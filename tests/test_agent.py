"""How Mia answers: tools, refusals, empty answers, history."""
import json

import pytest

from conftest import needs_mongo, say, with_mia
from core import agent, history
from core.client import Incoming
from core.llm import Media, ToolReturn
from core.tools import Connector, Image, Person, ToolResult, UserId, tool

PNG = b"\x89PNG\r\n\x1a\n"


class Demo(Connector):
    name = "demo"

    @tool(read_only=True)
    async def look_up(self, ctx, word: str, limit: int = 3, who: UserId = None) -> dict:
        """Look a word up."""
        return {"found": word, "limit": limit, "who": who}

    @tool
    async def draw(self, ctx, what: str) -> ToolResult:
        """Draw."""
        return ToolResult({"result": "ok"}, media=[Media(PNG, "image/png")], media_note="[Смотри]", outbox=[Image(PNG, what)])

    @tool
    async def silence(self, ctx) -> ToolResult:
        """Say nothing."""
        return ToolResult({}, stop=True)

    @tool
    async def broken(self, ctx) -> dict:
        """Fails."""
        raise RuntimeError("сломано")

    @tool(in_chat=False)
    async def slow(self, ctx) -> dict:
        """Not in a chat."""

    async def prompt(self, ctx):
        return "DEMO RULES"


class Off(Connector):
    name = "off"

    async def tools(self):
        raise RuntimeError("offline")

    async def prompt(self, ctx):
        raise RuntimeError("offline")


class Video(Connector):
    name = "video"
    requires = "video"

    @tool
    async def film(self, ctx) -> dict:
        """The client cannot show it."""


def answer(*replies, text="Привет", before=(), media=()):
    """(answer, requests to the model, history afterwards)"""
    async def scenario(mia, client):
        chat = await mia.open_chat("fake:1", False, person=Person("fake:1", "Оля"))
        for i, (role, line) in enumerate(before):
            await chat.add_message(role, line, i + 1, timestamp="2026-01-01 10:00")
        ctx = mia.context(chat, client, sender=Person("fake:1", "Оля"), message_id=50, timestamp="2026-01-01 11:00")
        result = await mia.agent.answer(ctx, text, media)
        return result, mia.llm.requests, chat.history
    return with_mia(scenario, *replies, connectors=[Demo(), Off(), Video()])


@needs_mongo
def test_plain_answer():
    result, requests, _ = answer(say("[MsgID: 7] Привет, Оля!"), before=[("user", "раз"), ("model", "два")], media=[Media(PNG, "image/png")])
    assert result.text == "Привет, Оля!" and not result.failed
    request = requests[0]
    assert [t.name for t in request.tools] == ["look_up", "draw", "silence", "broken"]
    assert "DEMO RULES" in request.system and "Name: Оля" in request.system and "Odessa" in request.system
    assert [m.role for m in request.messages] == ["user", "assistant", "user"]
    assert request.messages[-1].parts[0] == "[MsgID: 50] [2026-01-01 11:00] Привет" and request.messages[-1].parts[1].mime == "image/png"


@needs_mongo
def test_tools_run_and_their_results_go_back():
    first = say("Смотрю", ("look_up", {"word": "кот", "limit": "5", "who": "42"}), ("draw", {"what": "кот"}), ("broken", {}), ("nope", {}))
    result, requests, _ = answer(first, say("Готово"))
    assert result.text == "Готово" and [i.prompt for i in result.outbox] == ["кот"]
    call, results, seen = requests[1].messages[-3:]
    assert call is first.message and all(isinstance(p, ToolReturn) for p in results.parts)
    assert [p.response for p in results.parts] == [
        {"found": "кот", "limit": 5, "who": 42}, {"result": "ok"}, {"error": "сломано"}, {"error": "Unknown tool: nope"}]
    assert seen.parts[0].mime == "image/png" and seen.parts[1] == "[Смотри]"


@needs_mongo
def test_wrong_arguments_are_explained_to_the_model():
    _, requests, _ = answer(say("", ("look_up", {"limit": "много"})), say("ок"))
    assert "word" in requests[1].messages[-1].parts[0].response["error"]


@needs_mongo
def test_silence_keeps_what_was_made():
    result, _, _ = answer(say("", ("draw", {"what": "дом"}), ("silence", {})))
    assert result.text == "" and len(result.outbox) == 1 and not result.failed


@needs_mongo
def test_endless_tool_calls_end_with_a_summary(monkeypatch):
    monkeypatch.setattr(agent, "MAX_TURNS", 3)
    call = ("look_up", {"word": "x"})
    result, requests, _ = answer(say("", call), say("", call), say("", call), say("Итог"))
    assert result.text == "Итог" and [r.use_tools for r in requests] == [True, True, False, True]
    assert requests[2].messages[-1].parts[-1] == agent.ALMOST_LAST_TURN and requests[3].tools == []
    assert "look_up" in requests[3].messages[-1].parts[-1]


@needs_mongo
@pytest.mark.parametrize("replies,text,failed", [
    ([say(empty=True), say("Есть")], "Есть", False), ([say(empty=True)], agent.EMPTY_TEXT, True),
    ([RuntimeError("нет сети")], agent.ERROR_TEXT, True), ([say("")], agent.NO_ANSWER_TEXT, True)])
def test_trouble_with_the_model(replies, text, failed):
    result, _, _ = answer(*replies)
    assert result.text == text and result.failed is failed


@needs_mongo
def test_refused_message_leaves_the_history():
    result, _, saved = answer(say(blocked="SAFETY"), say("Сервер ругается, напиши иначе"), before=[("user", "раз")])
    assert result.text == "Сервер ругается, напиши иначе" and "удалено фильтром" in saved[-1]["text"]


@needs_mongo
def test_conversation_from_message_to_history():
    async def scenario(mia, client):
        for i, text in enumerate(["Привет", "как дела?"], 1):
            await mia.receive(client, "fake:1", False, "", Incoming(i, Person("fake:1", "Оля"), text, text, "2026-01-01 10:00"))
        await mia.wait("fake:1")
        chat = await mia.db.get_chat_context("fake:1")
        return client.sent, chat, mia.llm.requests
    sent, chat, requests = with_mia(scenario, say("Привет!\n\nХорошо"))
    assert sent == ["Привет!", "Хорошо"] and len(requests) == 1  # two messages, one answer
    assert [(m["role"], m["text"]) for m in chat.history] == [("user", "Привет"), ("user", "как дела?"), ("model", "Привет!"), ("model", "Хорошо")]
    assert not any("pending" in m for m in chat.history) and chat.doc["first_name"] == "Оля"


@needs_mongo
@pytest.mark.parametrize("replies,text,answers", [
    ([say("RESPOND"), say("Да?")], "Мия, ты тут?", 1), ([say("IGNORE")], "всем привет", 0),
    ([say("", ("look_up", {"word": "x"})), say("ищу"), say('{"reasoning": "a", "respond": true}'), say("Да")], "а помнишь?", 1),
    ([RuntimeError("down"), say("Да")], "мия?", 1), ([RuntimeError("down")], "Ярослав, привет", 0)])
def test_group(replies, text, answers):
    async def scenario(mia, client):
        await mia.receive(client, "fake:g", True, "Группа", Incoming(1, Person("fake:1", "Оля"), text, f"[Оля]: {text}", "2026-01-01 10:00"))
        await mia.wait("fake:g")
        return client.sent, (await mia.db.get_chat_context("fake:g")), mia.llm.requests
    sent, chat, requests = with_mia(scenario, *replies, connectors=[Demo()])
    assert len(sent) == answers and len(chat.history) == 1 + answers and chat.is_group
    assert requests[0].role == "light" and [t.name for t in requests[0].tools] == ["look_up"]


@needs_mongo
def test_long_history_becomes_an_epoch():
    async def scenario(mia, client):
        chat = await mia.open_chat("fake:1", False)
        await chat.replace_history([{"role": "user", "text": f"сообщение {i}", "timestamp": f"2026-01-{i // 10 + 1:02d} 10:00"} for i in range(160)])
        await history.compact(chat, mia.gatekeeper)
        return (await mia.db.get_chat_context("fake:1")).history
    summary = json.dumps({"topics": ["кот"], "participants": ["Оля"], "summary": "Говорили о коте"})
    saved = with_mia(scenario, say(summary))
    assert len(saved) == 31 and saved[0]["epoch_start_date"] == "2026-01-01" and "Говорили о коте" in saved[0]["text"]
    assert history.to_messages(saved)[1].parts == ["[Acknowledged]"]
    # Without a summary nothing is thrown away
    assert len(with_mia(scenario, RuntimeError("down"))) == 160


def test_history_entries():
    messages = history.to_messages([
        {"role": "user", "text": "раз", "message_id": 1, "timestamp": "2026-01-01 10:00", "reactions": ["❤"]},
        {"role": "user", "text": "нов", "edit_history": [{"old_text": "стар", "edited_at_str": "2026-01-01 10:05"}]},
        {"role": "model", "text": "ответ"}, {"role": "user", "text": "ждёт", "pending": True}], {0: Media(PNG, "image/png")})
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].parts[0] == "[MsgID: 1] [2026-01-01 10:00] [реакции: ❤] раз"
    assert messages[0].parts[2] == '[отредактировано в 2026-01-01 10:05, было: "стар"] нов'


def test_tool_description():
    spec = Demo()._tools[0].spec
    assert spec.description == "Look a word up." and spec.parameters["required"] == ["word"]
    assert spec.parameters["properties"]["who"]["type"] == "string" and "ctx" not in spec.parameters["properties"]


@pytest.mark.parametrize("raw,clean", [('```json\n{"message": "привет"}\n```', "привет"), ("[14:05] [Мия]: ну", "ну"), ("{не json}", "{не json}"), (None, "")])
def test_clean_text(raw, clean):
    assert agent.clean_text(raw) == clean
