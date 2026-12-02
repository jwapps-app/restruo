"""What Restruo does through an Arcane manager.

Arcane answers a deploy with a stream that is HTTP 200 whatever happens, so
most of what is tested here is the judging: what counts as worked, and what
is said when it did not.
"""
import pytest

from app import timing
from app.arcane import is_arcane_image
from app.arcane_actions import ArcaneActions
from app.backends import backend_for
from app.cleanup import claims_for_instance
from app.errors import ArcaneError, NotFound, Refused
from app.operations import Operations
from app.ownership import ARCANE, Ownership
from tests.fakes import FakeArcaneServer

ROOT = "/srv/arcane/projects"
NEW = "sha256:" + "9" * 64


class Checker:
    def __init__(self):
        self.marked = []

    def mark_updated(self, iid, **what):
        self.marked.append((iid, what))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(timing, "DEPLOY_POLL_SECONDS", 0)
    monkeypatch.setattr(timing, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(timing, "JOB_SYNC_WAIT_SECONDS", 5)


def lab():
    server = FakeArcaneServer()
    server.add_environment("env1", "docker-sandbox", hostname="docker-sandbox")
    server.add_project("env1", "p1", "whoami", path=f"{ROOT}/whoami", projectsRoot=ROOT,
                       images=("traefik/whoami",))
    server.add_container("env1", "whoami-whoami-1", "traefik/whoami", project="p1", id="a1" * 6)
    server.add_project("env1", "p2", "drafted", path=f"{ROOT}/drafted", projectsRoot=ROOT,
                       images=("nginx:latest",))
    server.add_container("env1", "by-hand", "redis:7", id="c1" * 6)
    server.add_container("env1", "dozzle", "amir20/dozzle", id="d1" * 6,
                         working_dir="/data/compose/3", compose_project="dozzle")
    return server


def acting(server):
    checker = Checker()
    return ArcaneActions(Operations(), checker, Ownership()), server.client(), checker


async def update(acts, client, sid="p1"):
    job = await acts.update_stack(client, 9, await acts.find_stack(client, sid, "env1"))
    assert job.done
    return job.result


# --- updating a project ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_project_with_a_newer_image_is_redeployed_and_checked_afterwards():
    server = lab()
    server.newer["traefik/whoami"] = NEW
    acts, client, checker = acting(server)
    result = await update(acts, client)
    assert result["ok"] and result["name"] == "whoami"
    assert result["message"] == "Redeployed 1 container, all running."
    assert server.actions == [("project", "p1", "redeploy"), ("check", "p1", "")]
    assert checker.marked == [(9, {"stack_id": "p1"})]


@pytest.mark.asyncio
async def test_nothing_newer_is_said_plainly_and_is_not_a_failure():
    acts, client, checker = acting(lab())
    result = await update(acts, client)
    assert result["ok"] and "already on the newest image" in result["message"]


@pytest.mark.asyncio
async def test_a_deploy_that_fails_mid_stream_is_a_failure_with_arcanes_reason():
    """The HTTP status is 200 and the first lines look fine."""
    server = lab()
    server.deploy_errors["p1"] = "pull access denied for traefik/whoami"
    acts, client, checker = acting(server)
    result = await update(acts, client)
    assert result["ok"] is False and "pull access denied" in result["message"]
    assert checker.marked == []


@pytest.mark.asyncio
async def test_a_stream_that_just_stops_is_not_called_done():
    server = lab()
    server.cut_streams = True
    acts, client, checker = acting(server)
    result = await update(acts, client)
    assert result["ok"] is False and "ended before it said the work was done" in result["message"]


@pytest.mark.asyncio
async def test_done_is_not_believed_when_the_new_container_is_not_running():
    server = lab()
    server.newer["traefik/whoami"] = NEW
    server.after_deploy = lambda project, containers: [
        c.update(state="exited", status="Exited (1) 1 second ago") for c in containers]
    acts, client, checker = acting(server)
    result = await update(acts, client)
    assert result["ok"] is False
    assert "Redeployed, but not working: whoami-whoami-1" in result["message"]
    assert checker.marked == []


@pytest.mark.asyncio
async def test_a_project_that_is_not_running_is_pulled_and_left_alone():
    server = lab()
    acts, client, checker = acting(server)
    result = await update(acts, client, "p2")
    assert result["ok"] and "stays that way" in result["message"]
    assert server.actions[0] == ("project", "p2", "pull")
    assert not [c for c in server.containers["env1"] if "drafted" in c["names"][0]]


# --- starting and stopping ------------------------------------------------------

@pytest.mark.asyncio
async def test_stop_is_down_and_start_is_up():
    server = lab()
    acts, client, _ = acting(server)
    target = await acts.find_stack(client, "p1", "env1")
    assert (await acts.set_stack_state(client, 9, target, running=False))["message"] == "Stopped."
    assert not (await acts.find_stack(client, "p1", "env1")).containers
    target = await acts.find_stack(client, "p1", "env1")
    assert (await acts.set_stack_state(client, 9, target, running=True))["message"] == "Started."
    assert (await acts.find_stack(client, "p1", "env1")).running
    assert [a[2] for a in server.actions] == ["down", "up"]


@pytest.mark.asyncio
async def test_a_container_nobody_manages_is_started_stopped_and_updated():
    server = lab()
    server.newer["redis:7"] = NEW
    acts, client, checker = acting(server)
    target = await acts.find_container(client, "c1" * 6, "env1")
    assert (await acts.set_container_state(client, 9, target, running=False))["ok"]
    assert (await acts.set_container_state(client, 9, target, running=True))["ok"]
    job = await acts.update_container(client, 9, target)
    assert job.result["ok"] and job.result["message"] == "Repulled and recreated by Arcane — running."
    assert [a[2] for a in server.actions] == ["stop", "start", "update"]
    assert checker.marked == [(9, {"container_id": "c1" * 6, "endpoint_id": "env1"})]


@pytest.mark.asyncio
async def test_a_container_arcane_would_not_update_says_why():
    server = lab()
    acts, client, checker = acting(server)
    target = await acts.find_container(client, "c1" * 6, "env1")
    job = await acts.update_container(client, 9, target)
    assert job.result["ok"] and "already on the newest image" in job.result["message"]

    async def refused(env, cid):
        return {"status": "failed", "error": "registry said no", "applied": False}
    client.update_container = refused
    job = await acts.update_container(client, 9, target)
    assert job.result["ok"] is False and "registry said no" in job.result["message"]


@pytest.mark.asyncio
async def test_a_replaced_container_that_does_not_stay_up_is_a_failure():
    server = lab()
    server.newer["redis:7"] = NEW
    acts, client, checker = acting(server)
    target = await acts.find_container(client, "c1" * 6, "env1")
    replace = server._replace

    def and_crash(env_id, container):
        fresh = replace(env_id, container)
        fresh.update(state="exited", status="Exited (1) 1 second ago")
        return fresh
    server._replace = and_crash
    job = await acts.update_container(client, 9, target)
    assert job.result["ok"] is False and "not running (Exited (1)" in job.result["message"]
    assert checker.marked == []


@pytest.mark.asyncio
async def test_a_stopped_container_is_replaced_and_not_started():
    server = lab()
    server.newer["redis:7"] = NEW
    server.containers["env1"][1].update(state="exited", status="Exited (0) 1 hour ago")
    acts, client, _ = acting(server)
    target = await acts.find_container(client, "c1" * 6, "env1")
    assert target.stopped
    job = await acts.update_container(client, 9, target)
    assert job.result["ok"] and "has not been started" in job.result["message"]


# --- what is refused ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_another_managers_container_is_not_touched_through_arcane():
    server = lab()
    acts, client, _ = acting(server)
    target = await acts.find_container(client, "d1" * 6, "env1")
    for call in (acts.update_container(client, 9, target),
                 acts.set_container_state(client, 9, target, running=False)):
        with pytest.raises(Refused) as refusal:
            await call
        assert "only Portainer may change it" in refusal.value.detail
    assert server.actions == []


@pytest.mark.asyncio
async def test_a_project_arcane_only_discovered_under_another_managers_directory_is_refused():
    server = lab()
    server.add_project("env1", "p9", "dozzle", path="/data/compose/3", images=("amir20/dozzle",))
    acts, client, _ = acting(server)
    with pytest.raises(Refused) as refusal:
        await acts.find_stack(client, "p9", "env1")
    assert "only Portainer may change it" in refusal.value.detail


@pytest.mark.parametrize("image", ["ghcr.io/getarcaneapp/manager:v3", "ghcr.io/getarcaneapp/agent:v3"])
@pytest.mark.asyncio
async def test_arcane_is_not_stopped_or_replaced_through_itself(image):
    server = lab()
    server.add_project("env1", "p5", "arcane", path=f"{ROOT}/arcane", projectsRoot=ROOT,
                       images=(image,))
    server.add_container("env1", "arcane", image, project="p5", id="e1" * 6)
    server.add_container("env1", "arcane-agent", image, id="e2" * 6)
    acts, client, _ = acting(server)
    project = await acts.find_stack(client, "p5", "env1")
    container = await acts.find_container(client, "e2" * 6, "env1")
    for call in (acts.update_stack(client, 9, project),
                 acts.set_stack_state(client, 9, project, running=False),
                 acts.update_container(client, 9, container),
                 acts.set_container_state(client, 9, container, running=False)):
        with pytest.raises(Refused):
            await call
    assert server.actions == []


@pytest.mark.asyncio
async def test_what_cannot_be_found_or_placed_is_said():
    acts, client, _ = acting(lab())
    with pytest.raises(NotFound):
        await acts.find_stack(client, "nope", "env1")
    with pytest.raises(NotFound):
        await acts.find_container(client, "ab" * 6, "env1")
    for missing in (None, "", "../x"):
        with pytest.raises(Refused):
            await acts.find_stack(client, "p1", missing)


@pytest.mark.asyncio
async def test_the_same_project_is_not_acted_on_twice_at_once():
    from app.errors import Busy
    from app.operations import stack_key
    acts, client, _ = acting(lab())
    target = await acts.find_stack(client, "p1", "env1")
    acts.ops.in_flight.add(stack_key(9, "env1", "p1"))
    with pytest.raises(Busy):
        await acts.update_stack(client, 9, target)
    with pytest.raises(Busy):
        await acts.set_stack_state(client, 9, target, running=False)


# --- the client --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_action_arcane_refuses_carries_its_words():
    client = lab().client()
    with pytest.raises(ArcaneError) as error:
        await client.project_action("env1", "nope", "down")
    assert "project not found" in error.value.message
    with pytest.raises(ArcaneError) as error:
        await client.deploy("env1", "nope", "up")
    assert error.value.message == "project not found"


@pytest.mark.asyncio
async def test_the_learned_directory_is_what_makes_a_project_arcanes():
    acts, client, _ = acting(lab())
    await acts.find_stack(client, "p1", "env1")
    assert ROOT in acts.owners.paths()[ARCANE]


@pytest.mark.parametrize("image,own", [
    ("ghcr.io/getarcaneapp/manager:v3", True), ("ghcr.io/getarcaneapp/agent@sha256:ab", True),
    ("ghcr.io/ofkm/arcane:latest", True), ("getarcaneapp/arcane-headless", True),
    ("traefik/whoami", False), ("someone/arcane-tools:1", False), ("", False)])
def test_which_images_are_arcane_itself(image, own):
    assert is_arcane_image(image) is own


# --- cleaning up -------------------------------------------------------------------

def with_leftovers():
    server = lab()
    server.add_environment("env2", "docker-apps", hostname="docker-apps")
    server.dangling = {"env1": ["sha256:a", "sha256:b"], "env2": ["sha256:c"]}
    server.add_image("env1", "nginx:1.25")     # no container uses it and no project names it
    server.add_volume("env1", "db-data")
    server.add_volume("env1", "0f" * 32, anonymous=True)   # left behind by a container since removed
    net = lambda nid, name, **more: {"id": nid, "name": name, "scope": "local",  # noqa: E731
                                     "inUse": False, "isDefault": False, **more}
    server.networks["env1"] = [
        net("n-bridge", "bridge", isDefault=True),
        net("n-live", "whoami_default", inUse=True),
        net("n-stopped", "paused_default"),
        net("n-gone", "leftover_default"),
        net("n-swarm", "ingress", scope="swarm"),
    ]
    live, stopped = server.containers["env1"][0], server.containers["env1"][1]
    live["networkSettings"] = {"networks": {"whoami_default": {"networkId": "n-live"}}}
    live["hostConfig"] = {"networkMode": "whoami_default"}
    live["mounts"] = [{"type": "volume", "name": "db-data"}]
    # A stopped container: Docker calls its network unused. Restruo does not.
    stopped.update(state="exited", status="Exited (0) 1 day ago")
    stopped["networkSettings"] = {"networks": {"paused_default": {"networkId": "n-stopped"}}}
    stopped["hostConfig"] = {"networkMode": "paused_default"}
    return server


async def clean(server, **asked):
    acts, client, _ = acting(server)
    options = {"images": True, "all_images": False, "networks": True, "volumes": False, **asked}
    claims = None
    if options["all_images"] or options["volumes"]:
        claims = claims_for_instance([await backend_for(client).view(9)], 9)
    return await acts.prune(client, 9, claims=claims, **options)


@pytest.mark.asyncio
async def test_a_clean_up_removes_leftover_images_and_unused_networks_on_every_host():
    server = with_leftovers()
    summary = await clean(server)
    assert summary == {"ok": True, "spaceReclaimed": 3000, "images": 3, "networks": 1,
                       "volumes": 0, "errors": [], "kept": []}
    assert server.bodies == [("images/prune", {"dangling": True})] * 2
    assert len(server.images["env1"]) == 1 and len(server.volumes["env1"]) == 2
    assert not [a for a in server.actions if a[0] in ("image", "volume")]


@pytest.mark.asyncio
async def test_a_stopped_containers_network_is_kept_and_dockers_own_prune_is_never_used():
    server = with_leftovers()
    await clean(server)
    assert [n["name"] for n in server.networks["env1"]] == [
        "bridge", "whoami_default", "paused_default", "ingress"]
    assert [a for a in server.actions if a[0] == "network"] == [("network", "n-gone", "delete")]
    assert not [a for a in server.actions if a[0] in ("networks", "system")]


@pytest.mark.asyncio
async def test_every_unused_image_and_volumes_only_when_asked():
    server = with_leftovers()
    summary = await clean(server, all_images=True, volumes=True, networks=False)
    assert summary["images"] == 4 and summary["volumes"] == 1 and summary["networks"] == 0
    assert summary["spaceReclaimed"] == 3000 + 1000 + 5000
    assert not [a for a in server.actions if a[0] == "network"]
    assert server.images["env1"] == []
    assert [v["name"] for v in server.volumes["env1"]] == ["db-data"], "the one in use is still there"


@pytest.mark.asyncio
async def test_arcanes_own_prunes_are_used_for_untagged_images_and_nothing_else():
    """Its volume prune and its general prune take what a stopped project
    still needs — the general one stopped containers too — and cannot be
    told not to. Images and volumes are removed one at a time instead."""
    server = with_leftovers()
    await clean(server, all_images=True, volumes=True)
    assert {what for what, _ in server.bodies} == {"images/prune"}
    assert all(body == {"dangling": True} for _, body in server.bodies)
    assert [a[0] for a in server.actions if a[2] == "delete"] == ["network", "image", "volume"]


@pytest.mark.asyncio
async def test_a_project_that_was_brought_down_keeps_its_images_and_volumes():
    server = with_leftovers()
    server.add_image("env1", "nginx:latest")                      # what “drafted” would run
    server.add_volume("env1", "drafted_data", project="drafted")
    summary = await clean(server, all_images=True, volumes=True, networks=False)
    assert [i["repoTags"] for i in server.images["env1"]] == [["nginx:latest"]]
    assert [v["name"] for v in server.volumes["env1"]] == ["db-data", "drafted_data"]
    assert summary["kept"] == [
        "docker-sandbox: 1 image of a stack that is not running but still exists",
        "docker-sandbox: 1 volume of a stack that is not running but still exists"]


@pytest.mark.asyncio
async def test_a_volume_with_a_name_is_left_however_unused():
    server = with_leftovers()
    server.add_volume("env1", "old-data")
    server.add_volume("env1", "oldapp_data", project="oldapp")     # of a project since removed
    summary = await clean(server, volumes=True, images=False, networks=False)
    assert [v["name"] for v in server.volumes["env1"]] == ["db-data", "old-data", "oldapp_data"]
    assert summary["volumes"] == 1 and summary["ok"] is True
    assert summary["kept"] == [
        "docker-sandbox: 2 named volumes nothing uses (old-data, oldapp_data) — "
        "a volume with a name is never removed from here"]


@pytest.mark.asyncio
async def test_what_a_stopped_container_uses_is_left_even_if_arcane_lists_it_as_unused():
    server = with_leftovers()
    server.images["env1"][0]["refuse"] = True
    server.volumes["env1"][1]["refuse"] = True
    summary = await clean(server, all_images=True, volumes=True, networks=False)
    assert summary["ok"] is True and summary["errors"] == []
    assert summary["images"] == 3 and summary["volumes"] == 0, "only the untagged leftovers went"
    assert len(server.images["env1"]) == 1 and len(server.volumes["env1"]) == 2


@pytest.mark.asyncio
async def test_one_host_failing_does_not_stop_the_others_and_is_named():
    server = with_leftovers()
    server.failing["/agents/env1/images"] = (500, "disk on fire")
    server.networks["env1"][3]["stuck"] = True
    server.add_environment("env3", "docker-off", connected=False, status="offline")
    summary = await clean(server)
    assert summary["ok"] is False and summary["images"] == 1
    assert any("disk on fire" in e for e in summary["errors"])
    assert any("leftover_default" in e and "active endpoints" in e for e in summary["errors"])
    assert any(e.startswith("docker-off: its agent is not connected") for e in summary["errors"])
    assert not [a for a in server.actions if a[1] == "env3"]


@pytest.mark.asyncio
async def test_nothing_is_removed_when_the_containers_cannot_be_listed():
    """Without them, every network looks unused."""
    server = with_leftovers()
    server.failing["/agents/env1/containers"] = (502, "agent busy")
    summary = await clean(server, images=False)
    assert summary["networks"] == 0 and any("agent busy" in e for e in summary["errors"])
    assert not [a for a in server.actions if a[0] == "network"]


@pytest.mark.asyncio
async def test_no_clean_up_while_something_deploys_on_the_instance():
    from app.errors import Busy
    from app.operations import stack_key
    server = with_leftovers()
    acts, client, _ = acting(server)
    acts.ops.in_flight.add(stack_key(9, "env1", "p1"))
    with pytest.raises(Busy):
        await acts.prune(client, 9, images=True, all_images=False, networks=True, volumes=False)
    assert server.actions == []
