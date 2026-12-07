"""Restruo — one dashboard over several Docker managers.

This module is the HTTP surface and the wiring. A route parses the request,
calls one function and shapes the response; what the buttons do lives in
actions.py, what may run at once in operations.py, and who may ask in auth.py.
What a manager is asked, whichever kind it is, is in backends.py.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

from . import auth, timing
from .actions import Actions
from .arcane_actions import ArcaneActions
from .auth import SESSION_COOKIE, SESSION_TTL_SECONDS, LoginLimiter, SessionManager, require_auth
from .backends import backend_for, client_for, kind_of
from .cleanup import claims_for_instance
from .config import AppConfig, load_config
from .consolidate import consolidate
from .errors import Refused, UpstreamFailed, describe
from .expected import MAX_NAME_LENGTH, ExpectedStopped
from .gather import Gatherer
from .handsoff import HandsOff
from .helper_runner import default_helper_image
from .instances import ClientManager, InstanceRecord, InstanceStore, destination
from .managed import MAX_URL_LENGTH, ManagedApps
from .notifiers import EmailNotifier, UpdateEvent, build_notifiers, compose_body
from .operations import Job, Operations
from .ownership import ARCANE, PORTAINER, PROJECT_LABEL, SWARM_STACK_LABEL, Ownership
from .registry import RegistryClient
from .updates import UpdateChecker

logger = logging.getLogger("restruo")


def _configure_logging() -> None:
    """Uvicorn sets up its own loggers and nothing else, so the app's INFO
    lines — the operation log, "Emailed N updates", the instance import —
    went nowhere. Give the app's logger a handler of its own, once. The level
    is INFO until the lifespan has read the configured one."""
    root = logging.getLogger("restruo")
    if root.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    root.propagate = False


_configure_logging()

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


@asynccontextmanager
async def lifespan(app: FastAPI):
    config: AppConfig = getattr(app.state, "config", None) or load_config()
    app.state.config = config
    logger.setLevel(config.log_level)

    store: InstanceStore = getattr(app.state, "store", None) or InstanceStore(config.data_path)
    app.state.store = store
    if not store.exists and config.instances:
        # One-time import of instances defined in config.yaml.
        await store.seed(
            [
                {
                    "name": i.name,
                    "type": i.type,
                    "base_url": i.base_url,
                    "verify_tls": i.verify_tls,
                    "auth_type": "api_key",
                    "api_key": i.api_key,
                }
                for i in config.instances
            ]
        )
        logger.info("Imported %d instance(s) from config.yaml", len(config.instances))

    manager = ClientManager(store)
    await manager.refresh()
    app.state.manager = manager
    app.state.sessions = SessionManager(
        store.path.parent / "session_secret", config.ui.auth.password
    )
    app.state.limiter = LoginLimiter()
    # Who deployed what: each manager's usual directory, what the
    # configuration adds, and what an Arcane instance reports as it is read.
    # …and the applications that create and run their own containers, which
    # no manager deployed and nothing but the application may change. The
    # file beside the instance list adds to what is built in.
    app.state.managed = ManagedApps(store.path.parent / "app_managed.json")
    app.state.owners = Ownership(apps=app.state.managed)
    for owner, paths in config.ownership.paths.items():
        for path in paths:
            app.state.owners.learn(owner, path)
    app.state.gatherer = Gatherer()
    # Containers someone has said are meant to sit stopped, kept beside the
    # instance list.
    app.state.expected = ExpectedStopped(store.path.parent / "expected_stopped.json")
    # …and the stacks and containers someone has said are not to be changed
    # from here at all.
    app.state.hands_off = HandsOff(store.path.parent / "hands_off.json")

    app.state.registry = RegistryClient(credentials={
        host: (creds.split(":", 1)[0], creds.split(":", 1)[1])
        for host, creds in config.updates.registry_auth.items()
    })
    app.state.checker = UpdateChecker(
        manager.items,
        app.state.registry,
        config.updates,
        notifiers=build_notifiers(config),
        state_path=store.path.parent / "notified.json",
        owners=app.state.owners,
        expected=app.state.expected,
        hands_off=app.state.hands_off,
    )
    # What is running right now, and the jobs that outlived their request.
    app.state.ops = Operations()
    # What a button does, by the kind of manager it goes through.
    app.state.actions = {
        PORTAINER: Actions(
            app.state.ops,
            app.state.checker,
            helper_image=config.helper_image or default_helper_image(config.version),
            owners=app.state.owners,
        ),
        ARCANE: ArcaneActions(app.state.ops, app.state.checker, owners=app.state.owners),
    }
    checker_task = None
    if config.updates.enabled:
        checker_task = asyncio.create_task(app.state.checker.run_periodic())
    logger.info("Managing %d instance(s)", len(store.list()))
    yield
    if checker_task:
        checker_task.cancel()
        try:
            await checker_task
        except (asyncio.CancelledError, Exception):
            pass
    await app.state.gatherer.aclose()
    await manager.aclose()
    await app.state.registry.aclose()


# No generated API docs: the API is documented in the README, and the
# OpenAPI routes would be three more public pages describing every endpoint.
app = FastAPI(title="Restruo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def validation_error_without_the_input(request: Request, exc: RequestValidationError):
    """FastAPI's default 422 quotes the offending input back — which, for a
    login or an instance form, is a password or an API key. Say what was
    wrong with it, never what it was."""
    errors = [
        {"loc": e.get("loc"), "msg": e.get("msg"), "type": e.get("type")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Refused)
async def refused(request: Request, exc: Refused):
    """An action that was not attempted, answered the way FastAPI answers an
    HTTPException: the reason in `detail`."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.middleware("http")
async def response_headers(request: Request, call_next):
    """Live state must never be served from a browser cache — a stale
    'unreachable' would outlive the outage that caused it. And the dashboard
    must not be framed: "same-site" ignores the port, so any other web UI on
    the same host could otherwise embed it with the session cookie attached."""
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


class LoginRequest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    username: str
    password: str


@app.post("/api/login")
async def login(request: Request, body: LoginRequest):
    if request.app.state.config.ui.auth.enabled:
        if not auth.check_login(request, body.username, body.password):
            await asyncio.sleep(1)
            raise HTTPException(status_code=401, detail="Wrong username or password.")
    response = JSONResponse({"ok": True})
    response.set_cookie(
        SESSION_COOKIE,
        request.app.state.sessions.issue(),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=auth.is_https(request),
    )
    return response


@app.post("/api/logout")
async def logout(request: Request):
    if auth.session_valid(request):
        auth.require_csrf_header(request)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE)
    return response


def _manager(request: Request) -> ClientManager:
    return request.app.state.manager


def _get_client(request: Request, iid: int):
    """The client an action goes through."""
    client = _manager(request).get(iid)
    if client is None:
        raise HTTPException(status_code=404, detail=f"No instance with id {iid}")
    backend = backend_for(client)
    if not backend.can_act:
        raise Refused(
            f"“{backend.name}” is an {backend.label} instance, which Restruo reads but "
            f"does not act through. Make the change in {backend.label}."
        )
    return client


def _actions(request: Request, client):
    """What a button does, for this client's kind of manager: actions.py for
    a Portainer, arcane_actions.py for an Arcane. Both answer to the same
    names."""
    return request.app.state.actions[kind_of(client)]


def _audit(request: Request, what: str, *args) -> None:
    """One line per change made through the API, with where it came from.
    Failed logins were already logged; the things a login lets you do were not."""
    logger.info("[%s] " + what, auth.client_addr(request), *args)


def _result_response(result: dict) -> JSONResponse:
    """Every action answers with the same body; the status says how it went."""
    return JSONResponse(status_code=200 if result.get("ok") else 502, content=result)


def _job_response(job: Job) -> JSONResponse:
    """The result when the work was quick, otherwise an id to ask about."""
    if not job.done:
        return JSONResponse(status_code=202, content={
            "ok": None, "jobId": job.id,
            "message": "Still deploying — Restruo keeps watching it.",
        })
    return _result_response(job.result or {"ok": False, "message": "No result recorded."})


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# --- instance management ----------------------------------------------------


class InstanceInput(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    type: str = "portainer"
    baseUrl: str
    verifyTls: bool = True
    authType: str = "api_key"
    apiKey: str | None = None
    username: str | None = None
    password: str | None = None

    def to_fields(self) -> dict:
        return {
            "name": self.name,
            "type": self.type,
            "base_url": self.baseUrl,
            "verify_tls": self.verifyTls,
            "auth_type": self.authType,
            "api_key": self.apiKey,
            "username": self.username,
            "password": self.password,
        }


async def _probe_record(record: InstanceRecord) -> dict:
    """Try the record's address and credentials, as the manager it says it is."""
    client = client_for(record)
    try:
        return await backend_for(client).probe()
    finally:
        await client.aclose()


@app.get("/api/instances", dependencies=[Depends(require_auth)])
async def list_instances(request: Request):
    async def probe(iid: int, client) -> dict:
        record = request.app.state.store.get(iid)
        entry = {**record.public(), "reachable": True, "error": None}
        try:
            # The settings page is not held up by one that is switched off.
            answer = await asyncio.wait_for(
                backend_for(client).probe(), timing.INSTANCE_WAIT_SECONDS)
        except asyncio.TimeoutError:
            answer = {"ok": False,
                      "error": f"No answer within {timing.INSTANCE_WAIT_SECONDS:g} s."}
        if answer.get("version"):
            entry["version"] = answer["version"]
        if answer.get("warning"):
            entry["warning"] = answer["warning"]
        if not answer["ok"]:
            entry.update(reachable=False, error=answer["error"])
            logger.warning("Instance %r unreachable: %s", record.name, answer["error"])
            await client.reconnect()
        return entry

    return await asyncio.gather(
        *(probe(iid, client) for iid, client in _manager(request).items())
    )


@app.post("/api/instances", dependencies=[Depends(require_auth)])
async def add_instance(request: Request, body: InstanceInput):
    store: InstanceStore = request.app.state.store
    try:
        record = await store.add(body.to_fields())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _audit(request, "added instance %r (%s)", record.name, destination(record.base_url))
    await _manager(request).refresh()
    return record.public()


@app.put("/api/instances/{iid}", dependencies=[Depends(require_auth)])
async def edit_instance(request: Request, iid: int, body: InstanceInput):
    store: InstanceStore = request.app.state.store
    try:
        record = await store.update(iid, body.to_fields())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if record is None:
        raise HTTPException(status_code=404, detail=f"No instance with id {iid}")
    _audit(request, "edited instance %r (%s)", record.name, destination(record.base_url))
    await _manager(request).refresh()
    return record.public()


class MoveInput(BaseModel):
    direction: str


@app.post("/api/instances/{iid}/move", dependencies=[Depends(require_auth)])
async def move_instance(request: Request, iid: int, body: MoveInput):
    """Reorder an instance. Stored order drives the dashboard and this list."""
    if body.direction not in ("up", "down"):
        raise HTTPException(status_code=422, detail="direction must be 'up' or 'down'")
    store: InstanceStore = request.app.state.store
    if store.get(iid) is None:
        raise HTTPException(status_code=404, detail=f"No instance with id {iid}")
    # No client rebuild needed: the manager reads store order on every call, so
    # sessions and CSRF tokens survive a reorder.
    await store.move(iid, body.direction)
    return [r.public() for r in store.list()]


@app.delete("/api/instances/{iid}", dependencies=[Depends(require_auth)])
async def delete_instance(request: Request, iid: int):
    if not await request.app.state.store.delete(iid):
        raise HTTPException(status_code=404, detail=f"No instance with id {iid}")
    _audit(request, "deleted instance %d", iid)
    await _manager(request).refresh()
    return {"ok": True}


@app.post("/api/instances/test", dependencies=[Depends(require_auth)])
async def test_instance(request: Request, body: InstanceInput, id: int | None = None):
    """Test a connection with form values. When editing (id given) and the
    secret field was left blank, the stored secret is used."""
    fields = body.to_fields()
    if id is not None:
        existing = request.app.state.store.get(id)
        if existing:
            reusing = (fields["auth_type"] == "api_key" and not fields["api_key"]) or \
                (fields["auth_type"] == "credentials" and not fields["password"])
            if reusing and fields["type"] != existing.type:
                return {"ok": False, "endpoints": 0,
                        "error": "The kind of manager changed — enter its API key to test it."}
            if reusing and destination(fields["base_url"]) != destination(existing.base_url):
                # A stored secret is only ever sent to the address it was
                # saved for. Anything else would let a request that names a
                # new URL collect the credential from the server.
                return {"ok": False, "endpoints": 0,
                        "error": "The address changed — enter the API key or "
                                 "password again to test it there."}
            if fields["auth_type"] == "api_key" and not fields["api_key"]:
                fields["api_key"] = existing.api_key
            if fields["auth_type"] == "credentials" and not fields["password"]:
                fields["password"] = existing.password
    try:
        record = InstanceRecord.model_validate({**fields, "id": 0})
    except ValueError as exc:
        # Not a failure to report but the form's own mistake, in pydantic's words.
        return {"ok": False, "error": str(exc), "endpoints": 0}
    return await _probe_record(record)


# --- stacks -------------------------------------------------------------------


@app.get("/api/stacks", dependencies=[Depends(require_auth)])
async def list_all_stacks(request: Request):
    """Every instance's section. Each is asked at once and none is waited for
    long (gather.py); what two managers both see is then shown once, under
    its owner (consolidate.py), what is marked hands off loses its buttons
    (handsoff.py), and a container marked as meant to be stopped is not
    called down for being so (expected.py)."""
    state = request.app.state
    sections = await state.gatherer.sections(
        [(iid, backend_for(client)) for iid, client in _manager(request).items()]
    )
    shown = state.hands_off.apply(consolidate(sections, state.owners), state.managed)
    return state.expected.apply(shown)


# --- containers meant to sit stopped -------------------------------------------


class ExpectedStoppedInput(BaseModel):
    # The host by its own name, as every row carries it, and the container by
    # name: an id would not survive the container being recreated.
    host: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    expected: bool


@app.get("/api/expected-stopped", dependencies=[Depends(require_auth)])
async def list_expected_stopped(request: Request):
    return request.app.state.expected.list()


@app.post("/api/expected-stopped", dependencies=[Depends(require_auth)])
async def set_expected_stopped(request: Request, body: ExpectedStoppedInput):
    """Mark a container as meant to sit stopped, or take the mark away. It
    changes how the container is shown and nothing on the host."""
    marks: ExpectedStopped = request.app.state.expected
    try:
        await marks.set(body.host, body.name, body.expected)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save that: {describe(exc)}")
    _audit(request, "%s container %r on host %r as expected to be stopped",
           "marked" if body.expected else "unmarked", body.name.strip(), body.host.strip())
    return marks.list()


# --- applications that manage their own containers -----------------------------


class ManagedUrlInput(BaseModel):
    app: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    host: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    # Blank forgets the address.
    url: str = Field(default="", max_length=MAX_URL_LENGTH)


@app.get("/api/managed-apps", dependencies=[Depends(require_auth)])
async def list_managed_apps(request: Request):
    """The applications whose containers are theirs alone to change, and
    where each one's own page is, host by host (managed.py)."""
    return request.app.state.managed.list()


@app.post("/api/managed-apps/url", dependencies=[Depends(require_auth)])
async def set_managed_app_url(request: Request, body: ManagedUrlInput):
    """Say where an application's own interface is on one host, for the
    link its rows carry in place of buttons. Nothing on the host changes."""
    managed: ManagedApps = request.app.state.managed
    try:
        await managed.set_url(body.app, body.host, body.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save that: {describe(exc)}")
    _audit(request, "set where %r is managed on host %r", body.app.strip(), body.host.strip())
    return managed.list()


# --- what is not to be changed from here ---------------------------------------


class HandsOffInput(BaseModel):
    host: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    kind: str = Field(pattern="^(stack|container)$")
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    on: bool
    # The application it is really managed in, if one of managed.py's.
    app: str = Field(default="", max_length=MAX_NAME_LENGTH)


@app.get("/api/hands-off", dependencies=[Depends(require_auth)])
async def list_hands_off(request: Request):
    return request.app.state.hands_off.list()


@app.post("/api/hands-off", dependencies=[Depends(require_auth)])
async def set_hands_off(request: Request, body: HandsOffInput):
    """Mark a stack or a container as not to be changed from here, or take
    the mark away. Nothing on the host changes either way."""
    marks: HandsOff = request.app.state.hands_off
    if body.on and body.app.strip() and request.app.state.managed.get(body.app) is None:
        raise HTTPException(status_code=422, detail="No such application.")
    try:
        await marks.set(body.host, body.kind, body.name, body.on, body.app)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save that: {describe(exc)}")
    _audit(request, "%s %s %r on host %r as hands off", "marked" if body.on else "unmarked",
           body.kind, body.name.strip(), body.host.strip())
    return marks.list()


def _where(target):
    """The environment an action's target is on, whichever manager's it is:
    a Portainer stack is a dict, everything else says so by one name or the other."""
    if isinstance(target, dict):
        return target.get("EndpointId")
    return getattr(target, "environment_id", None) or getattr(target, "endpoint_id", None)


async def _refuse_hands_off(request: Request, client, target, kind: str, name: str, verb: str,
                            labels: dict | None = None) -> None:
    """Refuse to change what is marked hands off (handsoff.py), whatever the
    page sent: a marked stack, a marked container, or a container of a
    marked stack. Which machine the target is on is only asked when
    something of that name is marked at all — and when it cannot then be
    told, the answer is no."""
    marks: HandsOff = request.app.state.hands_off
    wanted = [(kind, name)]
    project = (labels or {}).get(PROJECT_LABEL) or (labels or {}).get(SWARM_STACK_LABEL)
    if kind == "container" and project:
        wanted.append(("stack", project))
    wanted = [(k, n) for k, n in wanted if marks.named(k, n)]
    if not wanted:
        return
    try:
        host = await backend_for(client).host_of(_where(target))
    except Exception as exc:
        logger.info("Could not tell which host %r is on: %s", name, describe(exc))
        host = ""
    for marked_kind, marked_name in wanted:
        if host and not marks.marked(host, marked_kind, marked_name):
            continue
        _audit(request, "refused to %s %s %r: marked hands off", verb, kind, name)
        whose = "It" if (marked_kind, marked_name) == (kind, name) else f"Its stack “{marked_name}”"
        on = f"is marked as hands off on {host}" if host else \
            "may be the one marked as hands off — which machine this is could not be told just now"
        raise Refused(f"“{name}” is not changed from here. {whose} {on}. "
                      "Untick “Hands off” under ⋯ first if this is meant.")


# --- actions --------------------------------------------------------------------


# Ids arrive as text. Portainer's are numbers and Arcane's are not, and an
# Arcane project is only unique on its host, so `endpointId` comes with every
# row; each kind's actions make of them what they need.


@app.post("/api/instances/{iid}/stacks/{sid}/update", dependencies=[Depends(require_auth)])
async def update_stack(request: Request, iid: int, sid: str, endpointId: str | None = None):
    client = _get_client(request, iid)
    acts = _actions(request, client)
    stack = await acts.find_stack(client, sid, endpointId)
    await _refuse_hands_off(request, client, stack, "stack", acts.label(stack), "update")
    _audit(request, "update stack %r on instance %d", acts.label(stack), iid)
    return _job_response(await acts.update_stack(client, iid, stack))


async def _set_stack_state(request: Request, iid: int, sid: str, endpoint_id, action: str):
    client = _get_client(request, iid)
    acts = _actions(request, client)
    stack = await acts.find_stack(client, sid, endpoint_id)
    await _refuse_hands_off(request, client, stack, "stack", acts.label(stack), action)
    _audit(request, "%s stack %r on instance %d", action, acts.label(stack), iid)
    return _result_response(
        await acts.set_stack_state(client, iid, stack, running=action == "start")
    )


@app.post("/api/instances/{iid}/stacks/{sid}/start", dependencies=[Depends(require_auth)])
async def start_stack(request: Request, iid: int, sid: str, endpointId: str | None = None):
    return await _set_stack_state(request, iid, sid, endpointId, "start")


@app.post("/api/instances/{iid}/stacks/{sid}/stop", dependencies=[Depends(require_auth)])
async def stop_stack(request: Request, iid: int, sid: str, endpointId: str | None = None):
    return await _set_stack_state(request, iid, sid, endpointId, "stop")


@app.post("/api/instances/{iid}/containers/{cid}/update", dependencies=[Depends(require_auth)])
async def update_container(request: Request, iid: int, cid: str, endpointId: str):
    """Repull + recreate a standalone container. `endpointId` is required:
    container ids are unique per host, and cloned hosts share them, so a
    bare id can name several containers on several machines."""
    client = _get_client(request, iid)
    acts = _actions(request, client)
    target = await acts.find_container(client, cid, endpointId)
    await _refuse_hands_off(request, client, target, "container", target.name, "update",
                            target.labels)
    _audit(request, "update container %r (%s) on instance %d env %s",
           target.name, target.image, iid, endpointId)
    return _job_response(await acts.update_container(client, iid, target))


async def _set_container_state(
    request: Request, iid: int, cid: str, endpoint_id: str, action: str
):
    client = _get_client(request, iid)
    acts = _actions(request, client)
    target = await acts.find_container(client, cid, endpoint_id)
    await _refuse_hands_off(request, client, target, "container", target.name, action,
                            target.labels)
    _audit(request, "%s container %r on instance %d env %s",
           action, target.name, iid, endpoint_id)
    return _result_response(
        await acts.set_container_state(client, iid, target, running=action == "start")
    )


@app.post("/api/instances/{iid}/containers/{cid}/start", dependencies=[Depends(require_auth)])
async def start_container(request: Request, iid: int, cid: str, endpointId: str):
    return await _set_container_state(request, iid, cid, endpointId, "start")


@app.post("/api/instances/{iid}/containers/{cid}/stop", dependencies=[Depends(require_auth)])
async def stop_container(request: Request, iid: int, cid: str, endpointId: str):
    return await _set_container_state(request, iid, cid, endpointId, "stop")


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_auth)])
async def get_job(request: Request, job_id: str):
    job = request.app.state.ops.job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job — it may have expired.")
    return {"done": job.done, "result": job.result}


class PruneRequest(BaseModel):
    images: bool = True
    # The thorough two. Neither takes what a stack that still exists uses,
    # running or not, and `volumes` means the unnamed ones only: a volume
    # somebody named is never removed (cleanup.py).
    allImages: bool = False
    networks: bool = True
    volumes: bool = False


@app.post("/api/instances/{iid}/prune", dependencies=[Depends(require_auth)])
async def prune_instance(request: Request, iid: int, body: PruneRequest):
    """Remove unused Docker leftovers on every environment of one instance."""
    client = _get_client(request, iid)
    claims = None
    if body.allImages or body.volumes:
        # A host can be seen by several managers, and a stack stopped in any
        # of them keeps its images and volumes. So every instance is read
        # first; if one cannot be, this is refused rather than guessed.
        sections = await request.app.state.gatherer.sections(
            [(i, backend_for(c)) for i, c in _manager(request).items()]
        )
        claims = claims_for_instance(sections, iid, request.app.state.managed)
    _audit(request, "prune instance %d (images=%s all=%s networks=%s volumes=%s)",
           iid, body.images, body.allImages, body.networks, body.volumes)
    return await _actions(request, client).prune(
        client, iid, images=body.images or body.allImages, all_images=body.allImages,
        networks=body.networks, volumes=body.volumes, claims=claims,
    )


@app.get("/api/instances/{iid}/reclaimable", dependencies=[Depends(require_auth)])
async def reclaimable(request: Request, iid: int, thorough: bool = False):
    """What Clean up would free on every environment of one instance,
    without removing anything. `leftovers` is what the default clean-up
    takes; with `thorough`, `unused` is what the option for every other image
    adds. Sizes are an estimate (cleanup.image_bytes)."""
    client = _get_client(request, iid)
    claims = None
    unsure_reason = ""
    if thorough:
        sections = await request.app.state.gatherer.sections(
            [(i, backend_for(c)) for i, c in _manager(request).items()]
        )
        try:
            claims = claims_for_instance(sections, iid, request.app.state.managed)
        except UpstreamFailed as exc:
            unsure_reason = exc.detail
    result = await _actions(request, client).measure(
        client, thorough=thorough and not unsure_reason, claims=claims)
    if unsure_reason:
        result["unsureReason"] = unsure_reason
    return result


# --- updates & UI -------------------------------------------------------------


@app.get("/api/updates", dependencies=[Depends(require_auth)])
async def get_updates(request: Request):
    return request.app.state.checker.snapshot()


@app.post("/api/check-updates", dependencies=[Depends(require_auth)])
async def check_updates(request: Request):
    # Asked for by hand, so the answer is on screen — no mail for it.
    return await request.app.state.checker.check_all(notify=False)


@app.post("/api/test-email", dependencies=[Depends(require_auth)])
async def test_email(request: Request):
    """Send a sample notification so SMTP settings can be proven now rather
    than the next time an update happens to appear."""
    email = request.app.state.config.email
    if not email.configured:
        raise HTTPException(
            status_code=400,
            detail="Email isn't configured — set RESTRUO_SMTP_HOST, RESTRUO_EMAIL_TO "
                   "and a sender (RESTRUO_EMAIL_FROM or RESTRUO_SMTP_USER).",
        )
    sample = [UpdateEvent("Example NAS", "jellyfin", "jellyfin/jellyfin:latest")]
    try:
        await EmailNotifier(email).deliver(
            "Restruo: test notification",
            "This is what an update notification looks like:\n\n"
            + compose_body(sample),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=describe(exc))
    return {"ok": True, "sentTo": email.recipients}


@app.get("/api/ui-config")
async def ui_config(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(auth.basic_credentials),
):
    """Title and version are cosmetic and shown on the login screen, so they
    need no auth. Who gets emailed is not public."""
    config = request.app.state.config
    out = {
        "title": config.ui.title,
        "version": config.version,
        "authEnabled": config.ui.auth.enabled,
    }
    if auth.is_authenticated(request, credentials):
        out["refreshSeconds"] = config.ui.refresh_seconds
        out["jobWaitSeconds"] = timing.PAGE_JOB_WAIT_SECONDS
        out["email"] = {
            "configured": config.email.configured,
            "recipients": config.email.recipients,
            "host": config.email.host,
        }
    return out


@app.get("/icon.svg")
async def icon():
    return FileResponse(WEB_DIR / "icon.svg", media_type="image/svg+xml")


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(
        WEB_DIR / "manifest.webmanifest", media_type="application/manifest+json"
    )


@app.get("/icons/{filename}")
async def icons(filename: str):
    path = (WEB_DIR / "icons" / filename).resolve()
    if path.parent != (WEB_DIR / "icons").resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path)


# The app shell is public (it contains no data); every data endpoint stays
# behind auth. This makes first paint instant and lets the login form render
# immediately instead of blocking on the browser's basic-auth dialog.
@app.get("/")
async def index():
    # no-cache = revalidate on every load, so the UI can't go stale after an update.
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})
