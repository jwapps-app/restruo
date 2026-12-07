"""What Clean up removes, and what a stack still has a claim on.

Docker's own prune asks one thing of an image or a volume: does a container
use it? But stopping a stack removes its containers, so everything a stopped
stack needs looks exactly like rubbish, and a thorough prune deletes the
images it would start from and the volumes its data is in.

Stopping a stack and removing one are different intentions, and only the
second means its things are no longer wanted. So the two thorough options
are not handed to Docker's prune. For each host, every stack any manager
still has defined there is asked what it uses — the images its file names,
the compose project its volumes are labelled with — and those are kept
whether the stack is running or not. What is left, and no container uses,
is removed one thing at a time.

Nothing here is ever forced. Docker refuses to delete an image or a volume
that a container — running or stopped — still refers to, and that refusal
is taken as the answer, so nothing can go that Docker's own prune would
have kept. And where something cannot be read, the claim cannot be known,
and the thorough options are refused or skipped, with the reason: a guard
that cannot look does not pass.

Volumes get more care than images, because an image can be pulled again
and a volume cannot. Only a volume without a name is ever removed: the
anonymous kind Docker makes for a container that asked for none in
particular, which nothing can find again once that container is gone. A
volume somebody named is somebody's data, and is left where it is however
unused it looks — said in the result, so it can be removed by hand by
whoever knows it is finished with. And a volume of an application that
manages its own containers (managed.py) is not so much as considered.

Leftover images (untagged, which is what an update leaves behind) and
unused networks are a different matter and are handled as before.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from .errors import UpstreamFailed, describe
from .managed import ManagedApps
from .ownership import PROJECT_LABEL, SWARM_STACK_LABEL
from .portainer import image_names
from .registry import parse_image_ref

logger = logging.getLogger("restruo.cleanup")


@dataclass
class Claims:
    """What the stacks defined on one host still have a claim on."""
    tags: set[tuple[str, str, str]] = field(default_factory=set)        # registry, repository, tag
    digests: set[tuple[str, str, str]] = field(default_factory=set)     # registry, repository, digest
    # Every tag of these: the stack's file names the tag with a variable
    # that could not be resolved.
    repositories: set[tuple[str, str]] = field(default_factory=set)
    # Compose project names, which a stack's own volumes are labelled with…
    projects: set[str] = field(default_factory=set)
    # …and volumes a stack uses without having created them.
    volumes: set[str] = field(default_factory=set)
    # Stacks that could not say what they use.
    unknown: list[str] = field(default_factory=list)
    # Applications that manage their own containers, whose volumes are never
    # removed. What is built in applies even to claims nobody filled in.
    apps: ManagedApps = field(default_factory=ManagedApps, compare=False, repr=False)

    def claim_image(self, reference: str) -> bool:
        """Note a stack's claim on an image. False when the reference
        cannot be made sense of, and so nothing can be kept by it."""
        text = (reference or "").strip()
        if not text:
            return False
        if "$" in text:
            # ghcr.io/acme/app:${TAG} still says which repository.
            name, colon, tag = text.rpartition(":")
            ref = parse_image_ref(name) if colon and "$" not in name and "/" not in tag else None
            if ref is None:
                return False
            self.repositories.add((ref.registry, ref.repository))
            return True
        ref = parse_image_ref(text)
        if ref is None:
            return False
        if ref.pinned_digest:
            self.digests.add((ref.registry, ref.repository, text.rpartition("@")[2]))
            if ":" not in text.partition("@")[0].rsplit("/", 1)[-1]:
                return True  # named by digest alone: no tag to keep as well
        self.tags.add((ref.registry, ref.repository, ref.tag))
        return True

    def has_image(self, image: dict) -> bool:
        for tag in image.get("RepoTags") or []:
            ref = parse_image_ref(tag)
            if ref and ((ref.registry, ref.repository, ref.tag) in self.tags
                        or (ref.registry, ref.repository) in self.repositories):
                return True
        for entry in image.get("RepoDigests") or []:
            ref = parse_image_ref(entry)
            if ref and ((ref.registry, ref.repository, entry.rpartition("@")[2]) in self.digests
                        or (ref.registry, ref.repository) in self.repositories):
                return True
        return False

    def has_volume(self, volume: dict) -> bool:
        labels = volume.get("Labels") or {}
        project = labels.get(PROJECT_LABEL) or labels.get(SWARM_STACK_LABEL)
        return volume.get("Name") in self.volumes or (bool(project) and project in self.projects)

    def app_of_volume(self, volume: dict):
        """The application whose volume this is, if it is one's."""
        return self.apps.of_volume(volume.get("Name"))


def _host(value) -> str:
    return str(value or "").strip().lower()


def claims_by_host(sections: list[dict]) -> dict[str, Claims]:
    """Every host's claims, from every instance's section as its backend
    made it (before consolidation: a stack counts whoever shows it)."""
    hosts: dict[str, Claims] = {}
    for section in sections:
        for row in section.get("stacks") or []:
            host = _host(row.get("_host"))
            if not host:
                continue
            claims = hosts.setdefault(host, Claims())
            said = row.get("_claims") or {}
            name = str(row.get("name") or "")
            if name:
                claims.projects.add(name)
            claims.volumes.update(said.get("volumes") or [])
            understood = [claims.claim_image(image) for image in said.get("images") or []]
            if not said.get("complete") or not all(understood):
                claims.unknown.append(name or str(row.get("id")))
    return hosts


def claims_for_instance(sections: list[dict], iid: int, apps: ManagedApps | None = None) -> dict[str, Claims]:
    """The claims on each environment of one instance, by environment id.

    A host is often seen by more than one manager, so a stack stopped in one
    of them has to be known when the host is cleaned through another. If any
    instance cannot say what it has just now, that is not known — and the
    thorough options are not attempted.
    """
    unsure = [
        (section.get("instance") or {}).get("name") or "an instance"
        for section in sections
        if section.get("reachable") is False or section.get("stale") or section.get("_unread")
    ]
    if unsure:
        raise UpstreamFailed(
            f"{', '.join(sorted(set(unsure)))} could not be read in full just now, so it "
            "cannot be told which stacks are only stopped and still need their images and "
            "volumes. Try again in a moment, or untick the last two options: leftover images "
            "and unused networks can be cleaned regardless."
        )
    by_host = claims_by_host(sections)
    mine = next((s for s in sections if (s.get("instance") or {}).get("id") == iid), None)
    hosts = (mine or {}).get("_hosts") or {}
    out = {str(endpoint): by_host.get(_host(host)) or Claims()
           for endpoint, host in hosts.items() if _host(host)}
    if apps is not None:
        for claims in out.values():
            claims.apps = apps
    return out


# --- choosing ----------------------------------------------------------------------


def images_no_container_uses(images: list[dict], containers: list[dict]) -> list[dict]:
    """Named images no container, running or stopped, was created from.
    Untagged ones are leftovers, and the other option's business."""
    used = {c.get("ImageID") for c in containers if c.get("ImageID")}
    return [
        image for image in images
        if image.get("Id") and image["Id"] not in used and not image.get("InUse")
        and image_names(image)
    ]


def volumes_no_container_uses(volumes: list[dict], containers: list[dict]) -> list[dict]:
    """Volumes no container, running or stopped, mounts."""
    mounted = {
        mount.get("Name") for container in containers
        for mount in container.get("Mounts") or []
        if isinstance(mount, dict) and mount.get("Name")
    }
    return [
        volume for volume in volumes
        if volume.get("Name") and volume["Name"] not in mounted and not volume.get("InUse")
        # Docker's own prune leaves another driver's volumes alone, and so does this.
        and (volume.get("Driver") or "local") == "local"
    ]


def leftover_images(images: list[dict], containers: list[dict]) -> list[dict]:
    """Untagged images no container, running or stopped, was created from:
    what an update leaves behind, and what Docker's prune of dangling images
    takes."""
    used = {c.get("ImageID") for c in containers if c.get("ImageID")}
    return [
        image for image in images
        if image.get("Id") and image["Id"] not in used and not image.get("InUse")
        and not image_names(image)
    ]


def image_bytes(image: dict) -> int:
    """What removing an image would free, as near as a listing can say:
    its size less the layers it shares with other images, where the engine
    says what those are. Where it does not, the whole size, which is more
    than will be freed when an old version shares layers with the new one."""
    size = int(image.get("Size") or 0)
    shared = image.get("SharedSize")
    if isinstance(shared, int) and shared > 0:
        size -= shared
    return max(0, size)


# Docker's mark on a volume it made up a name for, since version 23. Before
# that the made-up name is the only sign: sixty-four hex digits, which
# nobody chooses.
ANONYMOUS_LABEL = "com.docker.volume.anonymous"
_MADE_UP_NAME_RE = re.compile(r"[0-9a-f]{64}")


def is_anonymous(volume: dict) -> bool:
    """A volume nobody named: made for one container, and of no use to any
    other once that one is gone."""
    return ANONYMOUS_LABEL in (volume.get("Labels") or {}) or \
        bool(_MADE_UP_NAME_RE.fullmatch(str(volume.get("Name") or "")))


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# How many names a note spells out before it says "and N more".
NAMES_IN_A_NOTE = 12


def _names(volumes: list[dict]) -> str:
    names = sorted(str(v.get("Name")) for v in volumes)
    more = len(names) - NAMES_IN_A_NOTE
    return ", ".join(names[:NAMES_IN_A_NOTE]) + (f" and {more} more" if more > 0 else "")


# --- removing ----------------------------------------------------------------------


async def _usage(client, endpoint_id) -> dict | None:
    try:
        return await client.disk_usage(endpoint_id)
    except Exception as exc:
        logger.info("Could not measure disk usage on %s: %s", endpoint_id, describe(exc))
        return None


def _freed(before: dict | None, after: dict | None, what: str) -> int:
    if not before or not after:
        return 0
    return max(0, int(before.get(what) or 0) - int(after.get(what) or 0))


def _unknown_note(where: str, claims: Claims, what: str) -> str:
    names = ", ".join(f"“{n}”" for n in sorted(set(claims.unknown)))
    return (f"{where}: kept every {what}, because it could not be worked out what "
            f"{names} uses")


async def remove_unused(client, endpoint_id, where: str, claims: Claims | None, *,
                        images: bool, volumes: bool) -> dict:
    """The thorough part of a clean-up on one environment. Returns
    {"images", "volumes", "spaceReclaimed", "kept", "errors"}; `kept` says
    what was left alone on purpose, in words for whoever asked."""
    out = {"images": 0, "volumes": 0, "spaceReclaimed": 0, "kept": [], "errors": []}
    if claims is None:
        out["errors"].append(f"{where}: which machine this is could not be told, so only "
                             "leftovers were removed here")
        return out
    if claims.unknown:
        out["kept"].append(_unknown_note(
            where, claims, " and ".join(w for w, on in (("named image", images), ("volume", volumes)) if on)))
        return out

    try:
        containers = await client.list_containers(endpoint_id)
    except Exception as exc:
        # Without them everything looks unused.
        out["errors"].append(f"{where}: could not list containers, so nothing more was "
                             f"removed: {describe(exc)}")
        return out
    before = await _usage(client, endpoint_id)

    if images:
        try:
            unused = images_no_container_uses(await client.list_images(endpoint_id), containers)
            held = [image for image in unused if claims.has_image(image)]
            for image in unused:
                if image not in held and await client.remove_image(endpoint_id, image):
                    out["images"] += 1
            if held:
                out["kept"].append(f"{where}: {_count(len(held), 'image')} "
                                   "of a stack that is not running but still exists")
        except Exception as exc:
            out["errors"].append(f"{where}: images: {describe(exc)}")

    if volumes:
        try:
            unused = volumes_no_container_uses(await client.list_volumes(endpoint_id), containers)
            # An application's own volumes first, and whatever else is true
            # of them: they are not candidates, and are not named as any.
            theirs = [volume for volume in unused if claims.app_of_volume(volume)]
            rest = [volume for volume in unused if volume not in theirs]
            held = [volume for volume in rest if claims.has_volume(volume)]
            named = [volume for volume in rest if volume not in held and not is_anonymous(volume)]
            for volume in rest:
                if volume in held or volume in named:
                    continue
                if await client.remove_volume(endpoint_id, volume["Name"]):
                    out["volumes"] += 1
            if held:
                out["kept"].append(f"{where}: {_count(len(held), 'volume')} "
                                   "of a stack that is not running but still exists")
            if named:
                out["kept"].append(
                    f"{where}: {_count(len(named), 'named volume')} nothing uses "
                    f"({_names(named)}) — a volume with a name is never removed from here")
            for app in {claims.app_of_volume(v).id: claims.app_of_volume(v) for v in theirs}.values():
                mine = [v for v in theirs if claims.app_of_volume(v).id == app.id]
                out["kept"].append(f"{where}: {_count(len(mine), 'volume')} of {app.name} — "
                                   "never removed from here")
        except Exception as exc:
            out["errors"].append(f"{where}: volumes: {describe(exc)}")

    if out["images"] or out["volumes"]:
        after = await _usage(client, endpoint_id)
        out["spaceReclaimed"] = _freed(before, after, "images") + _freed(before, after, "volumes")
    return out


async def prune_endpoints(
    client, endpoints: list[dict], *,
    images: bool, all_images: bool, networks: bool, volumes: bool,
    claims: dict[str, Claims] | None = None,
) -> dict:
    """Remove unused Docker leftovers on each environment, carrying on past
    one that fails. Every failure is in the summary's `errors`, and what was
    kept on purpose in `kept`. `client` is a PortainerClient or an
    ArcaneClient: both answer to the same names. `claims` is needed for
    `all_images` and `volumes`, and is what claims_for_instance() returns."""
    summary = {
        "ok": True, "spaceReclaimed": 0,
        "images": 0, "networks": 0, "volumes": 0, "errors": [], "kept": [],
    }
    for endpoint in endpoints:
        endpoint_id = endpoint["Id"]
        where = str(endpoint.get("Name") or f"environment {endpoint_id}")
        if images:
            try:
                pruned = await client.prune_images(endpoint_id)
                summary["images"] += len(pruned.get("ImagesDeleted") or [])
                summary["spaceReclaimed"] += pruned.get("SpaceReclaimed") or 0
            except Exception as exc:
                summary["errors"].append(f"images: {describe(exc)}")
        if networks:
            try:
                removed, failures = await client.remove_unused_networks(endpoint_id)
                summary["networks"] += removed
                summary["errors"].extend(f"networks: {f}" for f in failures)
            except Exception as exc:
                summary["errors"].append(f"networks: {describe(exc)}")
        if all_images or volumes:
            done = await remove_unused(
                client, endpoint_id, where, (claims or {}).get(str(endpoint_id)),
                images=all_images, volumes=volumes,
            )
            for key in ("images", "volumes", "spaceReclaimed"):
                summary[key] += done[key]
            summary["errors"].extend(done["errors"])
            summary["kept"].extend(done["kept"])
    summary["ok"] = not summary["errors"]
    return summary


# --- measuring ---------------------------------------------------------------------
#
# What Clean up would free, worked out the way it chooses and without
# removing anything: only lists are read. Docker's own disk-usage call is not
# used, as it walks every volume on the host and can take a long while.

# How many hosts are asked at once, and how long one gets to answer.
MEASURE_AT_ONCE = 8
MEASURE_TIMEOUT_SECONDS = 30.0


async def _measure_one(client, endpoint_id, where: str, claims: Claims | None,
                       thorough: bool) -> dict:
    out = {"leftovers": 0, "leftoverImages": 0, "unused": 0, "unusedImages": 0,
           "errors": [], "unsure": []}
    try:
        images, containers = await asyncio.gather(
            client.list_images(endpoint_id), client.list_containers(endpoint_id))
    except Exception as exc:
        out["errors"].append(f"{where}: {describe(exc)}")
        return out
    leftovers = leftover_images(images, containers)
    out["leftoverImages"] = len(leftovers)
    out["leftovers"] = sum(image_bytes(i) for i in leftovers)
    if thorough:
        if claims is None or claims.unknown:
            out["unsure"].append(where)
        else:
            unused = [i for i in images_no_container_uses(images, containers)
                      if not claims.has_image(i)]
            out["unusedImages"] = len(unused)
            out["unused"] = sum(image_bytes(i) for i in unused)
    return out


async def measure_endpoints(client, endpoints: list[dict], *, thorough: bool = False,
                            claims: dict[str, Claims] | None = None) -> dict:
    """What a clean-up of these environments would free. `leftovers` is
    what the default one takes; `unused`, asked for with `thorough`, is what
    the option for every other image adds, and is None where that could not
    be worked out for any host (`unsure` names the hosts it could not be for).
    Bytes are an estimate (image_bytes)."""
    gate = asyncio.Semaphore(MEASURE_AT_ONCE)

    async def one(endpoint):
        where = str(endpoint.get("Name") or f"environment {endpoint['Id']}")
        async with gate:
            try:
                return await asyncio.wait_for(
                    _measure_one(client, endpoint["Id"], where,
                                 (claims or {}).get(str(endpoint["Id"])), thorough),
                    MEASURE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                return {"errors": [f"{where}: no answer within {MEASURE_TIMEOUT_SECONDS:g} s"]}

    parts = await asyncio.gather(*(one(e) for e in endpoints))
    total = {"leftovers": 0, "leftoverImages": 0, "unused": 0, "unusedImages": 0,
             "hosts": 0, "errors": [], "unsure": []}
    for part in parts:
        if not part.get("errors"):
            total["hosts"] += 1
        for key in ("leftovers", "leftoverImages", "unused", "unusedImages"):
            total[key] += part.get(key, 0)
        total["errors"].extend(part.get("errors", []))
        total["unsure"].extend(part.get("unsure", []))
    if not thorough or (total["unsure"] and len(total["unsure"]) >= total["hosts"]):
        total["unused"] = total["unusedImages"] = None
    return total
