"""Ask every instance at once, and wait for none of them longer than a page should.

A host that is switched off does not refuse a connection; it ignores it, and
the caller waits out a timeout. With one response for the whole dashboard,
one such instance held up every other instance's section for as long as it
took to give up on it.

So each instance is asked in a task of its own, and the page waits for an
answer only so long (timing.INSTANCE_WAIT_SECONDS). An instance that has not
answered by then is drawn without one — and keeps being asked. Its answer is
shown to the next request, which the page makes soon when something is
missing. An instance whose last answer was a failure is not waited for at
all until it answers again.

What is shown is always one of: an answer from this request; an answer that
arrived just too late for the last one; the last good answer, marked stale;
or a card saying why there is none. Never an old answer passed off as new.
"""

import asyncio
import logging
import time

from . import timing
from .errors import describe

logger = logging.getLogger("restruo.gather")


def unreachable(iid: int, backend, reason: str) -> dict:
    return {
        "instance": {"id": iid, "name": backend.name, "kind": backend.kind},
        "stacks": [], "containers": [], "reachable": False, "error": reason,
    }


class _Slot:
    def __init__(self, backend):
        self.backend = backend
        self.task: asyncio.Task | None = None
        self.finished_at = 0.0
        self.unclaimed = False          # the task's answer has been shown to nobody
        self.good: dict | None = None   # the last answer that was one
        self.good_at = 0.0
        self.failure: dict | None = None    # the last answer, when it was a failure
        self.failed_at = 0.0


class Gatherer:
    def __init__(self):
        self._slots: dict[int, _Slot] = {}

    async def sections(self, backends: list[tuple[int, object]]) -> list[dict]:
        """One section per instance, in the order given."""
        for iid in set(self._slots) - {iid for iid, _ in backends}:
            self._forget(iid)
        return list(await asyncio.gather(*(self._one(iid, b) for iid, b in backends)))

    def _forget(self, iid: int) -> None:
        slot = self._slots.pop(iid, None)
        if slot and slot.task and not slot.task.done():
            slot.task.cancel()

    async def _ask(self, iid: int, slot: _Slot) -> dict:
        try:
            view = await slot.backend.view(iid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a backend's view() reports its own failures
            logger.exception("Reading instance %r failed unexpectedly", slot.backend.name)
            view = unreachable(iid, slot.backend, describe(exc))
        now = time.monotonic()
        slot.finished_at = now
        if view.get("reachable"):
            slot.good, slot.good_at, slot.failure = view, now, None
        else:
            slot.failure, slot.failed_at = view, now
        return view

    async def _one(self, iid: int, backend) -> dict:
        slot = self._slots.get(iid)
        # An edited instance gets a new client; what the old one said is not
        # about this one.
        if slot is None or slot.backend.client is not backend.client:
            self._forget(iid)
            slot = self._slots[iid] = _Slot(backend)
        now = time.monotonic()

        if slot.task is not None and slot.task.done():
            view, fresh = slot.task.result(), now - slot.finished_at
            slot.task = None
            if slot.unclaimed and fresh <= timing.LATE_ANSWER_FRESH_SECONDS:
                slot.unclaimed = False
                return view
        if slot.task is None:
            slot.task = asyncio.create_task(self._ask(iid, slot))
            slot.unclaimed = False

        known_down = slot.failure is not None and \
            now - slot.failed_at <= timing.UNREACHABLE_MEMORY_SECONDS
        wait = 0 if known_down else timing.INSTANCE_WAIT_SECONDS
        await asyncio.wait({slot.task}, timeout=wait)
        if slot.task.done():
            view, slot.task = slot.task.result(), None
            return view

        # Still asking. Its answer, when it comes, is for whoever asks next.
        slot.unclaimed = True
        if known_down:
            return slot.failure
        if slot.good is not None:
            return {**slot.good, "stale": True, "staleSeconds": int(now - slot.good_at)}
        return unreachable(
            iid, backend,
            f"No answer within {timing.INSTANCE_WAIT_SECONDS:g} s — still trying; "
            "this fills in when it responds.",
        )

    async def aclose(self) -> None:
        tasks = [s.task for s in self._slots.values() if s.task and not s.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._slots = {}
