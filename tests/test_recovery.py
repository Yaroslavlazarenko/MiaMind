"""What happens when Mia is stopped, hangs or something breaks."""
import asyncio
import logging
import os
import subprocess
import sys

import pytest

from conftest import FakeClient, FakeLLM, needs_mongo, say, with_mia
from core import alerts as alerts_module
from core import mia as mia_module
from core.alerts import Alerts
from core.client import Incoming
from core.gatekeeper import Gatekeeper
from core.llm import Media
from core.mia import Mia
from core.tools import Person, Toolbox

OLYA = Person("fake:1", "Оля")


class SlowLLM(FakeLLM):
    """Does not answer before it is stopped."""

    async def generate(self, *args, **options):
        await asyncio.sleep(60)


def new_mia(db, llm=None, client=None):
    toolbox, llm, client = Toolbox([]), llm or FakeLLM(), client or FakeClient()
    mia = Mia(db, llm, toolbox, Gatekeeper(llm, toolbox))
    mia.add_client(client)
    return mia, client


@needs_mongo
@pytest.mark.parametrize("thinking", [True, False])  # stopped while thinking / while waiting for more messages
def test_interrupted_answer_is_given_after_the_restart(monkeypatch, thinking):
    monkeypatch.setattr(mia_module, "FINISH_SECONDS", 0.05)

    async def scenario(mia, _):
        first, client = new_mia(mia.db, SlowLLM())
        if not thinking:
            monkeypatch.setattr(mia_module, "QUIET_SECONDS", 60)
        for i, text in enumerate(["Привет", "как дела?"], 1):
            await first.receive(client, "fake:1", False, "", Incoming(i, OLYA, text, text, "2026-01-01 10:00", Media(b"x", "image/jpeg")))
        await asyncio.sleep(0.4)
        await first.close()
        assert await mia.db.db["inbox"].count_documents({}) == 2 and not client.sent
        monkeypatch.setattr(mia_module, "QUIET_SECONDS", 0.05)

        second, client = new_mia(mia.db, FakeLLM(say("Хорошо")))
        await second.resume()
        await second.resume()  # and never twice
        await second.wait("fake:1")
        history = (await mia.db.get_chat_context("fake:1")).history
        assert client.sent == ["Хорошо"] and await mia.db.db["inbox"].count_documents({}) == 0
        assert [m["text"] for m in history] == ["Привет", "как дела?", "Хорошо"] and not any("pending" in m for m in history)
        assert await mia.db.messages.count_documents({}) == 3
        request, = second.llm.requests
        assert len(request.messages) == 1 and [getattr(p, "data", None) for p in request.messages[0].parts].count(b"x") == 2
    with_mia(scenario)


@needs_mongo
def test_half_an_answer_is_not_repeated():
    class Stops(FakeClient):
        async def deliver(self, chat, answer, reply_to=None):
            async for sent in super().deliver(chat, answer, reply_to):
                yield sent
                await asyncio.sleep(60)

    async def scenario(mia, _):
        first, client = new_mia(mia.db, FakeLLM(say("раз\n\nдва")), Stops())
        await first.receive(client, "fake:1", False, "", Incoming(1, OLYA, "а", "а"))
        await asyncio.sleep(0.4)
        assert client.sent == ["раз"] and await mia.inbox.unfinished(["fake"]) == []
        for worker in first._workers.values():
            worker.cancel()
    with_mia(scenario)


@needs_mongo
def test_inbox_belongs_to_a_client_and_gives_up():
    async def scenario(mia, _):
        await mia.inbox.put("other", "other:1", False, "", Incoming(1, OLYA, "а", "а"))
        await mia.inbox.put("fake", "fake:1", False, "", Incoming(1, OLYA, "а", "а"))
        assert [len(await mia.inbox.unfinished(["fake"])) for _ in range(5)] == [1, 1, 1, 0, 0]
        assert await mia.db.db["inbox"].count_documents({}) == 1
    with_mia(scenario)


@needs_mongo
def test_answer_that_never_ends(monkeypatch):
    monkeypatch.setattr(mia_module, "MAX_ANSWER_SECONDS", 0.2)

    async def scenario(mia, _):
        slow, client = new_mia(mia.db, SlowLLM())
        await slow.receive(client, "fake:1", False, "", Incoming(1, OLYA, "а", "а"))
        await asyncio.wait_for(slow.wait("fake:1"), 5)
        slow.agent._llm = slow.llm = None
        assert not slow.lock("fake:1").locked() and await mia.db.db["inbox"].count_documents({}) == 0
    with_mia(scenario)


@needs_mongo
def test_owner_hears_about_errors_once():
    async def scenario(mia, _):
        told = []

        async def send(text):
            told.append(text)
        alerts = Alerts(mia.db, send, '{"url": "https://x", "k": "abcdefghij0123456789"}')
        log = logging.getLogger("connectors.test")
        log.addHandler(alerts)
        try:
            for i in range(3):
                log.critical(f"Server {i} failed with abcdefghij0123456789\nand a second line")
            log.error("not important: a tool failed once")
            log.critical("GET /bot123:AAA/getMe?key=qwerty&a=1 Bearer zzz")
            await alerts.flush()
            log.critical("Server 7 failed with abcdefghij0123456789")
            await alerts.flush()
        finally:
            log.removeHandler(alerts)
        assert len(told) == 1 and "Server 0 failed with *** (×3)" in told[0] and "second line" not in told[0]
        assert "not important" not in told[0] and not any(s in told[0] for s in ("AAA", "qwerty", "zzz", "abcdef"))
    with_mia(scenario)


@needs_mongo
def test_report_that_could_not_be_sent_waits(monkeypatch):
    monkeypatch.setattr(alerts_module, "COLLECT_SECONDS", 0.01)

    async def scenario(mia, _):
        told, problems = [], [OSError("no network")]

        async def send(text):
            if problems:
                raise problems.pop()
            told.append(text)
        alerts = Alerts(mia.db, send)
        alerts.add("сломалось")
        await alerts.flush()
        assert not told
        await alerts.flush()
        assert len(told) == 1
        again = Alerts(mia.db, send)  # a program that crashes again and again does not repeat itself either
        task = asyncio.create_task(again.run())
        again.add("сломалось")
        await asyncio.sleep(0.3)
        task.cancel()
        assert len(told) == 1
    with_mia(scenario)


@needs_mongo
def test_last_run_did_not_end_properly(caplog):
    async def scenario(mia, _):
        found = []
        for ends_well in (True, False, True):
            alerts = Alerts(mia.db, None)
            caplog.clear()
            await alerts.started()
            assert not alerts._waiting  # Mia is back: nobody has to be told
            found.append(len(caplog.records))
            if ends_well:
                await alerts.stopped()
        return found
    assert with_mia(scenario) == [0, 0, 1]


@pytest.mark.parametrize("hangs,code", [(True, 1), (False, 0)])
def test_program_that_hangs_is_ended(hangs, code):
    program = (
        "import asyncio, time\nfrom core import heartbeat as h\nh.INTERVAL, h.HUNG_SECONDS = 0.1, 0.6\n"
        "async def main():\n    h.start_watchdog()\n    asyncio.create_task(h.heartbeat_loop())\n    await asyncio.sleep(0.2)\n"
        f"    {'time.sleep(20)' if hangs else 'await asyncio.sleep(1.5)'}\nasyncio.run(main())")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run([sys.executable, "-c", program], cwd=root, capture_output=True, text=True, timeout=15)
    assert done.returncode == code and ("time.sleep" in done.stderr or "in main" in done.stderr) == hangs
