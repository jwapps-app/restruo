"""The things Restruo does through an Arcane manager.

The same four a Portainer instance offers — update or start/stop a stack,
update or start/stop a container — answered in the same shape, so the
routes and the page do not care which manager is behind a row. In Arcane's
terms: a project is redeployed, brought up or brought down; a container is
updated, started or stopped.

Arcane deploys synchronously: it streams compose's output and says when it
is done, so there is no deploy to wait out as with Portainer. What it did is
still checked on the host afterwards, because "done" is compose's opinion
and a container can exit a second later.

Only what Arcane owns, or nobody does, is changed here. A Portainer or
Komodo stack that Arcane can see is refused, whatever the page sent.

Cleaning up is the exception, and for the reason it is with Portainer: it is
done to a host, not to a stack. Leftover images and unused networks belong
to no manager.
"""

import asyncio
import time
from dataclasses import dataclass, field

from . import health, ownership, timing
from .arcane import (
    OWN_STOP_REASON,
    OWN_UPDATE_REASON,
    ArcaneClient,
    _members,
    _well_formed_id,
    is_arcane_image,
)
from .errors import NotFound, Refused, UpstreamFailed, describe
from .cleanup import measure_endpoints, prune_endpoints
from .operations import Job, Operations, Timed, container_key, prune_key, stack_key
from .outcome import fingerprint
from .portainer import container_name, is_restruo_image

# How long a project's containers must stay as they are, after Arcane says a
# deploy is done, before it is called a success.
SETTLE_POLLS = 3

UNCHANGED = "image digest unchanged after pull"     # Arcane's words for "nothing newer"


@dataclass(frozen=True)
class ProjectTarget:
    environment_id: str
    id: str
    name: str
    path: str
    containers: list = field(default_factory=list, compare=False)

    @property
    def images(self) -> list[str]:
        return [c["Image"] for c in self.containers]

    @property
    def running(self) -> bool:
        return any(not health.is_stopped(c) for c in self.containers)


@dataclass(frozen=True)
class ContainerTarget:
    environment_id: str
    id: str
    name: str
    image: str
    stopped: bool
    labels: dict = field(default_factory=dict, compare=False)


def _environment(endpoint_id) -> str:
    """Which host. Arcane's project and container ids are only unique on
    one, so the row's environment always comes with them."""
    if not _well_formed_id(endpoint_id):
        raise Refused("Which host this is on was not said — reload the page and try again.")
    return endpoint_id


class ArcaneActions:
    def __init__(self, ops: Operations, checker, owners: ownership.Ownership | None = None):
        self.ops = ops
        self.checker = checker
        self.owners = owners or ownership.Ownership()

    # --- finding the target -----------------------------------------------------

    def _refuse_anothers(self, name: str, owner: str) -> None:
        reason = ownership.may_act(owner, ownership.ARCANE)
        if reason:
            raise Refused(f"“{name}” is not changed from here. {reason}")

    def _refuse_container(self, target: ContainerTarget) -> None:
        """Another manager's container, or one an application manages for
        itself (managed.py), is refused whatever the page offered."""
        reason = self.owners.why_not(target.labels, target.name, ownership.ARCANE)
        if reason:
            raise Refused(f"“{target.name}” is not changed from here. {reason}")

    async def find_stack(self, client: ArcaneClient, sid: str, endpoint_id) -> ProjectTarget:
        """The project as Arcane has it now, with the containers it has on
        the host."""
        environment_id = _environment(endpoint_id)
        try:
            projects, containers = await asyncio.gather(
                client.list_projects(environment_id), client.list_containers(environment_id))
        except Exception as exc:
            raise UpstreamFailed(f"Could not read the project from Arcane: {describe(exc)}")
        project = next((p for p in projects if p["id"] == sid), None)
        if project is None:
            raise NotFound("No such project on that host in Arcane — it may have been removed.")
        if project["root"]:
            self.owners.learn(ownership.ARCANE, project["root"])
        self._refuse_anothers(project["name"], self.owners.owner_of_path(project["path"]))
        return ProjectTarget(environment_id, project["id"], project["name"], project["path"],
                             _members(project, containers))

    async def find_container(self, client: ArcaneClient, cid: str, endpoint_id) -> ContainerTarget:
        environment_id = _environment(endpoint_id)
        try:
            containers = await client.list_containers(environment_id)
        except Exception as exc:
            raise UpstreamFailed(f"Could not find container: {describe(exc)}")
        container = next((c for c in containers if c["Id"] == cid), None)
        if container is None:
            raise NotFound(f"No container {cid[:12]} on that host in Arcane")
        return ContainerTarget(
            environment_id, cid, container_name(container), container["Image"],
            health.is_stopped(container), dict(container["Labels"]))

    @staticmethod
    def label(target) -> str:
        return target.name

    # --- projects ------------------------------------------------------------------

    async def _project_containers(self, client: ArcaneClient, target: ProjectTarget) -> list[dict] | None:
        """The project's containers as they are now; None when that could not
        be read, which says nothing about the project."""
        try:
            projects, containers = await asyncio.gather(
                client.list_projects(target.environment_id),
                client.list_containers(target.environment_id))
        except Exception:
            return None
        project = next((p for p in projects if p["id"] == target.id), None)
        return None if project is None else _members(project, containers)

    async def _settled(self, client: ArcaneClient, target: ProjectTarget) -> list[dict] | None:
        """The project's containers once they have stopped changing, or as
        last seen if they never do; None if they could not be read at all."""
        deadline = time.monotonic() + timing.DEPLOY_TIMEOUT_SECONDS
        last, same, seen = None, 0, None
        while True:
            containers = await self._project_containers(client, target)
            if containers is not None:
                seen, now = containers, fingerprint(containers)
                same = same + 1 if now == last else 1
                last = now
                if same >= SETTLE_POLLS:
                    return seen
            if time.monotonic() >= deadline:
                return seen
            await asyncio.sleep(timing.DEPLOY_POLL_SECONDS)

    async def _redeploy(self, client: ArcaneClient, target: ProjectTarget) -> dict:
        timed = Timed(target.name)
        before = {c["Id"] for c in target.containers}
        try:
            await client.deploy(target.environment_id, target.id, "redeploy")
        except Exception as exc:
            return timed.fail(describe(exc))
        containers = await self._settled(client, target)
        if containers is None:
            return timed.fail("Arcane said the redeploy finished, but the project's containers "
                              "could not be read afterwards to confirm it. Check it in Arcane.")
        if not containers:
            return timed.fail("The redeploy finished with no containers in the project.")
        broken = [container_name(c) for c in containers if not health.container_is_working(c)]
        if broken:
            return timed.fail(
                f"Redeployed, but not working: {', '.join(sorted(broken))} "
                f"({'is' if len(broken) == 1 else 'are'} stopped, restarting, or unhealthy).")
        replaced = len({c["Id"] for c in containers} - before)
        if not replaced:
            return timed.ok("Pulled — already on the newest image, so nothing was replaced. "
                            "All running.")
        return timed.ok(f"Redeployed {replaced} container{'' if replaced == 1 else 's'}, all running.")

    async def _pull_only(self, client: ArcaneClient, target: ProjectTarget) -> dict:
        """Update a project that is not running, and leave it that way: its
        images are pulled, and it starts on them whenever it is next started."""
        timed = Timed(target.name)
        try:
            await client.deploy(target.environment_id, target.id, "pull")
        except Exception as exc:
            return timed.fail(f"{describe(exc)}. The project is still not running.")
        return timed.ok("Pulled its images. The project was not running and stays that way — "
                        "the new images are used the next time it is started.")

    async def update_stack(self, client: ArcaneClient, iid: int, target: ProjectTarget) -> Job:
        if any(is_arcane_image(i) for i in target.images):
            raise Refused(f"“{target.name}” runs Arcane. {OWN_UPDATE_REASON}")

        async def work() -> dict:
            result = await (self._redeploy if target.running else self._pull_only)(client, target)
            if result["ok"]:
                self.checker.mark_updated(iid, stack_id=target.id)
                try:
                    # Arcane's own finding is what the next check reads; without
                    # this it would still say "update" until Arcane next looked.
                    await client.recheck_project(target.environment_id, target.id)
                except Exception:
                    pass
            return result

        return await self.ops.run(stack_key(iid, target.environment_id, target.id), work)

    async def set_stack_state(
        self, client: ArcaneClient, iid: int, target: ProjectTarget, running: bool
    ) -> dict:
        """Bring a project up, or down. Down is compose's: the containers are
        removed, and the project is then defined but not deployed."""
        timed = Timed(target.name)
        if not running and any(is_arcane_image(i) or is_restruo_image(i) for i in target.images):
            raise Refused(f"“{target.name}”: {OWN_STOP_REASON}")
        try:
            async with self.ops.exclusive(stack_key(iid, target.environment_id, target.id)):
                if running:
                    await client.deploy(target.environment_id, target.id, "up")
                else:
                    await client.project_action(target.environment_id, target.id, "down")
        except Refused:
            raise
        except Exception as exc:
            return timed.fail(describe(exc))
        return timed.ok("Started." if running else "Stopped.")

    # --- containers ----------------------------------------------------------------

    async def _replacement(self, client: ArcaneClient, target: ContainerTarget) -> dict:
        """How the container Arcane just recreated is doing. Arcane answers
        once the new one exists; whether it stays up is seen here. One that
        was stopped is left as Arcane leaves it: created, and not started."""
        if target.stopped:
            return {"ok": True, "message": "Repulled and recreated by Arcane. It was stopped "
                                           "before, and it has not been started."}
        seen = None
        for _ in range(timing.CONTAINER_STABLE_POLLS):
            await asyncio.sleep(timing.CONTAINER_POLL_SECONDS)
            try:
                containers = await client.list_containers(target.environment_id)
            except Exception:
                continue  # a failed poll says nothing about the container
            seen = next((c for c in containers if container_name(c) == target.name), seen)
            if seen is not None and not health.container_is_working(seen):
                return {"ok": False, "message": (
                    f"Recreated on the new image, but it is not running "
                    f"({seen['Status'] or seen['State']}).")}
        if seen is None:
            return {"ok": False, "message": (
                f"Recreated, but “{target.name}” could not be found afterwards to confirm "
                "it is running. Check it in Arcane.")}
        return {"ok": True, "message": "Repulled and recreated by Arcane — running."}

    async def update_container(self, client: ArcaneClient, iid: int, target: ContainerTarget) -> Job:
        self._refuse_container(target)
        if is_arcane_image(target.image):
            raise Refused(f"“{target.name}”: {OWN_UPDATE_REASON}")
        timed = Timed(target.name)

        async def work() -> dict:
            try:
                did = await client.update_container(target.environment_id, target.id)
            except Exception as exc:
                return timed.fail(describe(exc))
            if did["applied"] or did["status"] == "updated":
                result = timed.result(**await self._replacement(client, target))
                if not result["ok"]:
                    return result
            elif did["status"] == "skipped" and did["error"] in ("", UNCHANGED):
                result = timed.ok("Pulled — already on the newest image, so nothing was replaced.")
            else:
                said = did["error"] or did["status"] or "it gave no reason"
                return timed.fail(f"Arcane did not update it: {said}.")
            self.checker.mark_updated(
                iid, container_id=target.id, endpoint_id=target.environment_id)
            return result

        return await self.ops.run(container_key(iid, target.environment_id, target.id), work)

    async def set_container_state(
        self, client: ArcaneClient, iid: int, target: ContainerTarget, running: bool
    ) -> dict:
        self._refuse_container(target)
        timed = Timed(target.name)
        if not running and (is_arcane_image(target.image) or is_restruo_image(target.image)):
            raise Refused(f"“{target.name}”: {OWN_STOP_REASON}")
        try:
            async with self.ops.exclusive(container_key(iid, target.environment_id, target.id)):
                await client.container_action(
                    target.environment_id, target.id, "start" if running else "stop")
        except Refused:
            raise
        except Exception as exc:
            return timed.fail(describe(exc))
        return timed.ok("Started." if running else "Stopped.")

    async def measure(self, client: ArcaneClient, *, thorough: bool, claims=None) -> dict:
        """What a clean-up of every connected host would free (cleanup.py).
        A host whose agent is not connected is not counted, and is named."""
        try:
            environments = await client.list_environments()
        except Exception as exc:
            raise UpstreamFailed(f"Could not list environments: {describe(exc)}")
        reachable = [{"Id": e["id"], "Name": e["name"]} for e in environments
                     if e["enabled"] and e["connected"] is not False]
        summary = await measure_endpoints(client, reachable, thorough=thorough, claims=claims)
        summary["errors"].extend(f"{e['name']}: its agent is not connected"
                                 for e in environments if e["enabled"] and e["connected"] is False)
        return summary

    async def prune(
        self, client: ArcaneClient, iid: int, *,
        images: bool, all_images: bool, networks: bool, volumes: bool, claims=None,
    ) -> dict:
        """Remove unused Docker leftovers on every host this manager reaches.
        A host whose agent is not connected is named in the errors and the
        rest are still cleaned. `claims` says what stacks still need kept
        (cleanup.py)."""
        try:
            environments = await client.list_environments()
        except Exception as exc:
            raise UpstreamFailed(f"Could not list environments: {describe(exc)}")
        reachable = [{"Id": e["id"], "Name": e["name"]} for e in environments
                     if e["enabled"] and e["connected"] is not False]
        skipped = [f"{e['name']}: its agent is not connected, so it was not cleaned"
                   for e in environments if e["enabled"] and e["connected"] is False]
        async with self.ops.exclusive(prune_key(iid)):
            summary = await prune_endpoints(
                client, reachable, images=images, all_images=all_images,
                networks=networks, volumes=volumes, claims=claims,
            )
        summary["errors"].extend(skipped)
        summary["ok"] = not summary["errors"]
        return summary
