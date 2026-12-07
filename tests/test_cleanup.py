"""Clean up keeps what a stack that still exists needs.

Stopping a stack removes its containers. To Docker's own prune, the images
it would start from and the volumes its data is in then look like rubbish,
and "every unused image" and "unused volumes" used to delete them. A stack
that is stopped is not a stack that is gone: its images and volumes are kept
for as long as any manager still has it defined — whichever manager the host
is being cleaned through. Once it has been removed its images go.

Its volumes do not. An image can be pulled again; what was in a volume
cannot. So the only volume Clean up ever removes is one nobody named, which
nothing could find again anyway. A named one is left and said to be left.
And a volume of an application that manages its own containers — Nextcloud
AIO takes its containers away and puts them back whenever it updates, and
for that moment nothing uses its data — is never removed, whatever it looks
like.
"""
import json
import re

import httpx
import pytest

from app.actions import Actions
from app.cleanup import (
    Claims,
    claims_by_host,
    claims_for_instance,
    images_no_container_uses,
    is_anonymous,
    volumes_no_container_uses,
)
from app.config import InstanceConfig
from app.dashboard import instance_view
from app.errors import UpstreamFailed
from app.main import app
from app.operations import Operations
from app.portainer import PortainerClient, external_volumes
from tests.conftest import BASIC
from tests.fakes import FakeArcaneServer, FakePortainer

HOST = "docker-apps"
# The name Docker makes up for a volume nobody named.
ANON = "0a1b" * 16
ANONYMOUS = "com.docker.volume.anonymous"
INSTANCE = InstanceConfig(name="Proxmox", base_url="https://portainer.test:9443", api_key="ptr_x")
PROJECT = "com.docker.compose.project"
ARCANE_ROOT = "/home/me/arcane/projects"


# --- what a stack's file lays claim to -----------------------------------------------

def image(*tags, digests=(), id="sha256:" + "1" * 64):
    return {"Id": id, "RepoTags": list(tags), "RepoDigests": list(digests)}


@pytest.mark.parametrize("named,listed", [
    ("nginx", "nginx:latest"),
    ("nginx:1.25", "nginx:1.25"),
    ("docker.io/library/nginx:1.25", "nginx:1.25"),
    ("acme/app", "acme/app:latest"),
    ("ghcr.io/acme/app:2", "ghcr.io/acme/app:2"),
    ("localhost:5000/thing:dev", "localhost:5000/thing:dev"),
])
def test_an_image_a_stack_names_is_recognised_however_docker_lists_it(named, listed):
    claims = Claims()
    assert claims.claim_image(named) is True
    assert claims.has_image(image(listed))


def test_a_claim_is_on_that_tag_and_no_other():
    claims = Claims()
    claims.claim_image("ghcr.io/acme/app:2")
    assert not claims.has_image(image("ghcr.io/acme/app:1"))
    assert not claims.has_image(image("ghcr.io/other/app:2"))
    assert not claims.has_image(image("acme/app:2")), "another registry is another image"
    assert claims.has_image(image("ghcr.io/acme/app:1", "ghcr.io/acme/app:2")), "any one name is enough"


def test_an_image_named_by_digest_is_recognised_by_its_digest():
    digest = "sha256:" + "d" * 64
    claims = Claims()
    assert claims.claim_image(f"ghcr.io/acme/app@{digest}")
    assert claims.has_image(image("ghcr.io/acme/app:whatever", digests=[f"ghcr.io/acme/app@{digest}"]))
    assert not claims.has_image(image("ghcr.io/acme/app:latest",
                                      digests=["ghcr.io/acme/app@sha256:" + "e" * 64]))


def test_a_tag_that_is_a_variable_claims_every_tag_of_that_repository():
    claims = Claims()
    assert claims.claim_image("ghcr.io/acme/app:${TAG}") is True
    assert claims.has_image(image("ghcr.io/acme/app:1")) and claims.has_image(image("ghcr.io/acme/app:2"))
    assert not claims.has_image(image("ghcr.io/acme/other:1"))


@pytest.mark.parametrize("unreadable", ["${REGISTRY}/app:1", "${IMAGE}", "", "ghcr.io/${ORG}/app:1"])
def test_a_reference_that_cannot_be_read_claims_nothing_and_says_so(unreadable):
    claims = Claims()
    assert claims.claim_image(unreadable) is False
    assert not claims.tags and not claims.repositories


def test_a_volume_is_claimed_by_its_project_label_or_by_name():
    claims = Claims(projects={"paperless"}, volumes={"shared-media"})
    assert claims.has_volume({"Name": "paperless_data", "Labels": {PROJECT: "paperless"}})
    assert claims.has_volume({"Name": "x", "Labels": {"com.docker.stack.namespace": "paperless"}})
    assert claims.has_volume({"Name": "shared-media", "Labels": None})
    assert not claims.has_volume({"Name": "oldapp_data", "Labels": {PROJECT: "oldapp"}})
    assert not claims.has_volume({"Name": "paperless", "Labels": {}}), "a name is not a label"


def test_volumes_a_stack_uses_without_creating_are_read_from_its_file():
    file = """
services: {web: {image: nginx}}
volumes:
  data: {}
  media: {external: true}
  renamed: {external: true, name: "shared-${ENV}"}
  legacy: {external: {name: old-style}}
  unresolved: {external: true, name: "${NOWHERE}"}
"""
    assert external_volumes(file, {"ENV": "prod"}) == ["media", "shared-prod", "old-style"]
    assert external_volumes("not: [valid", {}) == [] and external_volumes("", {}) == []


def stack(name, host=HOST, images=(), volumes=(), complete=True):
    return {"id": name, "name": name, "_host": host,
            "_claims": {"images": list(images), "volumes": list(volumes), "complete": complete}}


def section(iid, name, stacks=(), hosts=None, **more):
    return {"instance": {"id": iid, "name": name}, "stacks": list(stacks), "containers": [],
            "reachable": True, "error": None, "_hosts": hosts or {}, "_unread": [], **more}


def test_a_host_has_the_claims_of_every_manager_that_sees_it():
    portainer = section(1, "Proxmox", [stack("paperless", "Docker-Apps", ["paperless:2"])])
    arcane = section(2, "Arcane", [stack("photos", "docker-apps", ["immich:release"], ["shared"]),
                                   stack("elsewhere", "docker-nas", ["restic:latest"])])
    hosts = claims_by_host([portainer, arcane])
    here = hosts["docker-apps"]
    assert here.has_image(image("paperless:2")) and here.has_image(image("immich:release"))
    assert here.projects == {"paperless", "photos"} and here.volumes == {"shared"}
    assert not here.has_image(image("restic:latest")) and here.unknown == []
    assert hosts["docker-nas"].has_image(image("restic:latest"))


def test_a_stack_that_cannot_say_what_it_uses_is_noted():
    hosts = claims_by_host([section(1, "Proxmox", [
        stack("readable", images=["nginx"]),
        stack("no-file", complete=False),
        stack("variables", images=["${REGISTRY}/app:1"]),
    ])])
    assert hosts[HOST].unknown == ["no-file", "variables"]


def test_claims_reach_each_environment_of_the_instance_being_cleaned():
    portainer = section(1, "Proxmox", [stack("paperless", images=["paperless:2"])], {"7": HOST})
    arcane = section(2, "Arcane", [stack("photos", images=["immich:release"])],
                     {"env-a": "Docker-Apps", "env-b": "docker-nas"})
    claims = claims_for_instance([portainer, arcane], 2)
    assert set(claims) == {"env-a", "env-b"}
    assert claims["env-a"].has_image(image("paperless:2")), "Portainer's stack, cleaned through Arcane"
    assert not claims["env-b"].has_image(image("paperless:2")) and claims["env-b"].projects == set()


@pytest.mark.parametrize("trouble", [{"reachable": False}, {"stale": True}, {"_unread": ["docker-nas"]}])
def test_no_claims_are_made_up_when_an_instance_cannot_be_read(trouble):
    portainer = section(1, "Proxmox", [], {"7": HOST})
    arcane = section(2, "Arcane", [], {"env-a": HOST}, **trouble)
    with pytest.raises(UpstreamFailed, match="Arcane could not be read in full"):
        claims_for_instance([portainer, arcane], 1)


# --- what no container uses ----------------------------------------------------------

def test_an_image_a_stopped_container_was_made_from_is_in_use():
    used, spare, untagged = "sha256:" + "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64
    images = [image("job:1", id=used), image("old:1", id=spare), image("<none>:<none>", id=untagged),
              {"Id": "sha256:" + "d" * 64, "RepoTags": ["flagged:1"], "InUse": True}]
    containers = [{"Id": "c1", "ImageID": used, "State": "exited"}]
    assert [i["RepoTags"] for i in images_no_container_uses(images, containers)] == [["old:1"]]


def test_a_volume_a_stopped_container_mounts_is_in_use():
    volumes = [{"Name": "job-data"}, {"Name": "old-data"}, {"Name": "nfs-share", "Driver": "nfs"},
               {"Name": "flagged", "InUse": True}]
    containers = [{"Id": "c1", "State": "exited", "Mounts": [{"Type": "volume", "Name": "job-data"},
                                                             {"Type": "bind", "Source": "/srv"}]}]
    assert [v["Name"] for v in volumes_no_container_uses(volumes, containers)] == ["old-data"]


# --- through Portainer, against a Docker that behaves as Docker does -------------------

class DockerHost:
    """One Portainer with one environment, and the Docker engine behind it.
    Deleting is Docker's: by name, one at a time, and refused for anything
    a container — running or stopped — still uses."""

    def __init__(self):
        self.stacks, self.files, self.containers = [], {}, []
        self.images, self.volumes = [], []
        self.requests: list[httpx.Request] = []
        self.failing: set[str] = set()

    def add_stack(self, stack_id, name, file, *, stopped=False, env=()):
        self.stacks.append({"Id": stack_id, "Name": name, "EndpointId": 7, "Type": 2,
                            "Status": 2 if stopped else 1,
                            "Env": [{"name": k, "value": v} for k, v in env]})
        self.files[stack_id] = file

    def add_image(self, *tags, size=1000, **extra):
        number = len(self.images) + 1
        self.images.append({"Id": "sha256:" + f"{number:064x}", "RepoTags": list(tags),
                            "RepoDigests": [], "Size": size, **extra})
        return self.images[-1]

    def add_volume(self, name, project=None, size=5000, anonymous=False, **extra):
        labels = {PROJECT: project} if project else {ANONYMOUS: ""} if anonymous else None
        self.volumes.append({"Name": name, "Driver": "local", "Scope": "local", "Labels": labels,
                             "UsageData": {"Size": size, "RefCount": 0}, **extra})

    def add_container(self, name, image, *, stack=None, state="running", volumes=()):
        number = len(self.containers) + 1
        self.containers.append({
            "Id": f"{number:012x}", "Names": [f"/{name}"], "Image": image["RepoTags"][0],
            "ImageID": image["Id"], "State": state, "Status": "",
            "Labels": {PROJECT: stack} if stack else {},
            "Mounts": [{"Type": "volume", "Name": v} for v in volumes]})

    def client(self) -> PortainerClient:
        return PortainerClient(INSTANCE, transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        conflict = httpx.Response(409, json={"message": "conflict: in use by a container"})
        if any(part in path for part in self.failing):
            return httpx.Response(500, json={"message": "engine not answering"})
        if path == "/api/stacks":
            return httpx.Response(200, json=self.stacks)
        if path == "/api/endpoints":
            return httpx.Response(200, json=[{"Id": 7, "Name": "apps (agent)", "Snapshots": [
                {"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]}])
        if match := re.fullmatch(r"/api/stacks/(\d+)/file", path):
            return httpx.Response(200, json={"StackFileContent": self.files[int(match[1])]})
        docker = "/api/endpoints/7/docker"
        assert path.startswith(docker), path
        what = path[len(docker):]
        if what == "/containers/json":
            return httpx.Response(200, json=self.containers)
        if what == "/images/json":
            return httpx.Response(200, json=self.images)
        if what == "/volumes" and method == "GET":
            return httpx.Response(200, json={"Volumes": self.volumes, "Warnings": None})
        if what == "/system/df":
            return httpx.Response(200, json={
                "LayersSize": sum(i["Size"] for i in self.images), "Volumes": self.volumes})
        if what == "/images/prune" and method == "POST":
            assert json.loads(request.url.params["filters"]) == {"dangling": ["true"]}, \
                "only untagged images may be pruned"
            return httpx.Response(200, json={"ImagesDeleted": None, "SpaceReclaimed": 0})
        assert method == "DELETE", f"unexpected {method} {path}"
        assert "force" not in request.url.params, "nothing is ever forced"
        if what.startswith("/images/"):
            name = what[len("/images/"):]
            found = next((i for i in self.images if name in i["RepoTags"]), None)
            if found is None:
                return httpx.Response(404, json={"message": "no such image"})
            if found.get("refuse") or any(c["ImageID"] == found["Id"] for c in self.containers):
                return conflict
            found["RepoTags"].remove(name)
            if not found["RepoTags"]:
                self.images.remove(found)
            return httpx.Response(200, json=[{"Untagged": name}])
        if what.startswith("/volumes/"):
            name = what[len("/volumes/"):]
            found = next((v for v in self.volumes if v["Name"] == name), None)
            if found is None:
                return httpx.Response(404, json={"message": "no such volume"})
            if any(m["Name"] == name for c in self.containers for m in c["Mounts"]):
                return conflict
            self.volumes.remove(found)
            return httpx.Response(204)
        raise AssertionError(f"unexpected {method} {path}")

    def deleted(self) -> list[str]:
        return [r.url.path.split("/docker/", 1)[1] for r in self.requests if r.method == "DELETE"]


PAPERLESS = """
services:
  web: {image: "ghcr.io/paperless/paperless:2.1"}
  broker: {image: "redis:${REDIS_TAG}"}
volumes:
  data: {}
  media: {external: true, name: shared-media}
"""


def host_with_a_stopped_stack() -> DockerHost:
    host = DockerHost()
    # Stopped: Portainer has taken its containers away, and still has the stack.
    host.add_stack(1, "paperless", PAPERLESS, stopped=True, env=[("REDIS_TAG", "7")])
    host.add_image("ghcr.io/paperless/paperless:2.1", size=900)
    host.add_image("redis:7", size=100)
    host.add_volume("paperless_data", project="paperless")
    host.add_volume("shared-media")
    # Running.
    host.add_stack(2, "web", "services: {web: {image: nginx}}")
    nginx = host.add_image("nginx:latest")
    host.add_volume("web_data", project="web")
    host.add_container("web-1", nginx, stack="web", volumes=["web_data"])
    # A container that is stopped, and still there.
    job = host.add_image("job:1")
    host.add_volume("job-data")
    host.add_container("job", job, state="exited", volumes=["job-data"])
    # A stack that has been removed: nothing has it any more.
    host.add_image("oldapp:1", "oldapp:latest", size=400)
    host.add_volume("oldapp_data", project="oldapp", size=7000)
    # And things that never belonged to anything.
    host.add_image("alpine:3.19", size=50)
    host.add_volume(ANON, size=10, anonymous=True)
    return host


async def clean(host: DockerHost, **asked):
    client = host.client()
    options = {"images": True, "all_images": True, "networks": False, "volumes": True, **asked}
    claims = claims_for_instance([await instance_view(1, "Proxmox", client)], 1)
    summary = await Actions(Operations(), None, helper_image="x").prune(
        client, 1, claims=claims, **options)
    await client.aclose()
    return summary


def names(things, key) -> list:
    return sorted(str(t[key]) for t in things)


async def test_a_stopped_stack_keeps_its_images_and_a_removed_one_does_not():
    host = host_with_a_stopped_stack()
    summary = await clean(host, volumes=False)

    assert names(host.images, "RepoTags") == [
        "['ghcr.io/paperless/paperless:2.1']", "['job:1']", "['nginx:latest']", "['redis:7']"]
    assert summary["ok"] is True and summary["images"] == 2 and summary["volumes"] == 0
    assert summary["spaceReclaimed"] == 450
    assert summary["kept"] == [
        "apps (agent): 2 images of a stack that is not running but still exists"]
    assert len(host.volumes) == 6, "volumes were not asked for"


async def test_only_a_volume_nobody_named_is_removed():
    host = host_with_a_stopped_stack()
    summary = await clean(host, all_images=False)

    assert names(host.volumes, "Name") == [
        "job-data", "oldapp_data", "paperless_data", "shared-media", "web_data"]
    assert summary["volumes"] == 1 and summary["images"] == 0 and summary["spaceReclaimed"] == 10
    assert summary["kept"] == [
        "apps (agent): 2 volumes of a stack that is not running but still exists",
        "apps (agent): 1 named volume nothing uses (oldapp_data) — "
        "a volume with a name is never removed from here"]
    assert len(host.images) == 6, "images were not asked for"


async def test_once_the_stack_is_removed_its_images_go_and_its_volumes_are_left_to_be_removed_by_hand():
    host = host_with_a_stopped_stack()
    host.stacks = [s for s in host.stacks if s["Name"] != "paperless"]
    summary = await clean(host)
    assert names(host.images, "RepoTags") == ["['job:1']", "['nginx:latest']"]
    assert names(host.volumes, "Name") == [
        "job-data", "oldapp_data", "paperless_data", "shared-media", "web_data"]
    assert summary["images"] == 4 and summary["volumes"] == 1
    assert summary["kept"] == [
        "apps (agent): 3 named volumes nothing uses (oldapp_data, paperless_data, shared-media) — "
        "a volume with a name is never removed from here"]


@pytest.mark.parametrize("volume,anonymous", [
    ({"Name": ANON, "Labels": {ANONYMOUS: ""}}, True),
    ({"Name": ANON, "Labels": None}, True),                # an engine older than the label
    ({"Name": "pgdata", "Labels": {ANONYMOUS: ""}}, True),    # Docker says so, whatever it is called
    ({"Name": "pgdata", "Labels": {}}, False),
    ({"Name": "paperless_data", "Labels": {PROJECT: "paperless"}}, False),
    ({"Name": "0a1b2c3d4e5f", "Labels": None}, False),     # hex, and still a name somebody chose
    ({"Name": ANON.upper(), "Labels": None}, False),
    ({"Name": ANON + "0", "Labels": None}, False),
    ({}, False),
])
def test_a_volume_is_anonymous_by_dockers_label_or_its_made_up_name(volume, anonymous):
    assert is_anonymous(volume) is anonymous


async def test_a_long_list_of_named_volumes_is_cut_short_in_the_note():
    host = DockerHost()
    for n in range(15):
        host.add_volume(f"old_{n:02}")
    summary = await clean(host, all_images=False)
    assert summary["volumes"] == 0 and len(host.volumes) == 15
    assert summary["kept"] == [
        "apps (agent): 15 named volumes nothing uses (" + ", ".join(f"old_{n:02}" for n in range(12))
        + " and 3 more) — a volume with a name is never removed from here"]


# --- an application's own volumes -------------------------------------------------------

AIO_VOLUMES = ["nextcloud_aio_database", "nextcloud_aio_nextcloud", "nextcloud_aio_nextcloud_data"]


def host_while_aio_is_updating() -> DockerHost:
    """AIO has taken its containers away and not yet put them back: for this
    moment nothing on the host uses Nextcloud's data."""
    host = DockerHost()
    for name in AIO_VOLUMES:
        host.add_volume(name)
    host.add_volume(ANON, size=10, anonymous=True)
    return host


async def test_an_applications_volumes_are_never_removed_and_never_named_as_removable():
    host = host_while_aio_is_updating()
    summary = await clean(host, all_images=False)
    assert names(host.volumes, "Name") == AIO_VOLUMES
    assert host.deleted() == [f"volumes/{ANON}"]
    assert summary["kept"] == [
        "apps (agent): 3 volumes of Nextcloud AIO — never removed from here"]
    assert "nextcloud_aio" not in json.dumps(summary)


async def test_not_even_one_docker_calls_anonymous():
    """The block is on the name and comes before every other question."""
    host = DockerHost()
    host.add_volume("nextcloud_aio_redis", anonymous=True)
    summary = await clean(host, all_images=False)
    assert host.deleted() == [] and summary["volumes"] == 0
    assert summary["kept"] == [
        "apps (agent): 1 volume of Nextcloud AIO — never removed from here"]


async def test_the_block_holds_for_claims_nobody_filled_in():
    host = host_while_aio_is_updating()
    client = host.client()
    summary = await Actions(Operations(), None, helper_image="x").prune(
        client, 1, images=False, all_images=False, networks=False, volumes=True,
        claims={"7": Claims()})
    await client.aclose()
    assert names(host.volumes, "Name") == AIO_VOLUMES and summary["volumes"] == 1
    assert Claims().app_of_volume({"Name": "nextcloud_aio_apache"}).name == "Nextcloud AIO"
    assert Claims().app_of_volume({"Name": "nextcloud_data"}) is None
    assert Claims().app_of_volume({"Name": "my_nextcloud_aio_copy"}) is None


async def test_things_are_removed_one_at_a_time_and_dockers_prunes_are_not_used():
    host = host_with_a_stopped_stack()
    await clean(host)
    assert sorted(host.deleted()) == [
        "images/alpine:3.19", "images/oldapp:1", "images/oldapp:latest", f"volumes/{ANON}"]
    pruned = [r.url.path for r in host.requests if r.url.path.endswith("/prune")]
    assert pruned == ["/api/endpoints/7/docker/images/prune"], "untagged leftovers, as before"


async def test_what_docker_will_not_delete_is_left_and_is_not_an_error():
    """Another image built on it, a container started since the listing:
    Docker says no, and that is the answer."""
    host = host_with_a_stopped_stack()
    next(i for i in host.images if "alpine:3.19" in i["RepoTags"])["refuse"] = True
    summary = await clean(host)
    assert summary["ok"] is True and summary["errors"] == []
    assert summary["images"] == 1 and "['alpine:3.19']" in names(host.images, "RepoTags")


async def test_a_stopped_stack_whose_images_cannot_be_worked_out_keeps_everything_named():
    host = host_with_a_stopped_stack()
    host.add_stack(3, "mystery", "services: {app: {image: '${REGISTRY}/app:1'}}", stopped=True)
    summary = await clean(host)
    assert host.deleted() == []
    assert summary["images"] == 0 and summary["volumes"] == 0 and summary["ok"] is True
    assert summary["kept"] == ["apps (agent): kept every named image and volume, because it "
                               "could not be worked out what “mystery” uses"]


async def test_a_running_stack_needs_no_readable_file_to_keep_what_it_uses():
    host = host_with_a_stopped_stack()
    host.files[2] = ""
    summary = await clean(host)
    assert summary["images"] == 2 and summary["volumes"] == 1, "its containers hold what it uses"


async def test_nothing_more_is_removed_when_the_containers_cannot_be_listed_then():
    """Without them, everything looks unused."""
    host = host_with_a_stopped_stack()
    client = host.client()
    claims = claims_for_instance([await instance_view(1, "Proxmox", client)], 1)
    host.failing.add("/containers/json")
    summary = await Actions(Operations(), None, helper_image="x").prune(
        client, 1, images=True, all_images=True, networks=False, volumes=True, claims=claims)
    await client.aclose()
    assert host.deleted() == [] and summary["ok"] is False
    assert any("could not list containers" in e for e in summary["errors"])


async def test_the_default_clean_up_asks_nothing_of_any_of_this():
    host = host_with_a_stopped_stack()
    client = host.client()
    summary = await Actions(Operations(), None, helper_image="x").prune(
        client, 1, images=True, all_images=False, networks=False, volumes=False)
    await client.aclose()
    assert host.deleted() == [] and summary["kept"] == [] and summary["ok"] is True
    assert len(host.images) == 6 and len(host.volumes) == 6


# --- one host, two managers, through the API --------------------------------------------

@pytest.fixture
def both(client):
    """docker-apps, seen by a Portainer and by an Arcane. Portainer has a
    stack there that is stopped; Arcane has a project that was brought down."""
    pid = client.post("/api/instances", auth=BASIC, json={
        "name": "Proxmox", "baseUrl": "https://portainer.test:9443", "apiKey": "ptr_x"}).json()["id"]
    aid = client.post("/api/instances", auth=BASIC, json={
        "name": "Arcane", "type": "arcane", "baseUrl": "http://arcane.test:3552",
        "apiKey": FakeArcaneServer.KEY}).json()["id"]

    portainer = FakePortainer("Proxmox", endpoints={7: "apps (agent)"})
    portainer.endpoints[0]["Snapshots"] = [{"DockerSnapshotRaw": {"Info": {"Name": HOST}}}]
    portainer.add_stack(1, "paperless", 7, Status=2,
                        file="services: {web: {image: 'ghcr.io/paperless/paperless:2.1'}}")

    arcane = FakeArcaneServer()
    arcane.add_environment("env-apps", "docker-apps", hostname=HOST, connected=True)
    arcane.add_project("env-apps", "p-photos", "photos", path=f"{ARCANE_ROOT}/photos",
                       projectsRoot=ARCANE_ROOT, images=("immich:release",))
    arcane.add_image("env-apps", "ghcr.io/paperless/paperless:2.1")
    arcane.add_image("env-apps", "immich:release")
    arcane.add_image("env-apps", "oldapp:1", size=400)
    arcane.add_image("env-apps", "ghcr.io/acme/gone:1", "ghcr.io/acme/gone:2", "mirror.lan/gone:1")
    arcane.add_volume("env-apps", "paperless_data", project="paperless")
    arcane.add_volume("env-apps", "photos_library", project="photos")
    arcane.add_volume("env-apps", "oldapp_data", project="oldapp", size=7000)
    arcane.add_volume("env-apps", ANON, anonymous=True, size=10)
    # Nextcloud AIO, caught between taking its containers away and putting them back.
    arcane.add_volume("env-apps", "nextcloud_aio_nextcloud_data", size=90000)

    app.state.manager._clients[pid] = portainer
    app.state.manager._clients[aid] = arcane.client()
    return client, pid, aid, portainer, arcane


EVERYTHING = {"images": True, "allImages": True, "networks": False, "volumes": True}


def test_a_stack_stopped_in_one_manager_is_safe_when_cleaning_through_the_other(both):
    client, pid, aid, portainer, arcane = both
    answer = client.post(f"/api/instances/{aid}/prune", auth=BASIC, json=EVERYTHING)
    assert answer.status_code == 200, answer.text
    done = answer.json()

    assert [i["repoTags"] for i in arcane.images["env-apps"]] == [
        ["ghcr.io/paperless/paperless:2.1"], ["immich:release"]]
    assert [v["name"] for v in arcane.volumes["env-apps"]] == [
        "paperless_data", "photos_library", "oldapp_data", "nextcloud_aio_nextcloud_data"]
    assert done["ok"] is True and done["images"] == 2 and done["volumes"] == 1
    assert done["spaceReclaimed"] == 1410
    assert done["kept"] == [
        "docker-apps: 2 images of a stack that is not running but still exists",
        "docker-apps: 2 volumes of a stack that is not running but still exists",
        "docker-apps: 1 named volume nothing uses (oldapp_data) — "
        "a volume with a name is never removed from here",
        "docker-apps: 1 volume of Nextcloud AIO — never removed from here"]
    # One name at a time, as Docker wants an image with several names removed.
    assert [a for a in arcane.actions if a[2] == "delete"] == [
        ("image", "oldapp:1", "delete"), ("image", "ghcr.io/acme/gone:1", "delete"),
        ("image", "ghcr.io/acme/gone:2", "delete"), ("image", "mirror.lan/gone:1", "delete"),
        ("volume", ANON, "delete")]


def test_the_thorough_options_are_refused_while_another_instance_cannot_be_read(both):
    client, pid, aid, portainer, arcane = both
    portainer.failing["list_stacks"] = RuntimeError("connection refused")

    answer = client.post(f"/api/instances/{aid}/prune", auth=BASIC, json=EVERYTHING)
    assert answer.status_code == 502
    assert "Proxmox could not be read in full" in answer.json()["detail"]
    assert not [a for a in arcane.actions if a[2] in ("delete", "prune")], "nothing was touched"

    # What does not depend on knowing still works.
    arcane.dangling["env-apps"] = ["sha256:old"]
    answer = client.post(f"/api/instances/{aid}/prune", auth=BASIC, json={})
    assert answer.status_code == 200 and answer.json()["images"] == 1
    assert len(arcane.images["env-apps"]) == 4


def test_asking_for_every_image_also_takes_the_leftovers(both):
    client, pid, aid, portainer, arcane = both
    arcane.dangling["env-apps"] = ["sha256:old"]
    done = client.post(f"/api/instances/{aid}/prune", auth=BASIC, json={
        "images": False, "allImages": True, "networks": False, "volumes": False}).json()
    assert done["images"] == 3, "the untagged one, oldapp and gone"


def test_what_a_section_says_for_cleanup_never_reaches_the_page(both):
    client, *_ = both
    for part in client.get("/api/stacks", auth=BASIC).json():
        assert not [k for k in part if k.startswith("_")], part.keys()
        for row in part["stacks"] + part["containers"]:
            assert not [k for k in row if k.startswith("_")]


# --- measuring what Clean up would free ---------------------------------------------

async def measure(host: DockerHost, *, thorough: bool):
    client = host.client()
    claims = claims_for_instance([await instance_view(1, "Proxmox", client)], 1) if thorough else None
    summary = await Actions(Operations(), None, helper_image="x").measure(
        client, thorough=thorough, claims=claims)
    await client.aclose()
    return summary


async def test_the_measure_counts_what_clean_up_would_take_and_removes_nothing():
    host = host_with_a_stopped_stack()
    # What an update left behind, one of them still under a stopped container.
    host.add_image(size=300, SharedSize=100)
    kept = host.add_image(size=700)
    host.add_container("old-job", {**kept, "RepoTags": ["job:0"]}, state="exited")

    quick = await measure(host, thorough=False)
    assert (quick["leftoverImages"], quick["leftovers"]) == (1, 200), "less the shared layers"
    assert quick["unused"] is None and quick["hosts"] == 1 and quick["errors"] == []

    full = await measure(host, thorough=True)
    # oldapp and alpine: the stopped stack's images are kept, as Clean up keeps them.
    assert (full["unusedImages"], full["unused"]) == (2, 450)
    assert host.deleted() == [] and [r for r in host.requests if r.method != "GET"] == []

    summary = await clean(host, volumes=False)
    assert summary["images"] == full["unusedImages"], "the measure and the clean-up agree"


async def test_a_host_whose_stacks_cannot_say_what_they_use_is_left_out_of_the_thorough_figure():
    host = host_with_a_stopped_stack()
    host.add_stack(9, "mystery", "services: {app: {image: '${IMAGE}'}}", stopped=True)
    full = await measure(host, thorough=True)
    assert full["unused"] is None and full["unsure"] == ["apps (agent)"]


def test_reclaimable_through_the_api(both):
    client, pid, aid, portainer, arcane = both
    answer = client.get(f"/api/instances/{aid}/reclaimable?thorough=true", auth=BASIC)
    assert answer.status_code == 200, answer.text
    done = answer.json()
    assert (done["unusedImages"], done["unused"]) == (2, 1400), "oldapp and gone"
    assert not [a for a in arcane.actions if a[2] in ("delete", "prune")], "nothing was touched"

    # While another manager cannot be read, the thorough figure is not guessed.
    portainer.failing["list_stacks"] = RuntimeError("connection refused")
    done = client.get(f"/api/instances/{aid}/reclaimable?thorough=true", auth=BASIC).json()
    assert done["unused"] is None and "Proxmox could not be read in full" in done["unsureReason"]
    assert done["leftovers"] == 0 and done["hosts"] == 1
