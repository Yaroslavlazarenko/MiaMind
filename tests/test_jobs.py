"""Long work goes on in the background while Mia answers."""
import asyncio

from conftest import FakeClient, FakeLLM, needs_mongo, say, with_mia
from connectors.background import Background
from core import jobs
from core.client import Incoming
from core.gatekeeper import Gatekeeper
from core.llm import Media
from core.mia import Mia
from core.tools import Connector, Image, Person, Toolbox, ToolResult, tool

OLYA = Person("fake:1", "Оля")


class Slow(Connector):
    name = "slow"

    def __init__(self):
        super().__init__()
        self.ready = asyncio.Event()

    @tool
    async def draw(self, ctx, what: str) -> ToolResult:
        """Draws slowly."""
        await self.ready.wait()
        return ToolResult({"result": "нарисовано"}, media=[Media(b"x", "image/png")], outbox=[Image(b"x", what)])

    @tool(in_chat=False)
    async def deep_research(self, ctx, topic: str) -> dict:
        """Only in the background."""
        await self.ready.wait()
        return {"result": f"всё про {topic}"}


async def write(mia, client, number, text):
    await mia.receive(client, "fake:1", False, "", Incoming(number, OLYA, text, text, "2026-01-01 10:00"))
    await mia.wait("fake:1")


async def until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen in time")


@needs_mongo
def test_mia_answers_while_a_job_runs():
    async def scenario(mia, client):
        slow = mia.toolbox.connectors[0]
        await write(mia, client, 1, "изучи маяки")
        assert client.sent == ["Взялась"] and [j["title"] for j in mia.jobs.in_chat("fake:1")] == ["Маяки"]
        await until(lambda: len(mia.llm.requests) == 3)  # the job is at work already
        mia.llm.replies = [say("Хорошо!")]
        await write(mia, client, 2, "как дела?")
        assert client.sent == ["Взялась", "Хорошо!"] and "- ID" in mia.llm.requests[-1].system and "Маяки" in mia.llm.requests[-1].system
        mia.llm.replies = [say("Вот про маяки")]
        slow.ready.set()
        await until(lambda: len(client.sent) == 3)
        await until(lambda: not mia.jobs.in_chat("fake:1"))
        await asyncio.sleep(0.05)
        assert client.sent[-1] == "Вот про маяки" and await mia.db.db["jobs"].count_documents({}) == 0
        chat, job = mia.llm.requests[0], mia.llm.requests[2]
        assert "deep_research" not in [t.name for t in chat.tools] and "start_background_job" in [t.name for t in chat.tools]
        assert "deep_research" in [t.name for t in job.tools] and "start_background_job" not in [t.name for t in job.tools]
        history = (await mia.db.get_chat_context("fake:1")).history
        assert [m["text"] for m in history] == ["изучи маяки", "Взялась", "как дела?", "Хорошо!", "Вот про маяки"]
    with_mia(scenario, say("", ("start_background_job", {"title": "Маяки", "request": "всё о маяках"})), say("Взялась"),
             say("", ("deep_research", {"topic": "маяки"})), connectors=[Slow(), Background()])


@needs_mongo
def test_answer_that_takes_long_gets_its_own_session(monkeypatch):
    monkeypatch.setattr(jobs, "PATIENCE_SECONDS", 0.15)

    async def scenario(mia, client):
        await write(mia, client, 1, "нарисуй кота")
        assert client.sent == ["Рисую отдельно"] and await mia.db.db["inbox"].count_documents({}) == 0
        assert [j["title"] for j in mia.jobs.in_chat("fake:1")] == ["нарисуй кота"]
        mia.llm.replies = [say("Да, рисую")]
        await write(mia, client, 2, "ты тут?")
        assert client.sent[-1] == "Да, рисую" and "нарисуй кота" in mia.llm.requests[-1].system
        mia.llm.replies = [say("Готово, держи")]
        mia.toolbox.connectors[0].ready.set()
        await until(lambda: len(client.sent) == 3)
        assert client.sent[-1] == "Готово, держи" and [i.prompt for i in client.outbox] == ["кот"]
        assert "нарисовано" in str(mia.llm.requests[-1].messages)  # it went on where it was
        history = (await mia.db.get_chat_context("fake:1")).history
        assert [m["text"] for m in history] == ["нарисуй кота", "Рисую отдельно", "ты тут?", "Да, рисую", "Готово, держи"]
    with_mia(scenario, say("", ("draw", {"what": "кот"})), say("Рисую отдельно"), connectors=[Slow(), Background()])


@needs_mongo
def test_job_begins_again_after_a_restart_and_can_be_stopped():
    async def scenario(mia, client):
        await write(mia, client, 1, "изучи маяки")
        await mia.jobs.close()
        assert await mia.db.db["jobs"].count_documents({}) == 1

        slow, llm, again = Slow(), FakeLLM(say("", ("deep_research", {"topic": "маяки"})), say("Вот")), FakeClient()
        toolbox = Toolbox([slow])
        second = Mia(mia.db, llm, toolbox, Gatekeeper(llm, toolbox))
        second.add_client(again)
        await second.resume()
        slow.ready.set()
        await until(lambda: again.sent == ["Вот"])
        slow.ready.clear()
        llm.replies = [say("", ("deep_research", {"topic": "x"}))]
        ctx = second.context(await mia.db.get_chat_context("fake:1"), again, sender=OLYA)
        found = [await second.jobs.start(ctx, f"дело {i}", "") for i in range(4)]
        assert found[-1] is None and not await second.jobs.cancel("fake:2", found[0]) and await second.jobs.cancel("fake:1", found[0])
        await asyncio.sleep(0.05)
        assert len(second.jobs.in_chat("fake:1")) == 2 and await mia.db.db["jobs"].count_documents({}) == 2
        await second.close()
    with_mia(scenario, say("", ("start_background_job", {"title": "Маяки", "request": "всё"})), say("Взялась"),
             say("", ("deep_research", {"topic": "маяки"})), connectors=[Slow(), Background()])


@needs_mongo
def test_job_that_fails_is_not_silent():
    async def scenario(mia, client):
        ctx = mia.context(await mia.open_chat("fake:1", False, person=OLYA), client, sender=OLYA)
        await mia.jobs.start(ctx, "отчёт", "")
        await until(lambda: client.sent)
        assert "отчёт" in client.sent[0]
    with_mia(scenario, RuntimeError("down"))
