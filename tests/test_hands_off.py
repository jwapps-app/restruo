"""A stack or a container marked hands off is shown, and never changed from here.

The case it was made for: Nextcloud AIO's master container. A manager
deployed it — it is an Arcane project called aio-master — so by every rule
it is that manager's to update, and yet AIO looks after it. Nothing can
work that out; somebody has to say so. Said, the row keeps its state and
loses its buttons, the server refuses what the buttons would have sent, for
the stack and for each container of it, and an update for it is found and
not announced. Nothing changes for a row that is not marked.

The lab is docker-nextcloud as test_managed.py has it.
"""
import json

import pytest
from fastapi.testclient import TestClient

from app.backends import ArcaneBackend
from app.handsoff import HandsOff
from app.main import app
from app.ownership import APP, ARCANE, PORTAINER, Ownership
from app.updates import UpdateChecker
from tests.conftest import BASIC, reset_app_state
from tests.fakes import FakeArcaneServer, FakePortainer, update_settings
from tests.test_managed import (
    AIO, AIO_URL, APACHE, ARCANE_ROOT, HOST, MASTER, NEW_DIGEST, OLD_DIGEST, OLD_IMAGE, PROJECT, WD,
    Capture, add, arcane_lab, portainer_lab, registry, rows,
)

MASTER_ID, BY_HAND_ID = "a9" * 6, "c0" * 6


# --- what a mark is ----------------------------------------------------------------

async def test_a_mark_is_a_host_a_kind_and_a_name():
    marks = HandsOff()
    await marks.set(HOST, "stack", "aio-master", True)

    assert marks.marked(HOST, "stack", "aio-master")
    assert marks.marked("Docker-Nextcloud ", "stack", "aio-master"), "a host's name is not case-sensitive"
    assert not marks.marked("docker-apps", "stack", "aio-master"), "another host's is another stack"
    assert not marks.marked(HOST, "container", "aio-master"), "a container of that name is not the stack"
    assert not marks.marked(HOST, "stack", "AIO-Master")
    assert not marks.marked(HOST, "stack", "") and not marks.marked("", "stack", "aio-master")
    assert marks.named("stack", "aio-master") and not marks.named("container", "aio-master")
    assert not marks.named("stack", "") and not marks.named("stack", "proxy")

    await marks.set(HOST, "stack", "aio-master", False)
    assert marks.list() == [] and not marks.named("stack", "aio-master")


async def test_a_mark_needs_all_three(tmp_path):
    marks = HandsOff(tmp_path / "hands_off.json")
    for host, kind, name in (("", "stack", "x"), (HOST, "", "x"), (HOST, "stack", " "),
                             (HOST, "volume", "x"), (HOST, "stack", "n" * 300)):
        with pytest.raises(ValueError):
            await marks.set(host, kind, name, True)
    assert marks.list() == [] and not (tmp_path / "hands_off.json").exists()


async def test_marks_are_kept_in_a_file_and_read_back(tmp_path):
    path = tmp_path / "hands_off.json"
    marks = HandsOff(path)
    await marks.set(HOST, "stack", "aio-master", True, app="nextcloud-aio")
    await marks.set("docker-apps", "container", "postgres", True)
    assert HandsOff(path).list() == [
        {"host": "docker-apps", "kind": "container", "name": "postgres", "app": ""},
        {"host": HOST, "kind": "stack", "name": "aio-master", "app": "nextcloud-aio"}]
    await marks.set("docker-apps", "container", "postgres", False)
    assert [m["name"] for m in HandsOff(path).list()] == ["aio-master"]


@pytest.mark.parametrize("content", ["{ not json", "[]", '{"rows": 7}', '{"rows": [3]}'])
def test_a_file_that_cannot_be_read_stops_nothing_from_starting(tmp_path, content):
    path = tmp_path / "hands_off.json"
    path.write_text(content)
    assert HandsOff(path).list() == []


async def test_a_write_that_fails_changes_nothing_in_memory(tmp_path):
    marks = HandsOff(tmp_path / "hands_off.json")
    await marks.set(HOST, "stack", "aio-master", True)
    (tmp_path / "hands_off.tmp").mkdir()
    with pytest.raises(OSError):
        await marks.set(HOST, "stack", "aio-master", False)
    assert marks.marked(HOST, "stack", "aio-master")


# --- on the dashboard ---------------------------------------------------------------

@pytest.fixture
def through_arcane(client):
    aid = add(client, ARCANE)
    arcane = arcane_lab()
    # The same names on another machine, to be told apart from.
    arcane.add_environment("env-other", "docker-other", hostname="docker-other", connected=True)
    arcane.add_container("env-other", "by-hand", "redis:7", id=BY_HAND_ID, labels={})
    app.state.manager._clients[aid] = arcane.client()
    return client, aid, arcane


@pytest.fixture
def through_portainer(client):
    pid = add(client, PORTAINER)
    portainer = portainer_lab()
    portainer.add_stack(3, "paperless", 7, file="services:\n  web:\n    image: paperless:latest\n")
    portainer.add_container(7, "paperless-web-1", "paperless:latest", Id="b1" * 6,
                            Labels={PROJECT: "paperless", WD: "/data/compose/3"})
    app.state.manager._clients[pid] = portainer
    return client, pid, portainer


def lock(client, kind, name, on=True, host=HOST, **more):
    answer = client.post("/api/hands-off", auth=BASIC,
                         json={"host": host, "kind": kind, "name": name, "on": on, **more})
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_a_stack_marked_hands_off_keeps_its_state_and_loses_its_buttons(through_arcane):
    client, aid, arcane = through_arcane
    before = rows(client)
    assert before["aio-master"]["readOnly"] is False and before["aio-master"]["handsOff"] is False

    assert lock(client, "stack", "aio-master") == [
        {"host": HOST, "kind": "stack", "name": "aio-master", "app": ""}]
    after = rows(client)
    master = after["aio-master"]
    assert master["handsOff"] is True and master["readOnly"] is True
    assert master["readOnlyReason"].startswith("This stack is marked as hands off")
    assert "manageIn" not in master and "managedBy" not in master
    assert (master["owner"], master["ownerLabel"]) == (ARCANE, "Arcane"), "it is still whose it was"
    changed = {k for k in master if master[k] != before["aio-master"].get(k)}
    assert changed == {"handsOff", "readOnly", "readOnlyReason"}, "and shown as it was otherwise"

    for name in set(after) - {"aio-master"}:
        assert after[name] == before[name], f"{name} is not marked, and nothing about it changed"


def test_a_container_can_be_marked_just_the_same(through_arcane):
    client, aid, arcane = through_arcane
    lock(client, "container", "by-hand")
    found = {(r["host"], r["name"]): r for s in client.get("/api/stacks", auth=BASIC).json()
             for r in s["containers"]}
    here, there = found[(HOST, "by-hand")], found[("docker-other", "by-hand")]
    assert here["handsOff"] is True and here["readOnly"] is True
    assert here["readOnlyReason"].startswith("This container is marked as hands off")
    assert there["handsOff"] is False and there["readOnly"] is False, \
        "the same name on another machine is another container"


def test_it_can_say_which_application_looks_after_it_and_then_links_there(through_arcane):
    client, aid, arcane = through_arcane
    client.post("/api/managed-apps/url", auth=BASIC,
                json={"app": "nextcloud-aio", "host": HOST, "url": AIO_URL})
    lock(client, "stack", "aio-master", app="nextcloud-aio")
    master = rows(client)["aio-master"]
    assert master["manageIn"] == {"id": "nextcloud-aio", "name": "Nextcloud AIO", "url": AIO_URL}
    assert "It is managed in Nextcloud AIO." in master["readOnlyReason"]
    assert master["owner"] == ARCANE

    answer = client.post("/api/hands-off", auth=BASIC, json={
        "host": HOST, "kind": "stack", "name": "proxy", "on": True, "app": "no-such-app"})
    assert answer.status_code == 422


def test_a_row_that_was_already_somebody_elses_keeps_the_reason_it_had(through_arcane):
    client, aid, arcane = through_arcane
    lock(client, "container", APACHE)
    apache = rows(client)[APACHE]
    assert apache["handsOff"] is True and apache["owner"] == APP
    assert apache["readOnlyReason"].startswith("Nextcloud AIO creates and manages")
    assert "manageIn" not in apache, "it already says where it is managed"


def test_unmarking_gives_the_buttons_back(through_arcane):
    client, aid, arcane = through_arcane
    before = rows(client)
    lock(client, "stack", "aio-master")
    assert lock(client, "stack", "aio-master", on=False) == []
    assert rows(client) == before


def test_marking_is_for_whoever_is_signed_in_and_needs_all_three(client):
    body = {"host": HOST, "kind": "stack", "name": "aio-master", "on": True}
    assert client.post("/api/hands-off", json=body).status_code == 401
    assert client.get("/api/hands-off").status_code == 401
    for bad in ({**body, "host": ""}, {**body, "kind": "volume"}, {**body, "name": ""},
                {"host": HOST, "kind": "stack", "name": "x"}, {**body, "name": "n" * 300}):
        assert client.post("/api/hands-off", auth=BASIC, json=bad).status_code == 422, bad
    assert client.get("/api/hands-off", auth=BASIC).json() == []


def test_marks_outlive_a_restart_of_restruo(app_env):
    with TestClient(app) as first:
        lock(first, "stack", "aio-master", app="nextcloud-aio")
    assert json.loads((app_env / "hands_off.json").read_text())["rows"] == [
        {"host": HOST, "kind": "stack", "name": "aio-master", "app": "nextcloud-aio"}]
    reset_app_state()
    with TestClient(app) as second:
        assert [m["name"] for m in second.get("/api/hands-off", auth=BASIC).json()] == ["aio-master"]


def test_it_sits_beside_a_mark_for_being_stopped(through_arcane):
    client, aid, arcane = through_arcane
    lock(client, "container", "by-hand")
    client.post("/api/expected-stopped", auth=BASIC,
                json={"host": HOST, "name": "by-hand", "expected": True})
    found = {(r["host"], r["name"]): r for s in client.get("/api/stacks", auth=BASIC).json()
             for r in s["containers"]}
    assert found[(HOST, "by-hand")]["handsOff"] is True
    assert found[(HOST, "by-hand")]["expectStopped"] is True


# --- the server refuses, whatever the page sent ---------------------------------------

@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_nothing_is_done_to_a_marked_stack_through_arcane(through_arcane, action):
    client, aid, arcane = through_arcane
    lock(client, "stack", "aio-master")
    answer = client.post(f"/api/instances/{aid}/stacks/p-master/{action}?endpointId=env-nc", auth=BASIC)
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"] == (
        "“aio-master” is not changed from here. It is marked as hands off on docker-nextcloud. "
        "Untick “Hands off” under ⋯ first if this is meant.")
    assert arcane.actions == [] and arcane.methods <= {"GET"}


@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_nor_to_a_container_of_it(through_arcane, action):
    """Its containers are not rows, but they have addresses."""
    client, aid, arcane = through_arcane
    lock(client, "stack", "aio-master")
    answer = client.post(f"/api/instances/{aid}/containers/{MASTER_ID}/{action}?endpointId=env-nc",
                         auth=BASIC)
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"].startswith(
        f"“{MASTER}” is not changed from here. Its stack “aio-master” is marked as hands off on")
    assert arcane.actions == []


@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_nothing_is_done_to_a_marked_container(through_arcane, action):
    client, aid, arcane = through_arcane
    lock(client, "container", "by-hand")
    answer = client.post(f"/api/instances/{aid}/containers/{BY_HAND_ID}/{action}?endpointId=env-nc",
                         auth=BASIC)
    assert answer.status_code == 400, answer.text
    assert "It is marked as hands off on docker-nextcloud" in answer.json()["detail"]
    assert arcane.actions == []


def test_the_one_of_the_same_name_on_another_machine_is_acted_on_as_before(through_arcane):
    client, aid, arcane = through_arcane
    lock(client, "container", "by-hand")
    answer = client.post(f"/api/instances/{aid}/containers/{BY_HAND_ID}/stop?endpointId=env-other",
                         auth=BASIC)
    assert answer.status_code == 200 and answer.json()["message"] == "Stopped."
    assert [a[0] for a in arcane.actions] == ["container"]


def test_when_the_machine_cannot_be_told_the_answer_is_no(through_arcane, monkeypatch):
    client, aid, arcane = through_arcane
    lock(client, "container", "by-hand")

    async def no_answer(self, endpoint_id):
        raise RuntimeError("agent busy")
    monkeypatch.setattr(ArcaneBackend, "host_of", no_answer)

    answer = client.post(f"/api/instances/{aid}/containers/{BY_HAND_ID}/stop?endpointId=env-other",
                         auth=BASIC)
    assert answer.status_code == 400
    assert "which machine this is could not be told just now" in answer.json()["detail"]
    assert arcane.actions == []
    # What is not marked anywhere never needed the machine's name.
    answer = client.post(f"/api/instances/{aid}/stacks/p-master/stop?endpointId=env-nc", auth=BASIC)
    assert answer.status_code == 200, answer.text


def test_once_unmarked_it_is_acted_on_again(through_arcane):
    client, aid, arcane = through_arcane
    lock(client, "stack", "aio-master")
    lock(client, "stack", "aio-master", on=False)
    answer = client.post(f"/api/instances/{aid}/stacks/p-master/stop?endpointId=env-nc", auth=BASIC)
    assert answer.status_code == 200, answer.text
    assert [a[:1] + a[2:] for a in arcane.actions] == [("project", "down")]


@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_it_is_the_same_through_portainer(through_portainer, action):
    client, pid, portainer = through_portainer
    lock(client, "stack", "paperless")
    lock(client, "container", "by-hand")
    for path in (f"stacks/3/{action}", f"containers/{'b1' * 6}/{action}?endpointId=7",
                 f"containers/{BY_HAND_ID}/{action}?endpointId=7"):
        answer = client.post(f"/api/instances/{pid}/{path}", auth=BASIC)
        assert answer.status_code == 400, (path, answer.text)
        assert "hands off on docker-nextcloud" in answer.json()["detail"]
    assert {call[0] for call in portainer.calls} <= {
        "list_containers", "list_endpoints", "list_stacks", "get_stack", "get_stack_file",
        "get_container_info"}
    found = rows(client)
    assert found["paperless"]["handsOff"] is True and found["paperless"]["readOnly"] is True
    assert found["paperless"]["owner"] == PORTAINER


# --- updates and mail -------------------------------------------------------------------

def portainer_with_updates() -> FakePortainer:
    lab = FakePortainer("Proxmox", endpoints={7: "nextcloud (agent)"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    lab.add_stack(3, "paperless", 7, file="services:\n  web:\n    image: registry.test/acme/paperless:latest\n")
    lab.add_container(7, "paperless-web-1", "registry.test/acme/paperless:latest", Id="b1" * 6,
                      ImageID=OLD_IMAGE, Labels={PROJECT: "paperless", WD: "/data/compose/3"})
    lab.add_stack(4, "photos", 7, file="services:\n  web:\n    image: registry.test/acme/photos:latest\n")
    lab.add_container(7, "photos-web-1", "registry.test/acme/photos:latest", Id="b2" * 6,
                      ImageID=OLD_IMAGE, Labels={PROJECT: "photos", WD: "/data/compose/4"})
    for name, cid in (("by-hand", "c0" * 6), ("other", "c1" * 6)):
        lab.add_container(7, name, f"registry.test/acme/{name}:latest", Id=cid, ImageID=OLD_IMAGE)
    lab.image_info[OLD_IMAGE] = {"Id": OLD_IMAGE, "RepoDigests": [f"registry.test/x@{OLD_DIGEST}"]}
    return lab


async def test_no_mail_about_an_update_for_what_is_marked_hands_off():
    marks, capture = HandsOff(), Capture()
    await marks.set(HOST, "stack", "paperless", True)
    await marks.set(HOST, "container", "by-hand", True)
    checker = UpdateChecker(lambda: [(5, portainer_with_updates())], registry(NEW_DIGEST),
                            update_settings(), notifiers=[capture], owners=Ownership(),
                            hands_off=marks)

    snapshot = await checker.check_all()

    result = snapshot["instances"][0]
    assert {s["name"]: s["updatesAvailable"] for s in result["stacks"]} == {"paperless": 1, "photos": 1}, \
        "the check still finds them, and the rows can say so"
    assert {c["name"]: c["status"] for c in result["containers"]} == {
        "by-hand": "update-available", "other": "update-available"}
    assert capture.sent == [["other", "photos"]]
    await checker.check_all()
    assert capture.sent == [["other", "photos"]], "and they are not saved up for the next check"

    await marks.set(HOST, "stack", "paperless", False)
    await checker.check_all()
    assert capture.sent == [["other", "photos"], ["paperless"]], "unmarked, it is announced"


async def test_unmarked_everything_is_announced_as_before():
    capture = Capture()
    checker = UpdateChecker(lambda: [(5, portainer_with_updates())], registry(NEW_DIGEST),
                            update_settings(), notifiers=[capture], owners=Ownership(),
                            hands_off=HandsOff())
    await checker.check_all()
    assert capture.sent == [["by-hand", "other", "paperless", "photos"]]
