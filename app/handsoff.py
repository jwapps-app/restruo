"""Stacks and containers that are not to be changed from here.

Ownership (ownership.py) already keeps one manager's hands off another's
stacks, and an application's own containers are that application's
(managed.py). This is the same thing decided by hand, for the cases no rule
can know: the stack that is somebody else's business in practice — Nextcloud
AIO's master container, which a manager deployed and AIO then looks after —
a database that must never be bounced by a stray click, something held back
on purpose.

A row marked hands off is shown exactly as it was: its state, whether it is
down, what the update check found. What goes is everything that changes it.
It has no Update, Stop or Start, the server refuses them whatever it is
sent — for a stack, and for each container of it — it is left out of Update
all, and an update for it is noted on the row and not flagged, counted or
mailed. The mark is a guard against a slip, not a lock on anything: it is
taken off where it was put on, and the manager that deployed the thing can
still do as it likes in its own interface.

A mark names the host by its own name, whether it is a stack or a
container, and the name — as the marks in expected.py do, and for the same
reason: so that it holds through an update and a change of manager. It can
also say which application the thing is really managed in, and then the row
carries that application's link in place of its buttons.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

logger = logging.getLogger("restruo.handsoff")

MAX_NAME_LENGTH = 255
STACK, CONTAINER = "stack", "container"
KINDS = (STACK, CONTAINER)


def _key(host, kind, name) -> tuple[str, str, str]:
    """Host names are case-insensitive, as host names are; a stack's or a
    container's name is not, as Docker's are not."""
    return str(host or "").strip().lower(), str(kind or "").strip().lower(), str(name or "").strip()


class HandsOff:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = asyncio.Lock()
        self._marks: dict[tuple[str, str, str], dict] = {}
        if self.path is not None and self.path.is_file():
            try:
                stored = json.loads(self.path.read_text() or "{}")
                for mark in stored.get("rows", []):
                    key = _key(mark.get("host"), mark.get("kind"), mark.get("name"))
                    if all(key) and key[1] in KINDS:
                        self._marks[key] = {"host": str(mark["host"]).strip(), "kind": key[1],
                                            "name": key[2],
                                            "app": str(mark.get("app") or "").strip().lower()}
            except (ValueError, TypeError, AttributeError, OSError):
                # Said loudly, because what this file held was protection.
                logger.exception("Could not read %s — NOTHING is marked hands off until "
                                 "it is put right", self.path)

    def list(self) -> list[dict]:
        return [dict(self._marks[key]) for key in sorted(self._marks)]

    def marked(self, host, kind, name) -> dict | None:
        """The mark on this stack or container of this host, if it has one."""
        key = _key(host, kind, name)
        return self._marks.get(key) if all(key) else None

    def named(self, kind, name) -> bool:
        """Whether anything of this kind and name is marked, on any host."""
        _, kind, name = _key("-", kind, name)
        return bool(name) and any(k[1:] == (kind, name) for k in self._marks)

    async def set(self, host: str, kind: str, name: str, on: bool, app: str = "") -> None:
        """Mark a stack or a container, or take its mark away. Persist, then
        publish: what is in memory changes only once the file is written."""
        key = _key(host, kind, name)
        if not all(key) or key[1] not in KINDS or max(map(len, key)) > MAX_NAME_LENGTH:
            raise ValueError("A mark needs the host's name, whether it is a stack or a "
                             "container, and its name.")
        async with self._lock:
            marks = dict(self._marks)
            if on:
                marks[key] = {"host": str(host).strip(), "kind": key[1], "name": key[2],
                              "app": str(app or "").strip().lower()[:MAX_NAME_LENGTH]}
            else:
                marks.pop(key, None)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"rows": [marks[k] for k in sorted(marks)]}, indent=2))
                tmp.replace(self.path)
            self._marks = marks

    # --- reading rows -----------------------------------------------------------

    def of_row(self, row: dict, kind: str) -> dict | None:
        """The mark on a row — the dashboard's or an update check's."""
        return self.marked(row.get("host"), kind, row.get("name"))

    def apply(self, sections: list[dict], apps=None) -> list[dict]:
        """Say on every row whether it is hands off. Takes consolidated
        sections, which are the caller's own copy, and returns them. `apps`
        is the managed.ManagedApps a mark's application is looked up in."""
        for section in sections:
            for kind, key in ((STACK, "stacks"), (CONTAINER, "containers")):
                for row in section.get(key) or []:
                    self._row(row, kind, apps)
        return sections

    def _row(self, row: dict, kind: str, apps) -> None:
        mark = self.of_row(row, kind)
        row["handsOff"] = mark is not None
        if mark is None:
            return
        app = apps.get(mark["app"]) if apps is not None and mark["app"] else None
        row["readOnly"] = True
        # A row that was already somebody else's keeps the reason it had.
        row.setdefault("readOnlyReason", reason(kind, app.name if app else ""))
        if app is not None and "managedBy" not in row:
            row["manageIn"] = {"id": app.id, "name": app.name,
                               "url": apps.url(app.id, row.get("host"))}


def reason(kind: str, app_name: str = "") -> str:
    """Why a marked row has no buttons, for whoever is looking at it."""
    where = f" It is managed in {app_name}." if app_name else ""
    return (f"This {kind} is marked as hands off, so nothing here updates, stops or starts "
            f"it.{where} Untick “Hands off” under ⋯ to change that.")
