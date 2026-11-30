"""Reading an Arcane manager, against a server shaped by its own OpenAPI
document (docs/arcane-openapi-v3.2.1.json; see tests/fakes.py).

The live values that document does not pin down — the words Arcane uses for
a project's state — are deliberately not relied on: whether a project is
deployed, stopped or running is read from the containers on the host.
"""
import json

import pytest

from app import arcane, status
from app.arcane import read_arcane
from app.backends import ArcaneBackend, backend_for
from app.errors import ArcaneError
from tests.fakes import FakeArcaneServer

ROOT = "/home/me/arcane/projects"


def lab() -> FakeArcaneServer:
    server = FakeArcaneServer()
    server.add_environment("0", "Local Docker")                      # the manager's own host
    server.docker_names["0"] = "docker-infra"
    server.add_environment("env-sbx", "docker-sandbox", hostname="docker-sandbox", connected=True)
    server.add_project("env-sbx", "p-who", "whoami-arcane", path=f"{ROOT}/whoami-arcane",
                       projectsRoot=ROOT, images=("traefik/whoami",), status="running")
    server.add_container("env-sbx", "whoami-arcane-whoami-1", "traefik/whoami", project="p-who")
    server.add_project("env-sbx", "p-new", "drafted", path=f"{ROOT}/drafted",
                       projectsRoot=ROOT, images=("nginx:latest", "redis:7"))
    server.add_container("env-sbx", "portainer_agent", "portainer/agent:latest")
    server.add_container("env-sbx", "komodo-core-1", "ghcr.io/moghtech/komodo-core:2",
                         working_dir="/home/me/docker/komodo", compose_project="komodo")
    return server


# --- the client ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_calls_go_to_api_agents_with_the_key_header():
    server = lab()
    client = server.client()
    environments = await client.list_environments()
    assert [e["id"] for e in environments] == ["0", "env-sbx"]
    assert "/api/agents" in server.requests
    assert not any("/environments" in path for path in server.requests)
    await client.aclose()


@pytest.mark.asyncio
async def test_a_wrong_key_is_reported_in_arcanes_own_words():
    client = lab().client(key="arc_wrong")
    with pytest.raises(ArcaneError) as caught:
        await client.list_environments()
    assert caught.value.status_code == 401
    assert "valid authentication required" in caught.value.message
    assert "arc_wrong" not in str(caught.value)


@pytest.mark.asyncio
async def test_every_page_of_a_listing_is_read():
    """Arcane pages at twenty unless asked; a busy host has more containers."""
    server = FakeArcaneServer()
    server.add_environment("0", "local", hostname="h")
    for n in range(230):
        server.add_container("0", f"c{n}", "busybox")
    containers = await server.client().list_containers("0")
    assert len(containers) == 230
    assert set(server.page_sizes) == {arcane.PAGE_SIZE}


@pytest.mark.asyncio
async def test_what_a_project_listing_carries_is_cut_down_on_arrival():
    """A project arrives with its compose file, its .env and every service's
    environment. None of it may be kept, and a container's labels can hold
    anything."""
    inventory = await read_arcane(lab().client())
    everything = json.dumps([[e.project, e.containers] for e in inventory.projects]) \
        + json.dumps(inventory.containers) + json.dumps(inventory.loose)
    assert "hunter2" not in everything
    assert "composeContent" not in everything and "envContent" not in everything
    assert "maintainer" not in everything, "only the compose labels are kept"


@pytest.mark.asyncio
async def test_malformed_ids_never_leave_the_client():
    server = FakeArcaneServer()
    server.add_environment("0", "ok", hostname="h")
    server.add_environment('1"><img src=x onerror=1>', "evil")
    server.add_project("0", "<svg/onload=1>", "evil", path="/x")
    server.add_project("0", "good-1", "fine", path="/y")
    server.add_container("0", "bad", "busybox", id="<script>")
    client = server.client()
    assert [e["id"] for e in await client.list_environments()] == ["0"]
    assert [p["id"] for p in await client.list_projects("0")] == ["good-1"]
    assert await client.list_containers("0") == []


# --- the inventory -------------------------------------------------------------

@pytest.mark.asyncio
async def test_projects_own_their_containers_and_the_rest_stand_alone():
    inventory = await read_arcane(lab().client())
    assert inventory.version == "v3.2.1"
    by_name = {e.project["name"]: e for e in inventory.projects}
    assert [c["Names"] for c in by_name["whoami-arcane"].containers] == [["/whoami-arcane-whoami-1"]]
    assert by_name["drafted"].containers == []
    assert sorted(c["Names"][0] for _, c in inventory.loose) == ["/komodo-core-1", "/portainer_agent"]
    assert inventory.roots == {ROOT}


@pytest.mark.asyncio
async def test_a_host_is_known_by_its_own_name_whoever_reports_it():
    """An agent reports its hostname; the manager's own host has no agent,
    so its Docker engine is asked."""
    inventory = await read_arcane(lab().client())
    assert inventory.hosts == {"0": "docker-infra", "env-sbx": "docker-sandbox"}


@pytest.mark.asyncio
async def test_a_project_matched_by_directory_when_arcane_names_no_containers():
    server = lab()
    project = next(p for p in server.projects["env-sbx"] if p["id"] == "p-who")
    project["runtimeServices"] = []
    inventory = await read_arcane(server.client())
    entry = next(e for e in inventory.projects if e.project["id"] == "p-who")
    assert len(entry.containers) == 1


@pytest.mark.asyncio
async def test_one_environment_failing_does_not_take_the_rest_with_it():
    server = lab()
    server.failing["/agents/env-sbx/containers"] = (502, "agent tunnel closed")
    server.add_environment("env-off", "docker-frigate", hostname="docker-frigate",
                           connected=False, status="offline")
    server.add_environment("env-disabled", "old", enabled=False)
    inventory = await read_arcane(server.client())
    assert "0" in inventory.containers
    assert "agent tunnel closed" in inventory.errors["env-sbx"]
    assert "env-sbx" not in inventory.containers, "unreadable, not empty"
    assert "not connected" in inventory.errors["env-off"] and "offline" in inventory.errors["env-off"]
    assert not any("env-off" in path for path in server.requests), "an offline agent is not asked"
    assert "env-disabled" not in inventory.errors, "a disabled environment is not an error"


@pytest.mark.asyncio
async def test_nothing_is_known_when_the_environments_cannot_be_listed():
    server = lab()
    server.failing["/agents"] = (500, "database is locked")
    with pytest.raises(ArcaneError, match="database is locked"):
        await read_arcane(server.client())


# --- the dashboard's rows --------------------------------------------------------

async def rows():
    server = lab()
    server.add_project("env-sbx", "p-down", "parked", path=f"{ROOT}/parked", projectsRoot=ROOT,
                       images=("nginx:latest",))
    server.add_container("env-sbx", "parked-web-1", "nginx:latest", project="p-down",
                         state="exited", status="Exited (0) 3 days ago")
    server.add_container("env-sbx", "whoami-arcane-sick-1", "traefik/whoami", project="p-who",
                         status="Up 2 hours (unhealthy)")
    view = arcane.arcane_view(await read_arcane(server.client()))
    return view, {r["name"]: r for r in view["stacks"]}


@pytest.mark.asyncio
async def test_defined_is_not_deployed_and_stopped_is_not_missing():
    """Saving a project's files starts nothing. Portainer has no such state;
    here it is read from the host, not from a word in Arcane's answer."""
    _, by_name = await rows()
    drafted, parked, live = by_name["drafted"], by_name["parked"], by_name["whoami-arcane"]

    assert (drafted["deployed"], drafted["stopped"], drafted["running"]) == (False, False, False)
    assert drafted["status"] == "not-deployed"
    assert drafted["images"] == ["nginx:latest", "redis:7"], "what it would run, from its compose file"

    assert (parked["deployed"], parked["stopped"], parked["running"]) == (True, True, False)
    assert parked["downNames"] == [], "stopped as a whole, not one container down"

    assert (live["deployed"], live["stopped"], live["running"]) == (True, False, True)
    assert live["downNames"] == ["whoami-arcane-sick-1"]
    assert live["containersTotal"] == 2


@pytest.mark.asyncio
async def test_rows_have_the_shape_the_page_already_draws():
    view, by_name = await rows()
    row = by_name["whoami-arcane"]
    for key in ("id", "name", "endpointId", "type", "git", "status", "images", "updatedAt",
                "containersTotal", "downNames", "unchecked", "environment", "stopped", "running",
                "selfCritical", "updateProtected", "isSelf"):
        assert key in row, key
    assert row["environment"] == "docker-sandbox" and row["type"] == "compose"
    assert isinstance(row["updatedAt"], float), "the page takes seconds, Arcane sends ISO 8601"
    container = next(c for c in view["containers"] if c["name"] == "portainer_agent")
    for key in ("id", "name", "image", "state", "statusText", "down", "endpointId",
                "environment", "stopped", "running", "helper", "selfCritical", "isSelf"):
        assert key in container, key
    assert container["helper"] == "", "nothing is replaced through a manager that is only read"


# --- updates, as Arcane found them -----------------------------------------------

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64


@pytest.mark.parametrize("info,expected,words", [
    ({"hasUpdate": True, "currentDigest": OLD, "latestDigest": NEW, "error": ""},
     status.UPDATE_AVAILABLE, "running aaaaaaaaaaaa · registry bbbbbbbbbbbb — found by Arcane"),
    ({"hasUpdate": True, "latestVersion": "2.1", "error": ""}, status.UPDATE_AVAILABLE, "2.1 is available"),
    ({"hasUpdate": False, "error": ""}, status.UP_TO_DATE, None),
    ({"hasUpdate": False, "error": "unauthorized: authentication required"},
     status.UNKNOWN, "Arcane could not check it: unauthorized"),
    (None, status.UNKNOWN, "Arcane has not checked this image"),
])
def test_arcanes_finding_in_the_checkers_words(info, expected, words):
    verdict = arcane.image_verdict("ghcr.io/acme/app:latest", info)
    assert verdict["status"] == expected
    if words:
        assert words in verdict["detail"]


@pytest.mark.asyncio
async def test_update_results_come_from_arcanes_watcher_not_a_second_check():
    server = lab()
    project = next(p for p in server.projects["env-sbx"] if p["id"] == "p-who")
    project["updateInfo"] = {"hasUpdate": True, "status": "has_update", "updateInfoByRef": {
        "traefik/whoami": {"hasUpdate": True, "currentDigest": OLD, "latestDigest": NEW, "error": ""}}}
    agent = next(c for c in server.containers["env-sbx"] if c["names"] == ["/portainer_agent"])
    agent["updateInfo"] = {"hasUpdate": False, "error": ""}
    result = arcane.arcane_check(await read_arcane(server.client()))

    by_name = {s["name"]: s for s in result["stacks"]}
    assert by_name["whoami-arcane"]["updatesAvailable"] == 1
    assert by_name["whoami-arcane"]["images"][0]["status"] == status.UPDATE_AVAILABLE
    assert [i["status"] for i in by_name["drafted"]["images"]] == [status.NOT_DEPLOYED] * 2
    assert by_name["drafted"]["updatesAvailable"] == 0
    containers = {c["name"]: c for c in result["containers"]}
    assert containers["portainer_agent"]["status"] == status.UP_TO_DATE
    assert containers["komodo-core-1"]["status"] == status.UNKNOWN


# --- the backend ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_probe_says_what_it_reached_and_warns_about_another_major_version():
    backend = backend_for(lab().client())
    assert isinstance(backend, ArcaneBackend) and backend.can_act and not backend.can_prune
    assert await backend.probe() == {"ok": True, "error": None, "endpoints": 2,
                                     "version": "v3.2.1", "warning": None}
    newer = FakeArcaneServer(version="v4.0.0")
    newer.add_environment("0", "local", hostname="h")
    answer = await backend_for(newer.client()).probe()
    assert answer["ok"] and "written against version 3" in answer["warning"]
    refused = await backend_for(lab().client(key="arc_wrong")).probe()
    assert refused["ok"] is False and "authentication" in refused["error"]


@pytest.mark.parametrize("version,major", [("v3.2.1", 3), ("3.0", 3), ("v12.1.0", 12), ("", None), ("dev", None)])
def test_major_version(version, major):
    assert arcane.major_version(version) == major


@pytest.mark.asyncio
async def test_an_unreachable_arcane_is_a_section_that_says_so():
    server = lab()
    server.failing["/agents"] = (503, "starting up")
    section = await backend_for(server.client()).view(9)
    assert section["reachable"] is False and "starting up" in section["error"]
    assert section["instance"] == {"id": 9, "name": "Arcane", "kind": "arcane",
                                   "kindLabel": "Arcane", "canAct": True, "canPrune": False}
    assert section["stacks"] == [] and section["containers"] == []
