"""Portainer and Arcane on the same hosts, through the HTTP API.

The migration this is for: every stack starts under Portainer, Arcane watches
the same Docker hosts, and stacks move across one at a time. Throughout, each
stack must appear once, under whoever owns it, and only its owner's buttons
may work.
"""
import pytest

from app import timing
from app.main import app
from tests.conftest import BASIC
from tests.fakes import FakeArcaneServer, FakePortainer

WD = "com.docker.compose.project.working_dir"
ARCANE_ROOT = "/home/me/arcane/projects"


def portainer_lab() -> FakePortainer:
    lab = FakePortainer("Proxmox", endpoints={18: "docker-sandbox"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": "docker-sandbox"}}}]
    lab.add_stack(1, "dozzle", 18, file="services:\n  dozzle:\n    image: amir20/dozzle:latest\n")
    lab.add_container(18, "dozzle", "amir20/dozzle:latest", stack="dozzle", Id="d0" * 6,
                      Labels={"com.docker.compose.project": "dozzle", WD: "/data/compose/1"})
    lab.add_container(18, "whoami-arcane-whoami-1", "traefik/whoami", Id="a0" * 6,
                      Labels={"com.docker.compose.project": "whoami-arcane",
                              WD: f"{ARCANE_ROOT}/whoami-arcane"})
    lab.add_container(18, "whoami-komodo-whoami-1", "traefik/whoami", Id="b0" * 6,
                      Labels={"com.docker.compose.project": "whoami-komodo",
                              WD: "/etc/komodo/stacks/whoami-komodo"})
    lab.add_container(18, "komodo-core-1", "ghcr.io/moghtech/komodo-core:2", Id="c0" * 6,
                      Labels={"com.docker.compose.project": "komodo",
                              WD: "/home/me/docker/komodo"})
    lab.add_container(18, "portainer_agent", "portainer/agent:latest", Id="e0" * 6)
    return lab


def arcane_lab() -> FakeArcaneServer:
    server = FakeArcaneServer()
    server.add_environment("env-sbx", "docker-sandbox", hostname="docker-sandbox", connected=True)
    server.add_project("env-sbx", "p-who", "whoami-arcane", path=f"{ARCANE_ROOT}/whoami-arcane",
                       projectsRoot=ARCANE_ROOT, images=("traefik/whoami",))
    server.add_container("env-sbx", "whoami-arcane-whoami-1", "traefik/whoami", project="p-who",
                         id="a0" * 6)
    server.add_project("env-sbx", "p-draft", "drafted", path=f"{ARCANE_ROOT}/drafted",
                       projectsRoot=ARCANE_ROOT, images=("nginx:latest",))
    server.add_container("env-sbx", "dozzle", "amir20/dozzle:latest", id="d0" * 6,
                         working_dir="/data/compose/1", compose_project="dozzle")
    server.add_container("env-sbx", "whoami-komodo-whoami-1", "traefik/whoami", id="b0" * 6,
                         working_dir="/etc/komodo/stacks/whoami-komodo", compose_project="whoami-komodo")
    server.add_container("env-sbx", "komodo-core-1", "ghcr.io/moghtech/komodo-core:2", id="c0" * 6,
                         working_dir="/home/me/docker/komodo", compose_project="komodo")
    server.add_container("env-sbx", "portainer_agent", "portainer/agent:latest", id="e0" * 6)
    return server


@pytest.fixture
def both(client):
    """A Portainer and an Arcane, both configured, both fronting docker-sandbox."""
    pid = client.post("/api/instances", auth=BASIC, json={
        "name": "Proxmox", "baseUrl": "https://portainer.test:9443", "apiKey": "ptr_x"}).json()["id"]
    aid = client.post("/api/instances", auth=BASIC, json={
        "name": "Arcane", "type": "arcane", "baseUrl": "http://arcane.test:3552",
        "apiKey": FakeArcaneServer.KEY}).json()["id"]
    portainer, arcane = portainer_lab(), arcane_lab()
    app.state.manager._clients[pid] = portainer
    app.state.manager._clients[aid] = arcane.client()
    return client, pid, aid, portainer, arcane


def names(section) -> list[str]:
    return sorted(r["name"] for r in section["stacks"] + section["containers"])


def find(section, name) -> dict:
    return next(r for r in section["stacks"] + section["containers"] if r["name"] == name)


def test_no_row_appears_twice_and_each_sits_under_its_owner(both):
    client, pid, aid, *_ = both
    portainer, arcane = client.get("/api/stacks", auth=BASIC).json()

    assert portainer["instance"]["kind"] == "portainer" and portainer["instance"]["canAct"] is True
    assert arcane["instance"] == {"id": aid, "name": "Arcane", "kind": "arcane",
                                  "kindLabel": "Arcane", "canAct": True, "canPrune": True,
                                  "version": "v3.2.1"}
    assert names(portainer) == ["dozzle", "komodo-core-1", "portainer_agent", "whoami-komodo-whoami-1"]
    assert names(arcane) == ["drafted", "whoami-arcane"]

    assert find(portainer, "dozzle")["owner"] == "portainer"
    assert find(arcane, "whoami-arcane")["owner"] == "arcane"
    assert find(portainer, "whoami-komodo-whoami-1")["owner"] == "komodo"
    assert find(portainer, "komodo-core-1")["owner"] == "cli"
    assert find(portainer, "portainer_agent")["owner"] == "standalone"


def test_a_project_that_is_only_defined_is_shown_as_not_deployed(both):
    client, *_ = both
    arcane = client.get("/api/stacks", auth=BASIC).json()[1]
    drafted = find(arcane, "drafted")
    assert drafted["deployed"] is False and drafted["stopped"] is False
    assert drafted["status"] == "not-deployed" and drafted["images"] == ["nginx:latest"]


def test_nothing_secret_from_arcane_reaches_the_page(both):
    client, *_ = both
    assert "hunter2" not in client.get("/api/stacks", auth=BASIC).text


def test_reading_arcane_changes_nothing_there(both):
    client, pid, aid, portainer, arcane = both
    client.get("/api/stacks", auth=BASIC)
    client.post("/api/check-updates", auth=BASIC)
    client.get("/api/instances", auth=BASIC)
    assert arcane.requests and arcane.methods == {"GET"} and arcane.actions == []


def test_an_arcane_project_is_updated_and_stopped_through_arcane_and_never_portainer(both):
    client, pid, aid, portainer, arcane = both
    arcane.newer["traefik/whoami"] = "sha256:" + "9" * 64
    where = f"/api/instances/{aid}/stacks/p-who"
    r = client.post(f"{where}/update?endpointId=env-sbx", auth=BASIC)
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert "Redeployed 1 container" in r.json()["message"]
    r = client.post(f"{where}/stop?endpointId=env-sbx", auth=BASIC)
    assert r.status_code == 200 and r.json()["message"] == "Stopped."
    assert [a for a in arcane.actions if a[0] == "project"] == [
        ("project", "p-who", "redeploy"), ("project", "p-who", "down")]
    assert not [c for c in portainer.calls if c[0] in (
        "update_stack", "set_stack_state", "recreate_container", "set_container_state")]

    # Brought down, it is defined and not deployed — and can be started again.
    arcane_section = client.get("/api/stacks", auth=BASIC).json()[1]
    who = find(arcane_section, "whoami-arcane")
    assert who["deployed"] is False and who["running"] is False and who["readOnly"] is False
    r = client.post(f"{where}/start?endpointId=env-sbx", auth=BASIC)
    assert r.status_code == 200 and r.json()["message"] == "Started."
    assert find(client.get("/api/stacks", auth=BASIC).json()[1], "whoami-arcane")["running"] is True


def test_what_portainer_or_komodo_owns_is_refused_through_arcane_whatever_the_page_sent(both):
    client, pid, aid, portainer, arcane = both
    for cid, owner in (("d0" * 6, "Portainer"), ("b0" * 6, "Komodo")):
        for action in ("update", "stop", "start"):
            r = client.post(f"/api/instances/{aid}/containers/{cid}/{action}?endpointId=env-sbx",
                            auth=BASIC)
            assert r.status_code == 400, (owner, action, r.text)
            assert f"only {owner} may change it" in r.json()["detail"]
    assert arcane.actions == []


def test_cleaning_up_through_arcane_answers_as_it_does_through_portainer(both):
    client, pid, aid, portainer, arcane = both
    arcane.dangling["env-sbx"] = ["sha256:old1", "sha256:old2"]
    r = client.post(f"/api/instances/{aid}/prune", auth=BASIC, json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "spaceReclaimed": 2000, "images": 2, "networks": 0,
                        "volumes": 0, "errors": [], "kept": []}
    assert not [a for a in arcane.actions if a[2] == "delete"], "only when asked for"


def test_what_another_manager_owns_is_refused_through_portainer_whatever_the_page_sent(both):
    client, pid, aid, portainer, _ = both
    client.get("/api/stacks", auth=BASIC)      # Arcane's directory is learned from Arcane here
    for cid, owner in (("a0" * 6, "Arcane"), ("b0" * 6, "Komodo")):
        for action in ("update", "stop", "start"):
            r = client.post(f"/api/instances/{pid}/containers/{cid}/{action}?endpointId=18", auth=BASIC)
            assert r.status_code == 400, (owner, action)
            assert f"only {owner} may change it" in r.json()["detail"]
    assert not [c for c in portainer.calls if c[0] in ("recreate_container", "set_container_state")]


def test_update_results_are_one_per_container_too(both):
    """The mail must not announce one update twice, once per manager."""
    client, pid, aid, portainer, arcane = both
    result = client.post("/api/check-updates", auth=BASIC).json()
    by_id = {r["instance"]["id"]: r for r in result["instances"]}
    assert sorted(s["name"] for s in by_id[aid]["stacks"]) == ["drafted", "whoami-arcane"]
    assert by_id[aid]["containers"] == []
    assert sorted(c["name"] for c in by_id[pid]["containers"]) == [
        "komodo-core-1", "portainer_agent", "whoami-komodo-whoami-1"]
    assert "hunter2" not in client.get("/api/updates", auth=BASIC).text


def test_an_arcane_that_is_down_shows_a_card_and_portainer_shows_everything(both):
    client, pid, aid, portainer, arcane = both
    arcane.failing["/agents"] = (503, "starting up")
    portainer_section, arcane_section = client.get("/api/stacks", auth=BASIC).json()
    assert arcane_section["reachable"] is False and "starting up" in arcane_section["error"]
    assert "whoami-arcane-whoami-1" in names(portainer_section), "nothing else shows it, so Portainer does"


def test_an_instance_that_does_not_answer_does_not_hold_up_the_others(both, monkeypatch):
    import asyncio
    import time
    client, pid, aid, portainer, arcane = both
    monkeypatch.setattr(timing, "INSTANCE_WAIT_SECONDS", 0.1)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)
    portainer.list_stacks = hang
    started = time.monotonic()
    sections = client.get("/api/stacks", auth=BASIC).json()
    assert time.monotonic() - started < 3
    assert sections[0]["reachable"] is False and "No answer within" in sections[0]["error"]
    assert sections[1]["reachable"] is True and "whoami-arcane" in names(sections[1])


# --- the instance itself ----------------------------------------------------------

def test_an_instance_saved_before_there_was_a_choice_is_a_portainer(tmp_path):
    import json
    from app.instances import InstanceStore
    path = tmp_path / "instances.json"
    path.write_text(json.dumps({"nextId": 2, "instances": [
        {"id": 1, "name": "old", "base_url": "https://p.test", "auth_type": "api_key", "api_key": "k"}]}))
    record = InstanceStore(path).get(1)
    assert record.type == "portainer" and record.public()["type"] == "portainer"


def test_arcane_takes_an_api_key_and_nothing_else(client):
    r = client.post("/api/instances", auth=BASIC, json={
        "name": "A", "type": "arcane", "baseUrl": "http://a.test:3552", "authType": "credentials",
        "username": "admin", "password": "pw"})
    assert r.status_code == 422 and "API key" in r.json()["detail"]
    r = client.post("/api/instances", auth=BASIC, json={
        "name": "A", "type": "komodo", "baseUrl": "http://a.test", "apiKey": "k"})
    assert r.status_code == 422


def test_a_key_saved_for_one_manager_is_not_offered_to_another(client):
    iid = client.post("/api/instances", auth=BASIC, json={
        "name": "P", "baseUrl": "https://p.test:9443", "apiKey": "ptr_SECRET"}).json()["id"]
    r = client.put(f"/api/instances/{iid}", auth=BASIC, json={
        "name": "P", "type": "arcane", "baseUrl": "https://p.test:9443", "apiKey": ""})
    assert r.status_code == 422 and "kind of manager changed" in r.json()["detail"]
    assert app.state.store.get(iid).type == "portainer"
    r = client.post(f"/api/instances/test?id={iid}", auth=BASIC, json={
        "name": "P", "type": "arcane", "baseUrl": "https://p.test:9443", "apiKey": ""})
    assert r.json()["ok"] is False and "kind of manager changed" in r.json()["error"]


def test_the_settings_list_says_which_manager_and_never_the_key(both):
    client, pid, aid, *_ = both
    listed = {i["id"]: i for i in client.get("/api/instances", auth=BASIC).json()}
    assert listed[pid]["type"] == "portainer" and listed[aid]["type"] == "arcane"
    assert listed[aid]["version"] == "v3.2.1" and listed[aid]["reachable"] is True
    assert FakeArcaneServer.KEY not in client.get("/api/instances", auth=BASIC).text
