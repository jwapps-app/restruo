"""Unit tests for the compose-vs-git redeploy branching (spec §3.7) against a
mocked Portainer API."""

import json

import httpx
import pytest

from app.config import InstanceConfig
from app.portainer import PortainerClient, PortainerError, extract_images, normalize_stack

INSTANCE = InstanceConfig(
    name="Test", base_url="https://portainer.test:9443", api_key="ptr_test", verify_tls=True
)

COMPOSE_YAML = "services:\n  web:\n    image: nginx:1.27\n  db:\n    image: mariadb:11\n"

GIT_STACK = {
    "Id": 5,
    "Name": "git-stack",
    "EndpointId": 2,
    "Type": 2,
    "GitConfig": {"URL": "https://github.com/x/y", "ReferenceName": "refs/heads/main"},
    "Env": [{"name": "IMAGE_TAG", "value": "latest"}],
}

COMPOSE_STACK = {
    "Id": 7,
    "Name": "compose-stack",
    "EndpointId": 3,
    "Type": 2,
    "GitConfig": None,
    "Env": [{"name": "FOO", "value": "bar"}],
}


def make_client(handler) -> tuple[PortainerClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = PortainerClient(INSTANCE, transport=httpx.MockTransport(recording_handler))
    return client, requests


async def test_git_stack_uses_git_redeploy_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/stacks/5/git/redeploy"
        return httpx.Response(200, json={"Id": 5})

    client, requests = make_client(handler)
    await client.update_stack(GIT_STACK)
    await client.aclose()

    assert len(requests) == 1
    request = requests[0]
    assert request.url.params["endpointId"] == "2"
    assert request.headers["X-API-Key"] == "ptr_test"
    body = json.loads(request.content)
    assert body["RepullImageAndRedeploy"] is True
    assert body["Prune"] is False
    assert body["Env"] == [{"name": "IMAGE_TAG", "value": "latest"}]
    assert "StackFileContent" not in body


async def test_compose_stack_fetches_file_then_puts_with_pullimage():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/stacks/7/file":
            return httpx.Response(200, json={"StackFileContent": COMPOSE_YAML})
        if request.method == "PUT" and request.url.path == "/api/stacks/7":
            return httpx.Response(200, json={"Id": 7})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client, requests = make_client(handler)
    await client.update_stack(COMPOSE_STACK)
    await client.aclose()

    # File is fetched fresh right before the PUT.
    assert [r.method for r in requests] == ["GET", "PUT"]
    put = requests[1]
    assert put.url.params["endpointId"] == "3"
    body = json.loads(put.content)
    assert body["PullImage"] is True
    assert body["Prune"] is False
    assert body["StackFileContent"] == COMPOSE_YAML
    assert body["Env"] == [{"name": "FOO", "value": "bar"}]
    assert "RepullImageAndRedeploy" not in body


async def test_branching_uses_gitconfig_not_type():
    # A swarm-typed stack (Type: 1) with GitConfig must still take the git path.
    swarm_git = {**GIT_STACK, "Type": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/stacks/5/git/redeploy"
        return httpx.Response(200, json={"Id": 5})

    client, requests = make_client(handler)
    await client.update_stack(swarm_git)
    await client.aclose()
    assert len(requests) == 1


async def test_missing_env_defaults_to_empty_list():
    stack = {**GIT_STACK, "Env": None}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Id": 5})

    client, requests = make_client(handler)
    await client.update_stack(stack)
    await client.aclose()
    assert json.loads(requests[0].content)["Env"] == []


async def test_resolve_image_name_recovers_repo_from_digest():
    from app.portainer import resolve_image_name

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/endpoints/2/docker/images/sha256:img-id/json"
        return httpx.Response(200, json={
            "RepoTags": [],
            "RepoDigests": ["portainer/portainer-ce@sha256:" + "a" * 64],
        })

    client, _ = make_client(handler)
    # Container whose tag was re-pulled elsewhere: Image is a bare digest.
    resolved = await resolve_image_name(client, 2, {
        "Image": "sha256:" + "f" * 64, "ImageID": "sha256:img-id",
    })
    await client.aclose()
    assert resolved.startswith("portainer/portainer-ce@")

    # Normal tagged images pass through without an inspect call.
    client2, requests = make_client(handler)
    assert await resolve_image_name(client2, 2, {"Image": "nginx:latest"}) == "nginx:latest"
    await client2.aclose()
    assert requests == []


async def test_set_stack_state_start_and_stop():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}?{request.url.params}")
        return httpx.Response(200, json={"Id": 7})

    client, _ = make_client(handler)
    await client.set_stack_state(7, 2, running=False)
    await client.set_stack_state(7, 2, running=True)
    await client.aclose()
    assert seen == [
        "POST /api/stacks/7/stop?endpointId=2",
        "POST /api/stacks/7/start?endpointId=2",
    ]


async def test_set_container_state_tolerates_already_in_state():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/endpoints/2/docker/containers/abc/stop"
        # Docker answers 304 when the container is already stopped.
        return httpx.Response(304)

    client, _ = make_client(handler)
    await client.set_container_state(2, "abc", running=False)  # must not raise
    await client.aclose()


def test_is_self_critical_image():
    from app.portainer import is_self_critical_image

    assert is_self_critical_image("portainer/portainer-ce:latest") is True
    assert is_self_critical_image("portainer/portainer-ee:2.39") is True
    assert is_self_critical_image("ghcr.io/jwapps-app/restruo:latest") is True
    assert is_self_critical_image("jellyfin/jellyfin:latest") is False
    assert is_self_critical_image("") is False


async def test_recreate_container_uses_portainer_recreate_action():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/docker/2/containers/abc123/recreate"
        assert json.loads(request.content) == {"PullImage": True}
        return httpx.Response(200, json={"Id": "def456"})

    client, requests = make_client(handler)
    await client.recreate_container(2, "abc123")
    await client.aclose()
    assert len(requests) == 1


async def test_only_untagged_images_are_ever_handed_to_dockers_prune():
    """Stopping a stack removes its containers, so its images look unused.
    Docker's prune of every unused image would delete them; it is not used
    (tests/test_cleanup.py is what happens instead)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/endpoints/2/docker/images/prune"
        seen.append(json.loads(request.url.params["filters"]))
        return httpx.Response(200, json={"ImagesDeleted": [{}, {}], "SpaceReclaimed": 123})

    client, _ = make_client(handler)
    pruned = await client.prune_images(2)
    await client.aclose()
    assert seen == [{"dangling": ["true"]}]
    assert pruned["SpaceReclaimed"] == 123
    assert not hasattr(client, "prune_volumes"), "nor is Docker's volume prune"


async def test_a_removal_docker_refuses_is_an_answer_and_is_never_forced():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/volumes/busy") or request.url.path.endswith("/images/busy:1"):
            return httpx.Response(409, json={"message": "conflict: in use"})
        if request.url.path.endswith("/volumes/gone"):
            return httpx.Response(404, json={"message": "no such volume"})
        return httpx.Response(200, json=[])

    client, _ = make_client(handler)
    assert await client.remove_volume(2, "old") is True
    assert await client.remove_volume(2, "busy") is False
    assert await client.remove_volume(2, "gone") is False
    assert await client.remove_image(2, {"RepoTags": ["ghcr.io/acme/app:1", "ghcr.io/acme/app:2"]}) is True
    assert await client.remove_image(2, {"RepoTags": ["busy:1", "busy:2"]}) is False
    assert await client.remove_image(2, {"RepoTags": ["<none>:<none>"]}) is False
    await client.aclose()
    assert all(method == "DELETE" and params == {} for method, _, params in asked)
    assert ("DELETE", "/api/endpoints/2/docker/images/ghcr.io/acme/app:2", {}) in asked


async def test_unused_networks_are_removed_one_by_one_never_with_dockers_prune():
    """Docker's prune deletes the network of a stopped container; see
    tests/test_container_outcome.py for the full story."""
    removed = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert not path.endswith("/networks/prune"), "Docker's own prune must not be used"
        if path == "/api/endpoints/2/docker/containers/json":
            return httpx.Response(200, json=[])
        if path == "/api/endpoints/2/docker/networks" and request.method == "GET":
            return httpx.Response(200, json=[{"Id": "n1", "Name": "old_default", "Scope": "local"},
                                             {"Id": "n2", "Name": "bridge", "Scope": "local"}])
        if request.method == "DELETE":
            removed.append(path.rsplit("/", 1)[-1])
            return httpx.Response(204)
        return httpx.Response(404)

    client, _ = make_client(handler)
    count, errors = await client.remove_unused_networks(2)
    await client.aclose()
    assert (count, errors, removed) == (1, [], ["n1"])


async def test_portainer_error_surfaces_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "access denied to resource"})

    client, _ = make_client(handler)
    with pytest.raises(PortainerError) as excinfo:
        await client.update_stack(GIT_STACK)
    await client.aclose()
    assert excinfo.value.status_code == 403
    assert "access denied" in excinfo.value.message


def test_container_is_down():
    from app.portainer import container_is_down

    assert container_is_down({"State": "exited", "Status": "Exited (1) 2 hours ago"}) is True
    assert container_is_down({"State": "dead", "Status": ""}) is True
    assert container_is_down({"State": "restarting", "Status": ""}) is True
    assert container_is_down({"State": "running", "Status": "Up 3 hours (unhealthy)"}) is True
    assert container_is_down({"State": "running", "Status": "Up 3 hours (healthy)"}) is False
    assert container_is_down({"State": "running", "Status": "Up 3 hours"}) is False


def test_extract_images():
    yaml = (
        "services:\n"
        "  web:\n"
        "    image: nginx:1.27\n"
        "  app:\n"
        "    image: 'ghcr.io/acme/app:v2'  # pinned\n"
        "  dupe:\n"
        "    image: nginx:1.27\n"
    )
    assert extract_images(yaml) == ["nginx:1.27", "ghcr.io/acme/app:v2"]
    assert extract_images("") == []


def test_normalize_stack():
    normalized = normalize_stack(
        {**COMPOSE_STACK, "Status": 1, "UpdateDate": 1751400000}, ["nginx:1.27"]
    )
    assert normalized == {
        "id": 7,
        "name": "compose-stack",
        "endpointId": 3,
        "type": "compose",
        "git": False,
        "status": "active",
        "images": ["nginx:1.27"],
        "updatedAt": 1751400000,
    }


def test_interpolates_compose_variables_in_images():
    """Stack files routinely use ${VAR} — the raw text alone can't be checked."""
    from app.portainer import stack_images

    content = (
        "services:\n"
        "  backend:\n"
        "    image: ${IMAGE_PREFIX}-backend:${IMAGE_TAG:-latest}\n"
        "  frontend:\n"
        "    image: ${IMAGE_PREFIX}-frontend:${IMAGE_TAG:-latest}\n"
        "  db:\n"
        "    image: postgres:16-alpine\n"
    )
    stack = {"Name": "app", "Env": [{"name": "IMAGE_PREFIX", "value": "ghcr.io/acme/app"}]}
    # IMAGE_TAG is unset, so its :- default applies.
    assert stack_images(stack, content, []) == [
        "ghcr.io/acme/app-backend:latest",
        "ghcr.io/acme/app-frontend:latest",
        "postgres:16-alpine",
    ]

    # Explicit tag wins over the default.
    stack_tagged = {"Name": "app", "Env": [
        {"name": "IMAGE_PREFIX", "value": "ghcr.io/acme/app"},
        {"name": "IMAGE_TAG", "value": "v2"},
    ]}
    assert stack_images(stack_tagged, content, [])[0] == "ghcr.io/acme/app-backend:v2"


def test_falls_back_to_running_images_when_variables_are_unknown():
    """Variables defined outside Portainer can't be resolved — but the stack's
    containers know exactly what they are running."""
    from app.portainer import stack_images

    content = "services:\n  app:\n    image: ${SOMETHING_EXTERNAL}:latest\n"
    stack = {"Name": "app", "Env": []}
    containers = [{"Image": "ghcr.io/acme/real-app:latest"}]
    assert stack_images(stack, content, containers) == ["ghcr.io/acme/real-app:latest"]


def test_plain_images_are_untouched():
    from app.portainer import stack_images

    content = "services:\n  web:\n    image: nginx:latest\n"
    assert stack_images({"Name": "w", "Env": []}, content, []) == ["nginx:latest"]
