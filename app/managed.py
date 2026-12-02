"""Containers an application manages for itself.

Some applications are their own manager. Nextcloud AIO is the one this was
written for: its master container creates the others through the Docker
socket, in an order and with settings it works out, and expects to be the
only thing that ever replaces, stops or starts them. Recreate one from
outside and it is no longer the container AIO set up — which is how an
Update pressed here once took Nextcloud down until AIO rebuilt it.

So such a container is somebody's, as surely as a Portainer stack is
Portainer's, and nothing is done to it from here: it is shown, said to be
the application's, and changed in the application's own interface. Its
volumes are the application's too, and Clean up never takes one, used or not.

A rule says how the application's containers are told: by the compose
project label they carry, by what their names start with, or both. What is
built in applies on every host. More can be added in the file kept beside
the instance list, which also holds, per host, the address of the
application's own page — that being a fact about one installation and not
about the application.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .ownership import PROJECT_LABEL

logger = logging.getLogger("restruo.managed")

MAX_NAME_LENGTH = 255
MAX_URL_LENGTH = 2048
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


@dataclass(frozen=True)
class ManagedApp:
    id: str
    name: str
    project: str = ""        # the compose project label its containers carry
    name_prefix: str = ""    # …or what their names start with
    volume_prefix: str = ""  # what its volumes' names start with
    built_in: bool = False

    def has(self, labels: dict | None, name: str | None) -> bool:
        if self.project and (labels or {}).get(PROJECT_LABEL) == self.project:
            return True
        return bool(self.name_prefix) and str(name or "").startswith(self.name_prefix)

    def has_volume(self, name: str | None) -> bool:
        return bool(self.volume_prefix) and str(name or "").startswith(self.volume_prefix)

    @property
    def reason(self) -> str:
        """Why nothing is done to one of its containers from here."""
        return (f"{self.name} creates and manages this container itself, so it is only "
                f"changed from {self.name}'s own interface — replaced, stopped or started "
                f"from anywhere else, it is no longer the container {self.name} set up.")

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "project": self.project,
                "namePrefix": self.name_prefix, "volumePrefix": self.volume_prefix,
                "builtIn": self.built_in}


BUILT_IN = (
    # AIO labels every container it creates with this project, and nothing
    # else; its master container is somebody's compose project and carries
    # that project's name instead, so it is not one of these.
    ManagedApp("nextcloud-aio", "Nextcloud AIO", project="nextcloud-aio",
               volume_prefix="nextcloud_aio_", built_in=True),
)


def _text(value, limit: int = MAX_NAME_LENGTH) -> str:
    text = str(value or "").strip() if isinstance(value, (str, int)) else ""
    return text if len(text) <= limit else ""


def _app_from(entry) -> ManagedApp | None:
    """A rule as the file gives it, or None when it is not one. A rule that
    matches nothing is refused, and so is one that would match everything."""
    if not isinstance(entry, dict):
        return None
    app = ManagedApp(
        id=_text(entry.get("id")).lower(), name=_text(entry.get("name")),
        project=_text(entry.get("project")), name_prefix=_text(entry.get("namePrefix")),
        volume_prefix=_text(entry.get("volumePrefix")))
    if not _ID_RE.fullmatch(app.id) or not app.name or not (app.project or app.name_prefix):
        return None
    return app


def clean_url(url) -> str:
    """An address a browser can be sent to, or ValueError. It becomes a link
    on the dashboard, so nothing but http and https will do."""
    text = str(url or "").strip()
    if not text:
        return ""
    if len(text) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 32 for c in text):
        raise ValueError("That is not an address.")
    try:
        parts = urlsplit(text)
        usable = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        usable = False
    if not usable:
        raise ValueError("The address has to start with http:// or https:// and name a host.")
    return text


def _url_key(app_id, host) -> tuple[str, str]:
    return str(app_id or "").strip().lower(), str(host or "").strip().lower()


class ManagedApps:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = asyncio.Lock()
        self._added: list[ManagedApp] = []
        # (app id, host) -> {"app", "host", "url"}, the host as it was given.
        self._urls: dict[tuple[str, str], dict] = {}
        if self.path is not None and self.path.is_file():
            try:
                stored = json.loads(self.path.read_text() or "{}")
                for entry in stored.get("apps") or []:
                    app = _app_from(entry)
                    if app is None:
                        logger.warning("%s: skipped a rule that names no application, or "
                                       "nothing to tell its containers by", self.path)
                    else:
                        self._added.append(app)
                for entry in stored.get("urls") or []:
                    key = _url_key(entry.get("app"), entry.get("host"))
                    try:
                        url = clean_url(entry.get("url"))
                    except ValueError:
                        url = ""
                    if all(key) and url:
                        self._urls[key] = {"app": key[0], "host": _text(entry.get("host")), "url": url}
            except (ValueError, TypeError, AttributeError, OSError):
                # What is built in still holds: a file that cannot be read
                # must not be what lets an application's containers be touched.
                logger.exception("Could not read %s — only the built-in rules apply", self.path)
                self._added, self._urls = [], {}

    @property
    def apps(self) -> list[ManagedApp]:
        """Every rule. One in the file with a built-in rule's id replaces it."""
        added = {app.id: app for app in self._added}
        return [added.pop(app.id, app) for app in BUILT_IN] + list(added.values())

    def get(self, app_id) -> ManagedApp | None:
        wanted = str(app_id or "").strip().lower()
        return next((app for app in self.apps if app.id == wanted), None)

    def match(self, labels: dict | None, name: str | None) -> ManagedApp | None:
        return next((app for app in self.apps if app.has(labels, name)), None)

    def of_volume(self, name: str | None) -> ManagedApp | None:
        return next((app for app in self.apps if app.has_volume(name)), None)

    def url(self, app_id, host) -> str:
        return (self._urls.get(_url_key(app_id, host)) or {}).get("url", "")

    def list(self) -> dict:
        return {"apps": [app.public() for app in self.apps],
                "urls": [dict(self._urls[key]) for key in sorted(self._urls)]}

    async def set_url(self, app_id: str, host: str, url: str) -> None:
        """Where an application's own page is on one host; blank forgets it.
        Persist, then publish, as everything kept on the data volume is."""
        app = self.get(app_id)
        if app is None:
            raise ValueError("No such application.")
        key = _url_key(app.id, host)
        if not key[1] or len(key[1]) > MAX_NAME_LENGTH:
            raise ValueError("Which host that is on was not said.")
        cleaned = clean_url(url)
        async with self._lock:
            urls = dict(self._urls)
            if cleaned:
                urls[key] = {"app": app.id, "host": str(host).strip(), "url": cleaned}
            else:
                urls.pop(key, None)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({
                    "apps": [{k: v for k, v in app.public().items() if k != "builtIn"}
                             for app in self._added],
                    "urls": [urls[k] for k in sorted(urls)],
                }, indent=2))
                tmp.replace(self.path)
            self._urls = urls
