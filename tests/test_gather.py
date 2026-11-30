"""A dead instance must not hold up the page.

A host that is switched off ignores a connection instead of refusing it, and
the caller waits out a timeout. With one response for the whole dashboard,
that wait was every instance's. Each is now asked on its own and waited for
only so long; what is shown is always labelled for what it is.
"""
import asyncio
import time

import pytest

from app import timing
from app.gather import Gatherer


class Slow:
    """A backend whose view() takes as long as it is told to."""
    kind, label, can_act = "portainer", "Portainer", True

    def __init__(self, name="nas", delay=0.0, reachable=True):
        self.name, self.delay, self.reachable = name, delay, reachable
        self.client = object()
        self.asked = 0

    async def view(self, iid):
        self.asked += 1
        asked = self.asked
        await asyncio.sleep(self.delay)
        return {"instance": {"id": iid, "name": self.name, "kind": self.kind},
                "stacks": [{"id": asked}], "containers": [], "reachable": self.reachable,
                "error": None if self.reachable else "ConnectTimeout"}


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(timing, "INSTANCE_WAIT_SECONDS", 0.05)


@pytest.mark.asyncio
async def test_a_slow_instance_costs_the_page_only_the_wait():
    quick, dead = Slow("quick"), Slow("dead", delay=5)
    gatherer = Gatherer()
    started = time.monotonic()
    sections = await gatherer.sections([(1, quick), (2, dead)])
    assert time.monotonic() - started < 1
    assert sections[0]["reachable"] is True and sections[0]["instance"]["name"] == "quick"
    assert sections[1]["reachable"] is False
    assert "No answer within" in sections[1]["error"] and "still trying" in sections[1]["error"]
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_an_answer_that_came_too_late_is_shown_to_the_next_request():
    slow = Slow(delay=0.15)
    gatherer = Gatherer()
    first = (await gatherer.sections([(1, slow)]))[0]
    assert first["reachable"] is False
    await asyncio.sleep(0.2)
    second = (await gatherer.sections([(1, slow)]))[0]
    assert second["reachable"] is True and "stale" not in second
    assert slow.asked == 1, "the answer already on its way was used, not asked for again"
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_known_dead_instance_is_not_waited_for_at_all():
    dead = Slow(reachable=False)
    gatherer = Gatherer()
    assert (await gatherer.sections([(1, dead)]))[0]["error"] == "ConnectTimeout"
    dead.delay = 5      # now it hangs, as a powered-off host does
    started = time.monotonic()
    again = (await gatherer.sections([(1, dead)]))[0]
    assert time.monotonic() - started < 0.04, "no wait: it failed a moment ago"
    assert again["reachable"] is False and again["error"] == "ConnectTimeout"
    assert dead.asked == 2, "but it is still being asked, in the background"
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_dead_instance_is_shown_as_soon_as_it_answers_again():
    host = Slow(reachable=False)
    gatherer = Gatherer()
    await gatherer.sections([(1, host)])
    host.reachable = True                     # it came back
    await gatherer.sections([(1, host)])      # asked in the background; old failure shown
    await asyncio.sleep(0.02)
    back = (await gatherer.sections([(1, host)]))[0]
    assert back["reachable"] is True
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_failure_is_forgotten_after_a_while_and_waited_for_again(monkeypatch):
    monkeypatch.setattr(timing, "UNREACHABLE_MEMORY_SECONDS", 0.01)
    host = Slow(reachable=False)
    gatherer = Gatherer()
    await gatherer.sections([(1, host)])
    await asyncio.sleep(0.03)
    host.reachable, host.delay = True, 0.02   # back, and answering within the wait
    assert (await gatherer.sections([(1, host)]))[0]["reachable"] is True
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_slow_instance_that_answered_before_is_shown_stale_and_says_so():
    host = Slow()
    gatherer = Gatherer()
    assert (await gatherer.sections([(1, host)]))[0]["stacks"] == [{"id": 1}]
    host.delay = 5
    late = (await gatherer.sections([(1, host)]))[0]
    assert late["reachable"] is True and late["stale"] is True
    assert late["stacks"] == [{"id": 1}], "the last good answer, labelled as old"
    assert isinstance(late["staleSeconds"], int)
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_late_answer_too_old_to_be_news_is_asked_for_again(monkeypatch):
    monkeypatch.setattr(timing, "LATE_ANSWER_FRESH_SECONDS", 0.01)
    host = Slow(delay=0.08)
    gatherer = Gatherer()
    await gatherer.sections([(1, host)])
    await asyncio.sleep(0.15)
    host.delay = 0
    fresh = (await gatherer.sections([(1, host)]))[0]
    assert host.asked == 2 and fresh["stacks"] == [{"id": 2}]
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_an_edited_instance_starts_with_no_memory():
    old = Slow(reachable=False)
    gatherer = Gatherer()
    await gatherer.sections([(1, old)])
    replacement = Slow(reachable=True)        # same id, new client
    assert (await gatherer.sections([(1, replacement)]))[0]["reachable"] is True
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_removed_instance_is_no_longer_asked():
    gone = Slow(delay=5)
    gatherer = Gatherer()
    await gatherer.sections([(1, Slow()), (2, gone)])
    await gatherer.sections([(1, Slow())])
    await asyncio.sleep(0)
    assert 2 not in gatherer._slots
    await gatherer.aclose()


@pytest.mark.asyncio
async def test_a_backend_that_raises_is_a_section_that_says_so():
    class Broken(Slow):
        async def view(self, iid):
            raise RuntimeError("boom")
    section = (await Gatherer().sections([(1, Broken())]))[0]
    assert section["reachable"] is False and "boom" in section["error"]
