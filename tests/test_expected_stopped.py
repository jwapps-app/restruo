"""Containers marked as meant to sit stopped.

Some containers are stopped by design — Nextcloud AIO's domaincheck helper,
which AIO starts and stops for itself, is the one this was written for.
Unmarked, such a container reads as down. Marked, it is shown as stopped and
expected: not down, not counted, not announced. A mark is a host and a
container name, so it holds when the container is recreated and whichever
manager is showing it; and nothing changes for anything that is not marked.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.expected import ExpectedStopped
from app.main import app
from app.ownership import Ownership
from app.registry import RegistryClient
from app.updates import UpdateChecker
from tests.conftest import BASIC, reset_app_state
from tests.fakes import FakeArcaneServer, FakePortainer, update_settings

HOST = "docker-nextcloud"
HELPER = "nextcloud-aio-domaincheck"
HELPER_IMAGE = "registry.test/nextcloud/aio-domaincheck:latest"
WD = "com.docker.compose.project.working_dir"
ARCANE_ROOT = "/home/me/arcane/projects"

OLD_IMAGE = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "1" * 64
NEW_DIGEST = "sha256:" + "2" * 64


def portainer_lab() -> FakePortainer:
    lab = FakePortainer("Proxmox", endpoints={7: "nextcloud (agent)"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    # Here without the project label AIO gives its containers (test_managed.py has
    # them as they are): a mark goes by host and name, and needs no label.
    lab.add_container(7, HELPER, HELPER_IMAGE, Id="d0" * 6, ImageID=OLD_IMAGE,
                      state="exited", status="Exited (0) 3 days ago")
    lab.add_container(7, "nextcloud-aio-apache", "registry.test/nextcloud/aio-apache:latest",
                      Id="a0" * 6)
    lab.add_container(7, "crashed", "registry.test/acme/crashed:latest", Id="c0" * 6,
                      state="exited", status="Exited (1) 2 hours ago")
    lab.add_stack(3, "paperless", 7, file="services:\n  web:\n    image: paperless:latest\n")
    for cid, name, state, status in (
            ("b1" * 6, "paperless-web-1", "running", "Up 2 hours"),
            ("b2" * 6, "paperless-migrate-1", "exited", "Exited (0) 2 hours ago"),
            ("b3" * 6, "paperless-broker-1", "exited", "Exited (137) 5 minutes ago")):
        lab.add_container(7, name, "paperless:latest", Id=cid, state=state, status=status,
                          Labels={"com.docker.compose.project": "paperless", WD: "/data/compose/3"})
    return lab


def arcane_lab() -> FakeArcaneServer:
    server = FakeArcaneServer()
    server.add_environment("env-nc", "docker-nextcloud", hostname=HOST, connected=True)
    # A project with one container that is meant to run and exit…
    server.add_project("env-nc", "p-backup", "backup", path=f"{ARCANE_ROOT}/backup",
                       projectsRoot=ARCANE_ROOT, images=("restic:latest",))
    server.add_container("env-nc", "backup-job-1", "restic:latest", project="p-backup",
                         id="e1" * 6, state="exited", status="Exited (0) 6 hours ago")
    # …and one where that is only part of it.
    server.add_project("env-nc", "p-photos", "photos", path=f"{ARCANE_ROOT}/photos",
                       projectsRoot=ARCANE_ROOT, images=("immich:release",))
    server.add_container("env-nc", "photos-web-1", "immich:release", project="p-photos",
                         id="f1" * 6)
    server.add_container("env-nc", "photos-init-1", "immich:release", project="p-photos",
                         id="f2" * 6, state="exited", status="Exited (0) 6 hours ago")
    # The same Docker socket: Arcane sees what Portainer runs, too.
    server.add_container("env-nc", HELPER, HELPER_IMAGE, id="d0" * 6, state="exited",
                         status="Exited (0) 3 days ago")
    server.add_container("env-nc", "nextcloud-aio-apache",
                         "registry.test/nextcloud/aio-apache:latest", id="a0" * 6)
    server.add_container("env-nc", "crashed", "registry.test/acme/crashed:latest", id="c0" * 6,
                         state="exited", status="Exited (1) 2 hours ago")
    for cid, name, state in (("b1" * 6, "paperless-web-1", "running"),
                             ("b2" * 6, "paperless-migrate-1", "exited"),
                             ("b3" * 6, "paperless-broker-1", "exited")):
        server.add_container("env-nc", name, "paperless:latest", id=cid, state=state,
                             working_dir="/data/compose/3", compose_project="paperless")
    return server


@pytest.fixture
def both(client):
    """A Portainer and an Arcane, both fronting docker-nextcloud."""
    pid = client.post("/api/instances", auth=BASIC, json={
        "name": "Proxmox", "baseUrl": "https://portainer.test:9443", "apiKey": "ptr_x"}).json()["id"]
    aid = client.post("/api/instances", auth=BASIC, json={
        "name": "Arcane", "type": "arcane", "baseUrl": "http://arcane.test:3552",
        "apiKey": FakeArcaneServer.KEY}).json()["id"]
    portainer, arcane = portainer_lab(), arcane_lab()
    app.state.manager._clients[pid] = portainer
    app.state.manager._clients[aid] = arcane.client()
    return client, pid, aid, portainer, arcane


def rows(client) -> dict[str, dict]:
    """Every row on the dashboard, by name."""
    return {row["name"]: row
            for section in client.get("/api/stacks", auth=BASIC).json()
            for row in section["stacks"] + section["containers"]}


def mark(client, name, expected=True, host=HOST):
    answer = client.post("/api/expected-stopped", auth=BASIC,
                         json={"host": host, "name": name, "expected": expected})
    assert answer.status_code == 200, answer.text
    return answer.json()


def down_total(client) -> int:
    """What the page adds up for its "N down" badges: a stopped stack is one,
    otherwise each of its containers that is down; a container that is down is one."""
    total = 0
    for section in client.get("/api/stacks", auth=BASIC).json():
        for stack in section["stacks"]:
            if stack["stopped"]:
                total += 0 if stack["stoppedAsExpected"] else 1
            else:
                total += len(stack["downNames"])
        total += sum(1 for c in section["containers"] if c["down"])
    return total


# --- what a mark matches -----------------------------------------------------------

async def test_a_mark_is_a_host_and_a_container_name():
    marks = ExpectedStopped()
    await marks.set(HOST, HELPER, True)

    assert marks.marked(HOST, HELPER)
    assert marks.marked("Docker-Nextcloud ", HELPER), "a host's name is not case-sensitive"
    assert not marks.marked("docker-apps", HELPER), "the same name on another host is another container"
    assert not marks.marked(HOST, "Nextcloud-AIO-Domaincheck"), "Docker's names are case-sensitive"
    assert not marks.marked(HOST, "nextcloud-aio-apache")
    assert not marks.marked("", HELPER) and not marks.marked(HOST, "")


async def test_a_mark_goes_by_name_and_state_and_never_by_id():
    marks = ExpectedStopped()
    await marks.set(HOST, HELPER, True)
    row = {"id": "d0" * 6, "host": HOST, "name": HELPER, "state": "exited"}

    assert marks.stopped_as_expected(row)
    assert marks.stopped_as_expected({**row, "id": "ffff" * 3}), "recreated: a new id, the same container"
    assert marks.stopped_as_expected({**row, "state": "created"})
    for state in ("running", "restarting", "paused", ""):
        assert not marks.stopped_as_expected({**row, "state": state}), state
    assert not marks.stopped_as_expected({**row, "host": "docker-apps"})
    assert not marks.stopped_as_expected({**row, "host": ""})


async def test_a_mark_needs_both_names():
    marks = ExpectedStopped()
    for host, name in (("", HELPER), (HOST, "  "), (HOST, "x" * 300)):
        with pytest.raises(ValueError):
            await marks.set(host, name, True)
    assert marks.list() == []


# --- where marks are kept ----------------------------------------------------------

async def test_marks_are_kept_in_a_file_and_read_back(tmp_path):
    path = tmp_path / "expected_stopped.json"
    marks = ExpectedStopped(path)
    await marks.set(HOST, HELPER, True)
    await marks.set("docker-apps", "backup-job", True)
    await marks.set(HOST, HELPER, True)  # twice is once

    assert json.loads(path.read_text()) == {"containers": [
        {"host": "docker-apps", "name": "backup-job"}, {"host": HOST, "name": HELPER}]}
    again = ExpectedStopped(path)
    assert again.marked(HOST, HELPER) and again.marked("docker-apps", "backup-job")

    await again.set("DOCKER-APPS", "backup-job", False)
    assert ExpectedStopped(path).list() == [{"host": HOST, "name": HELPER}]


def test_a_file_that_cannot_be_read_marks_nothing_and_stops_nothing(tmp_path):
    path = tmp_path / "expected_stopped.json"
    path.write_text("{not json")
    assert ExpectedStopped(path).list() == []
    path.write_text('["a list, not what was written"]')
    assert ExpectedStopped(path).list() == []


async def test_a_write_that_fails_changes_nothing_in_memory(tmp_path):
    path = tmp_path / "expected_stopped.json"
    marks = ExpectedStopped(path)
    await marks.set(HOST, HELPER, True)
    path.with_suffix(".tmp").mkdir()  # the next write cannot happen
    with pytest.raises(OSError):
        await marks.set(HOST, "another", True)
    assert marks.list() == [{"host": HOST, "name": HELPER}]


def test_marks_outlive_a_restart_of_restruo(app_env):
    with TestClient(app) as first:
        mark(first, HELPER)
    assert (app_env / "expected_stopped.json").is_file(), "beside the instance list"
    reset_app_state()
    with TestClient(app) as second:
        assert second.get("/api/expected-stopped", auth=BASIC).json() == [
            {"host": HOST, "name": HELPER}]


# --- the API ------------------------------------------------------------------------

def test_marking_is_for_whoever_is_signed_in_and_needs_both_names(client):
    body = {"host": HOST, "name": HELPER, "expected": True}
    assert client.post("/api/expected-stopped", json=body).status_code == 401
    assert client.get("/api/expected-stopped").status_code == 401
    for bad in ({**body, "host": ""}, {**body, "name": "   "}, {"host": HOST, "name": HELPER},
                {**body, "name": "x" * 300}):
        assert client.post("/api/expected-stopped", auth=BASIC, json=bad).status_code == 422, bad
    assert client.get("/api/expected-stopped", auth=BASIC).json() == []

    assert mark(client, HELPER) == [{"host": HOST, "name": HELPER}]
    assert mark(client, HELPER, expected=False) == []


# --- on the dashboard --------------------------------------------------------------

def test_unmarked_it_is_down_as_it_always_was(both):
    client, *_ = both
    helper = rows(client)[HELPER]
    assert helper["down"] is True and helper["stopped"] is True
    assert helper["expectStopped"] is False and helper["stoppedAsExpected"] is False
    assert helper["host"] == HOST


def test_marked_and_stopped_it_is_shown_as_expected_and_not_as_down(both):
    client, *_ = both
    mark(client, HELPER)
    helper = rows(client)[HELPER]
    assert helper["stoppedAsExpected"] is True and helper["expectStopped"] is True
    assert helper["down"] is False
    assert helper["stopped"] is True and helper["state"] == "exited", "still there, and still said to be stopped"


def test_marking_one_container_changes_no_other_row(both):
    client, *_ = both
    before = rows(client)
    mark(client, HELPER)
    after = rows(client)
    assert set(after) == set(before), "nothing is hidden"
    for name in before:
        if name != HELPER:
            assert after[name] == before[name], name
    assert after["crashed"]["down"] is True and after["crashed"]["stoppedAsExpected"] is False


def test_the_mark_holds_when_the_container_is_recreated(both):
    client, pid, aid, portainer, arcane = both
    mark(client, HELPER)
    portainer.containers[7][0]["Id"] = "9f" * 6
    next(c for c in arcane.containers["env-nc"] if c["names"] == [f"/{HELPER}"])["id"] = "9f" * 6
    helper = rows(client)[HELPER]
    assert helper["id"] == "9f" * 6
    assert helper["stoppedAsExpected"] is True and helper["down"] is False


def test_marked_and_running_it_is_shown_as_any_other_container(both):
    client, pid, aid, portainer, arcane = both
    mark(client, HELPER)
    theirs = next(c for c in arcane.containers["env-nc"] if c["names"] == [f"/{HELPER}"])

    portainer.containers[7][0].update(State="running", Status="Up 4 seconds")
    theirs.update(state="running", status="Up 4 seconds")
    helper = rows(client)[HELPER]
    assert helper["expectStopped"] is True, "the mark is still on it, to be taken off"
    assert helper["stoppedAsExpected"] is False and helper["down"] is False and helper["running"] is True

    # Meant to be stopped is not meant to be crash-looping.
    portainer.containers[7][0].update(State="restarting", Status="Restarting (1) 2 seconds ago")
    theirs.update(state="restarting", status="Restarting (1) 2 seconds ago")
    helper = rows(client)[HELPER]
    assert helper["stoppedAsExpected"] is False and helper["down"] is True


def test_the_same_name_on_another_host_is_not_marked(both):
    client, pid, aid, portainer, arcane = both
    portainer.endpoints.append({"Id": 8, "Name": "docker-apps", "Snapshots": [
        {"DockerSnapshotRaw": {"Info": {"Name": "docker-apps"}}}]})
    portainer.add_container(8, "paperless-job", "paperless:latest", Id="77" * 6,
                            state="exited", status="Exited (0) 1 hour ago")
    mark(client, "paperless-job", host=HOST)   # this host has no such container
    assert rows(client)["paperless-job"]["down"] is True
    mark(client, "paperless-job", host="docker-apps")
    assert rows(client)["paperless-job"]["stoppedAsExpected"] is True


def test_marked_containers_are_left_out_of_what_is_counted_as_down(both):
    client, *_ = both
    # The helper, the crashed one, two of paperless's, the backup project, one of photos's.
    assert down_total(client) == 6

    mark(client, HELPER)
    assert down_total(client) == 5
    mark(client, "paperless-migrate-1")
    mark(client, "photos-init-1")
    mark(client, "backup-job-1")
    assert down_total(client) == 2, "what is left is what is really down"

    after = rows(client)
    assert after["crashed"]["down"] is True
    assert after["paperless"]["downNames"] == ["paperless-broker-1"]

    mark(client, HELPER, expected=False)
    assert down_total(client) == 3 and rows(client)[HELPER]["down"] is True


def test_a_stack_says_which_of_its_containers_are_stopped_as_expected(both):
    client, *_ = both
    stack = rows(client)["paperless"]
    assert stack["downNames"] == ["paperless-migrate-1", "paperless-broker-1"]
    assert stack["expectedStoppedNames"] == [] and stack["host"] == HOST

    mark(client, "paperless-migrate-1")
    stack = rows(client)["paperless"]
    assert stack["downNames"] == ["paperless-broker-1"], "the one that died is still down"
    assert stack["expectedStoppedNames"] == ["paperless-migrate-1"]
    assert stack["stoppedAsExpected"] is False
    assert {m["name"]: (m["expectStopped"], m["stoppedAsExpected"]) for m in stack["members"]} == {
        "paperless-web-1": (False, False), "paperless-migrate-1": (True, True),
        "paperless-broker-1": (False, False)}


def test_it_works_the_same_for_an_arcane_project(both):
    client, *_ = both
    mark(client, "photos-init-1")
    photos = rows(client)["photos"]
    assert photos["owner"] == "arcane"
    assert photos["downNames"] == [] and photos["expectedStoppedNames"] == ["photos-init-1"]
    assert photos["running"] is True and photos["stoppedAsExpected"] is False

    # A project whose every container is meant to be stopped is stopped as expected.
    backup = rows(client)["backup"]
    assert backup["stopped"] is True and backup["stoppedAsExpected"] is False
    mark(client, "backup-job-1")
    backup = rows(client)["backup"]
    assert backup["stopped"] is True and backup["stoppedAsExpected"] is True
    assert backup["expectedStoppedNames"] == ["backup-job-1"]


def test_a_mark_made_under_one_manager_holds_under_the_other(both):
    """Portainer shows the helper while both are configured. Take Portainer
    away, as the migration will, and Arcane shows it — still marked."""
    client, pid, aid, portainer, arcane = both
    sections = client.get("/api/stacks", auth=BASIC).json()
    assert HELPER in [c["name"] for c in sections[0]["containers"]]
    assert HELPER not in [c["name"] for c in sections[1]["containers"]]
    mark(client, HELPER)

    assert client.delete(f"/api/instances/{pid}", auth=BASIC).status_code == 200
    app.state.manager._clients[aid] = arcane.client()  # deleting one rebuilds the rest
    (arcane_section,) = client.get("/api/stacks", auth=BASIC).json()
    assert arcane_section["instance"]["kind"] == "arcane"
    helper = next(c for c in arcane_section["containers"] if c["name"] == HELPER)
    assert helper["stoppedAsExpected"] is True and helper["down"] is False


# --- updates and mail ----------------------------------------------------------------

class Capture:
    def __init__(self):
        self.sent = []

    async def send(self, events):
        self.sent.append([event.stack_name for event in events])


def registry(digest: str) -> RegistryClient:
    return RegistryClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"Docker-Content-Digest": digest})))


async def portainer_checker(marks):
    """A Portainer whose helper and one other container both run an image the
    registry has since replaced."""
    lab = FakePortainer("Proxmox", endpoints={7: "nextcloud (agent)"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    helper = lab.add_container(7, HELPER, HELPER_IMAGE, Id="d0" * 6, ImageID=OLD_IMAGE,
                               state="exited", status="Exited (0) 3 days ago")
    lab.add_container(7, "apache", "registry.test/nextcloud/aio-apache:latest", Id="a0" * 6,
                      ImageID=OLD_IMAGE)
    lab.image_info[OLD_IMAGE] = {"Id": OLD_IMAGE, "RepoDigests": [f"registry.test/x@{OLD_DIGEST}"]}
    capture = Capture()
    checker = UpdateChecker(lambda: [(5, lab)], registry(NEW_DIGEST), update_settings(),
                            notifiers=[capture], owners=Ownership(), expected=marks)
    return checker, capture, helper


async def test_no_mail_about_an_update_for_a_container_stopped_as_expected():
    marks = ExpectedStopped()
    await marks.set(HOST, HELPER, True)
    checker, capture, _ = await portainer_checker(marks)

    snapshot = await checker.check_all()

    found = {c["name"]: c["status"] for c in snapshot["instances"][0]["containers"]}
    assert found == {HELPER: "update-available", "apache": "update-available"}, \
        "the check still finds it; it is the announcing that is left out"
    assert capture.sent == [["apache"]]
    await checker.check_all()
    assert capture.sent == [["apache"]], "and it is not saved up for the next check either"


async def test_unmarked_the_same_container_is_announced_as_before():
    checker, capture, _ = await portainer_checker(ExpectedStopped())
    await checker.check_all()
    assert sorted(capture.sent[0]) == ["apache", HELPER]


async def test_it_is_announced_once_it_runs_or_is_no_longer_marked():
    marks = ExpectedStopped()
    await marks.set(HOST, HELPER, True)
    checker, capture, helper = await portainer_checker(marks)
    await checker.check_all()
    assert capture.sent == [["apache"]]

    helper.update(State="running", Status="Up 5 seconds")
    await checker.check_all()
    assert capture.sent == [["apache"], [HELPER]], "running, it is a container like any other"

    # Stopped again: quiet again, and forgotten, so a later unmarking speaks up.
    helper.update(State="exited", Status="Exited (0) 1 second ago")
    await checker.check_all()
    await marks.set(HOST, HELPER, False)
    await checker.check_all()
    assert capture.sent == [["apache"], [HELPER], [HELPER]]


async def test_no_mail_when_the_update_was_found_by_arcane_either():
    update = {"hasUpdate": True, "error": "", "currentDigest": OLD_DIGEST, "latestDigest": NEW_DIGEST}
    server = FakeArcaneServer()
    server.add_environment("env-nc", "docker-nextcloud", hostname=HOST, connected=True)
    server.add_container("env-nc", HELPER, HELPER_IMAGE, state="exited",
                         status="Exited (0) 3 days ago", update=update)
    server.add_container("env-nc", "apache", "registry.test/nextcloud/aio-apache:latest",
                         update=update)
    marks, capture = ExpectedStopped(), Capture()
    await marks.set(HOST, HELPER, True)
    client = server.client()
    checker = UpdateChecker(lambda: [(9, client)], None, update_settings(),
                            notifiers=[capture], owners=Ownership(), expected=marks)

    snapshot = await checker.check_all()

    found = {c["name"]: c["status"] for c in snapshot["instances"][0]["containers"]}
    assert found == {HELPER: "update-available", "apache": "update-available"}
    assert capture.sent == [["apache"]]
    await client.aclose()
