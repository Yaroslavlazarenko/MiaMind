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
