"""Containers that are meant to sit stopped.

Some containers are stopped most of the time by design: a helper its
application starts and stops for itself, a job that runs and exits. Listed
as they are, they read as failures. Marking one says that when it is
stopped, that is how it should be.

A mark names a host and a container name — never a container id, which
changes every time the container is recreated — and the host by the name its
own Docker engine gives, which is the same whichever manager is asked. So a
mark holds through an update, and through a move from one manager to another.

The marks live in a JSON file beside the instance list on the data volume.
They are applied to the rows the dashboard is about to show, after
consolidation and whoever supplied them: a marked container that is stopped
is no longer down, and says so; one that is running, restarting or unhealthy
is shown as it always was. Nothing a row already said changes unless it is
marked and stopped.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from .health import STOPPED_STATES

logger = logging.getLogger("restruo.expected")

# A host or container name longer than this is not one.
MAX_NAME_LENGTH = 255


def _key(host, name) -> tuple[str, str]:
    """What a mark is compared by. Host names are case-insensitive, as host
    names are; container names are not, as Docker's are not."""
    return str(host or "").strip().lower(), str(name or "").strip()


class ExpectedStopped:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = asyncio.Lock()
        # key -> the mark as it was given, so a host keeps the spelling it was shown with.
        self._marks: dict[tuple[str, str], dict] = {}
        if self.path is not None and self.path.is_file():
            try:
                stored = json.loads(self.path.read_text() or "{}")
                for mark in stored.get("containers", []):
                    key = _key(mark.get("host"), mark.get("name"))
                    if all(key):
                        self._marks[key] = {"host": str(mark["host"]).strip(), "name": key[1]}
            except (ValueError, TypeError, AttributeError, OSError):
                # A display preference is not worth refusing to start over.
                logger.exception("Could not read %s — starting with nothing marked", self.path)

    def list(self) -> list[dict]:
        return [dict(self._marks[key]) for key in sorted(self._marks)]

    def marked(self, host, name) -> bool:
        key = _key(host, name)
        return all(key) and key in self._marks

    async def set(self, host: str, name: str, expected: bool) -> None:
        """Mark a container, or take its mark away. Persist, then publish:
        what is in memory changes only once the file is safely written."""
        key = _key(host, name)
        if not all(key) or max(map(len, key)) > MAX_NAME_LENGTH:
            raise ValueError("A mark needs the host's name and the container's name.")
        async with self._lock:
            marks = dict(self._marks)
            if expected:
                marks[key] = {"host": str(host).strip(), "name": key[1]}
            else:
                marks.pop(key, None)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                listed = [marks[k] for k in sorted(marks)]
                tmp.write_text(json.dumps({"containers": listed}, indent=2))
                tmp.replace(self.path)
            self._marks = marks

    # --- reading rows -----------------------------------------------------------

    def stopped_as_expected(self, row: dict) -> bool:
        """A container row — the dashboard's or an update check's — that is
        marked and is stopped. Anything else it might be doing is not what
        the mark was for."""
        return self.marked(row.get("host"), row.get("name")) and \
            str(row.get("state") or "").lower() in STOPPED_STATES

    def apply(self, sections: list[dict]) -> list[dict]:
        """Say on every row what its marks make of it. Takes consolidated
        sections, which are the caller's own copy, and returns them."""
        for section in sections:
            for row in section.get("containers") or []:
                self._container(row)
            for row in section.get("stacks") or []:
                self._stack(row)
        return sections

    def _container(self, row: dict) -> None:
        row["expectStopped"] = self.marked(row.get("host"), row.get("name"))
        row["stoppedAsExpected"] = row["expectStopped"] and self.stopped_as_expected(row)
        if row["stoppedAsExpected"]:
            row["down"] = False

    def _stack(self, row: dict) -> None:
        members = row.get("members") or []
        for member in members:
            member["expectStopped"] = self.marked(row.get("host"), member.get("name"))
            member["stoppedAsExpected"] = member["expectStopped"] and \
                str(member.get("state") or "").lower() in STOPPED_STATES
        resting = [m["name"] for m in members if m["stoppedAsExpected"]]
        row["expectedStoppedNames"] = resting
        row["downNames"] = [n for n in row.get("downNames") or [] if n not in resting]
        # A stack every container of which is stopped, and meant to be.
        row["stoppedAsExpected"] = bool(
            row.get("stopped") and members and len(resting) == len(members))
