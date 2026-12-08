"""What an Arcane manager runs is checked against the registry directly.

Restruo used to read Arcane's own findings for Arcane's hosts, so a check was
only as fresh as Arcane's last look. An image pushed at 12:05 stayed
invisible until Arcane looked again, an hour or more later, however often
Refresh was pressed. A Portainer's hosts never had that wait: the registry is
asked at the moment of the check.

Now Arcane's hosts are checked the same way. Arcane says what is running and
what it was pulled as; the registry says what the tag holds now. Arcane's own
finding is kept only where the registry gives no answer: a registry that
wants a login Restruo does not have, one that is down, a version tag that is
not being watched, an image Arcane cannot inspect.
"""
import httpx
import pytest

from app import status
from app.registry import RegistryClient
from app.updates import REPUBLISHED, UpdateChecker
from tests.fakes import FakeArcaneServer, update_settings
from tests.test_republished_tag import AMD64, AMD64_NEWER, ARM64_REBUILT, FakeRegistry, digest, index

ROOT = "/home/me/arcane/projects"
IMAGE = "ghcr.io/acme/dash:latest"
REPO = "acme/dash"
OLD, NEW = digest("dash-old-index"), digest("dash-new-index")
NOT_LOOKED = {"hasUpdate": False, "currentDigest": OLD, "latestDigest": OLD, "error": ""}


def proxdash(update: dict | None = NOT_LOOKED) -> FakeArcaneServer:
    """docker-proxdash: a project and a loose container, both on the image
    that was the tag's when Arcane last looked."""
    server = FakeArcaneServer()
    server.add_environment("env-px", "docker-proxdash", hostname="docker-proxdash", connected=True)
    server.docker_info["env-px"] = {"OSType": "linux", "Architecture": "x86_64"}
    # Docker's containerd image store: an image's id is its index digest.
    server.add_image("env-px", IMAGE, id=OLD, repoDigests=[f"ghcr.io/acme/dash@{OLD}"])
    project = server.add_project("env-px", "p-dash", "proxdash", path=f"{ROOT}/proxdash",
                                 projectsRoot=ROOT, images=(IMAGE,))
    project["updateInfo"] = {"hasUpdate": bool(update and update["hasUpdate"]),
                             "updateInfoByRef": {IMAGE: update} if update else {}}
    server.add_container("env-px", "proxdash-web-1", IMAGE, project="p-dash", imageId=OLD,
                         update=update)
    server.add_container("env-px", "dash-preview", IMAGE, imageId=OLD, update=update)
    return server


def pushed() -> FakeRegistry:
    """A new build pushed since Arcane looked: the tag holds a new image for this host."""
    registry = FakeRegistry()
    registry.keep(OLD, index(AMD64))
    registry.publish(REPO, "latest", NEW, index(AMD64_NEWER))
    return registry


def unchanged() -> FakeRegistry:
    registry = FakeRegistry()
    registry.publish(REPO, "latest", OLD, index(AMD64))
    return registry


async def check(server: FakeArcaneServer, registry: FakeRegistry | httpx.MockTransport) -> dict:
    transport = registry if isinstance(registry, httpx.MockTransport) else registry.transport()
    client = server.client()
    checker = UpdateChecker(lambda: [(1, client)], RegistryClient(transport=transport),
                            update_settings())
    result = (await checker.check_all(notify=False))["instances"][0]
    await client.aclose()
    return result


def found(result: dict) -> dict[str, tuple]:
    out = {s["name"]: (s["updatesAvailable"], s["images"][0]["status"], s["images"][0].get("detail", ""))
           for s in result["stacks"]}
    out.update({c["name"]: (int(c["status"] == status.UPDATE_AVAILABLE), c["status"], c.get("detail", ""))
                for c in result["containers"]})
    return out


@pytest.mark.asyncio
async def test_an_image_pushed_since_arcanes_last_look_shows_at_once():
    result = await check(proxdash(), pushed())
    for name in ("proxdash", "dash-preview"):
        updates, verdict, detail = found(result)[name]
        assert (updates, verdict) == (1, status.UPDATE_AVAILABLE), name
        assert "found by Arcane" not in detail
        assert NEW.removeprefix("sha256:")[:12] in detail, "it says what the registry holds"


@pytest.mark.asyncio
async def test_an_image_arcane_has_never_looked_at_is_answered_too():
    result = await check(proxdash(update=None), pushed())
    assert found(result)["proxdash"][:2] == (1, status.UPDATE_AVAILABLE)
    assert found(result)["dash-preview"][:2] == (1, status.UPDATE_AVAILABLE)


@pytest.mark.asyncio
async def test_an_update_arcane_still_reports_is_gone_once_the_registry_says_so():
    """Arcane remembers an update that has since been applied, or pulled back."""
    stale = {"hasUpdate": True, "currentDigest": OLD, "latestDigest": NEW, "error": ""}
    result = await check(proxdash(update=stale), unchanged())
    assert found(result)["proxdash"] == (0, status.UP_TO_DATE, "")
    assert found(result)["dash-preview"] == (0, status.UP_TO_DATE, "")


@pytest.mark.asyncio
async def test_a_republished_tag_is_still_not_an_update():
    registry = FakeRegistry()
    registry.keep(OLD, index(AMD64))
    registry.publish(REPO, "latest", NEW, index(AMD64, ARM64_REBUILT))
    result = await check(proxdash(), registry)
    assert found(result)["proxdash"] == (0, status.UP_TO_DATE, REPUBLISHED)


@pytest.mark.asyncio
async def test_each_image_is_looked_up_once_per_check():
    registry = pushed()
    server = proxdash()
    await check(server, registry)
    tag_lookups = [asked for asked in registry.asked if asked[1] == "latest"]
    assert len(tag_lookups) == 1, "the project and the loose container share the answer"
    assert server.methods <= {"GET"}, "and nothing but reading is asked of Arcane"


# --- where Arcane's own finding still stands -------------------------------------------

def refusing(status_code: int, registry: FakeRegistry) -> httpx.MockTransport:
    inner = registry.transport()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith(f"/v2/{REPO}/"):
            return httpx.Response(status_code, json={"errors": [{"code": "DENIED"}]})
        return inner.handle_request(request)
    return httpx.MockTransport(handler)


ARCANE_SAYS = {"hasUpdate": True, "currentDigest": OLD, "latestDigest": NEW, "error": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403, 429, 503])
async def test_arcanes_finding_stands_where_the_registry_will_not_answer(code):
    """A private registry Arcane has a login for and Restruo has not; one
    that is rate-limiting this address; one that is down."""
    result = await check(proxdash(update=ARCANE_SAYS), refusing(code, pushed()))
    for name in ("proxdash", "dash-preview"):
        updates, verdict, detail = found(result)[name]
        assert (updates, verdict) == (1, status.UPDATE_AVAILABLE), (code, name)
        assert "found by Arcane" in detail


@pytest.mark.asyncio
async def test_and_where_arcane_cannot_show_the_image():
    server = proxdash(update=ARCANE_SAYS)
    server.failing["/agents/env-px/images/"] = (500, "agent busy")
    result = await check(server, pushed())
    assert found(result)["proxdash"][:2] == (1, status.UPDATE_AVAILABLE)
    assert "found by Arcane" in found(result)["proxdash"][2]


@pytest.mark.asyncio
async def test_a_version_tag_nobody_is_watching_is_left_to_arcane():
    server = FakeArcaneServer()
    server.add_environment("env-px", "docker-proxdash", hostname="docker-proxdash", connected=True)
    server.docker_info["env-px"] = {"OSType": "linux", "Architecture": "x86_64"}
    server.add_image("env-px", "postgres:16-alpine", id=OLD, repoDigests=[f"postgres@{OLD}"])
    server.add_container("env-px", "db", "postgres:16-alpine", imageId=OLD, update=ARCANE_SAYS)
    registry = pushed()
    result = await check(server, registry)
    db = result["containers"][0]
    assert db["status"] == status.UPDATE_AVAILABLE and "found by Arcane" in db["detail"]


@pytest.mark.asyncio
async def test_a_project_with_nothing_deployed_asks_no_registry():
    server = FakeArcaneServer()
    server.add_environment("env-px", "docker-proxdash", hostname="docker-proxdash", connected=True)
    server.add_project("env-px", "p-draft", "drafted", path=f"{ROOT}/drafted", projectsRoot=ROOT,
                       images=(IMAGE,))
    registry = pushed()
    result = await check(server, registry)
    assert result["stacks"][0]["images"][0]["status"] == status.NOT_DEPLOYED
    assert registry.asked == [] and server.inspected == []


@pytest.mark.asyncio
async def test_nothing_the_direct_check_used_leaves_the_check():
    result = await check(proxdash(), pushed())
    assert not [key for row in (*result["stacks"], *result["containers"])
                for key in row if key.startswith("_")]


# --- a version tag Arcane has nothing to say about ---------------------------------

FORGEJO = "codeberg.org/forgejo/forgejo:15"
ARCANE_FAILED = {"hasUpdate": False, "currentDigest": OLD, "latestDigest": "",
                 "error": "distribution inspect of codeberg.org/forgejo/forgejo:15 failed: "
                          "received unexpected HTTP status: 503 Service Unavailable"}


def forge(update: dict | None) -> FakeArcaneServer:
    """docker-dev: a container on a version tag, which Restruo leaves to
    Arcane, and what Arcane last made of it."""
    server = FakeArcaneServer()
    server.add_environment("env-dev", "docker-dev", hostname="docker-dev", connected=True)
    server.docker_info["env-dev"] = {"OSType": "linux", "Architecture": "x86_64"}
    server.add_image("env-dev", FORGEJO, id=OLD, repoDigests=[f"codeberg.org/forgejo/forgejo@{OLD}"])
    server.add_container("env-dev", "forgejo", FORGEJO, imageId=OLD, update=update)
    return server


def forgejo_registry(at: str = OLD) -> FakeRegistry:
    registry = FakeRegistry()
    registry.keep(OLD, index(AMD64))
    registry.publish("forgejo/forgejo", "15", at, index(AMD64 if at == OLD else AMD64_NEWER))
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize("arcane", [ARCANE_FAILED, None], ids=["its look failed", "it never looked"])
async def test_a_version_tag_arcane_could_not_check_is_asked_of_the_registry(arcane):
    """Arcane's look at forgejo met a 503 and the row read "unchecked" until
    its next good one, while the registry was answering all along."""
    result = await check(forge(arcane), forgejo_registry())
    row = result["containers"][0]
    assert row["status"] == status.UP_TO_DATE
    assert "Arcane" not in row.get("detail", "")


@pytest.mark.asyncio
async def test_and_a_new_build_under_that_tag_shows_as_one():
    result = await check(forge(ARCANE_FAILED), forgejo_registry(at=NEW))
    row = result["containers"][0]
    assert row["status"] == status.UPDATE_AVAILABLE and row["rebuild"] is True
    assert "found by Arcane" not in row["detail"]


@pytest.mark.asyncio
async def test_when_the_registry_will_not_answer_either_arcanes_reason_is_shown():
    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")
    result = await check(forge(ARCANE_FAILED), httpx.MockTransport(down))
    row = result["containers"][0]
    assert row["status"] == status.UNKNOWN
    assert row["detail"].startswith("Arcane could not check it: ")


@pytest.mark.asyncio
async def test_a_version_tag_arcane_did_check_is_still_arcanes_to_answer():
    fine = {"hasUpdate": False, "currentDigest": OLD, "latestDigest": OLD, "error": ""}
    registry = forgejo_registry(at=NEW)
    result = await check(forge(fine), registry)
    assert result["containers"][0]["status"] == status.UP_TO_DATE
    assert registry.asked == [], "the tag is not watched, and Arcane had an answer"
