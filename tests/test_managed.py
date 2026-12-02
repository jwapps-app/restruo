"""Containers an application manages for itself are that application's alone.

Nextcloud AIO's master container creates the rest of Nextcloud through the
Docker socket and expects to be the only thing that ever replaces, stops or
starts them. Pressing Update on those rows here recreated them outside AIO
and took Nextcloud down until AIO rebuilt them. So they are shown as
Nextcloud AIO's, with nothing to press; the server refuses whatever is sent
for them all the same; no mail is sent about their updates; and nothing at
all changes for a container that is not one of them.

The lab is docker-nextcloud as it is: seven containers AIO made, each
carrying the compose project label "nextcloud-aio" and nothing else, and
the master container, which is an Arcane project called aio-master.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.managed import BUILT_IN, ManagedApp, ManagedApps, clean_url
from app.ownership import APP, ARCANE, CLI, PORTAINER, STANDALONE, Ownership
from app.registry import RegistryClient
from app.updates import UpdateChecker
from tests.conftest import BASIC, reset_app_state
from tests.fakes import FakeArcaneServer, FakePortainer, update_settings

HOST = "docker-nextcloud"
PROJECT = "com.docker.compose.project"
WD = "com.docker.compose.project.working_dir"
AIO = {PROJECT: "nextcloud-aio"}
ARCANE_ROOT = "/home/me/arcane/projects"
AIO_URL = "https://192.0.2.16:8080"

APACHE, DATABASE, HELPER = "nextcloud-aio-apache", "nextcloud-aio-database", "nextcloud-aio-domaincheck"
MASTER = "nextcloud-aio-mastercontainer"

OLD_IMAGE = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "1" * 64
NEW_DIGEST = "sha256:" + "2" * 64


# --- which containers are an application's ----------------------------------------

def test_aio_containers_are_told_by_the_project_label_they_carry():
    apps = ManagedApps()
    assert apps.match(AIO, APACHE).name == "Nextcloud AIO"
    assert apps.match(AIO, "renamed-by-someone").name == "Nextcloud AIO", "the label, not the name"
    assert apps.match({PROJECT: "aio-master"}, MASTER) is None, "the master container is not one"
    assert apps.match({}, APACHE) is None, "a name alone is not what the built-in rule goes by"
    assert apps.match({PROJECT: "nextcloud"}, "nextcloud-app-1") is None
    assert apps.match({PROJECT: "Nextcloud-AIO"}, APACHE) is None
    assert apps.match(None, None) is None


def test_a_rule_can_go_by_what_the_names_start_with_instead():
    app_ = ManagedApp("thing", "Thing", name_prefix="thing-")
    assert app_.has({}, "thing-db") and app_.has(None, "thing-")
    assert not app_.has({}, "something-db") and not app_.has({}, "") and not app_.has({}, None)
    both = ManagedApp("thing", "Thing", project="thing", name_prefix="thing-")
    assert both.has({PROJECT: "thing"}, "db") and both.has({}, "thing-db")
    assert not both.has({PROJECT: "other"}, "db")


@pytest.mark.parametrize("labels,owner", [
    (AIO, CLI),                                              # as the table in ownership.py has it
    ({PROJECT: "aio-master", WD: f"{ARCANE_ROOT}/aio-master"}, ARCANE),
    ({}, STANDALONE),
])
def test_who_deployed_a_container_is_worked_out_as_before(labels, owner):
    owners = Ownership()
    owners.learn(ARCANE, ARCANE_ROOT)
    assert owners.owner_of(labels) == owner


def test_what_a_manager_deployed_is_never_an_applications_whatever_it_is_called():
    """Arcane's aio-master project is Arcane's to redeploy, and a rule that
    goes by name must not take it away."""
    apps = ManagedApps()
    apps._added.append(ManagedApp("by-name", "By Name", name_prefix="nextcloud-aio-"))
    owners = Ownership(apps=apps)
    owners.learn(ARCANE, ARCANE_ROOT)
    master = {PROJECT: "aio-master", WD: f"{ARCANE_ROOT}/aio-master"}
    assert owners.app_of(master, MASTER) is None
    assert owners.why_not(master, MASTER, ARCANE) is None
    assert owners.app_of({}, "nextcloud-aio-something").name == "By Name"


def test_why_an_applications_container_is_not_changed_from_here():
    owners = Ownership()
    for through in (PORTAINER, ARCANE):
        reason = owners.why_not(AIO, APACHE, through)
        assert "Nextcloud AIO creates and manages this container itself" in reason
        assert "Nextcloud AIO's own interface" in reason
    assert owners.why_not({}, "by-hand", PORTAINER) is None
    assert owners.why_not({PROJECT: "komodo"}, "komodo-core-1", ARCANE) is None


def test_the_built_in_rule_holds_wherever_ownership_is_asked():
    assert [a.id for a in BUILT_IN] == ["nextcloud-aio"]
    assert Ownership().app_of(AIO, APACHE).id == "nextcloud-aio"
    assert Ownership({PORTAINER: ["/data/compose"]}).app_of(AIO, APACHE).id == "nextcloud-aio"


# --- the file beside the instance list --------------------------------------------

async def test_where_an_application_is_managed_is_kept_per_host_and_read_back(tmp_path):
    path = tmp_path / "app_managed.json"
    apps = ManagedApps(path)
    await apps.set_url("nextcloud-aio", HOST, AIO_URL)
    await apps.set_url("Nextcloud-AIO", "docker-other", " http://other.lan:8080/ ")

    assert apps.url("nextcloud-aio", HOST) == AIO_URL
    assert apps.url("nextcloud-aio", "Docker-Nextcloud ") == AIO_URL, "a host's name is not case-sensitive"
    assert apps.url("nextcloud-aio", "docker-apps") == "", "another host has its own"
    again = ManagedApps(path)
    assert again.list()["urls"] == [
        {"app": "nextcloud-aio", "host": HOST, "url": AIO_URL},
        {"app": "nextcloud-aio", "host": "docker-other", "url": "http://other.lan:8080/"}]

    await again.set_url("nextcloud-aio", HOST, "")
    assert ManagedApps(path).url("nextcloud-aio", HOST) == ""
    assert ManagedApps(path).url("nextcloud-aio", "docker-other") == "http://other.lan:8080/"


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "data:text/html,x", "ftp://host/x", "192.0.2.16:8080", "https://",
    "//host/path", "https://host/a b", "https://host/\nx", "x" * 3000, "https://[bad",
])
def test_only_an_address_a_browser_can_be_sent_to_becomes_a_link(url):
    with pytest.raises(ValueError):
        clean_url(url)


async def test_an_address_needs_an_application_and_a_host(tmp_path):
    apps = ManagedApps(tmp_path / "app_managed.json")
    for app_id, host in (("no-such-app", HOST), ("nextcloud-aio", " "), ("", HOST),
                         ("nextcloud-aio", "h" * 300)):
        with pytest.raises(ValueError):
            await apps.set_url(app_id, host, AIO_URL)
    assert apps.list()["urls"] == [] and not (tmp_path / "app_managed.json").exists()


async def test_a_write_that_fails_changes_nothing_in_memory(tmp_path):
    apps = ManagedApps(tmp_path / "app_managed.json")
    await apps.set_url("nextcloud-aio", HOST, AIO_URL)
    (tmp_path / "app_managed.tmp").mkdir()      # the write has nowhere to go
    with pytest.raises(OSError):
        await apps.set_url("nextcloud-aio", HOST, "https://elsewhere.lan")
    assert apps.url("nextcloud-aio", HOST) == AIO_URL


def test_more_applications_can_be_added_in_the_file(tmp_path):
    path = tmp_path / "app_managed.json"
    path.write_text(json.dumps({"apps": [
        {"id": "mailcow", "name": "mailcow", "project": "mailcowdockerized",
         "volumePrefix": "mailcowdockerized_"},
        {"id": "byname", "name": "By Name", "namePrefix": "thing-"},
        {"id": "nothing", "name": "Matches nothing"},          # would match nothing: skipped
        {"id": "Bad Id!", "name": "x", "project": "x"},
        {"name": "No id", "project": "y"},
        "not a rule",
    ], "urls": [
        {"app": "mailcow", "host": "docker-mail", "url": "https://mail.lan"},
        {"app": "mailcow", "host": "docker-mail2", "url": "javascript:alert(1)"},
        {"app": "mailcow", "host": "", "url": "https://mail.lan"},
    ]}))
    apps = ManagedApps(path)
    assert [a.id for a in apps.apps] == ["nextcloud-aio", "mailcow", "byname"]
    assert apps.match({PROJECT: "mailcowdockerized"}, "postfix-1").name == "mailcow"
    assert apps.match({}, "thing-1").name == "By Name"
    assert apps.of_volume("mailcowdockerized_vmail").id == "mailcow"
    assert apps.match(AIO, APACHE).id == "nextcloud-aio", "what is built in is still there"
    assert apps.list()["urls"] == [{"app": "mailcow", "host": "docker-mail", "url": "https://mail.lan"}]
    assert [a["builtIn"] for a in apps.list()["apps"]] == [True, False, False]


def test_a_rule_in_the_file_replaces_the_built_in_one_of_the_same_id(tmp_path):
    path = tmp_path / "app_managed.json"
    path.write_text(json.dumps({"apps": [
        {"id": "nextcloud-aio", "name": "Nextcloud", "project": "nextcloud-aio",
         "namePrefix": "nextcloud-aio-", "volumePrefix": "nextcloud_aio_"}]}))
    apps = ManagedApps(path)
    assert [a.name for a in apps.apps] == ["Nextcloud"]
    assert apps.match({}, HELPER).name == "Nextcloud"


async def test_saving_an_address_keeps_the_rules_the_file_added(tmp_path):
    path = tmp_path / "app_managed.json"
    path.write_text(json.dumps({"apps": [{"id": "mailcow", "name": "mailcow",
                                          "project": "mailcowdockerized"}]}))
    await ManagedApps(path).set_url("mailcow", "docker-mail", "https://mail.lan")
    again = ManagedApps(path)
    assert [a.id for a in again.apps] == ["nextcloud-aio", "mailcow"]
    assert again.url("mailcow", "docker-mail") == "https://mail.lan"


@pytest.mark.parametrize("content", ["{ not json", "[]", '{"apps": 7}', '{"urls": [3]}', ""])
def test_a_file_that_cannot_be_read_leaves_the_built_in_rules_in_force(tmp_path, content):
    path = tmp_path / "app_managed.json"
    path.write_text(content)
    apps = ManagedApps(path)
    assert apps.match(AIO, APACHE).id == "nextcloud-aio"
    assert apps.of_volume("nextcloud_aio_nextcloud_data") is not None


# --- on the dashboard, through either manager ----------------------------------------

def portainer_lab() -> FakePortainer:
    lab = FakePortainer("Proxmox", endpoints={7: "nextcloud (agent)"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    lab.add_container(7, APACHE, "ghcr.io/nextcloud-releases/aio-apache:latest", Id="a0" * 6,
                      Labels=dict(AIO))
    lab.add_container(7, DATABASE, "ghcr.io/nextcloud-releases/aio-postgresql:latest", Id="a1" * 6,
                      Labels=dict(AIO))
    lab.add_container(7, HELPER, "ghcr.io/nextcloud-releases/aio-domaincheck:latest", Id="a2" * 6,
                      Labels=dict(AIO), state="exited", status="Exited (0) 3 days ago")
    lab.add_container(7, MASTER, "ghcr.io/nextcloud-releases/all-in-one:latest", Id="a9" * 6,
                      Labels={PROJECT: "aio-master", WD: f"{ARCANE_ROOT}/aio-master"})
    lab.add_container(7, "by-hand", "redis:7", Id="c0" * 6)
    lab.add_container(7, "caddy", "caddy:2", Id="c1" * 6,
                      Labels={PROJECT: "proxy", WD: "/home/me/proxy"})
    return lab


def arcane_lab() -> FakeArcaneServer:
    server = FakeArcaneServer()
    server.add_environment("env-nc", HOST, hostname=HOST, connected=True)
    server.add_project("env-nc", "p-master", "aio-master", path=f"{ARCANE_ROOT}/aio-master",
                       projectsRoot=ARCANE_ROOT,
                       images=("ghcr.io/nextcloud-releases/all-in-one:latest",))
    server.add_container("env-nc", MASTER, "ghcr.io/nextcloud-releases/all-in-one:latest",
                         project="p-master", id="a9" * 6)
    server.add_container("env-nc", APACHE, "ghcr.io/nextcloud-releases/aio-apache:latest",
                         id="a0" * 6, labels=dict(AIO))
    server.add_container("env-nc", DATABASE, "ghcr.io/nextcloud-releases/aio-postgresql:latest",
                         id="a1" * 6, labels=dict(AIO))
    server.add_container("env-nc", HELPER, "ghcr.io/nextcloud-releases/aio-domaincheck:latest",
                         id="a2" * 6, labels=dict(AIO), state="exited",
                         status="Exited (0) 3 days ago")
    server.add_container("env-nc", "by-hand", "redis:7", id="c0" * 6, labels={})
    server.add_container("env-nc", "caddy", "caddy:2", id="c1" * 6,
                         working_dir="/home/me/proxy", compose_project="proxy")
    return server


def add(client, kind):
    body = ({"name": "Proxmox", "baseUrl": "https://portainer.test:9443", "apiKey": "ptr_x"}
            if kind == PORTAINER else
            {"name": "Arcane", "type": "arcane", "baseUrl": "http://arcane.test:3552",
             "apiKey": FakeArcaneServer.KEY})
    return client.post("/api/instances", auth=BASIC, json=body).json()["id"]


@pytest.fixture
def through_arcane(client):
    """docker-nextcloud as it is: watched by Arcane and by nothing else."""
    aid = add(client, ARCANE)
    arcane = arcane_lab()
    app.state.manager._clients[aid] = arcane.client()
    return client, aid, arcane


@pytest.fixture
def through_portainer(client):
    pid = add(client, PORTAINER)
    portainer = portainer_lab()
    app.state.manager._clients[pid] = portainer
    return client, pid, portainer


def rows(client) -> dict[str, dict]:
    return {row["name"]: row
            for section in client.get("/api/stacks", auth=BASIC).json()
            for row in section["stacks"] + section["containers"]}


def test_aio_rows_are_shown_as_nextcloud_aios_with_nothing_to_press(through_arcane):
    client, aid, arcane = through_arcane
    found = rows(client)
    for name in (APACHE, DATABASE, HELPER):
        row = found[name]
        assert row["owner"] == APP and row["ownerLabel"] == "Nextcloud AIO"
        assert row["readOnly"] is True, "which is what takes the buttons away"
        assert "Nextcloud AIO creates and manages this container itself" in row["readOnlyReason"]
        assert row["managedBy"] == {"id": "nextcloud-aio", "name": "Nextcloud AIO", "url": ""}
        assert row["host"] == HOST
    assert found[APACHE]["running"] is True and found[APACHE]["down"] is False, "still shown as it is"
    assert found[HELPER]["down"] is True


def test_it_is_the_same_when_portainer_is_what_shows_them(through_portainer):
    client, pid, portainer = through_portainer
    found = rows(client)
    for name in (APACHE, DATABASE, HELPER):
        assert found[name]["owner"] == APP and found[name]["readOnly"] is True
        assert found[name]["ownerLabel"] == "Nextcloud AIO"


def test_nothing_changes_for_a_row_that_is_not_an_applications(through_arcane):
    client, aid, arcane = through_arcane
    found = rows(client)
    assert (found["by-hand"]["owner"], found["by-hand"]["readOnly"]) == (STANDALONE, False)
    assert (found["caddy"]["owner"], found["caddy"]["readOnly"]) == (CLI, False)
    assert (found["aio-master"]["owner"], found["aio-master"]["readOnly"]) == (ARCANE, False), \
        "the master container stays Arcane's to redeploy"
    for name in ("by-hand", "caddy", "aio-master"):
        assert "managedBy" not in found[name] and "readOnlyReason" not in found[name]
    assert MASTER not in found, "it is shown as its project, as before"


def test_the_row_carries_the_link_once_the_address_has_been_said(through_arcane):
    client, aid, arcane = through_arcane
    answer = client.post("/api/managed-apps/url", auth=BASIC,
                         json={"app": "nextcloud-aio", "host": HOST, "url": AIO_URL})
    assert answer.status_code == 200, answer.text
    assert answer.json()["urls"] == [{"app": "nextcloud-aio", "host": HOST, "url": AIO_URL}]
    found = rows(client)
    assert found[APACHE]["managedBy"]["url"] == AIO_URL
    assert found[HELPER]["managedBy"]["url"] == AIO_URL
    assert client.get("/api/managed-apps", auth=BASIC).json()["apps"] == [
        {"id": "nextcloud-aio", "name": "Nextcloud AIO", "project": "nextcloud-aio",
         "namePrefix": "", "volumePrefix": "nextcloud_aio_", "builtIn": True}]

    client.post("/api/managed-apps/url", auth=BASIC,
                json={"app": "nextcloud-aio", "host": HOST, "url": ""})
    assert rows(client)[APACHE]["managedBy"]["url"] == ""


def test_saying_the_address_is_for_whoever_is_signed_in_and_takes_only_an_address(client):
    body = {"app": "nextcloud-aio", "host": HOST, "url": AIO_URL}
    assert client.post("/api/managed-apps/url", json=body).status_code == 401
    assert client.get("/api/managed-apps").status_code == 401
    for bad in ({**body, "url": "javascript:alert(1)"}, {**body, "app": "no-such"},
                {**body, "host": ""}, {"app": "nextcloud-aio", "url": AIO_URL},
                {**body, "url": "x" * 3000}):
        assert client.post("/api/managed-apps/url", auth=BASIC, json=bad).status_code == 422, bad
    assert client.get("/api/managed-apps", auth=BASIC).json()["urls"] == []


def test_the_address_outlives_a_restart_of_restruo(app_env):
    with TestClient(app) as first:
        first.post("/api/managed-apps/url", auth=BASIC,
                   json={"app": "nextcloud-aio", "host": HOST, "url": AIO_URL})
    assert json.loads((app_env / "app_managed.json").read_text())["urls"] == [
        {"app": "nextcloud-aio", "host": HOST, "url": AIO_URL}]
    reset_app_state()
    with TestClient(app) as second:
        assert second.get("/api/managed-apps", auth=BASIC).json()["urls"] == [
            {"app": "nextcloud-aio", "host": HOST, "url": AIO_URL}]


# --- the server refuses, whatever the page sent ---------------------------------------

@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_nothing_is_done_to_an_aio_container_through_arcane(through_arcane, action):
    client, aid, arcane = through_arcane
    for cid, name in (("a0" * 6, APACHE), ("a1" * 6, DATABASE), ("a2" * 6, HELPER)):
        answer = client.post(f"/api/instances/{aid}/containers/{cid}/{action}?endpointId=env-nc",
                             auth=BASIC)
        assert answer.status_code == 400, (name, action, answer.text)
        assert answer.json()["detail"].startswith(f"“{name}” is not changed from here. Nextcloud AIO")
    assert arcane.actions == [], "and nothing was asked of Arcane"
    assert arcane.methods <= {"GET"}


@pytest.mark.parametrize("action", ["update", "stop", "start"])
def test_nothing_is_done_to_an_aio_container_through_portainer(through_portainer, action):
    client, pid, portainer = through_portainer
    for cid, name in (("a0" * 6, APACHE), ("a2" * 6, HELPER)):
        answer = client.post(f"/api/instances/{pid}/containers/{cid}/{action}?endpointId=7",
                             auth=BASIC)
        assert answer.status_code == 400, (name, action, answer.text)
        assert answer.json()["detail"].startswith(f"“{name}” is not changed from here. Nextcloud AIO")
    assert {call[0] for call in portainer.calls} <= {"list_containers", "list_endpoints", "list_stacks"}


def test_the_others_on_the_host_are_acted_on_as_before(through_arcane):
    client, aid, arcane = through_arcane
    answer = client.post(f"/api/instances/{aid}/containers/{'c0' * 6}/stop?endpointId=env-nc",
                         auth=BASIC)
    assert answer.status_code == 200 and answer.json()["message"] == "Stopped."
    answer = client.post(f"/api/instances/{aid}/stacks/p-master/stop?endpointId=env-nc", auth=BASIC)
    assert answer.status_code == 200, "the master container's project is Arcane's"
    assert [a[:1] + a[2:] for a in arcane.actions] == [("container", "stop"), ("project", "down")]


# --- marking one as expected to be stopped is still allowed ---------------------------

def test_an_aio_container_can_still_be_marked_as_expected_to_be_stopped(through_arcane):
    client, aid, arcane = through_arcane
    assert rows(client)[HELPER]["down"] is True
    answer = client.post("/api/expected-stopped", auth=BASIC,
                         json={"host": HOST, "name": HELPER, "expected": True})
    assert answer.status_code == 200, answer.text
    helper = rows(client)[HELPER]
    assert helper["expectStopped"] is True and helper["stoppedAsExpected"] is True
    assert helper["down"] is False
    assert helper["readOnly"] is True and helper["owner"] == APP, "and it is no less AIO's for it"
    assert arcane.actions == [], "a mark changes how it is shown and nothing on the host"


# --- updates and mail -------------------------------------------------------------------

class Capture:
    def __init__(self):
        self.sent = []

    async def send(self, events):
        self.sent.append(sorted(event.stack_name for event in events))


def registry(digest: str) -> RegistryClient:
    return RegistryClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"Docker-Content-Digest": digest})))


async def test_no_mail_about_an_update_for_an_aio_container_found_through_portainer():
    lab = FakePortainer("Proxmox", endpoints={7: "nextcloud (agent)"})
    lab.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    lab.add_container(7, APACHE, "registry.test/nextcloud/aio-apache:latest", Id="a0" * 6,
                      ImageID=OLD_IMAGE, Labels=dict(AIO))
    lab.add_container(7, "by-hand", "registry.test/acme/thing:latest", Id="c0" * 6,
                      ImageID=OLD_IMAGE)
    lab.image_info[OLD_IMAGE] = {"Id": OLD_IMAGE, "RepoDigests": [f"registry.test/x@{OLD_DIGEST}"]}
    capture = Capture()
    checker = UpdateChecker(lambda: [(5, lab)], registry(NEW_DIGEST), update_settings(),
                            notifiers=[capture], owners=Ownership())

    snapshot = await checker.check_all()

    found = {c["name"]: (c["status"], c["owner"]) for c in snapshot["instances"][0]["containers"]}
    assert found == {APACHE: ("update-available", APP), "by-hand": ("update-available", STANDALONE)}, \
        "the check still finds it, and the row can say so; it is the announcing that is left out"
    assert capture.sent == [["by-hand"]]
    await checker.check_all()
    assert capture.sent == [["by-hand"]], "and it is not saved up for the next check either"


async def test_no_mail_when_the_update_was_found_by_arcane_either():
    update = {"hasUpdate": True, "error": "", "currentDigest": OLD_DIGEST, "latestDigest": NEW_DIGEST}
    server = FakeArcaneServer()
    server.add_environment("env-nc", HOST, hostname=HOST, connected=True)
    server.add_container("env-nc", APACHE, "registry.test/nextcloud/aio-apache:latest",
                         update=update, labels=dict(AIO))
    server.add_container("env-nc", "by-hand", "registry.test/acme/thing:latest", update=update,
                         labels={})
    capture = Capture()
    client = server.client()
    checker = UpdateChecker(lambda: [(9, client)], None, update_settings(),
                            notifiers=[capture], owners=Ownership())

    snapshot = await checker.check_all()

    found = {c["name"]: c["status"] for c in snapshot["instances"][0]["containers"]}
    assert found == {APACHE: "update-available", "by-hand": "update-available"}
    assert capture.sent == [["by-hand"]]
    await client.aclose()
