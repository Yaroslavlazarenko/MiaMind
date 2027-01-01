"""Long work goes on in the background while Mia answers."""
import asyncio

from conftest import FakeClient, FakeLLM, needs_mongo, say, with_mia
from connectors.background import Background
from core import agent, jobs
from core.client import Incoming
from core.gatekeeper import Gatekeeper
from core.llm import Media
from core.mia import Mia
from core.tools import Connector, Image, Person, Toolbox, ToolResult, run_tool, tool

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


@needs_mongo
def test_job_status_and_update_during_tool_execution():
    async def scenario(mia, client):
        slow = mia.toolbox.connectors[0]
        bg = mia.toolbox.connectors[1]
        await write(mia, client, 1, "найди новости")
        active = mia.jobs.in_chat("fake:1")
        assert len(active) == 1
        job_id = active[0]["_id"]

        await until(lambda: (mia.jobs.status("fake:1", job_id) or {}).get("current_tool") == "deep_research")
        chat = await mia.db.get_chat_context("fake:1")
        ctx = mia.context(chat, client, sender=OLYA)
        bg_tools = {t.name: t for t in await bg.tools()}

        all_status = (await run_tool(bg_tools, ctx, "get_background_job_status", {})).response
        assert all_status["count"] == 1 and all_status["jobs"][0]["job_id"] == job_id
        one = (await run_tool(bg_tools, ctx, "get_background_job_status", {"job_id": job_id})).response
        assert one["status"] == "running" and one["turn"] == 1 and one["stage"] == "running_tools"
        assert one["current_tool"] == "deep_research" and "deep_research" in one["recent_tools"]
        assert one["elapsed_seconds"] >= 0 and one["updates"] == []
        assert "error" in (await run_tool(bg_tools, ctx, "get_background_job_status", {"job_id": "missing"})).response

        prompt_text = await bg.prompt(ctx)
        assert "update_background_job" in prompt_text and "get_background_job_status" in prompt_text
        voice_prompt = await bg.prompt(mia.context(chat, client, sender=OLYA, aloud=True))
        assert "update_background_job" not in voice_prompt and "get_background_job_status" not in voice_prompt

        # User writes a follow-up in chat; main model calls update_background_job
        mia.llm.replies = [
            say("", ("update_background_job", {"job_id": job_id, "instruction": "но тоже в аудио"})),
            say("Добавила про аудио!"),
        ]
        await write(mia, client, 2, "но тоже в аудио")
        assert client.sent[-1] == "Добавила про аудио!"

        after_update = (await run_tool(bg_tools, ctx, "get_background_job_status", {"job_id": job_id})).response
        assert after_update["updates_pending"] == 1 and after_update["updates"][0]["text"] == "но тоже в аудио"
        saved = await mia.db.db["jobs"].find_one({"_id": job_id})
        assert saved["updates"][0]["text"] == "но тоже в аудио"

        mia.llm.replies = [say("Готово в аудио!")]
        slow.ready.set()
        await until(lambda: not mia.jobs.in_chat("fake:1"))
        await asyncio.sleep(0.05)
        assert client.sent[-1] == "Готово в аудио!"
        assert "но тоже в аудио" in str(mia.llm.requests[-1].messages)
        # Updating a finished job returns an error
        finished = (await run_tool(bg_tools, ctx, "update_background_job", {"job_id": job_id, "instruction": "ещё раз"})).response
        assert "error" in finished

    with_mia(
        scenario,
        say("", ("start_background_job", {"title": "Новости", "request": "свежие новости"})),
        say("Ищу новости"),
        say("", ("deep_research", {"topic": "новости"})),
        connectors=[Slow(), Background()],
    )


@needs_mongo
def test_job_update_arriving_while_model_drafts_final_answer():
    class BlockingLLM(FakeLLM):
        def __init__(self, *replies):
            super().__init__(*replies)
            self.waiting = asyncio.Event()
            self.proceed = asyncio.Event()
            self.calls = 0

        async def generate(self, messages, *, role="main", **options):
            self.calls += 1
            if self.calls == 1:
                self.waiting.set()
                await self.proceed.wait()
            return await super().generate(messages, role=role, **options)

    async def scenario():
        from conftest import URI
        from core.database import DatabaseManager
        import os

        db = DatabaseManager(URI, f"mia_test_draft_{os.getpid()}")
        await db.client.drop_database(db.db.name)
        await db.connect()
        llm = BlockingLLM(say("Черновик без аудио"), say("Итоговый ответ с аудио"))
        bg = Background()
        toolbox = Toolbox([bg])
        mia, client = Mia(db, llm, toolbox, Gatekeeper(llm, toolbox)), FakeClient()
        mia.add_client(client)
        try:
            chat = await mia.open_chat("fake:1", False, person=OLYA)
            ctx = mia.context(chat, client, sender=OLYA)
            job_id = await mia.jobs.start(ctx, "Новости", "подборка")
            await llm.waiting.wait()
            res = await mia.jobs.update("fake:1", job_id, "сделай ещё и в аудио")
            assert "result" in res
            llm.proceed.set()
            await until(lambda: client.sent == ["Итоговый ответ с аудио"])
            assert len(llm.requests) == 2
            assert "сделай ещё и в аудио" in str(llm.requests[1].messages)
            assert "Черновик без аудио" in str(llm.requests[1].messages)
        finally:
            await mia.close()
            await db.client.drop_database(db.db.name)
            await db.close()

    asyncio.run(scenario())


@needs_mongo
def test_adopted_job_tracks_progress_and_receives_updates(monkeypatch):
    monkeypatch.setattr(jobs, "PATIENCE_SECONDS", 0.15)

    async def scenario(mia, client):
        slow = mia.toolbox.connectors[0]
        bg = mia.toolbox.connectors[1]
        await write(mia, client, 1, "нарисуй кота")
        active = mia.jobs.in_chat("fake:1")
        assert len(active) == 1
        job_id = active[0]["_id"]

        chat = await mia.db.get_chat_context("fake:1")
        ctx = mia.context(chat, client, sender=OLYA)
        bg_tools = {t.name: t for t in await bg.tools()}
        status = (await run_tool(bg_tools, ctx, "get_background_job_status", {"job_id": job_id})).response
        assert status["adopted"] is True and status["turn"] == 1 and status["current_tool"] == "draw"

        upd = (await run_tool(bg_tools, ctx, "update_background_job", {"job_id": job_id, "instruction": "в тёмных тонах"})).response
        assert "result" in upd

        mia.llm.replies = [say("Готово, тёмный кот")]
        slow.ready.set()
        await until(lambda: len(client.sent) == 2)
        assert client.sent[-1] == "Готово, тёмный кот"
        assert "в тёмных тонах" in str(mia.llm.requests[-1].messages)

    with_mia(scenario, say("", ("draw", {"what": "кот"})), say("Рисую отдельно"), connectors=[Slow(), Background()])


@needs_mongo
def test_job_update_edge_cases_and_restart_persistence(monkeypatch):
    class FinalTurnBlockingLLM(FakeLLM):
        def __init__(self, *replies):
            super().__init__(*replies)
            self.waiting = asyncio.Event()
            self.proceed = asyncio.Event()
            self.calls = 0

        async def generate(self, messages, *, role="main", **options):
            self.calls += 1
            if self.calls == 1:
                self.waiting.set()
                await self.proceed.wait()
            return await super().generate(messages, role=role, **options)

    async def scenario(mia, client):
        slow = mia.toolbox.connectors[0]
        bg = mia.toolbox.connectors[1]
        chat = await mia.open_chat("fake:1", False, person=OLYA)
        ctx = mia.context(chat, client, sender=OLYA)
        bg_tools = {t.name: t for t in await bg.tools()}

        # Empty instruction is rejected
        empty_res = (await run_tool(bg_tools, ctx, "update_background_job", {"job_id": "abc", "instruction": "   "})).response
        assert "error" in empty_res

        # Cancelling job rejects updates and reports cancelling status before cleanup
        job_id = await mia.jobs.start(ctx, "Маяки", "всё")
        await until(lambda: (mia.jobs.status("fake:1", job_id) or {}).get("current_tool") == "deep_research")
        assert await mia.jobs.cancel("fake:1", job_id) is True
        cancelling_status = mia.jobs.status("fake:1", job_id)
        if cancelling_status:
            assert cancelling_status["status"] == "cancelling"
        cancel_upd = (await run_tool(bg_tools, ctx, "update_background_job", {"job_id": job_id, "instruction": "поздно"})).response
        assert "error" in cancel_upd
        await asyncio.sleep(0.05)

        # Persisted update survives restart via resume()
        job2 = await mia.jobs.start(ctx, "Одесса", "новости")
        await until(lambda: (mia.jobs.status("fake:1", job2) or {}).get("current_tool") == "deep_research")
        assert "result" in await mia.jobs.update("fake:1", job2, "добавь ссылки")
        await mia.jobs.close()

        llm2, again = FakeLLM(say("Итог после рестарта")), FakeClient()
        toolbox2 = Toolbox([slow, bg])
        second = Mia(mia.db, llm2, toolbox2, Gatekeeper(llm2, toolbox2))
        second.add_client(again)
        await second.resume()
        await until(lambda: again.sent == ["Итог после рестарта"])
        assert "добавь ссылки" in str(llm2.requests[0].messages)
        await second.close()

    with_mia(scenario, say("", ("deep_research", {"topic": "x"})), connectors=[Slow(), Background()])

    # Job on MAX_TURNS rejects updates cleanly
    monkeypatch.setattr(agent, "MAX_TURNS", 1)

    async def final_turn_scenario():
        from conftest import URI
        from core.database import DatabaseManager
        import os

        db = DatabaseManager(URI, f"mia_test_last_{os.getpid()}")
        await db.client.drop_database(db.db.name)
        await db.connect()
        llm = FinalTurnBlockingLLM(say("Финал"))
        toolbox = Toolbox([Background()])
        mia, client = Mia(db, llm, toolbox, Gatekeeper(llm, toolbox)), FakeClient()
        mia.add_client(client)
        try:
            chat = await mia.open_chat("fake:1", False, person=OLYA)
            ctx = mia.context(chat, client, sender=OLYA)
            job_id = await mia.jobs.start(ctx, "Тест", "задача")
            await llm.waiting.wait()
            late = await mia.jobs.update("fake:1", job_id, "не успело")
            assert "error" in late
            llm.proceed.set()
            await until(lambda: client.sent == ["Финал"])
        finally:
            await mia.close()
            await db.client.drop_database(db.db.name)
            await db.close()

    asyncio.run(final_turn_scenario())


@needs_mongo
def test_background_job_keeps_typing_until_done():
    from contextlib import asynccontextmanager

    class TypingClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.typing_active = 0
            self.typing_events = []
            self.break_typing = False

        @asynccontextmanager
        async def typing(self, chat_id):
            if self.break_typing:
                raise RuntimeError("typing unavailable")
            self.typing_active += 1
            self.typing_events.append(("enter", chat_id))
            try:
                yield
            finally:
                self.typing_active -= 1
                self.typing_events.append(("exit", chat_id))

    async def scenario(mia, client):
        slow = mia.toolbox.connectors[0]
        await write(mia, client, 1, "изучи маяки")
        await until(lambda: (mia.jobs.status("fake:1", mia.jobs.in_chat("fake:1")[0]["_id"]) or {}).get("current_tool") == "deep_research")
        assert client.typing_active >= 1
        assert ("enter", "fake:1") in client.typing_events

        mia.llm.replies = [say("Готово!")]
        slow.ready.set()
        await until(lambda: not mia.jobs.in_chat("fake:1"))
        await asyncio.sleep(0.05)
        assert client.typing_active == 0
        assert client.sent[-1] == "Готово!"

        # Typing failure must never break background job execution
        client.break_typing = True
        slow.ready.clear()
        mia.llm.replies = [say("", ("deep_research", {"topic": "тест"})), say("Успех")]
        ctx = mia.context(await mia.db.get_chat_context("fake:1"), client, sender=OLYA)
        await mia.jobs.start(ctx, "Без typing", "сделай")
        await until(lambda: (mia.jobs.status("fake:1", mia.jobs.in_chat("fake:1")[0]["_id"]) or {}).get("current_tool") == "deep_research")
        slow.ready.set()
        await until(lambda: client.sent[-1] == "Успех")

    with_mia(
        scenario,
        say("", ("start_background_job", {"title": "Маяки", "request": "всё о маяках"})),
        say("Взялась"),
        say("", ("deep_research", {"topic": "маяки"})),
        connectors=[Slow(), Background()],
        client=TypingClient(),
    )


