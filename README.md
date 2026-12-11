<img src="web/icon.svg" alt="" width="72" align="left" hspace="12">

# Restruo

**One dashboard for all your Portainer instances, with a one-click repull + redeploy per
stack.** It replaces the per-stack ritual — log in → open stack → Editor → Update the
stack → tick *Re-pull image* → Deploy — and it replaces doing that on every machine
separately.

[![build](https://github.com/jwapps-app/restruo/actions/workflows/docker.yml/badge.svg)](https://github.com/jwapps-app/restruo/actions/workflows/docker.yml)
[![license: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)

![The Restruo dashboard: three Portainer instances with their stacks, update badges, and down-container alerts](docs/screenshot.png)

## What it does

- **Aggregates every Portainer you own** into one list — stacks *and* containers that
  aren't part of a stack.
- **Update button per stack**: repulls the image(s) and redeploys through the Portainer
  API, preserving env vars. Standalone containers are recreated on a fresh pull.
- **Tells you what actually needs updating.** It compares the digest of the image your
  container is *really running* against the registry, and badges only what's behind.
  Pinned tags (`postgres:16`) are deliberately left alone. **Update all** then touches
  only the flagged items.
- **Red dot for trouble** — containers that are stopped, or running but failing their
  healthcheck. A container that is *meant* to sit stopped can be
  [marked as such](#containers-that-are-meant-to-be-stopped), and is then left out of it.
- **Start / stop** per stack and container, so you can bring something back without
  logging into that machine's Portainer.
- **Cleans up after itself**: prune the leftover images your `:latest` updates leave
  behind, plus networks no container uses, and — only if you ask — every other image
  nothing needs any more and the unnamed volumes containers leave behind. A stack that is
  merely stopped [keeps its images and volumes](#cleaning-up), and a volume with a name is
  never removed.
- **Leaves alone what manages itself**: the containers of an application that runs its
  own, such as Nextcloud AIO, are [shown and never acted on](#applications-that-manage-their-own-containers).
- **Hands off, when you say so**: any stack or container can be
  [marked as not to be changed from Restruo](#hands-off) — still shown, never updated,
  stopped or started.
- **Installs as a web app.** Add it to your phone's home screen; a 30-day session means a
  force-closed app reopens signed in.
- Instances are added from a settings page — no config files, no restarts.

- **Works with Arcane too.** Add an [Arcane](https://getarcane.app) manager beside your
  Portainers and its projects appear in the same list with the same buttons, each stack
  shown once and labelled with whoever manages it — see
  [More than one manager](#more-than-one-manager).

Stateless apart from its instance list and a few display preferences: Portainer stays
the source of truth for stacks.
Built and tested against Portainer 2.x (Community Edition) and Arcane 3.

## Quick start

**Requirements:** Docker, and at least one Portainer 2.x instance you can reach.

Deploy as a Portainer stack (paste this into **Stacks → Add stack**) or with
`docker compose up -d`:

```yaml
services:
  restruo:
    image: ghcr.io/jwapps-app/restruo:latest
    container_name: restruo
    ports:
      - "8080:8080"
    volumes:
      - restruo-data:/data
    environment:
      - DASHBOARD_PASSWORD=change-me
    restart: unless-stopped

volumes:
  restruo-data:
```

Then open `http://<host>:8080`, sign in as `admin` with that password, and click
**⚙ Instances** to add your Portainers. For each one you can use:

- **Username & password** — the same login you use in the Portainer UI. Restruo exchanges
  it for a session token and re-authenticates when it expires. (Not for OAuth/SSO
  accounts.)
- **API token** — create one under **My account → Access tokens** in that Portainer.
  Preferred: it's revocable without changing your password.

Untick **Verify TLS certificate** for self-signed certs, and use **Test connection**
before saving. Instances persist in the `restruo-data` volume, so they survive updates.

### Configuration

Everything is optional except the password.

| Variable | Default | Purpose |
|----------|---------|---------|
| `DASHBOARD_PASSWORD` | — | **Required.** Dashboard login password |
| `RESTRUO_USERNAME` | `admin` | Dashboard login username |
| `RESTRUO_TITLE` | `Restruo` | Dashboard title |
| `RESTRUO_FLOATING_TAGS` | channel tags | Comma-separated tags treated as rolling. Defaults to the tags that name a channel rather than a version — `latest`, `lts`, `stable`, `release`, `edge`, `main`, `master`, `nightly`, `rolling`, `dev`. Set it to override |
| `RESTRUO_CHECK_VERSION_TAGS` | `false` | Also check tags that name a version (`mariadb:10.11`, `postgres:16-alpine`). They are republished under the same name, so they can have an update too — see [How updates work](#how-updates-work) |
| `RESTRUO_REFRESH_SECONDS` | `180` | How often an open dashboard re-reads container state. `0` disables |
| `RESTRUO_SMTP_USER` / `RESTRUO_SMTP_PASSWORD` | — | Your mail address and password — enough on its own for Gmail, Outlook, Yahoo, iCloud, or Fastmail |
| `RESTRUO_SMTP_HOST` | inferred from the address | Only needed for a provider not in that list, or your own relay |
| `RESTRUO_SMTP_PORT` | `587` | `587` for STARTTLS, `465` for SSL, `25` for a local relay |
| `RESTRUO_EMAIL_TO` | your own address | Where to send notifications (comma-separate several) |
| `RESTRUO_EMAIL_FROM` | `RESTRUO_SMTP_USER` | Sender address |
| `RESTRUO_SMTP_SECURITY` | `starttls` | `starttls`, `ssl`, or `none` |
| `RESTRUO_HELPER_IMAGE` | this build's image | Image the update helper runs from, for Portainer and agent updates — set it if your hosts pull from a mirror |
| `RESTRUO_REGISTRY_AUTH` | — | Logins for private registries, `host=user:token` (comma-separate several) — e.g. `ghcr.io=me:ghp_…` with a `read:packages` token |
| `RESTRUO_OWNER_PATHS` | each manager's usual directory | Where a manager keeps its compose projects, when it isn't the usual place: `manager=/absolute/path`, comma-separate several. See [More than one manager](#more-than-one-manager) |
| `RESTRUO_LOG_LEVEL` | `INFO` | How much Restruo logs: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |

For the rest (update-check interval, disabling auth, pre-seeding instances) mount a YAML
file at `/config/config.yaml` — see [`config.example.yaml`](config.example.yaml).

## How updates work

**A stopped stack stays stopped.** Redeploying one would start it, so Restruo doesn't:
it pulls the stack's images on that environment and leaves everything else alone, and the
stack starts on the new images whenever you next start it. A stopped standalone container
is recreated on the new image and then stopped again — Portainer's recreate always starts
what it creates, so it does run for a moment.

**Applying an update** to anything running does exactly what the Portainer UI does:

- **Git-based stack**: `PUT /api/stacks/{id}/git/redeploy` with
  `RepullImageAndRedeploy: true`.
- **Compose/editor stack**: fetches the current stack file, then `PUT /api/stacks/{id}`
  re-sending file and env vars with `PullImage: true`.
- **Standalone container**: Portainer's recreate action with a fresh pull.

Either way Restruo then watches the result. A stack is a success when its containers were
replaced and are all running; a standalone container when it has stayed up — not
restarting, and not failing its health check — for a few polls. A new image that rejects
the old configuration and exits is reported as a failure, with the container's last log
line, instead of a tick.

Env vars and the stack's `EndpointId` are always re-sent from the live stack object, so a
redeploy never wipes your environment. Swarm stacks use the compose path, which Portainer
performs as a rolling service update.

**Detecting an update** compares digests, downloading nothing:

- Only images on a **floating tag** are checked. A tag that names a *channel* moves under
  you — `latest`, `lts`, `stable`, `release`, `edge`, `main`, `nightly` — and all of those
  are checked by default. A tag containing a digit names a *version* you chose
  (`postgres:16-alpine`, `app:2026.07.2`), reads as **pinned**, and is left alone, which
  is the point of pinning. Override the list with `RESTRUO_FLOATING_TAGS`.
- A version tag is not as fixed as it looks. `mariadb:10.11` is published again under the
  same name for every 10.11.x patch release, and again whenever its base image gets a
  security fix; the tag stays put while the image behind it changes. Set
  `RESTRUO_CHECK_VERSION_TAGS=true` to have those checked too: a tag whose registry digest
  no longer matches what you run shows as **new build**, counts as an update, and is
  included in **Update all** and in notifications. Only an image pinned by digest
  (`name@sha256:…`) can never change, and that is never checked. Be aware of what turning
  this on means for a database: a newer build of `postgres:16` is a patch upgrade, and
  **Update all** will apply it.
- The comparison uses the digest of the image the container is *actually running*, not
  what the local tag points at — those drift apart when something re-pulls a tag without
  recreating the container.
- A different digest is only an update if the image *this host* runs changed. A tag on a
  multi-platform image points at an index, one image per platform, and the index is
  republished whenever any of them is rebuilt. Before calling it an update, Restruo looks
  inside both indexes and compares the image for the host's own platform; when it is the
  same one, the row reads up to date ("the tag was republished") instead of an update that
  pulling could never apply. This is done for what Arcane reports too, since Arcane
  compares whole tags. A lookup that fails never hides an update: it is then reported as
  before.
- Works anonymously against Docker Hub, ghcr.io, lscr.io and other v2 registries. An
  image with no repo digest was never pulled from a registry (built on the box, or made
  by the NAS itself) and is labelled **local** — there is nothing to compare it to. The
  exception is a container whose tag has since been re-pulled onto a newer image: the
  newer one is already on the host and only the container is behind, so that reads as an
  update waiting to be applied.
  Images in a registry that refuses anonymous access are labelled **private**; give
  Restruo a login with `RESTRUO_REGISTRY_AUTH` and they get checked like anything else.
  Neither counts as a failed check.
- A service behind a compose `profiles:` list is never started by Portainer, so its
  image is declared but not running. It shows as **not deployed** and is left alone.
- Runs every 6 hours (configurable) and whenever you hit **Refresh**, which reloads
  container state immediately and scans registries in the background.

## Email notifications

For a mainstream mail account, two variables are the whole setup:

```
RESTRUO_SMTP_USER=you@gmail.com
RESTRUO_SMTP_PASSWORD=your-app-password
```

The server, port, sender, and recipient are all inferred from that address (Gmail,
Outlook/Hotmail, Yahoo, iCloud and Fastmail are recognised; anything else needs
`RESTRUO_SMTP_HOST`). Restruo then emails you when a scheduled check finds something new — grouped by instance, one message per check, and only
for findings it hasn't already reported. Pressing **Refresh** never sends mail: you are
looking at the result already. Sending is outbound only, so nothing has to be
exposed to the internet and no HTTPS or reverse proxy is involved.

**⚙ Instances → Update notifications** shows the current setting and has a **Send test
email** button, so you can prove the settings work without waiting for the next check.

For Gmail, use an [App Password](https://support.google.com/accounts/answer/185833)
rather than your account password, with `smtp.gmail.com`, port `587`, STARTTLS.

## More than one manager

An instance is a Portainer or an [Arcane](https://getarcane.app) manager — choose which
when you add it. For Arcane, create an API key under *System → API Keys* and give Restruo
the manager's address, e.g. `http://192.168.1.20:3552`. A key that may only view
environments, projects, containers and Docker info shows everything; for the buttons it
also has to be allowed to deploy and bring down projects and to start, stop and update
containers. With a view-only key the buttons are there and Arcane refuses them.

An Arcane project gets the same three buttons as a Portainer stack, done by Arcane:

- **Update** pulls the project's images and brings it up again, replacing the containers
  whose image changed. Restruo then checks that they are running. A project that isn't
  running is only pulled, and stays down.
- **Stop** is `compose down`: the containers are removed, and the project shows as *not
  deployed* until you start it.
- **Start** brings it up.

Updates for what an Arcane instance runs are checked the way a Portainer's are: Restruo
asks Arcane what each container is running and what it was pulled as, and asks the
registry what the tag holds now. So **Refresh** shows an image pushed a minute ago, not
only once Arcane has next looked. Arcane's own finding is used where the registry gives
no answer: a private registry Arcane has a login for and Restruo has not, one that is
down or rate-limiting, a version tag that is not being watched, or an image Arcane cannot
show. Those rows say "found by Arcane". Where Arcane has no finding for a version tag
either, because its own look failed or it has not looked yet, Restruo asks the registry
about that tag after all, so the row is not left "unchecked" until Arcane's next look.
**Clean up** works on an Arcane instance as it does on a
Portainer one, with the same choices and the same care: a stopped container's network is
kept. [What it asks of Arcane](docs/arcane-api.md) is written down, with the API
description it was built from.

Two managers pointed at one Docker host both see every container on it. Restruo shows
each **once**, under the manager that owns it, and says who that is:

| Label | Meaning | Told by the directory it was deployed from |
|-------|---------|-----|
| `Portainer` | A Portainer stack | `/data/compose/<id>` |
| `Arcane` | An Arcane project | `/app/data/projects/<name>`, or wherever your Arcane says it keeps them |
| `Komodo` | A Komodo stack | `/etc/komodo/stacks/<name>` |
| `compose, by hand` | `docker compose up` in a directory of your own | anywhere else |
| `standalone` | A container that was just `docker run` | no compose labels at all |

A manager's stack is only ever changed through that manager: Restruo will not update or
stop an Arcane project by way of Portainer, nor a Portainer stack by way of Arcane, nor a
Komodo stack at all, whatever it is asked — the manager that owns it would no longer know
what it is running. Those rows are marked `read-only`. Containers nobody manages — run by
hand, or from a compose file of your own — keep their buttons, as before. Every
confirmation says which host and which manager is about to act.

Arcane is not stopped or replaced through Arcane, for the reason Portainer is not through
Portainer: the command would be cut off by its own effect.

An Arcane you have added tells Restruo where it keeps its projects. If a manager Restruo
cannot ask keeps them somewhere unusual, say so with `RESTRUO_OWNER_PATHS`
(`komodo=/opt/komodo/stacks`).

A project Arcane holds but has not deployed is listed as **not deployed** rather than
left out. And an instance that does not answer costs the page about four seconds, once:
it gets a card saying so, the others are drawn without waiting for it, and it fills in
when it responds. While it is down it is not waited for again.

## Applications that manage their own containers

Some applications are their own manager. Nextcloud AIO's master container creates the
rest of Nextcloud through the Docker socket and expects to be the only thing that ever
replaces, stops or starts those containers. No manager deployed them, so by the table
above they would be nobody's and keep their buttons — and pressing **Update** on one
recreates it outside AIO, which breaks Nextcloud until AIO has rebuilt it.

So Restruo treats such containers as the application's:

- the row is labelled with the application (`Nextcloud AIO`) and has no Update, Stop or
  Start. In their place is a **Manage in Nextcloud AIO** link, once you have said where
  that is;
- the server refuses an update, stop or start for one whatever it is sent, through
  Portainer and through Arcane alike;
- a newer image is still noted on the row, as text. It is not flagged, counted, part of
  **Update all** or emailed: the application updates its own containers;
- its volumes are never removed by [Clean up](#cleaning-up), used or not.

Status is shown as for any container, and one can still be
[marked as expected to be stopped](#containers-that-are-meant-to-be-stopped), which
changes nothing on the host.

Nextcloud AIO is built in and recognised on every host, by the compose project label
`nextcloud-aio` that AIO puts on each container it creates. Its master container does
not carry that label — it is whatever stack or project you deployed it as — and stays
with the manager that deployed it. AIO's volumes are recognised by the `nextcloud_aio_`
their names start with.

The address of the application's own page is a fact about your installation, so it is
not built in: open **⋯** on any of its rows and enter it (for AIO, usually
`https://<host>:8080`). One address serves every row of that application on that host.
It is kept in `app_managed.json` beside the instance list on the data volume. Further
applications can be added in the same file, each told by a compose project label, by
what its containers' names start with, or both:

```json
{
  "apps": [
    {"id": "mailcow", "name": "mailcow", "project": "mailcowdockerized",
     "namePrefix": "", "volumePrefix": "mailcowdockerized_"}
  ]
}
```

The file is read when Restruo starts. A container that a manager deployed is never
matched by such a rule, whatever it is called: it is that manager's.

## Hands off

Some things should be watched and never touched from a dashboard: a stack another tool
really looks after, a database that must not be bounced by a stray click, something you
are holding back on purpose. Nextcloud AIO's master container is the case this was made
for — a manager deployed it, so it has buttons, and yet AIO is what updates it.

Every row has a **⋯** button. Tick **Hands off** there and that stack or container:

- is still shown exactly as it is — its state, whether it is down, what it runs — with a
  `hands off` tag;
- has no Update, Stop or Start, and is left out of **Update all**;
- is refused by the server whatever it is sent. For a stack that covers each of its
  containers too;
- has a newer image noted on the row as text, and not flagged, counted or emailed.

If it is hands off because an [application](#applications-that-manage-their-own-containers)
looks after it, choose that application in the same place, and the row carries its
**Manage in …** link in place of the buttons.

Untick it to undo it. This guards against a slip; it is not a lock on anything. The
manager that deployed the stack can still change it in its own interface, and Restruo's
[Clean up](#cleaning-up) treats it as it did before.

A mark is the host's name, whether it is a stack or a container, and its name — so it
holds when the thing is recreated or updated, and whichever manager is showing it. Marks
are kept in `hands_off.json` beside the instance list on the data volume. If the server
cannot tell which machine a request is for at the moment it arrives, and something of
that name is marked on any machine, it refuses.

## Containers that are meant to be stopped

Some containers are stopped by design: a helper its application starts and stops for
itself (Nextcloud AIO's `nextcloud-aio-domaincheck`), a job that runs and exits. Shown as
they are, they look like something is wrong.

Every row has a **⋯** button. On a container's, tick **Expected to be stopped**, and while
that container is stopped it is shown greyed out as **stopped (expected)**: not red, not
counted in any "down" total, and an update for it is neither flagged, included in
**Update all**, nor emailed. Whenever it is running it is shown, counted and announced
like any other container — and so is one that is restarting or failing its healthcheck,
which is not what "meant to be stopped" covers. Untick it in the same place to undo it.

A stack's **⋯** has a tick box for each of its containers. A marked one that is stopped comes off the stack's
"down" count and is listed beside it as stopped (expected). The stack's own updates are
flagged as before: its images are the stack's, and redeploying it is how they are kept
current.

A mark is the host's name and the container's name, never the container's id, so it
holds when the container is recreated or updated, and whichever manager is showing it —
it carries over when a host moves from Portainer to Arcane. Marks are kept in
`expected_stopped.json` beside the instance list on the data volume, so they outlive
restarts and redeploys. Marking changes how Restruo shows a container and nothing on the
host.

## Managers and Apps

The switch beside the filter lays the page out one of two ways. **Managers**, the
default, shows each Portainer or Arcane with what runs under it. **Apps** puts together
whatever runs on two or more hosts under the same name: every copy of a `monitoring`
stack, every `arcane-agent`, each as one group with a row per host. Everything that runs
on a single host is listed after the groups, under *On one host only*.

In either view, tap the blue count of updates on a header ("⬆ 3 updates") to see only
the rows that have one, instead of scrolling a long list for them. The count turns solid
while the list is narrowed. Tap it again and the section goes back to how it was, closed
if it was closed; **Show everything** leaves it open on the whole list instead. A row
stays in view while it is being updated, so its result can be read, and once nothing in
the section has an update it goes back by itself.

A group's header counts what is down, what has an update and what could not be checked
across all its hosts. When some copies run the same image on another tag (an agent on
`:lts` where the rest follow `:latest`) it says how many, and pointing at that says which
hosts follow which tag. *Update all* never fixes that, as each copy only follows its own
tag. Copies that run other images altogether, like a central `monitoring` stack beside
small exporter ones, are taken as set up that way on purpose and not counted. Its *Update all* updates the
copies that have an update, each through its own manager, as that row's own button
would; hands off, an application's own containers and everything else the server
refuses are refused here too. A manager that could not be read is left out, and the
page says so.

Nothing is stored for this: the groups are worked out from what is on the page each
time, so a new host's `monitoring` joins its group by itself. Which layout was chosen is
remembered in the browser.

## Updating Portainer and its agents

Portainer cannot recreate these two itself. It relays every command for an agent
environment *through that agent*, and performs its own from its own container — so a
recreate stops the container carrying the command, and the create that should follow is
never sent. Asked to do it anyway, Portainer answers `Stop container error: error during
connect`, and leaves the container stopped with the new image pulled and unused.

Restruo gets round that with a **helper**: a short-lived container it starts on the
target host, from Restruo's own image, with the Docker socket mounted and no network.
The Docker daemon runs it — not the agent, not Portainer — so it keeps going while they
are down. It:

1. pulls the new image **first**, so a failed download touches nothing;
2. stops the old container and sets it aside;
3. creates the replacement with the same ports, mounts, networks, restart policy and
   settings — leaving out anything the old container merely inherited from its image, so
   the new image's own start command and environment apply;
4. waits for it to stay up, then removes the old one — or, if it doesn't, removes the new
   one and **puts the old one back**.

The environment is unreachable for about twenty seconds while an agent is swapped.

- **Agents** are included in **Update all**, but run last: every stack on an environment
  deploys through its agent, so replacing it mid-deploy would cut that deploy off.
- **Portainer itself** is never part of **Update all**. A new version upgrades its
  database on first start and that can't be undone by going back to the old image, so it
  takes its own click and its own warning. Back up first (Portainer → Settings → Backup).
- **Stopping** either is still refused — there would be nothing left to start it with.
- A *stack* that contains Portainer or an agent is still refused; the helper replaces
  single containers. Set `RESTRUO_HELPER_IMAGE` to run the helper from a mirror.
- What the helper assumes: a Linux host with the Engine socket at
  `/var/run/docker.sock`; that the target's image can be pulled without a login (it does
  not carry registry credentials); and that the container was created with the Engine
  API's standard fields — exotic settings are copied as found, not interpreted.

## Cleaning up

**Clean up** (per instance) prunes, by default, only *dangling* images — the untagged
old versions a re-pull leaves behind, which is where update leftovers accumulate — plus
networks that no container refers to. That is deliberately narrower than Docker's own
`network prune`, which treats a network as unused the moment nothing *running* is attached
and so deletes the network of a container that is merely stopped, or that crashed a few
seconds ago — after which that container can never start again. Restruo keeps any network
a container still points at, running or not.

When there is something worth removing, the instance's header says roughly how much the
default clean-up would free across every host of that instance ("≈ 1.5 GB to clear") in
a pill beside the others, and the button takes the same colour, as an update turns
*Update all* blue. Tap the pill for how many leftover images that is. With less than
50 MB to clear there is no pill and the button stays plain.
It is measured in the background when the page opens, on
**Refresh**, and after an update or a clean-up, from the image lists alone, so it never
holds the page up. Opening Clean up adds what the option for every other image would
free. Both are estimates: an old version shares layers with the new one, and Arcane does
not say how much, so a little less may be freed than shown. The result of the clean-up
says what actually was.

Two more options are off by default:

- **Every other image nothing needs** — the images of stacks you have removed, and
  anything pulled and never used.
- **Unnamed volumes nothing uses** — the anonymous volumes Docker makes for a container
  that asked for none in particular, left behind when that container was removed. This
  permanently deletes the data in them.

A volume that has a **name** is never removed, by either option or any other: an image
can be pulled again, and what was in a volume cannot. Named volumes that nothing uses are
listed in the result instead, so you can remove the ones you know are finished with by
hand (`docker volume rm <name>`). And a volume of an
[application that manages its own containers](#applications-that-manage-their-own-containers)
is not considered at all — Nextcloud AIO removes its containers and creates them again
whenever it updates, and for that moment nothing on the host uses Nextcloud's data.

Neither takes anything from a stack that is only **stopped**. Stopping a stack removes
its containers, so to Docker's own prune its images and volumes look exactly like
rubbish; Restruo does not use that prune for these two. For each host it asks every stack
that is still defined there — in any manager you have added, so a stack stopped in
Portainer is safe when the host is cleaned through Arcane, and the other way round —
what it uses: the images its file names, the volumes compose labelled as its own, and
any it declares `external`. Those are kept whether the stack is running or not, and the
result says how many were. Remove the stack, and the next clean-up takes its images.

What is left is removed one item at a time and never forced, so Docker's own refusal to
delete anything a container still uses — running or stopped — always stands. Where it
cannot be known what a stack uses, nothing is guessed:

- if an instance cannot be read at that moment, the two options are refused until it
  can (the default clean-up still runs);
- if a stopped stack's file cannot be read, or names its image through a variable that
  cannot be resolved, every named image and volume on that host is kept, and the result
  says which stack was the reason.

A stack Restruo cannot see is not protected by this: one brought down with
`docker compose down` by hand, or stopped in a manager you have not added, looks removed.
For an Arcane project, volumes it declares `external` are not recognised either, since
Arcane's listing does not include the compose file.

## Security

Restruo holds credentials that can redeploy anything on every machine you connect to it,
so keep auth on and keep it on your LAN. See [SECURITY.md](SECURITY.md) for what's stored
where, deployment expectations, and how to report a vulnerability.

A few behaviours worth knowing:

- **Changing `DASHBOARD_PASSWORD` signs every device out.** Sessions are signed with a
  key derived from the password, so a rotated password takes effect everywhere at once.
- **Ten failed logins from one address blocks that address for fifteen minutes**, for
  both the login form and HTTP basic auth. Failures are logged with the source address.
- **The container runs as an unprivileged user** (`restruo`, uid 1000). On start it makes
  `/data` writable by that user and drops root before the app runs — an existing volume
  from an earlier version needs nothing done to it.
- **Browser sessions must send an `X-Restruo: 1` header on any request that changes
  something** (the page does this itself). It stops a page on another port of the same
  host from reusing the session cookie. Basic-auth callers are unaffected.

## API

Every endpoint except `/healthz`, `/api/login`, `/api/ui-config` (which answers with only
the title, version and whether auth is on until you are signed in) and the static shell
requires auth (session cookie or HTTP basic, so `curl -u` works). There are no generated
API docs routes.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/instances` | Managed instances + reachability (never secrets) |
| POST | `/api/instances` | Add an instance. `type` is `portainer` (the default) or `arcane` |
| PUT | `/api/instances/{iid}` | Edit an instance (blank secret = keep existing) |
| DELETE | `/api/instances/{iid}` | Remove an instance |
| POST | `/api/instances/test` | Test a connection without saving |
| GET | `/api/stacks` | All stacks and standalone containers, with state. Each row has an `owner` (`portainer`, `arcane`, `komodo`, `cli`, `standalone`, or `app` with `managedBy: {id, name, url}`), `readOnly`, `handsOff`, and its `host` |
| GET | `/api/hands-off` | What is marked as not to be changed from here: `[{host, kind, name, app}]` |
| POST | `/api/hands-off` | Mark a stack or container, or unmark it: `{"host": …, "kind": "stack"\|"container", "name": …, "on": true, "app": ""}`. `app` is optionally a managed application's id |
| GET | `/api/managed-apps` | The applications whose containers are theirs alone to change, and where each is managed: `{apps, urls}` |
| POST | `/api/managed-apps/url` | Say where one is managed on a host: `{"app": "nextcloud-aio", "host": …, "url": "https://…"}`. A blank `url` forgets it |
| GET | `/api/expected-stopped` | The containers marked as meant to be stopped: `[{host, name}]` |
| POST | `/api/expected-stopped` | Mark one, or unmark it: `{"host": …, "name": …, "expected": true}`. `host` is a row's `host` |
| POST | `/api/instances/{iid}/stacks/{sid}/update` | Repull + redeploy one stack |
| POST | `/api/instances/{iid}/stacks/{sid}/start`, `/stop` | Start or stop a stack |
| POST | `/api/instances/{iid}/containers/{cid}/update?endpointId=` | Repull + recreate one container. `endpointId` is required: ids are unique per host, and cloned hosts share them |
| POST | `/api/instances/{iid}/containers/{cid}/start`, `/stop` — `?endpointId=` | Start or stop a container |
| GET | `/api/instances/{iid}/reclaimable` | What Clean up would free, removing nothing: `{leftovers, leftoverImages, hosts, errors}` in bytes; with `?thorough=true` also `unused`/`unusedImages` for every other image, `null` with `unsureReason` when that cannot be worked out just now |
| POST | `/api/instances/{iid}/prune` | Remove unused images, networks and unnamed volumes. The answer's `kept` says what was left on purpose |
| GET | `/api/jobs/{id}` | Progress of a redeploy that outlived its request (see below) |
| GET | `/api/updates` | Cached update-check results |
| POST | `/api/check-updates` | Run an update check now |
| POST | `/api/login`, `/api/logout` | Session cookie in / out |
| GET | `/healthz` | Liveness (no auth) |

A stack or container update waits for the deploy and reports what happened. If that
takes longer than 25 seconds the response is `202` with a `jobId`; poll `/api/jobs/{id}`
until `done` is true and read `result`. The page does this for you — it exists so an
update behind a reverse proxy isn't cut off mid-deploy by the proxy's timeout.

Session-cookie requests that change something must also send `X-Restruo: 1`; basic auth
(`curl -u`) does not need it.

For an Arcane instance the stack id is the project's id, and the stack routes take
`?endpointId=` too: a project is found on its host. Any of these routes answers `400` for
something another manager owns.

## Deployment notes

Restruo runs as a single process. Jobs in progress, the one-at-a-time rules, login
throttling and the update cache live in that process, so run **one** replica with one
worker (the default command does). Updating Restruo itself restarts it, which forgets any
job that was in flight — the deploy it started carries on in Portainer regardless.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
DASHBOARD_PASSWORD=dev .venv/bin/uvicorn app.main:app --reload --port 8080
.venv/bin/pytest
```

The backend is FastAPI (`app/`), the frontend is one dependency-free `web/index.html`,
and the tests mock Portainer and the registries with `httpx.MockTransport` — no live
instance needed.

Where things live in `app/`:

| Module | What it holds |
|--------|---------------|
| `main.py` | Routes and wiring only: parse the request, call one function, shape the response |
| `auth.py` | Sessions, the login limiter, and the dependency every data endpoint sits behind |
| `actions.py` | What each button does: update, start, stop, clean up — and what it checks first |
| `operations.py` | What may run at once, and the jobs that outlive their request |
| `outcome.py` | Watching a redeploy or a recreated container until it has settled |
| `inventory.py` | The one walk of an instance: stacks, their containers, and the rest |
| `dashboard.py` | The rows the page is sent, with every flag the page needs to draw them |
| `updates.py`, `registry.py` | The update check and the registry client behind it |
| `portainer.py` | The Portainer client, and reading compose files and images |
| `helper.py`, `helper_runner.py` | The helper that replaces Portainer or an agent, and the side that starts it |
| `health.py`, `timing.py`, `errors.py` | The single definitions of "is it working", every deadline, and every error message |
| `config.py`, `instances.py`, `notifiers.py` | Settings, the instance store, and mail |

The page never decides anything from an image name or a state word: the server sends
each row with what it needs (`helper`, `selfCritical`, `stopped`, `running`, `isSelf`).

## Alternatives

Worth knowing about, because they may fit you better:

- **[Watchtower](https://github.com/containrrr/watchtower)** — automatic scheduled
  updates. Hands-off, but no dashboard and it can fight Portainer's view of stacks.
- **[What's-Up-Docker](https://github.com/getwud/wud)** — excellent update *detection* and
  notifications, per-container rather than per-stack.
- **Portainer stack webhooks** — a redeploy URL per stack; fine for one or two, no
  aggregation.
- **Portainer Agent** — consolidates machines into one Portainer as environments. Changes
  your topology and still has no bulk one-click repull.

Restruo exists for the specific gap: several independent Portainers, one page, a manual
button per stack, and a badge that tells you which button is worth pressing.

## License

[AGPL-3.0](LICENSE) — you're free to use, modify, and self-host this software;
if you run a modified version as a network service, you must make your source
available to its users.
