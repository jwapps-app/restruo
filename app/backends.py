"""The managers Restruo can read, behind one interface.

An instance is a Portainer or an Arcane (and later, perhaps, a Komodo). The
rest of the application asks every one of them the same three things and
never which kind it is talking to:

    probe()   can it be reached with these credentials, and what is it
    view()    its section of the dashboard
    check()   what an update check finds on it

and, when something is about to be changed on one of its hosts, host_of():
which machine that is, by the name its own Docker engine gives.

Each answers in the same shape — the rows dashboard.py documents — so the
page draws a row the same way whoever supplied it, and consolidate.py can
compare what two managers say about one host.

A backend is a thin, stateless reading of a client: making one is free, and
everything that lasts (the connection pool, a login) belongs to the client.
"""

import logging
from abc import ABC, abstractmethod

from . import arcane, dashboard, ownership
from .errors import describe
from .inventory import docker_hostname
from .portainer import PortainerClient

logger = logging.getLogger("restruo.backends")


class Backend(ABC):
    kind: str = ""
    label: str = ""
    # Whether Restruo starts, stops and updates through this kind of manager,
    # or only reads it; and whether it prunes Docker leftovers through it.
    can_act: bool = False
    can_prune: bool = False

    def __init__(self, client):
        self.client = client

    @property
    def name(self) -> str:
        return self.client.instance.name

    def describe_instance(self, iid: int) -> dict:
        return {"id": iid, "name": self.name, "kind": self.kind, "kindLabel": self.label,
                "canAct": self.can_act, "canPrune": self.can_prune}

    def _section(self, iid: int) -> dict:
        return {"instance": self.describe_instance(iid), "stacks": [], "containers": [],
                "reachable": True, "error": None}

    @abstractmethod
    async def probe(self) -> dict:
        """{"ok", "error", "endpoints", and what it says about itself}. Raises
        nothing: a failure is an answer here."""

    @abstractmethod
    async def view(self, iid: int) -> dict:
        """This instance's section of the dashboard, before consolidation.
        Raises nothing: an instance that cannot be read says so in it."""

    @abstractmethod
    async def check(self, iid: int, checker) -> dict:
        """This instance's part of an update check, before consolidation."""

    @abstractmethod
    async def host_of(self, endpoint_id) -> str:
        """The name of the machine behind one of its environments, worked
        out as view() works out a row's `host`. Empty when it has no such
        environment; raises when it cannot be asked."""


class PortainerBackend(Backend):
    kind = ownership.PORTAINER
    label = "Portainer"
    can_act = True
    can_prune = True

    async def probe(self) -> dict:
        try:
            endpoints = await self.client.list_endpoints()
        except Exception as exc:
            return {"ok": False, "error": describe(exc), "endpoints": 0}
        return {"ok": True, "error": None, "endpoints": len(endpoints)}

    async def view(self, iid: int) -> dict:
        section = await dashboard.instance_view(iid, self.name, self.client)
        section["instance"] = self.describe_instance(iid)
        return section

    async def check(self, iid: int, checker) -> dict:
        result = await checker.check_portainer(iid, self.client)
        result["instance"] = self.describe_instance(iid)
        return result

    async def host_of(self, endpoint_id) -> str:
        for endpoint in await self.client.list_endpoints():
            if str(endpoint.get("Id")) == str(endpoint_id):
                return docker_hostname(endpoint) or endpoint.get("Name") or f"env {endpoint['Id']}"
        return ""


class ArcaneBackend(Backend):
    kind = ownership.ARCANE
    label = "Arcane"
    can_act = True
    can_prune = True

    def _describe(self, iid: int, version: str) -> dict:
        about = self.describe_instance(iid)
        if version:
            about["version"] = version
        warning = arcane.version_warning(version)
        if warning:
            about["warning"] = warning
        return about

    async def probe(self) -> dict:
        try:
            environments = await self.client.list_environments()
            version = await self.client.version()
        except Exception as exc:
            return {"ok": False, "error": describe(exc), "endpoints": 0}
        return {"ok": True, "error": None, "endpoints": len(environments),
                "version": version, "warning": arcane.version_warning(version)}

    async def _read(self, section: dict, failed: dict):
        """The inventory, or None with `failed` merged into the section."""
        try:
            return await arcane.read_arcane(self.client)
        except Exception as exc:
            section.update(failed, error=describe(exc))
            logger.warning("Instance %r unreachable: %s", self.name, describe(exc))
            await self.client.reconnect()
            return None

    async def view(self, iid: int) -> dict:
        section = self._section(iid)
        inventory = await self._read(section, {"reachable": False})
        if inventory is not None:
            section.update(arcane.arcane_view(inventory))
            section["instance"] = self._describe(iid, inventory.version)
        return section

    async def check(self, iid: int, checker) -> dict:
        result = {"instance": self.describe_instance(iid), "stacks": [], "containers": [],
                  "error": None}
        inventory = await self._read(result, {})
        if inventory is not None:
            result.update(arcane.arcane_check(inventory))
            # The registries are asked directly, as for a Portainer, so a
            # check is as fresh as the moment it runs and not as Arcane's
            # last look; Arcane's own finding stands where they give no answer.
            await checker.check_arcane(self.client, result)
        return result

    async def host_of(self, endpoint_id) -> str:
        for environment in await self.client.list_environments():
            if environment["id"] == str(endpoint_id):
                hostname = environment["hostname"]
                if not hostname:
                    # The manager's own host has no agent to report it.
                    try:
                        hostname = await self.client.docker_hostname(environment["id"])
                    except Exception:
                        hostname = ""
                return hostname or environment["name"]
        return ""


BACKENDS = {backend.kind: backend for backend in (PortainerBackend, ArcaneBackend)}


def kind_of(client) -> str:
    """Which manager a client talks to. A client that does not say is a
    Portainer: that was the only kind there was."""
    return getattr(client, "kind", None) or ownership.PORTAINER


def backend_for(client) -> Backend:
    return BACKENDS[kind_of(client)](client)


def client_for(record, transport=None):
    """The client for a stored instance, by its `type`."""
    if getattr(record, "type", ownership.PORTAINER) == ownership.ARCANE:
        return arcane.ArcaneClient(record, transport=transport)
    return PortainerClient(record, transport=transport)
