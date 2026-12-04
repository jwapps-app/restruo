# What Restruo asks of Arcane

Restruo reads an [Arcane](https://getarcane.app) manager through its HTTP API. This is
the whole of what it uses — the surface to re-check when Arcane publishes a new major
version. Everything here was taken from Arcane's own OpenAPI description, saved beside
this file as [`arcane-openapi-v3.2.1.json`](arcane-openapi-v3.2.1.json) (from
`GET /api/openapi.json` on a v3.2.1 manager; the `servers` address in it was replaced
with a placeholder, nothing else).

## Calls

All paths are under `/api`. Every call but the first sends the key in an `X-API-Key`
header.

### Reading

These are all a dashboard or an update check makes; they are `GET`s and change nothing.

| Call | Used for |
|------|----------|
| `GET /app/version` | The version shown beside the instance, and the warning when its major version is not one Restruo was written against. Needs no key |
| `GET /agents` | The environments (Docker hosts) this manager reaches. `id` `"0"` is the manager's own host |
| `GET /agents/{id}/projects` | The compose projects Arcane holds for one environment, with what Arcane found when it last checked their images |
| `GET /agents/{id}/containers?includeInternal=true&includeHidden=true` | Every container on that host, so the ones that belong to no project can be shown and so the same container can be recognised when Portainer reports it too |
| `GET /agents/{id}/system/docker/info` | The host's own name (`Name`), when the environment does not carry one, and its platform (`OSType`, `Architecture`) |
| `GET /agents/{id}/images/{id or name}` (`id`, `repoDigests`, `os`, `architecture`) | What a container is running, so the registry can be asked whether its tag now holds something else |

Lists are paged (`start`, `limit`); Restruo asks for 100 at a time and follows
`pagination.hasNextPage`. Errors arrive as `application/problem+json`
(`title`, `status`, `detail`) and are shown as Arcane worded them.

### Acting

Made only when a button is pressed, and only on what Arcane owns or nobody does.

| Call | Button |
|------|--------|
| `POST /agents/{id}/projects/{projectId}/deploy?action=redeploy` | **Update** on a running project: pull, then up |
| `POST /agents/{id}/projects/{projectId}/deploy?action=pull` | **Update** on a project that is not running: pull, and nothing else |
| `POST /agents/{id}/projects/{projectId}/deploy?action=up` | **Start** on a project |
| `POST /agents/{id}/projects/{projectId}?action=down` | **Stop** on a project |
| `POST /agents/{id}/updater/projects/{projectId}/check` | After an update, so Arcane's finding about the project is current |
| `POST /agents/{id}/containers/{containerId}/update` | **Update** on a container in no project |
| `POST /agents/{id}/containers/{containerId}?action=start` / `stop` | **Start** / **Stop** on one |

The `deploy` calls answer `200` with a stream (`application/x-json-stream`) whatever
happens: one JSON object per line — `{"log": "…"}` for compose's output, `{"error": "…"}`
when it fails, and `{"done": true}` last. Restruo reads the stream for the outcome, treats
one that ends without `done` as a failure, and then looks at the project's containers
itself before calling it a success. The others answer
`{"success", "data": {"message"}}`; a container update answers with what was done to it
(`items[].status`, `error`, `updateApplied`).

**Clean up** makes these, on every environment whose agent is connected:

| Call | For |
|------|-----|
| `POST /agents/{id}/images/prune` with `{"dangling": true}` | Leftover (untagged) images. Never with `false` |
| `GET /agents/{id}/networks`, then `DELETE /agents/{id}/networks/{networkId}` | Networks no container points at, one by one |
| `GET /agents/{id}/images` (`id`, `repoTags`, `repoDigests`, `inUse`), then `DELETE /agents/{id}/images/{name}` | Every other image nothing needs, one name at a time, only when asked for |
| `GET /agents/{id}/volumes` (`name`, `driver`, `inUse`, `labels`), then `DELETE /agents/{id}/volumes/{volumeName}` | Unnamed volumes nothing uses, one by one, only when asked for. One is unnamed by its made-up 64-digit name — Arcane 3.2.1's listing leaves out Docker's `com.docker.volume.anonymous` label, which is what says so through Portainer; a named volume is never deleted |
| `GET /agents/{id}/system/df` (`unusedImagesBytes`, `unusedVolumesBytes`) | Before and after, to say how much was freed |

Arcane's own prunes are deliberately not used for anything but untagged images.
`networks/prune` is Docker's, which removes the network of a container that is merely
stopped, and that container can then never start; Restruo lists the networks and the
containers and removes only what nothing points at. `images/prune` with `dangling: false`,
`volumes/prune` and `system/prune` cannot be told to leave alone what a project that was
brought down still needs, so images and volumes are listed and removed individually
(`app/cleanup.py`). `force` is never sent: Arcane then answers `409` for anything a
container still uses, and that is taken as the answer.

An image is removed by name (`…/images/ghcr.io%2Facme%2Fapp:1`), not by id: by id, Docker
refuses an image that has more than one name unless forced. Verified against v3.2.1.

No project, container or file is created, edited or deleted through Arcane, and Arcane's
own containers are not stopped or replaced through it.

Arcane calls its environments *agents* in the API: the paths are `/agents/{id}/…`.
There is no `/environments`.

## Fields

Only these are read. Anything else in a response is dropped as it arrives.

**Environment** — `id`, `name`, `enabled`, `connected`, `status`, `agentHost.hostname`.
A disabled environment is skipped; one whose agent is not connected is reported as such
rather than asked.

**Project** — `id`, `name`, `path`, `projectsRoot`, `status`, `isDiscovered`,
`gitRepositoryURL`, `updatedAt`; from `services[]` only `image`; from
`runtimeServices[]` only `containerId` and `image`; from `updateInfo` only
`updateInfoByRef` and `imageRefs`.

A project listing also carries `composeContent`, `envContent`, `overrideContent`,
`includeFiles` and each service's `environment` — the compose file and its secrets.
**None of it is kept**, not in memory past the response and not in a log. The tests
feed secrets through every one of those fields and check that none comes out.

**Container** — `id`, `names`, `image`, `imageId`, `state`, `status`, the three compose
labels that say which project it belongs to and where that was deployed from, and
`updateInfo` (`hasUpdate`, `error`, `currentVersion`, `latestVersion`, `updateType`,
`checkTime`). Other labels are dropped: people put tokens in them.

## What Restruo decides for itself

- **Whether a project is running** comes from its containers on the host, not from
  Arcane's `status` word, so a project reads the same as a Portainer stack in the same
  state. Arcane's word is passed along as `managerStatus`.
- **Whether there is an update** is asked of the registry directly, as for a Portainer's
  hosts, so it is as fresh as the check and not as Arcane's last look. Arcane's own
  finding (`updateInfo`) is used where the registry gives no answer — a login only Arcane
  has, a registry that is down or rate-limiting, a version tag that is not watched, an
  image that cannot be inspected — and an update it reports is then kept only where this
  host's image changed. Restruo never asks Arcane to run a check of its own.
- **Who owns a project** comes from the directory it was deployed from. Arcane says
  where it keeps its projects (`projectsRoot`), and Restruo learns that from it.

## Version

Written against Arcane 3. A manager that reports another major version is still read,
with a warning beside its name, since the calls above may have moved.
