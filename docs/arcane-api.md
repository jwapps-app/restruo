# What Restruo asks of Arcane

Restruo reads an [Arcane](https://getarcane.app) manager through its HTTP API. This is
the whole of what it uses — the surface to re-check when Arcane publishes a new major
version. Everything here was taken from Arcane's own OpenAPI description, saved beside
this file as [`arcane-openapi-v3.2.1.json`](arcane-openapi-v3.2.1.json) (from
`GET /api/openapi.json` on a v3.2.1 manager; the `servers` address in it was replaced
with a placeholder, nothing else).

Restruo sends **only `GET` requests** to Arcane. It starts, stops, deploys and deletes
nothing there.

## Calls

All paths are under `/api`. Every call but the first sends the key in an `X-API-Key`
header.

| Call | Used for |
|------|----------|
| `GET /app/version` | The version shown beside the instance, and the warning when its major version is not one Restruo was written against. Needs no key |
| `GET /agents` | The environments (Docker hosts) this manager reaches. `id` `"0"` is the manager's own host |
| `GET /agents/{id}/projects` | The compose projects Arcane holds for one environment, with what Arcane found when it last checked their images |
| `GET /agents/{id}/containers?includeInternal=true&includeHidden=true` | Every container on that host, so the ones that belong to no project can be shown and so the same container can be recognised when Portainer reports it too |
| `GET /agents/{id}/system/docker/info` | The host's own name (`Name`), when the environment does not carry one |

Lists are paged (`start`, `limit`); Restruo asks for 100 at a time and follows
`pagination.hasNextPage`. Errors arrive as `application/problem+json`
(`title`, `status`, `detail`) and are shown as Arcane worded them.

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
`updateInfoByRef`.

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
- **Whether there is an update** comes from Arcane's own check, not a second one by
  Restruo: an image Arcane has not checked is reported as unknown, with that reason.
- **Who owns a project** comes from the directory it was deployed from. Arcane says
  where it keeps its projects (`projectsRoot`), and Restruo learns that from it.

## Version

Written against Arcane 3. A manager that reports another major version is still read,
with a warning beside its name, since the calls above may have moved.
