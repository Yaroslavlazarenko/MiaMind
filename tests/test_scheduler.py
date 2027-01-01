"""Scheduled tasks against a real MongoDB: MONGO_TEST_URI=mongodb://localhost:27017 pytest tests"""
from datetime import datetime, timedelta, timezone

import pytest

from conftest import FakeClient, needs_mongo, say, with_mia
from core import clock
from core import scheduler as sch

UTC = timezone.utc
CHAT = "fake:5"
ERROR = RuntimeError("the model is down")


def run_task(*replies, task=None, client=None, messages=(), runs=1):
    """Create a task that is due, run it and return (its state in the database, the client)."""
    client = client or FakeClient()

    async def scenario(mia, _):
        now = datetime.now(UTC)
        await mia.db.scheduled_tasks.insert_one({
            "_id": "task_1", "chat_id": CHAT, "task_description": "напомни", "is_recurring": True, "interval_minutes": 1440,
            "next_run_at": now - timedelta(seconds=5), "last_run_at": None, "created_at": now - timedelta(days=2),
            "status": "active", "execution_count": 0, "last_error": None, **(task or {})})
        for text in messages:
            await mia.db.messages.insert_one({"chat_id": CHAT, "role": "user", "text": text})
        for _ in range(runs):
            await sch.Scheduler(mia)._execute_scheduled_task(await mia.db.scheduled_tasks.find_one({"_id": "task_1"}))
        return await mia.db.scheduled_tasks.find_one({"_id": "task_1"})

    return with_mia(scenario, *(replies or [say("Привет!")]), client=client), client


def minutes_left(state):
    return (state["next_run_at"].replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds() / 60


@needs_mongo
def test_success_plans_the_next_day():
    state, client = run_task()
    assert client.sent == ["Привет!"] and state["status"] == "active" and state["execution_count"] == 1
    assert 1435 < minutes_left(state) < 1441 + 60


@needs_mongo
@pytest.mark.parametrize("reply", [ERROR, say(""), say("", empty=True)])
def test_model_failure_is_repeated_and_not_sent_to_the_chat(reply):
    state, client = run_task(reply)
    assert client.sent == [] and state["status"] == "active" and state["retry_count"] == 1
    assert 1 < minutes_left(state) <= 2


@needs_mongo
def test_recurring_task_survives_any_number_of_failures():
    state, _ = run_task(ERROR, runs=4)
    assert state["status"] == "active" and "retry_count" not in state and "scheduled_for" not in state
    assert 1435 < minutes_left(state) < 1441 + 60


@needs_mongo
def test_one_time_task_ends_as_failed():
    once = {"is_recurring": False, "interval_minutes": None}
    assert run_task(ERROR, task=once, runs=3)[0]["status"] == "active"
    state, _ = run_task(ERROR, task=once, runs=4)
    assert state["status"] == "failed" and state["last_error"]
    assert run_task(task=once)[0]["status"] == "completed"


@needs_mongo
@pytest.mark.parametrize("allowed", [False, "changed"])
def test_missing_permission_skips_one_run_only(allowed):
    state, client = run_task(client=FakeClient(allowed=allowed))
    assert client.sent == [] and state["status"] == "active" and minutes_left(state) > 1000


@needs_mongo
def test_half_delivered_answer_is_not_repeated():
    state, client = run_task(say("раз\n\nдва"), client=FakeClient(fail_after=1))
    assert client.sent == ["раз"] and "retry_count" not in state and minutes_left(state) > 1000


@needs_mongo
def test_undelivered_answer_is_repeated():
    state, _ = run_task(client=FakeClient(fail_after=0))
    assert state["retry_count"] == 1


@needs_mongo
def test_task_of_a_client_that_is_not_running_waits():
    state, client = run_task(task={"chat_id": 5})
    assert client.sent == [] and state["execution_count"] == 0 and "retry_count" not in state and minutes_left(state) < 0


@needs_mongo
@pytest.mark.parametrize("text,status", [("стоп", "cancelled"), ("Миа, хватит!", "cancelled"), ("[Оля]: стоп", "cancelled"),
                                         ("не выключи случайно свет", "active"), ("когда хватит денег, куплю", "active")])
def test_only_a_plain_stop_cancels(text, status):
    assert run_task(messages=[text])[0]["status"] == status


@needs_mongo
def test_old_stop_does_not_cancel():
    assert run_task(task={"last_run_at": datetime.now(UTC) + timedelta(minutes=1)}, messages=["стоп"])[0]["status"] == "active"


def test_daily_task_keeps_local_hour_when_clocks_change():
    anchor = datetime(2026, 10, 24, 6, 0, tzinfo=UTC)  # 09:00 in Kyiv, summer time ends next night
    after = sch.next_regular_run(anchor, 1440, datetime(2026, 10, 24, 6, 1, tzinfo=UTC))
    assert after.astimezone(clock.HOME).hour == 9 and after == datetime(2026, 10, 25, 7, 0, tzinfo=UTC)


def test_missed_runs_are_not_piled_up():
    anchor = datetime(2026, 1, 1, tzinfo=UTC)
    assert sch.next_regular_run(anchor, 45, datetime(2026, 1, 1, 10, 1, tzinfo=UTC)) == datetime(2026, 1, 1, 10, 30, tzinfo=UTC)


def test_serialize_and_deserialize_prepared_voice_answer():
    from core.client import Answer
    from core.tools import Voice

    run_at = datetime(2026, 12, 29, 18, 0, tzinfo=UTC)
    orig = Answer("", [Voice(b"OggS-fake-opus-bytes", "Привет, это выпуск новостей!")])
    doc = sch._serialize_answer(orig, run_at)
    assert doc["for_run_at"] == run_at.replace(tzinfo=None)
    rebuilt = sch._deserialize_answer(doc)
    assert rebuilt.text == ""
    assert len(rebuilt.outbox) == 1
    assert isinstance(rebuilt.outbox[0], Voice)
    assert rebuilt.outbox[0].data == b"OggS-fake-opus-bytes"
    assert rebuilt.outbox[0].text == "Привет, это выпуск новостей!"


@needs_mongo
def test_prepare_ahead_then_deliver_on_time_without_second_model_call():
    import asyncio
    from conftest import FakeClient, FakeLLM, with_mia
    from core.tools import Connector, ToolResult, Voice, tool

    class FakeVoice(Connector):
        name = "voice"
        requires = "voice"

        @tool
        async def send_voice(self, ctx, text: str) -> ToolResult:
            """Send a voice message."""
            return ToolResult({"result": "ok"}, outbox=[Voice(b"ogg-data", text)])

    client = FakeClient()

    async def scenario(mia, _):
        now = datetime.now(UTC)
        run_at = now + timedelta(seconds=2)
        await mia.db.scheduled_tasks.insert_one({
            "_id": "task_prep",
            "chat_id": CHAT,
            "task_description": "Вечерний голосовой выпуск",
            "is_recurring": True,
            "interval_minutes": 1440,
            "prepare_lead_minutes": 1,
            "next_run_at": run_at,
            "last_run_at": None,
            "created_at": now - timedelta(days=1),
            "status": "active",
            "execution_count": 0,
            "last_error": None,
        })
        sched = sch.Scheduler(mia)
        due_prep = await mia.db.get_tasks_to_prepare(now)
        assert [t["_id"] for t in due_prep] == ["task_prep"]
        assert await mia.db.get_due_scheduled_tasks(now) == []

        assert await sched._prepare_scheduled_task(due_prep[0]) is True
        assert client.outbox == [] and client.sent == []
        calls_after_prep = len(mia.llm.requests)
        assert calls_after_prep >= 1

        # Already prepared for this run_at -> should NOT prepare a second time
        assert await mia.db.get_tasks_to_prepare(now + timedelta(milliseconds=100)) == []

        # Wait until exact delivery time arrives -> sends stored Voice without calling LLM again
        await asyncio.sleep(2.2)
        task_now = await mia.db.scheduled_tasks.find_one({"_id": "task_prep"})
        await sched._execute_scheduled_task(task_now)
        assert len(mia.llm.requests) == calls_after_prep
        assert len(client.outbox) == 1
        assert isinstance(client.outbox[0], Voice)
        assert client.outbox[0].data == b"ogg-data"
        after = await mia.db.scheduled_tasks.find_one({"_id": "task_prep"})
        assert after["execution_count"] == 1
        assert "prepared" not in after
        assert after["next_run_at"].replace(tzinfo=UTC) > now + timedelta(hours=23)

    with_mia(
        scenario,
        say("", ("send_voice", {"text": "Тестовый выпуск"})),
        say(""),
        connectors=[FakeVoice()],
        client=client,
    )


def test_strip_voice_only_text_and_leaked_thought():
    from core import agent
    from core.client import Answer
    from core.tools import Voice

    assert agent.clean_text(
        'Testing/Checking: Leave final text completely empty as instructed ("СТРОГО БЕЗ текстовых сообщений"). Let\'s output nothing.'
    ) == ""
    assert agent.clean_text("Привет, как дела?") == "Привет, как дела?"

    voice_only_desc = "Отправь голосовой подкаст через send_voice (СТРОГО БЕЗ текстовых сообщений со ссылками, только аудио!)."
    ans = Answer("Случайный текст или утечка", [Voice(b"ogg", "Текст озвучки")])
    stripped = sch._strip_voice_only_text(voice_only_desc, ans)
    assert stripped.text == ""

    mixed_desc = "Отправь голосовой подкаст через send_voice и напиши ссылки текстом"
    ans_mixed = Answer("https://example.com", [Voice(b"ogg", "Текст озвучки")])
    assert sch._strip_voice_only_text(mixed_desc, ans_mixed).text == "https://example.com"

