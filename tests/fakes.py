"""Stand-ins shared by the tests."""

from app.config import UpdatesConfig


def update_settings(**overrides) -> UpdatesConfig:
    """Update-check settings for a test: only `latest` floats unless the test
    says otherwise, whatever the environment the tests run in."""
    return UpdatesConfig(**{"floating_tags": ["latest"], **overrides})


class FakePortainer:
    """A Portainer described by plain attributes, for anything that takes a
    PortainerClient. Fill in what the test is about; every call is recorded
    in `calls`, and a method named in `failing` raises instead of answering.

        lab = FakePortainer()
        lab.add_stack(1, "web", file="services: {web: {image: nginx:latest}}")
        lab.add_container(1, "web-1", "nginx:latest", stack="web")
    """

    def __init__(self, name: str = "lab", endpoints: dict[int, str] | None = None):
        self.instance = type("Instance", (), {"name": name})()
        self.endpoints = [{"Id": i, "Name": n} for i, n in (endpoints or {1: "local"}).items()]
        self.stacks: list[dict] = []
        self.stack_files: dict[int, str] = {}
        self.containers: dict[int, list[dict]] = {e["Id"]: [] for e in self.endpoints}
        self.container_info: dict[str, dict] = {}   # container id -> inspect
        self.image_info: dict[str, dict] = {}       # image name or id -> inspect
        # "list_endpoints" -> exception, or ("list_containers", 2) for one argument.
        self.failing: dict = {}
        self.calls: list[tuple] = []
        self.reconnected = 0

    # --- describing it ---

    def add_stack(self, stack_id: int, name: str, endpoint_id: int = 1, *,
                  file: str | None = None, **extra) -> dict:
        stack = {"Id": stack_id, "Name": name, "EndpointId": endpoint_id,
                 "Type": 2, "Status": 1, "Env": [], **extra}
        self.stacks.append(stack)
        if file is not None:
            self.stack_files[stack_id] = file
        return stack

    def add_container(self, endpoint_id: int, name: str, image: str, *,
                      stack: str | None = None, state: str = "running",
                      status: str = "Up 2 hours", **extra) -> dict:
        cid = f"{len(self.calls) + sum(map(len, self.containers.values())) + 1:012x}"
        container = {
            "Id": extra.pop("Id", cid), "Names": [f"/{name}"], "Image": image,
            "ImageID": "sha256:" + "0" * 64, "State": state, "Status": status,
            "Labels": {"com.docker.compose.project": stack} if stack else {}, **extra,
        }
        self.containers.setdefault(endpoint_id, []).append(container)
        return container

    # --- answering as PortainerClient does ---

    def _answer(self, method: str, *args):
        self.calls.append((method, *args))
        for key in ((method, *args[:1]), method):
            if key in self.failing:
                raise self.failing[key]

    async def list_stacks(self):
        self._answer("list_stacks")
        return list(self.stacks)

    async def list_endpoints(self):
        self._answer("list_endpoints")
        return list(self.endpoints)

    async def list_containers(self, endpoint_id):
        self._answer("list_containers", endpoint_id)
        return list(self.containers[endpoint_id])

    async def get_stack(self, stack_id):
        self._answer("get_stack", stack_id)
        return next(s for s in self.stacks if s["Id"] == stack_id)

    async def get_stack_file(self, stack_id):
        self._answer("get_stack_file", stack_id)
        return self.stack_files[stack_id]

    async def get_container_info(self, endpoint_id, container_id):
        self._answer("get_container_info", endpoint_id, container_id)
        return self.container_info[container_id]

    async def get_image_info(self, endpoint_id, image):
        self._answer("get_image_info", endpoint_id, image)
        return self.image_info[image]

    async def reconnect(self):
        self.reconnected += 1

    async def aclose(self):
        pass


class FakeArcaneServer:
    """An Arcane manager, as its OpenAPI document (docs/arcane-openapi-v3.2.1.json)
    describes it: /api/agents/{id}/…, X-API-Key, lists paged twenty at a time
    with {data, pagination}, errors as RFC 7807 problems. Serve it to a real
    ArcaneClient with `transport()`, so the client's own code is what runs.

        arcane = FakeArcaneServer()
        arcane.add_environment("0", "local", hostname="docker-infra")
        arcane.add_project("0", "p1", "whoami", path="/app/data/projects/whoami")
        arcane.add_container("0", "whoami-1", "traefik/whoami", project="p1")
    """

    KEY = "arc_test_key"

    def __init__(self, version: str = "v3.2.1"):
        self.version = version
        self.environments: list[dict] = []
        self.projects: dict[str, list[dict]] = {}
        self.containers: dict[str, list[dict]] = {}
        self.docker_names: dict[str, str] = {}
        # More of what a host's Docker engine says about itself (OSType, Architecture).
        self.docker_info: dict[str, dict] = {}
        self.failing: dict[str, tuple[int, str]] = {}   # path prefix -> (status, detail)
        self.requests: list[str] = []
        self.methods: set[str] = set()
        # Everything asked for that changes something: (what, id, action).
        self.actions: list[tuple] = []
        # image -> the image id a pull would now bring, when there is a newer one.
        self.newer: dict[str, str] = {}
        # project id -> what a deploy of it fails with, mid-stream.
        self.deploy_errors: dict[str, str] = {}
        # Called with (project, containers) after a deploy, to break something.
        self.after_deploy = None
        # A deploy stream that stops without saying it is done.
        self.cut_streams = False
        # What cleaning up would find, per environment.
        self.networks: dict[str, list[dict]] = {}
        self.dangling: dict[str, list[str]] = {}
        # Named images and volumes on each host (add_image, add_volume).
        self.images: dict[str, list[dict]] = {}
        self.volumes: dict[str, list[dict]] = {}
        self.bodies: list[tuple[str, dict]] = []
        # Images looked at one by one: (environment, id or name).
        self.inspected: list[tuple[str, str]] = []
        self.page_sizes: list[int] = []

    def add_environment(self, env_id: str, name: str, *, hostname: str | None = None, **extra):
        env = {"id": env_id, "name": name, "status": "online", "enabled": True,
               "apiUrl": "http://x", **extra}
        if hostname is not None:
            env["agentHost"] = {"hostname": hostname}
        self.environments.append(env)
        self.projects.setdefault(env_id, [])
        self.containers.setdefault(env_id, [])
        return env

    def add_project(self, env_id: str, project_id: str, name: str, *, path: str,
                    images: tuple[str, ...] = (), **extra) -> dict:
        project = {
            "id": project_id, "name": name, "path": path, "status": "stopped",
            "createdAt": "2026-11-01T10:00:00Z", "updatedAt": "2026-11-20T10:00:00Z",
            "isArchived": False, "runningCount": 0, "serviceCount": len(images),
            "tags": [], "services": [{"name": f"s{n}", "image": i, "command": [], "entrypoint": [],
                                      "environment": {"DB_PASSWORD": "hunter2-in-compose"}}
                                     for n, i in enumerate(images)],
            # What a real listing carries and Restruo must never keep.
            "composeContent": "services: {db: {environment: {POSTGRES_PASSWORD: hunter2-in-compose}}}",
            "envContent": "SECRET_TOKEN=hunter2-in-env\n",
            "runtimeServices": [],
            **extra,
        }
        self.projects.setdefault(env_id, []).append(project)
        return project

    def add_container(self, env_id: str, name: str, image: str, *, project: str | None = None,
                      working_dir: str | None = None, state: str = "running",
                      status: str = "Up 2 hours", update: dict | None = None, **extra) -> dict:
        number = sum(map(len, self.containers.values())) + 1
        labels = {"maintainer": "someone", "secret.label": "hunter2-in-label"}
        owner = next((p for p in self.projects.get(env_id, []) if p["id"] == project), None)
        if owner is not None:
            labels["com.docker.compose.project"] = owner["name"]
            labels["com.docker.compose.project.working_dir"] = owner["path"]
        if working_dir is not None:
            labels["com.docker.compose.project"] = extra.pop("compose_project", name.rsplit("-", 1)[0])
            labels["com.docker.compose.project.working_dir"] = working_dir
        container = {
            "id": extra.pop("id", f"{number:012x}"), "names": [f"/{name}"], "image": image,
            "imageId": "sha256:" + f"{number:064x}", "state": state, "status": status,
            "labels": labels, "created": 1, "command": "", "autoUpdateEnabled": False,
            "hostConfig": {}, "mounts": [], "networkSettings": {"networks": {}}, "ports": [],
            **({"updateInfo": update} if update is not None else {}), **extra,
        }
        if owner is not None:
            owner["runtimeServices"].append(
                {"containerId": container["id"], "containerName": name, "image": image,
                 "name": name, "status": state})
        self.containers.setdefault(env_id, []).append(container)
        return container

    def add_image(self, env_id: str, *tags: str, id: str | None = None, size: int = 1000,
                  **extra) -> dict:
        """A named image. It is in use when a container's imageId is its id;
        `refuse=True` makes Docker refuse to delete it all the same."""
        number = sum(map(len, self.images.values())) + 1
        image = {"id": id or "sha256:" + f"{number:x}".rjust(64, "e"), "repoTags": list(tags),
                 "repoDigests": [], "size": size, **extra}
        self.images.setdefault(env_id, []).append(image)
        return image

    def add_volume(self, env_id: str, name: str, *, project: str | None = None,
                   size: int = 5000, anonymous: bool = False, **extra) -> dict:
        """A volume, labelled as compose labels the ones it creates when
        `project` is given, and as Docker labels one it made up a name for
        when `anonymous`. It is in use when a container mounts it."""
        labels = {"com.docker.compose.project": project,
                  "com.docker.compose.volume": name} if project else {}
        if anonymous:
            labels["com.docker.volume.anonymous"] = ""
        volume = {"name": name, "driver": "local", "scope": "local", "labels": labels,
                  "size": size, **extra}
        self.volumes.setdefault(env_id, []).append(volume)
        return volume

    def _image_in_use(self, env_id: str, image: dict) -> bool:
        return any(c.get("imageId") == image["id"] for c in self.containers[env_id])

    def _volume_in_use(self, env_id: str, volume: dict) -> bool:
        return any(m.get("name") == volume["name"]
                   for c in self.containers[env_id] for m in c.get("mounts") or [])

    # --- answering as Arcane does ---

    def transport(self):
        import httpx
        return httpx.MockTransport(self._handle)

    def _handle(self, request):
        import httpx
        path = request.url.path
        self.requests.append(path)
        self.methods.add(request.method)
        problem = lambda status, title, detail: httpx.Response(  # noqa: E731
            status, json={"title": title, "status": status, "detail": detail},
            headers={"content-type": "application/problem+json"})
        if not path.startswith("/api/"):
            return httpx.Response(200, text="<html>the web app</html>")
        path = path[len("/api"):]
        if path == "/app/version":
            return httpx.Response(200, json={"currentVersion": self.version,
                                             "displayVersion": self.version})
        if request.headers.get("X-API-Key") != self.KEY:
            return problem(401, "Unauthorized", "Unauthorized: valid authentication required")
        for prefix, (code, detail) in self.failing.items():
            if path.startswith(prefix):
                return problem(code, "Error", detail)

        def page(items):
            start = int(request.url.params.get("start", 0))
            limit = int(request.url.params.get("limit", 20))
            self.page_sizes.append(limit)
            chunk = items[start:start + limit]
            return httpx.Response(200, json={"success": True, "data": chunk, "pagination": {
                "currentPage": start // limit + 1, "itemsPerPage": limit,
                "totalItems": len(items), "totalPages": -(-len(items) // limit) or 1,
                "hasNextPage": start + limit < len(items)}})

        if path == "/agents":
            return page(self.environments)
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "agents":
            env_id, what = parts[1], "/".join(parts[2:])
            if env_id not in self.projects:
                return problem(404, "Not Found", "environment not found")
            if what == "projects":
                return page(self.projects[env_id])
            if what == "containers":
                return page(self.containers[env_id])
            if what == "system/docker/info":
                return httpx.Response(200, json={"Name": self.docker_names.get(env_id, ""),
                                                 "ID": "engine",
                                                 **self.docker_info.get(env_id, {})})
            if what == "networks":
                return page(self.networks.get(env_id, []))
            if parts[2] == "images" and len(parts) >= 4 and request.method == "GET" \
                    and parts[3] not in ("updates", "counts", "builds", "patches", "search"):
                # Inspect, by id or by any of its names.
                ref = "/".join(parts[3:])
                image = next((i for i in self.images.get(env_id, [])
                              if ref == i["id"] or ref in i["repoTags"]), None)
                if image is None:
                    return problem(404, "Not Found", f"No such image: {ref}")
                self.inspected.append((env_id, ref))
                return httpx.Response(200, json={"success": True, "data": {
                    "id": image["id"], "repoTags": image["repoTags"],
                    "repoDigests": image["repoDigests"], "os": image.get("os", "linux"),
                    "architecture": image.get("architecture", "amd64"), "size": image["size"]}})
            if what == "images" and request.method == "GET":
                return page([{**i, "inUse": self._image_in_use(env_id, i)}
                             for i in self.images.get(env_id, [])])
            if what == "volumes" and request.method == "GET":
                return page([{**v, "inUse": self._volume_in_use(env_id, v)}
                             for v in self.volumes.get(env_id, [])])
            if what == "system/df":
                return httpx.Response(200, json={"success": True, "data": {
                    "unusedImagesBytes": sum(i["size"] for i in self.images.get(env_id, [])
                                             if not self._image_in_use(env_id, i)),
                    "unusedVolumesBytes": sum(v["size"] for v in self.volumes.get(env_id, [])
                                              if not self._volume_in_use(env_id, v)),
                    "buildCacheBytes": 0, "stoppedContainersBytes": 0}})
            if request.method == "DELETE" and parts[2] in ("images", "volumes") and len(parts) >= 4:
                # As Docker does it: one name at a time, and not if a
                # container — running or stopped — still uses the thing.
                kind, name = parts[2][:-1], "/".join(parts[3:])
                self.actions.append((kind, name, "delete"))
                if request.url.params.get("force") not in (None, "false"):
                    return problem(500, "Error", "Restruo must never force a removal")
                if kind == "image":
                    listed = self.images.get(env_id, [])
                    thing = next((i for i in listed if name in i["repoTags"]), None)
                    if thing is None:
                        # By id, Docker refuses an image with several names
                        # unless forced — which is why it is not asked by id.
                        by_id = any(i["id"] == name for i in listed)
                        return problem(409, "Conflict", "must be forced") if by_id \
                            else problem(404, "Not Found", "no such image")
                    if self._image_in_use(env_id, thing) or thing.get("refuse"):
                        return problem(409, "Conflict", "a container is using its referenced image")
                    thing["repoTags"].remove(name)
                    if not thing["repoTags"]:
                        listed.remove(thing)
                else:
                    listed = self.volumes.get(env_id, [])
                    thing = next((v for v in listed if v["name"] == name), None)
                    if thing is None:
                        return problem(404, "Not Found", "no such volume")
                    if self._volume_in_use(env_id, thing) or thing.get("refuse"):
                        return problem(409, "Conflict", "volume is in use")
                    listed.remove(thing)
                return httpx.Response(200, json={"success": True, "data": {"message": "removed"}})
            if request.method == "DELETE" and parts[2] == "networks":
                self.actions.append(("network", parts[3], "delete"))
                listed = self.networks.get(env_id, [])
                network = next((n for n in listed if n["id"] == parts[3]), None)
                if network is None:
                    return problem(404, "Not Found", "network not found")
                if network.get("stuck"):
                    return problem(409, "Conflict", "network has active endpoints")
                listed.remove(network)
                return httpx.Response(200, json={"success": True, "data": {"message": "removed"}})
            if request.method == "POST" and parts[2:] in (["images", "prune"], ["volumes", "prune"],
                                                          ["networks", "prune"], ["system", "prune"]):
                import json as jsonlib
                body = jsonlib.loads(request.content or b"{}")
                self.bodies.append((what, body))
                self.actions.append((parts[2], env_id, "prune"))
                if parts[2] == "images" and body == {"dangling": True}:
                    gone = list(self.dangling.pop(env_id, []))
                    return httpx.Response(200, json={"success": True, "data": {
                        "imagesDeleted": gone, "spaceReclaimed": 1000 * len(gone)}})
                # Every other prune takes what a stopped stack or a stopped
                # container still needs, and none can be told not to.
                return problem(500, "Error", "Restruo must only ever prune untagged images: "
                                             f"{what} {body}")
            if request.method == "POST":
                return self._act(env_id, parts[2:], request, problem)
        return problem(404, "Not Found", f"no route {path}")

    # --- doing as Arcane does ---

    def _project_containers(self, env_id: str, project: dict) -> list[dict]:
        return [c for c in self.containers[env_id]
                if c["labels"].get("com.docker.compose.project.working_dir") == project["path"]]

    def _replace(self, env_id: str, container: dict) -> dict:
        """What a recreate does: same name, new id, the newer image."""
        fresh = dict(container, id=("f" + container["id"])[:len(container["id"])],
                     imageId=self.newer.get(container["image"], container["imageId"]),
                     state="running", status="Up 1 second")
        self.containers[env_id][self.containers[env_id].index(container)] = fresh
        return fresh

    def _act(self, env_id, parts, request, problem):
        import httpx
        import json as jsonlib
        action = request.url.params.get("action", "")
        message = lambda text: httpx.Response(200, json={  # noqa: E731
            "success": True, "data": {"message": text, "activityId": "act-1"}})
        if parts[0] == "updater" and parts[-1] == "check":
            self.actions.append(("check", parts[2], ""))
            return httpx.Response(200, json={"success": True, "data": {}})
        if parts[0] == "containers":
            container = next((c for c in self.containers[env_id] if c["id"] == parts[1]), None)
            if container is None:
                return problem(404, "Not Found", f"No such container: {parts[1]}")
            if parts[2:] == ["update"]:
                self.actions.append(("container", container["id"], "update"))
                changed = container["image"] in self.newer
                if changed:
                    self._replace(env_id, container)
                return httpx.Response(200, json={"success": True, "data": {
                    "success": True, "checked": 1, "updated": int(changed), "items": [{
                        "resourceId": container["id"], "resourceType": "container",
                        "status": "updated" if changed else "skipped",
                        "error": "" if changed else "image digest unchanged after pull",
                        "updateApplied": changed}]}})
            self.actions.append(("container", container["id"], action))
            running = action in ("start", "restart")
            container.update(state="running" if running else "exited",
                             status="Up 1 second" if running else "Exited (0) 1 second ago")
            return message(f"Container {action}ed successfully")
        if parts[0] == "projects":
            project = next((p for p in self.projects[env_id] if p["id"] == parts[1]), None)
            own = self._project_containers(env_id, project) if project else []
            if parts[2:] == ["deploy"]:
                self.actions.append(("project", parts[1], action))
                lines = [{"type": "activity", "activityId": "act-1"}]
                if project is None:
                    lines.append({"error": "project not found"})
                elif parts[1] in self.deploy_errors:
                    lines.append({"log": "Pulling"})
                    lines.append({"error": self.deploy_errors[parts[1]]})
                else:
                    if action in ("redeploy", "pull"):
                        lines.append({"log": "Pulling from registry"})
                    if action == "up" and not own:
                        for n, service in enumerate(project["services"]):
                            self.add_container(env_id, f"{project['name']}-s{n}-1", service["image"],
                                               project=project["id"])
                    elif action == "up":
                        for c in own:
                            c.update(state="running", status="Up 1 second")
                    elif action == "redeploy":
                        for c in own:
                            if c["image"] in self.newer:
                                self._replace(env_id, c)
                    if self.after_deploy and action != "pull":
                        self.after_deploy(project, self._project_containers(env_id, project))
                    if not self.cut_streams:
                        lines.append({"done": True})
                return httpx.Response(
                    200, content="\n".join(jsonlib.dumps(line) for line in lines) + "\n",
                    headers={"content-type": "application/x-json-stream"})
            if project is None:
                return problem(400, "Bad Request", f"Failed to {action} project: project not found")
            self.actions.append(("project", parts[1], action))
            if action == "down":
                for c in own:
                    self.containers[env_id].remove(c)
                project["runtimeServices"] = []
                return message("Project brought down successfully")
            return message(f"Project {action}ed successfully")
        return problem(404, "Not Found", "no such action")

    def client(self, key: str | None = None, base_url: str = "http://arcane.test:3552"):
        from app.arcane import ArcaneClient
        from app.instances import InstanceRecord
        record = InstanceRecord(id=9, name="Arcane", type="arcane", base_url=base_url,
                                auth_type="api_key", api_key=key or self.KEY)
        return ArcaneClient(record, transport=self.transport())
