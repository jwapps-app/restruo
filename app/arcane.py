"""Reading an Arcane manager.

Arcane (getarcane.app) keeps compose projects the way Portainer keeps stacks.
One manager fronts many hosts: each is an "environment", reached through an
agent that dials out to the manager. This module is the client and the
reading of it; what Restruo does through Arcane is in arcane_actions.py.

The contract is Arcane's own OpenAPI document, kept in
docs/arcane-openapi-v3.2.1.json; docs/arcane-api.md lists the calls made
here and the fields read from each, which is the surface to re-check when
Arcane is upgraded.

What Arcane sends is cut down to the fields this module names the moment it
arrives. A project comes with its compose file and its .env — which is where
the passwords are — and none of that is kept, logged or passed on.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

import httpx

from . import status, timing
from .errors import ArcaneError, describe
from .health import container_is_down, is_stopped
from .ownership import PROJECT_LABEL, SWARM_STACK_LABEL, WORKING_DIR_LABEL
from .registry import Platform, is_digest, platform_of
from .portainer import (
    container_name,
    image_names,
    is_restruo_image,
    networks_safe_to_remove,
    normalize_container,
    stack_member,
)

logger = logging.getLogger("restruo.arcane")

# The major version this was written against. Another one may have moved
# things; the dashboard says so rather than guessing.
SUPPORTED_MAJOR = 3

PAGE_SIZE = 100
MAX_PAGES = 50

# Ids go into URLs and into the page. Arcane's are short opaque strings
# ("0" for the manager's own host); anything else is not acted on.
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_CONTAINER_ID_RE = re.compile(r"[0-9a-fA-F]{12,64}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,254}")
_VOLUME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")

# The only labels read from a container: which compose project it belongs
# to and where that was deployed from. Labels can hold anything, so the rest
# is dropped.
_KEPT_LABELS = (WORKING_DIR_LABEL, PROJECT_LABEL, SWARM_STACK_LABEL,
                "com.docker.compose.service")

_UPDATE_FIELDS = ("hasUpdate", "error", "currentDigest", "latestDigest",
                  "currentVersion", "latestVersion", "updateType", "checkTime")


# Arcane's own containers. Stopping or replacing one through Arcane takes
# away the thing carrying the command, the way Portainer's agent does.
_OWN_IMAGE_RE = re.compile(r"(^|/)(getarcaneapp|ofkm)/(arcane|manager|agent)[a-z-]*([:@]|$)")


def is_arcane_image(image: str) -> bool:
    return bool(_OWN_IMAGE_RE.search((image or "").lower()))


def _well_formed_id(value) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _update_info(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    return {key: raw.get(key) for key in _UPDATE_FIELDS}


def _container(raw: dict) -> dict | None:
    """One container, in the shape the Docker API (and so the rest of this
    codebase) uses, plus what Arcane's watcher last said about its image."""
    cid = raw.get("id")
    if not isinstance(cid, str) or not _CONTAINER_ID_RE.fullmatch(cid):
        return None
    labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
    return {
        "Id": cid,
        "Names": [n for n in (raw.get("names") or []) if isinstance(n, str)],
        "Image": str(raw.get("image") or ""),
        "ImageID": str(raw.get("imageId") or ""),
        "State": str(raw.get("state") or ""),
        "Status": str(raw.get("status") or ""),
        "Labels": {k: str(labels[k]) for k in _KEPT_LABELS if labels.get(k)},
        # Which volumes it mounts, by name, and nothing else about them.
        "Mounts": [{"Name": str(m["name"])} for m in (raw.get("mounts") or [])
                   if isinstance(m, dict) and m.get("name")],
        "update": _update_info(raw.get("updateInfo")),
    }


def _project(raw: dict) -> dict | None:
    if not _well_formed_id(raw.get("id")):
        return None
    updates = raw.get("updateInfo") if isinstance(raw.get("updateInfo"), dict) else {}
    by_ref = updates.get("updateInfoByRef") if isinstance(updates.get("updateInfoByRef"), dict) else {}
    return {
        "id": raw["id"],
        "name": str(raw.get("name") or raw.get("composeName") or raw.get("dirName") or raw["id"]),
        "path": str(raw.get("path") or ""),
        "root": str(raw.get("projectsRoot") or ""),
        # Arcane's own word for its state, shown as-is; nothing is decided on it.
        "status": str(raw.get("status") or ""),
        "discovered": bool(raw.get("isDiscovered")),
        "git": bool(raw.get("gitRepositoryURL")),
        "updatedAt": raw.get("updatedAt") or raw.get("createdAt"),
        # What it would run: the image of each service in its compose file,
        # or the images Arcane's watcher lists for it when the listing leaves
        # the services out.
        "declared": [
            str(s["image"]) for s in (raw.get("services") or [])
            if isinstance(s, dict) and s.get("image")
        ] or [str(ref) for ref in (updates.get("imageRefs") or []) if isinstance(ref, str) and ref],
        # What Arcane sees running for it.
        "runtime": [
            {"containerId": str(s.get("containerId") or ""), "image": str(s.get("image") or "")}
            for s in (raw.get("runtimeServices") or []) if isinstance(s, dict)
        ],
        "updates": {str(ref): _update_info(info) for ref, info in by_ref.items()},
    }


class ArcaneClient:
    """Async client for one Arcane manager, authenticated with an API key
    (System → API Keys in Arcane). Reading needs only permission to view;
    updating, starting and stopping need the key to allow those."""

    kind = "arcane"

    def __init__(self, instance, transport: httpx.AsyncBaseTransport | None = None):
        self.instance = instance
        self._injected_transport = transport
        self._client = self._new_client(timing.READ_TIMEOUT)
        # Actions get a pool of their own: a deploy streams for as long as it
        # pulls, and must not be cut off when a failed poll resets the other.
        self._acting = self._new_client(timing.REDEPLOY_TIMEOUT)

    def _new_client(self, read_timeout: float) -> httpx.AsyncClient:
        transport = self._injected_transport
        if transport is None:
            transport = httpx.AsyncHTTPTransport(verify=self.instance.verify_tls)
        return httpx.AsyncClient(
            base_url=self.instance.base_url,
            headers={"X-API-Key": self.instance.api_key or ""},
            timeout=httpx.Timeout(read_timeout, connect=timing.CONNECT_TIMEOUT),
            transport=transport,
        )

    async def reconnect(self) -> None:
        """Start the next poll from a clean connection pool. Only reads run
        on it, so the old pool can go at once."""
        old, self._client = self._client, self._new_client(timing.READ_TIMEOUT)
        try:
            await old.aclose()
        except Exception:
            pass

    async def aclose(self) -> None:
        await self._client.aclose()
        await self._acting.aclose()

    @staticmethod
    def _problem(response: httpx.Response) -> ArcaneError:
        # Arcane answers errors as RFC 7807 problems: title, status, detail.
        try:
            body = response.json()
            message = body.get("detail") or body.get("title") or response.text
        except (ValueError, AttributeError):
            message = response.text
        return ArcaneError(response.status_code, str(message).strip() or "no reason given")

    async def _get(self, path: str, params: dict | None = None) -> dict:
        response = await self._client.get(f"/api{path}", params=params)
        if response.is_error:
            raise self._problem(response)
        body = response.json()
        if not isinstance(body, dict):
            raise ArcaneError(response.status_code, f"unexpected answer from {path}")
        return body

    async def _paged(self, path: str, params: dict | None = None) -> list[dict]:
        """Every item of a listing. Arcane pages at twenty by default, which
        is fewer than the containers on one busy host."""
        items: list[dict] = []
        for page in range(MAX_PAGES):
            body = await self._get(path, {**(params or {}), "start": page * PAGE_SIZE,
                                          "limit": PAGE_SIZE})
            batch = body.get("data") or []
            items.extend(item for item in batch if isinstance(item, dict))
            more = (body.get("pagination") or {}).get("hasNextPage")
            if not more or len(batch) < PAGE_SIZE:
                break
        return items

    async def version(self) -> str:
        """The manager's version, e.g. "v3.2.1". Needs no key."""
        body = await self._get("/app/version")
        return str(body.get("displayVersion") or body.get("currentVersion") or "")

    async def list_environments(self) -> list[dict]:
        """The hosts this manager fronts: its own, and one per agent."""
        out = []
        for raw in await self._paged("/agents"):
            if not _well_formed_id(raw.get("id")):
                logger.warning("Ignoring an environment with a malformed id: %r", str(raw.get("id"))[:60])
                continue
            host = raw.get("agentHost") if isinstance(raw.get("agentHost"), dict) else {}
            out.append({
                "id": raw["id"],
                "name": str(raw.get("name") or f"env {raw['id']}"),
                "status": str(raw.get("status") or ""),
                "enabled": raw.get("enabled") is not False,
                "connected": raw.get("connected"),      # None when Arcane does not say
                "hostname": str(host.get("hostname") or ""),
            })
        return out

    async def list_projects(self, environment_id: str) -> list[dict]:
        projects = []
        for raw in await self._paged(f"/agents/{environment_id}/projects"):
            project = _project(raw)
            if project is None:
                logger.warning("Ignoring a project with a malformed id: %r", str(raw.get("id"))[:60])
            else:
                projects.append(project)
        return projects

    async def list_containers(self, environment_id: str) -> list[dict]:
        """All containers on the host — Arcane's own included, so this sees
        what the Docker socket sees and can be compared with another manager."""
        raws = await self._paged(
            f"/agents/{environment_id}/containers",
            {"includeInternal": "true", "includeHidden": "true"},
        )
        return [c for c in map(_container, raws) if c is not None]

    async def _docker_info(self, environment_id: str) -> dict:
        body = await self._get(f"/agents/{environment_id}/system/docker/info")
        return body.get("data") if isinstance(body.get("data"), dict) else body

    async def docker_hostname(self, environment_id: str) -> str:
        """The host's own name, from its Docker engine."""
        return str((await self._docker_info(environment_id)).get("Name") or "")

    async def docker_platform(self, environment_id: str) -> Platform | None:
        """Which image of a multi-platform tag this host runs; None when its
        engine does not say."""
        info = await self._docker_info(environment_id)
        return platform_of(info.get("OSType"), info.get("Architecture"))


    # --- changing things -------------------------------------------------------

    async def _post(self, path: str, params: dict | None = None, *,
                    body: dict | None = None, method: str = "POST") -> dict:
        """An action Arcane answers when it is done: {"data": …, "success"}."""
        response = await self._acting.request(method, f"/api{path}", params=params, json=body)
        if response.is_error:
            raise self._problem(response)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ArcaneError(response.status_code, f"unexpected answer from {path}")
        if body.get("success") is False:
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            raise ArcaneError(response.status_code, str(data.get("message") or "Arcane said it failed"))
        return body.get("data") if isinstance(body.get("data"), dict) else {}

    async def project_action(self, environment_id: str, project_id: str, action: str) -> str:
        """`down` (compose down: the containers are removed) or `restart`."""
        data = await self._post(f"/agents/{environment_id}/projects/{project_id}",
                                {"action": action})
        return str(data.get("message") or "")

    async def deploy(self, environment_id: str, project_id: str, action: str) -> list[str]:
        """`up`, `redeploy` (pull, then up) or `pull`. Arcane streams compose's
        progress as lines of JSON and ends with {"done": true}; a failure is
        a line with "error" in it — the HTTP status is 200 either way, so the
        stream is what says how it went. Returns what compose printed."""
        log: list[str] = []
        finished = False
        async with self._acting.stream(
            "POST", f"/api/agents/{environment_id}/projects/{project_id}/deploy",
            params={"action": action}, json={},
        ) as response:
            if response.is_error:
                await response.aread()
                raise self._problem(response)
            async for line in response.aiter_lines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error"):
                    error = event["error"]
                    if isinstance(error, dict):
                        error = error.get("message") or error
                    raise ArcaneError(response.status_code, str(error).strip())
                if isinstance(event.get("log"), str) and event["log"].strip():
                    log.append(event["log"].strip())
                if event.get("done"):
                    finished = True
        if not finished:
            raise ArcaneError(502, "Arcane's answer ended before it said the work was done")
        return log

    async def container_action(self, environment_id: str, container_id: str, action: str) -> str:
        """`start`, `stop` or `restart`."""
        data = await self._post(f"/agents/{environment_id}/containers/{container_id}",
                                {"action": action})
        return str(data.get("message") or "")

    async def update_container(self, environment_id: str, container_id: str) -> dict:
        """Pull the container's image and replace it if that brought a new
        one. Answers with what Arcane did: {"status", "error", "applied"}."""
        data = await self._post(f"/agents/{environment_id}/containers/{container_id}/update")
        items = [i for i in (data.get("items") or []) if isinstance(i, dict)]
        item = next((i for i in items if i.get("resourceId") == container_id), None) \
            or (items[0] if items else {})
        return {
            "status": str(item.get("status") or ""),
            "error": str(item.get("error") or ""),
            "applied": bool(item.get("updateApplied")),
        }

    # --- cleaning up ---------------------------------------------------------------
    #
    # Named and shaped as PortainerClient's, so cleanup.prune_endpoints serves
    # both: an environment here is what an endpoint is there.

    async def prune_images(self, environment_id: str) -> dict:
        """Remove leftover images: the untagged ones a re-pull leaves behind.
        Never every unused image — see cleanup.py."""
        data = await self._post(f"/agents/{environment_id}/images/prune", body={"dangling": True})
        return {"ImagesDeleted": data.get("imagesDeleted") or [],
                "SpaceReclaimed": data.get("spaceReclaimed") or 0}

    # What cleanup.py removes one at a time. Arcane's own prunes are not
    # used for these: none of them can be told to leave a stack's things
    # alone. Nothing is forced, so Docker's refusal to delete what a
    # container still uses stands, and is taken as the answer.

    async def _remove(self, path: str) -> bool:
        try:
            await self._post(path, method="DELETE")
        except ArcaneError as exc:
            if exc.status_code in (404, 409):
                return False
            raise
        return True

    async def get_image_info(self, environment_id: str, image: str) -> dict:
        """One image on the host, by id or by name, in the shape Docker's own
        inspect gives it: its id, the registry digests it was pulled as, and
        the platform it is for. What the update check needs to ask a
        registry about it directly, as it does for a Portainer's hosts."""
        if not (_IMAGE_ID_RE.fullmatch(image or "") or _IMAGE_NAME_RE.fullmatch(image or "")):
            raise ValueError(f"Not an image reference: {str(image)[:80]!r}")
        body = await self._get(f"/agents/{environment_id}/images/{quote(image, safe=':')}")
        data = body.get("data") if isinstance(body.get("data"), dict) else body

        def text(key: str) -> str:
            return data.get(key) if isinstance(data.get(key), str) else ""

        def names(key: str) -> list[str]:
            return [n for n in data.get(key) or [] if isinstance(n, str)]

        return {"Id": text("id"), "RepoTags": names("repoTags"), "RepoDigests": names("repoDigests"),
                "Os": text("os"), "Architecture": text("architecture"), "Variant": text("variant")}

    async def list_images(self, environment_id: str) -> list[dict]:
        return [
            {"Id": i["id"],
             "RepoTags": [t for t in (i.get("repoTags") or []) if isinstance(t, str)],
             "RepoDigests": [d for d in (i.get("repoDigests") or []) if isinstance(d, str)],
             "InUse": bool(i.get("inUse")),
             "Size": i.get("size") if isinstance(i.get("size"), int) else 0}
            for i in await self._paged(f"/agents/{environment_id}/images")
            if isinstance(i.get("id"), str) and _IMAGE_ID_RE.fullmatch(i["id"])
        ]

    async def remove_image(self, environment_id: str, image: dict) -> bool:
        """Remove an image by taking away each of its names; it goes with
        the last one. True when it is gone. By name and not by id: Docker
        will not remove an image with more than one name by its id unless
        forced, and forcing is what must never happen."""
        gone = [
            await self._remove(f"/agents/{environment_id}/images/{quote(name, safe=':')}")
            for name in image_names(image) if _IMAGE_NAME_RE.fullmatch(name)
        ]
        return bool(gone) and len(gone) == len(image_names(image)) and all(gone)

    async def list_volumes(self, environment_id: str) -> list[dict]:
        out = []
        for v in await self._paged(f"/agents/{environment_id}/volumes"):
            labels = v.get("labels") if isinstance(v.get("labels"), dict) else {}
            if isinstance(v.get("name"), str) and _VOLUME_NAME_RE.fullmatch(v["name"]):
                out.append({
                    "Name": v["name"], "Driver": str(v.get("driver") or "local"),
                    "InUse": bool(v.get("inUse")),
                    "Labels": {k: str(labels[k]) for k in (PROJECT_LABEL, SWARM_STACK_LABEL)
                               if labels.get(k)},
                })
        return out

    async def remove_volume(self, environment_id: str, name: str) -> bool:
        return await self._remove(f"/agents/{environment_id}/volumes/{name}")

    async def disk_usage(self, environment_id: str) -> dict:
        """Bytes that unused images and unused volumes hold, to tell what a
        removal freed."""
        data = (await self._get(f"/agents/{environment_id}/system/df")).get("data") or {}
        return {"images": data.get("unusedImagesBytes") or 0,
                "volumes": data.get("unusedVolumesBytes") or 0}

    async def _networks_and_their_users(self, environment_id: str) -> tuple[list[dict], list[dict]]:
        """Every network and every container on the host, as the Docker API
        shapes them, with just what says which container points at which
        network."""
        networks = [
            {"Id": n.get("id"), "Name": n.get("name"), "Scope": n.get("scope") or "local"}
            for n in await self._paged(f"/agents/{environment_id}/networks")
            if not n.get("isDefault")
        ]
        users = []
        for raw in await self._paged(f"/agents/{environment_id}/containers",
                                     {"includeInternal": "true", "includeHidden": "true"}):
            settings = raw.get("networkSettings") if isinstance(raw.get("networkSettings"), dict) else {}
            attached = settings.get("networks") if isinstance(settings.get("networks"), dict) else {}
            host = raw.get("hostConfig") if isinstance(raw.get("hostConfig"), dict) else {}
            users.append({
                "HostConfig": {"NetworkMode": host.get("networkMode")},
                "NetworkSettings": {"Networks": {
                    name: {"NetworkID": (ep or {}).get("networkId")}
                    for name, ep in attached.items() if isinstance(ep, dict) or ep is None
                }},
            })
        return networks, users

    async def remove_unused_networks(self, environment_id: str) -> tuple[int, list[str]]:
        """Remove networks no container refers to. Returns (removed, errors).

        Not Arcane's network prune, which is Docker's: that deletes the
        network of a container that is merely stopped, and the container can
        then never start again. A network is kept here if any container,
        running or not, still points at it — the rule portainer.py applies.
        If the containers cannot be listed, nothing is removed.
        """
        networks, users = await self._networks_and_their_users(environment_id)
        removed, errors = 0, []
        for network in networks_safe_to_remove(networks, users):
            try:
                await self._post(f"/agents/{environment_id}/networks/{network['Id']}",
                                 method="DELETE")
                removed += 1
            except Exception as exc:
                errors.append(f"{network.get('Name')}: {describe(exc)}")
        return removed, errors

    async def recheck_project(self, environment_id: str, project_id: str) -> None:
        """Have Arcane look at the project's images again, so what it says
        about updates is from after a redeploy and not before."""
        await self._post(f"/agents/{environment_id}/updater/projects/{project_id}/check")


def major_version(version: str) -> int | None:
    match = re.match(r"v?(\d+)", version or "")
    return int(match.group(1)) if match else None


def version_warning(version: str) -> str | None:
    major = major_version(version)
    if major is None or major == SUPPORTED_MAJOR:
        return None
    return (f"This is Arcane {version}; Restruo was written against version "
            f"{SUPPORTED_MAJOR}. What it shows may be incomplete.")


# --- one reading of what an Arcane manager runs --------------------------------


@dataclass
class ProjectEntry:
    environment_id: str
    project: dict
    containers: list[dict]      # what exists for it on the host; may be none


@dataclass
class ArcaneInventory:
    version: str
    environments: dict[str, str]            # id -> name, every one Arcane lists
    hosts: dict[str, str]                   # id -> the machine's own hostname
    containers: dict[str, list[dict]]       # of each environment that could be read
    errors: dict[str, str]                  # id -> why it could not be
    projects: list[ProjectEntry]
    loose: list[tuple[str, dict]]           # containers in none of Arcane's projects
    roots: set[str] = field(default_factory=set)   # where Arcane keeps its projects

    def environment_name(self, environment_id: str) -> str:
        return self.environments.get(environment_id) or f"env {environment_id}"


def _members(project: dict, containers: list[dict]) -> list[dict]:
    """The containers that belong to a project: the ones Arcane names, and
    the ones compose labelled as deployed from the project's directory."""
    named = {s["containerId"] for s in project["runtime"] if s["containerId"]}
    path = project["path"].rstrip("/")
    own = []
    for container in containers:
        deployed_from = (container["Labels"].get(WORKING_DIR_LABEL) or "").rstrip("/")
        if container["Id"] in named or (path and deployed_from == path):
            own.append(container)
    return own


async def read_arcane(client: ArcaneClient) -> ArcaneInventory:
    """Walk one manager. Raises if its environments cannot be listed — then
    nothing is known. Each environment after that fails on its own."""
    environments = await client.list_environments()
    try:
        version = await client.version()
    except Exception:
        version = ""

    names = {e["id"]: e["name"] for e in environments}
    hosts: dict[str, str] = {}
    containers: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}
    listed: dict[str, list[dict]] = {}

    async def read(environment: dict):
        env_id = environment["id"]
        if environment["connected"] is False:
            # Arcane would only time out asking an agent it has no line to.
            said = f" (Arcane says: {environment['status']})" if environment["status"] else ""
            errors[env_id] = f"its agent is not connected{said}"
            return
        try:
            listed[env_id], containers[env_id] = await asyncio.gather(
                client.list_projects(env_id), client.list_containers(env_id)
            )
        except Exception as exc:
            containers.pop(env_id, None)
            errors[env_id] = describe(exc)
            return
        hostname = environment["hostname"]
        if not hostname:
            # The manager's own host has no agent to report it.
            try:
                hostname = await client.docker_hostname(env_id)
            except Exception:
                hostname = ""
        hosts[env_id] = hostname or environment["name"]

    await asyncio.gather(*(read(e) for e in environments if e["enabled"]))

    projects: list[ProjectEntry] = []
    loose: list[tuple[str, dict]] = []
    roots: set[str] = set()
    for env_id, found in listed.items():
        claimed: set[str] = set()
        for project in found:
            own = _members(project, containers.get(env_id, []))
            claimed.update(c["Id"] for c in own)
            projects.append(ProjectEntry(env_id, project, own))
            if project["root"]:
                roots.add(project["root"])
        loose.extend((env_id, c) for c in containers.get(env_id, []) if c["Id"] not in claimed)

    return ArcaneInventory(
        version=version, environments=names, hosts=hosts, containers=containers,
        errors=errors, projects=projects, loose=loose, roots=roots,
    )


# --- the dashboard's rows -------------------------------------------------------


def _epoch(when) -> float | None:
    """Arcane sends times as ISO 8601; the page takes seconds since 1970."""
    if not isinstance(when, str) or not when:
        return None
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _project_images(entry: ProjectEntry) -> list[str]:
    """What the project runs if anything of it exists, else what its compose
    file says it would."""
    running = [c["Image"] for c in entry.containers if c["Image"]]
    images = running or [s["image"] for s in entry.project["runtime"] if s["image"]] \
        or entry.project["declared"]
    return list(dict.fromkeys(images))


OWN_UPDATE_REASON = ("This is Arcane itself. Replacing it through its own API would stop "
                     "the container carrying the command — upgrade it from Arcane.")
OWN_STOP_REASON = ("Can't be stopped from here — it is Arcane, or Restruo itself, and "
                   "stopping it would cut off the connection needed to start it again.")


def protections(images: list[str]) -> dict:
    """What must not be done to something running these images through
    Arcane, as the flags every row carries (see dashboard.py). The actions
    refuse the same things on their own account."""
    own = any(is_arcane_image(i) for i in images)
    itself = any(is_restruo_image(i) for i in images)
    flags = {"selfCritical": own or itself, "updateProtected": own, "isSelf": itself}
    if own:
        flags["protectedReason"] = OWN_UPDATE_REASON
    return flags


def project_row(entry: ProjectEntry, inventory: ArcaneInventory) -> dict:
    project, own = entry.project, entry.containers
    # A project is a directory with a compose file in it; saving one starts
    # nothing. "Exists" and "is deployed" are different facts, read from
    # the host: deployed means some container of it is there.
    deployed = bool(own)
    stopped = deployed and all(is_stopped(c) for c in own)
    return {
        "id": project["id"],
        "name": project["name"],
        "endpointId": entry.environment_id,
        "type": "compose",
        "git": project["git"],
        "status": "not-deployed" if not deployed else "inactive" if stopped else "active",
        "managerStatus": project["status"],
        "images": _project_images(entry),
        "updatedAt": _epoch(project["updatedAt"]),
        "containersTotal": len(own),
        "downNames": [] if stopped else [container_name(c) for c in own if container_is_down(c)],
        "members": [stack_member(c) for c in own],
        "unchecked": False,
        "environment": inventory.environment_name(entry.environment_id),
        "deployed": deployed,
        "stopped": stopped,
        "running": deployed and not stopped,
        **protections([c["Image"] for c in own]),
        "_host": inventory.hosts.get(entry.environment_id, ""),
        "_members": [c["Id"] for c in own],
        "_dir": project["path"],
        # For cleanup.py, as dashboard.stack_claims: the compose file is not
        # kept, so what a project uses is what Arcane says its images are.
        "_claims": {"images": _project_images(entry), "volumes": [],
                    "complete": bool(_project_images(entry))},
    }


def container_row(environment_id: str, container: dict, inventory: ArcaneInventory) -> dict:
    row = normalize_container(container, environment_id)
    row.update(
        environment=inventory.environment_name(environment_id),
        stopped=is_stopped(container),
        running=container["State"].lower() == "running",
        helper="",
        **protections([container["Image"]]),
        _host=inventory.hosts.get(environment_id, ""),
        _labels=container["Labels"],
    )
    return row


def environment_errors(inventory: ArcaneInventory) -> dict[str, str]:
    return {
        inventory.environment_name(env_id): f"could not be read: {reason}"
        for env_id, reason in inventory.errors.items()
    }


def arcane_view(inventory: ArcaneInventory) -> dict:
    """The parts of a dashboard section that come from the inventory."""
    return {
        "stacks": [project_row(entry, inventory) for entry in inventory.projects],
        "containers": [container_row(e, c, inventory) for e, c in inventory.loose],
        "environments": len(inventory.environments),
        "environmentErrors": environment_errors(inventory),
        "_roots": sorted(inventory.roots),
        # For cleanup.py: which machine each environment is, and the ones
        # whose projects could not be listed.
        "_hosts": dict(inventory.hosts),
        "_unread": sorted(inventory.environment_name(e) for e in inventory.errors),
    }


# --- updates, as Arcane's own watcher found them --------------------------------


def _short(digest) -> str:
    return str(digest or "").removeprefix("sha256:")[:12]


def image_verdict(image: str, info: dict | None) -> dict:
    """Arcane's finding about one image, in the checker's words. It is the
    answer of last resort: the registry is asked directly first
    (UpdateChecker.check_arcane), and this stands where the registry gives
    none — a private one only Arcane has a login for, say."""
    if not info:
        return {"image": image, "status": status.UNKNOWN,
                "detail": "Arcane has not checked this image"}
    if info.get("error"):
        return {"image": image, "status": status.UNKNOWN,
                "detail": f"Arcane could not check it: {info['error']}"}
    if info.get("hasUpdate"):
        current, latest = _short(info.get("currentDigest")), _short(info.get("latestDigest"))
        newer = info.get("latestVersion")
        found = f"running {current} · registry {latest}" if current and latest \
            else f"{newer} is available" if newer else "a newer image is available"
        return {"image": image, "status": status.UPDATE_AVAILABLE,
                "detail": f"{found} — found by Arcane"}
    return {"image": image, "status": status.UP_TO_DATE}


def second_look(image: str, info: dict | None, containers: list[dict],
                by_ref: dict | None = None) -> dict | None:
    """What it takes to check an update Arcane reports against the registry:
    the reference to ask about, and the digests that are running. None when
    Arcane reports no update, or there is nothing to ask with.

    Arcane compares whole tags. On a multi-platform image that is the index,
    which is republished when any platform's image changes, so "update" can
    mean "an image this host would never run was rebuilt". Whether this
    host's image changed is settled by UpdateChecker.check_arcane.

    A container whose tag has since been pulled onto another image is listed
    by id, not name; its name is the reference Arcane tracks that digest under.
    """
    if not info or info.get("error") or not info.get("hasUpdate"):
        return None
    running = {c["ImageID"] for c in containers if c["Image"] == image and is_digest(c["ImageID"])}
    if is_digest(info.get("currentDigest")):
        running.add(info["currentDigest"])
    ref = image
    if is_digest(image):
        ref = next((name for name, known in (by_ref or {}).items()
                    if known and not is_digest(name) and known.get("currentDigest") in running), "")
    if not ref or not running:
        return None
    return {"ref": ref, "running": sorted(running)}


def _project_verdicts(entry: ProjectEntry) -> tuple[list[dict], dict[int, dict]]:
    """Arcane's finding for each image of a project, and for the ones it
    calls updates, what a second look at them needs (by position)."""
    if not entry.containers:
        return [{"image": image, "status": status.NOT_DEPLOYED,
                 "detail": "the project is defined in Arcane but nothing of it is deployed"}
                for image in _project_images(entry)], {}
    by_ref = entry.project["updates"]
    by_image = {c["Image"]: c["update"] for c in entry.containers if c["update"]}
    verdicts, verify = [], {}
    for index, image in enumerate(_project_images(entry)):
        info = by_ref.get(image) or by_image.get(image)
        verdicts.append(image_verdict(image, info))
        hint = second_look(image, info, entry.containers, by_ref)
        if hint:
            verify[index] = hint
    return verdicts, verify


def arcane_check(inventory: ArcaneInventory) -> dict:
    """The parts of an update-check result that come from the inventory."""
    stacks = []
    for entry in inventory.projects:
        verdicts, verify = _project_verdicts(entry)
        stacks.append({
            "id": entry.project["id"],
            "name": entry.project["name"],
            "images": verdicts,
            "updatesAvailable": sum(1 for v in verdicts if v["status"] == status.UPDATE_AVAILABLE),
            "_host": inventory.hosts.get(entry.environment_id, ""),
            "_members": [c["Id"] for c in entry.containers],
            "_dir": entry.project["path"],
            "_environment": entry.environment_id,
            "_verify": verify,
            # What runs it, for asking the registry directly.
            "_containers": entry.containers,
        })
    containers = []
    for environment_id, container in inventory.loose:
        row = normalize_container(container, environment_id)
        row.update(image_verdict(container["Image"], container["update"]))
        row.update(
            environment=inventory.environment_name(environment_id),
            _host=inventory.hosts.get(environment_id, ""),
            _labels=container["Labels"],
            _environment=environment_id,
            _verify=second_look(container["Image"], container["update"], [container]),
            _containers=[container],
        )
        containers.append(row)
    result = {"stacks": stacks, "containers": containers, "_roots": sorted(inventory.roots)}
    if inventory.errors:
        result["environmentErrors"] = {
            inventory.environment_name(env_id): reason
            for env_id, reason in inventory.errors.items()
        }
    return result
