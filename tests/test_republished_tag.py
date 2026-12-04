"""A republished tag is not an update when this host's image did not change.

A tag on a multi-platform image points at an index: one image per platform,
plus attestations. Publishers push a new index whenever any entry changes, so
the tag's digest moves while the image a given host runs stays byte-for-byte
the same. Comparing tag digests then reports an update that nothing can
apply: pulling moves the tag, compose sees the same image and replaces no
container, and the "update" is still there on the next check.

Seen on docker-apps with postgres:16-alpine: Arcane kept reporting it for
three projects, and pressing Update could never clear it. With Docker's
containerd image store an image's id IS its index digest, so the same thing
reaches Restruo's own check of a Portainer host as "already pulled".
"""
import httpx
import pytest

from app import status
from app.errors import RegistryError
from app.instances import InstanceRecord
from app.portainer import PortainerClient
from app.registry import Platform, RegistryClient, parse_image_ref, platform_of
from app.updates import REPUBLISHED, UpdateChecker
from tests.fakes import FakeArcaneServer, update_settings


def digest(name: str) -> str:
    return "sha256:" + name.encode().hex().ljust(64, "0")[:64]


OLD_INDEX, NEW_INDEX = digest("old-index"), digest("new-index")
AMD64, ARM64, AMD64_NEWER = digest("amd64"), digest("arm64"), digest("amd64-newer")
ARM64_REBUILT, ATTESTATION = digest("arm64-rebuilt"), digest("attestation")
LINUX_AMD64 = Platform("linux", "amd64")


def index(amd64: str, arm64: str = ARM64) -> dict:
    return {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {"digest": amd64, "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": arm64, "platform": {"os": "linux", "architecture": "arm64",
                                               "variant": "v8"}},
                {"digest": ATTESTATION, "platform": {"os": "unknown", "architecture": "unknown"}},
            ]}


class FakeRegistry:
    """One registry: what each tag points at, and each manifest by digest."""

    def __init__(self):
        self.tags: dict[tuple[str, str], str] = {}        # (repository, tag) -> digest
        self.manifests: dict[str, dict] = {}              # digest -> body
        self.asked: list[tuple[str, str]] = []

    def publish(self, repository: str, tag: str, at: str, body: dict) -> None:
        self.tags[(repository, tag)] = at
        self.manifests[at] = body

    def keep(self, at: str, body: dict) -> None:
        """An index no tag points at any more, still served by digest."""
        self.manifests[at] = body

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            repository, _, reference = request.url.path.removeprefix("/v2/").partition("/manifests/")
            self.asked.append((request.method, reference))
            at = self.tags.get((repository, reference), reference)
            if at not in self.manifests:
                return httpx.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})
            headers = {"docker-content-digest": at}
            if request.method == "HEAD":
                return httpx.Response(200, headers=headers)
            return httpx.Response(200, headers=headers, json=self.manifests[at])
        return httpx.MockTransport(handler)


def republished(repository: str = "library/nginx", tag: str = "latest") -> FakeRegistry:
    """The tag moved to a new index because the arm64 image was rebuilt. The
    amd64 image is the one it always was."""
    registry = FakeRegistry()
    registry.keep(OLD_INDEX, index(AMD64))
    registry.publish(repository, tag, NEW_INDEX, index(AMD64, ARM64_REBUILT))
    return registry


def rebuilt(repository: str = "library/nginx", tag: str = "latest") -> FakeRegistry:
    """The tag moved to a new index with a new amd64 image: a real update."""
    registry = FakeRegistry()
    registry.keep(OLD_INDEX, index(AMD64))
    registry.publish(repository, tag, NEW_INDEX, index(AMD64_NEWER))
    return registry


def checker_for(registry: FakeRegistry, clients=None) -> UpdateChecker:
    return UpdateChecker(lambda: clients or [], RegistryClient(transport=registry.transport()),
                         update_settings())


# --- looking inside an index -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_image_for_one_platform_is_read_out_of_the_index():
    registry = republished()
    client = RegistryClient(transport=registry.transport())
    ref = parse_image_ref("nginx:latest")
    assert await client.get_platform_digest(ref, "latest", LINUX_AMD64) == AMD64
    assert await client.get_platform_digest(ref, OLD_INDEX, LINUX_AMD64) == AMD64
    assert await client.get_platform_digest(ref, "latest", Platform("linux", "arm64")) \
        == ARM64_REBUILT                      # the lone arm64 entry, marked v8 or not
    with pytest.raises(RegistryError, match="no image for linux/s390x"):
        await client.get_platform_digest(ref, "latest", Platform("linux", "s390x"))


@pytest.mark.asyncio
async def test_a_single_platform_manifest_is_its_own_answer():
    registry = FakeRegistry()
    registry.publish("library/nginx", "latest", AMD64, {"schemaVersion": 2, "config": {}})
    client = RegistryClient(transport=registry.transport())
    assert await client.get_platform_digest(parse_image_ref("nginx:latest"), "latest",
                                            LINUX_AMD64) == AMD64


@pytest.mark.asyncio
async def test_only_a_tag_or_a_digest_is_ever_asked_for():
    registry = republished()
    client = RegistryClient(transport=registry.transport())
    with pytest.raises(RegistryError, match="not a tag or digest"):
        await client.get_platform_digest(parse_image_ref("nginx:latest"),
                                         "../../other/manifests/latest", LINUX_AMD64)
    assert registry.asked == []


@pytest.mark.parametrize("os_name, architecture, variant, expected", [
    ("linux", "x86_64", "", Platform("linux", "amd64")),          # docker info
    ("linux", "aarch64", "", Platform("linux", "arm64")),
    ("linux", "armv7l", "", Platform("linux", "arm", "v7")),
    ("linux", "arm64", "v8", Platform("linux", "arm64", "v8")),   # image inspect
    ("linux", "amd64", None, Platform("linux", "amd64")),
    ("linux", "vax", "", None),
    ("", "x86_64", "", None),
])
def test_a_platform_as_an_engine_or_an_image_names_it(os_name, architecture, variant, expected):
    assert platform_of(os_name, architecture, variant) == expected


# --- Restruo's own check, on a Portainer host ---------------------------------------

RECORD = InstanceRecord(id=5, name="Proxmox", base_url="https://p.test:9443",
                        auth_type="api_key", api_key="k")
CONFIG_ID = digest("image-config")


def engine(images: dict[str, dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        for name, info in images.items():
            if request.url.path.endswith(f"/images/{name}/json"):
                return httpx.Response(200, json={"Os": "linux", "Architecture": "amd64", **info})
        return httpx.Response(404, json={"message": "not found"})
    return httpx.MockTransport(handler)


def containerd_store() -> tuple[dict, httpx.MockTransport]:
    """Docker's containerd image store after the tag was pulled again: an
    image's id is its index digest, so the old index is now a nameless image
    of its own and the tag names another."""
    container = {"Id": "c1", "Names": ["/web"], "Image": OLD_INDEX, "ImageID": OLD_INDEX,
                 "State": "running"}
    return container, engine({
        OLD_INDEX: {"Id": OLD_INDEX, "RepoTags": [], "RepoDigests": []},
        "nginx:latest": {"Id": NEW_INDEX, "RepoTags": ["nginx:latest"],
                         "RepoDigests": ["nginx@" + NEW_INDEX]},
    })


def classic_store() -> tuple[dict, httpx.MockTransport]:
    """The classic image store, before any pull: the image is known by its
    config and remembers the index it was pulled by."""
    container = {"Id": "c1", "Names": ["/web"], "Image": "nginx:latest", "ImageID": CONFIG_ID,
                 "State": "running"}
    return container, engine({
        CONFIG_ID: {"Id": CONFIG_ID, "RepoTags": ["nginx:latest"],
                    "RepoDigests": ["nginx@" + OLD_INDEX]},
    })


async def check(registry: FakeRegistry, store) -> dict:
    container, transport = store
    client = PortainerClient(RECORD, transport=transport)
    return await checker_for(registry)._check_image(
        client, 11, "nginx:latest", [container], lambda c: "nginx:latest")


@pytest.mark.asyncio
@pytest.mark.parametrize("store", [containerd_store, classic_store])
async def test_a_republished_tag_is_not_an_update(store):
    result = await check(republished(), store())
    assert result == {"image": "nginx:latest", "status": status.UP_TO_DATE, "detail": REPUBLISHED}


@pytest.mark.asyncio
async def test_a_rebuilt_image_already_pulled_is_still_waiting_to_be_applied():
    result = await check(rebuilt(), containerd_store())
    assert result["status"] == status.UPDATE_AVAILABLE, result
    assert "already pulled" in result["detail"]


@pytest.mark.asyncio
async def test_a_rebuilt_image_on_the_registry_is_still_an_update():
    result = await check(rebuilt(), classic_store())
    assert result["status"] == status.UPDATE_AVAILABLE, result
    assert "registry" in result["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("store", [containerd_store, classic_store])
async def test_an_update_is_never_hidden_by_a_lookup_that_fails(store):
    """The registry has dropped the old index: nothing says the images are
    the same, so the update stands."""
    registry = republished()
    del registry.manifests[OLD_INDEX]
    assert (await check(registry, store()))["status"] == status.UPDATE_AVAILABLE


@pytest.mark.asyncio
async def test_a_host_that_does_not_say_what_it_is_keeps_the_update():
    container, _ = classic_store()
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={
        "Id": CONFIG_ID, "RepoDigests": ["nginx@" + OLD_INDEX]}))        # no Os, no Architecture
    result = await checker_for(republished())._check_image(
        PortainerClient(RECORD, transport=transport), 11, "nginx:latest", [container],
        lambda c: "nginx:latest")
    assert result["status"] == status.UPDATE_AVAILABLE


# --- what Arcane reports ------------------------------------------------------------

ROOT = "/home/me/arcane/projects"
REDIS_OLD, REDIS_NEW = digest("redis-old-index"), digest("redis-new-index")


def docker_apps(architecture: str | None = "x86_64") -> FakeArcaneServer:
    """docker-apps as it was: notabula's database runs the old index of
    postgres:16-alpine, whose tag has been pulled again (so Arcane lists the
    container by id), and kryptovox's Redis is behind a real rebuild."""
    server = FakeArcaneServer()
    server.add_environment("env-apps", "docker-apps", hostname="docker-apps", connected=True)
    if architecture:
        server.docker_info["env-apps"] = {"OSType": "linux", "Architecture": architecture}
    flagged = {"hasUpdate": True, "currentDigest": OLD_INDEX, "latestDigest": NEW_INDEX, "error": ""}
    notabula = server.add_project("env-apps", "p-nota", "notabula", path=f"{ROOT}/notabula",
                                  projectsRoot=ROOT, images=("postgres:16-alpine",))
    # After the pull Arcane no longer names a newer digest: only that the
    # container's image is not the tag's.
    notabula["updateInfo"] = {"hasUpdate": True, "updateInfoByRef": {"postgres:16-alpine": {
        "hasUpdate": True, "currentDigest": OLD_INDEX, "latestDigest": "", "error": ""}}}
    server.add_container("env-apps", "notabula-db-1", OLD_INDEX, project="p-nota",
                         imageId=OLD_INDEX, update=flagged)
    kryptovox = server.add_project("env-apps", "p-kry", "kryptovox", path=f"{ROOT}/kryptovox",
                                   projectsRoot=ROOT, images=("redis:7-alpine",))
    real = {"hasUpdate": True, "currentDigest": REDIS_OLD, "latestDigest": REDIS_NEW, "error": ""}
    kryptovox["updateInfo"] = {"hasUpdate": True, "updateInfoByRef": {"redis:7-alpine": real}}
    server.add_container("env-apps", "kryptovox-redis-1", "redis:7-alpine", project="p-kry",
                         imageId=REDIS_OLD, update=real)
    server.add_container("env-apps", "loose-db", "postgres:16-alpine", imageId=OLD_INDEX,
                         update=flagged)
    return server


def docker_hub() -> FakeRegistry:
    registry = republished("library/postgres", "16-alpine")
    registry.keep(REDIS_OLD, index(AMD64))
    registry.publish("library/redis", "7-alpine", REDIS_NEW, index(AMD64_NEWER))
    return registry


async def arcane_result(server: FakeArcaneServer, registry: FakeRegistry) -> dict:
    checker = checker_for(registry, [(1, server.client())])
    return (await checker.check_all(notify=False))["instances"][0]


@pytest.mark.asyncio
async def test_arcanes_update_is_kept_only_where_this_hosts_image_changed():
    result = await arcane_result(docker_apps(), docker_hub())
    stacks = {s["name"]: s for s in result["stacks"]}

    assert stacks["notabula"]["updatesAvailable"] == 0
    assert stacks["notabula"]["images"] == [
        {"image": OLD_INDEX, "status": status.UP_TO_DATE, "detail": REPUBLISHED}]
    assert stacks["kryptovox"]["updatesAvailable"] == 1
    assert stacks["kryptovox"]["images"][0]["status"] == status.UPDATE_AVAILABLE
    assert "found by Arcane" in stacks["kryptovox"]["images"][0]["detail"]
    loose = next(c for c in result["containers"] if c["name"] == "loose-db")
    assert (loose["status"], loose["detail"]) == (status.UP_TO_DATE, REPUBLISHED)
    # What the second look worked from stays inside the check.
    assert not [key for row in (*result["stacks"], *result["containers"])
                for key in row if key.startswith("_")]


@pytest.mark.asyncio
async def test_arcanes_finding_stands_when_the_registry_cannot_settle_it():
    registry = docker_hub()
    del registry.manifests[OLD_INDEX]
    result = await arcane_result(docker_apps(), registry)
    assert {s["name"]: s["updatesAvailable"] for s in result["stacks"]} == \
        {"notabula": 1, "kryptovox": 1}


@pytest.mark.asyncio
async def test_arcanes_finding_stands_when_the_host_does_not_say_what_it_is():
    registry = docker_hub()
    result = await arcane_result(docker_apps(architecture=None), registry)
    assert {s["name"]: s["updatesAvailable"] for s in result["stacks"]} == \
        {"notabula": 1, "kryptovox": 1}
    assert registry.asked == []                # and no registry is bothered about it


@pytest.mark.asyncio
async def test_a_version_tag_nobody_watches_is_not_asked_about_when_arcane_sees_no_update():
    """Version tags are left to Arcane unless RESTRUO_CHECK_VERSION_TAGS is set
    (test_arcane_direct.py has the floating ones, which are always asked about)."""
    server = docker_apps()
    for container in server.containers["env-apps"]:
        container["updateInfo"] = {"hasUpdate": False, "error": ""}
    for project in server.projects["env-apps"]:
        project["updateInfo"] = {"hasUpdate": False, "updateInfoByRef": {}}
    registry = docker_hub()
    result = await arcane_result(server, registry)
    assert [s["updatesAvailable"] for s in result["stacks"]] == [0, 0]
    assert registry.asked == []
