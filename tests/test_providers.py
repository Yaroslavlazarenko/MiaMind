"""The same conversation in the language of each model service."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from anthropic.types import Message as ClaudeMessage
from google.genai import types
from openai.types.chat import ChatCompletion
from pydantic import BaseModel

import providers
from core.config import Config
from core.llm import LIGHT, LLM, Media, Message, Request, ToolCall, ToolReturn, ToolSpec, parse_json, split_model

CONFIG = Config(_env_file=None, gemini_api_key="k", openai_api_key="k", anthropic_api_key="k")
CALL = ToolCall("weather", {"city": "Одесса"}, "id_1")
TALK = [Message("assistant", ["Я тут"]), Message("user", ["Что на фото?", Media(b"jpg", "image/jpeg"), Media(b"mp4", "video/mp4")]),
        Message("assistant", ["Смотрю", CALL]), Message("user", [ToolReturn(CALL, {"error": "нет"}), "дальше"])]
TOOL = ToolSpec("weather", "Weather", {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]})


class Shape(BaseModel):
    ok: bool


def openai_reply(message, finish="stop"):
    return ChatCompletion.model_validate({"id": "1", "object": "chat.completion", "created": 1, "model": "gpt-x", "choices": [
        {"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": None, **message}}]})


def claude_reply(content, stop="end_turn"):
    return ClaudeMessage.model_validate({"id": "1", "type": "message", "role": "assistant", "model": "claude-x", "content": content,
                                         "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})


def gemini_reply(parts, **more):
    return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=parts))], **more)


def ask(name, response, config=CONFIG, **request):
    """Send TALK through a provider whose service is replaced; returns (what was sent, reply)."""
    provider, seen = providers.create(name, config), {}

    async def create(**kwargs):
        seen.update(kwargs)
        return response

    def generate(model, contents, config):
        seen.update(model=model, contents=contents, config=config)
        return response

    if name == "openai":
        provider._client = NS(chat=NS(completions=NS(create=create)))
    elif name == "anthropic":
        provider._client = NS(messages=NS(create=create), beta=NS(messages=NS(create=create)))
    else:
        provider._pool.generate_content = generate
    options = {"messages": TALK, "system": "Ты Мия", "tools": [TOOL], "temperature": 0.7, **request}
    return seen, asyncio.run(provider.generate(Request(model="m", **options)))


def test_openai():
    sent, reply = ask("openai", openai_reply({"tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Киев"}'}}]}, "tool_calls"))
    assert reply.tool_calls == [ToolCall("weather", {"city": "Киев"}, "c1")] and not reply.empty
    system, first, question, call, result, more = sent["messages"]
    assert system == {"role": "system", "content": "Ты Мия"} and first["content"] == "Я тут"
    assert [c["type"] for c in question["content"]] == ["text", "image_url", "text"]  # the video became a note
    assert call["tool_calls"][0]["id"] == "id_1" and result["role"] == "tool" and result["tool_call_id"] == "id_1"
    assert more["role"] == "user" and "temperature" not in sent and sent["tool_choice"] == "auto"


def test_openai_problems():
    assert ask("openai", openai_reply({"refusal": "нет"}))[1].blocked == "нет"
    assert ask("openai", openai_reply({}))[1].empty
    broken = openai_reply({"tool_calls": [{"id": "c", "type": "function", "function": {"name": "weather", "arguments": "{"}}]})
    assert ask("openai", broken)[1].tool_calls[0].args == {}


def test_anthropic():
    content = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Сейчас"},
               {"type": "tool_use", "id": "t1", "name": "weather", "input": {"city": "Киев"}}]
    sent, reply = ask("anthropic", claude_reply(content, "tool_use"))
    assert reply.text == "Сейчас" and reply.tool_calls == [ToolCall("weather", {"city": "Киев"}, "t1")]
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user", "assistant", "user"]
    assert [b["type"] for b in sent["messages"][2]["content"]] == ["text", "image", "text"]
    result = sent["messages"][4]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "id_1" and result["is_error"]
    assert "temperature" not in sent and sent["tool_choice"] == {"type": "auto"} and sent["fallbacks"] == "default"
    # Thoughts go back untouched with the next request
    again, _ = ask("anthropic", claude_reply([]), messages=[TALK[1], reply.message])
    assert [b.type for b in again["messages"][1]["content"]] == ["thinking", "text", "tool_use"]


def test_anthropic_problems():
    assert ask("anthropic", claude_reply([], "refusal"))[1].blocked
    cut = [{"type": "tool_use", "id": "t1", "name": "weather", "input": {}}]
    assert ask("anthropic", claude_reply(cut, "max_tokens"))[1].tool_calls == []
    gateway = Config(_env_file=None, anthropic_api_key="k", anthropic_base_url="http://gateway")
    assert "fallbacks" not in ask("anthropic", claude_reply([]), gateway)[0]


def test_gemini():
    parts = [types.Part(text="думаю", thought=True), types.Part(text="Сейчас"),
             types.Part(function_call=types.FunctionCall(name="weather", args={"city": "Киев"}), thought_signature=b"s")]
    sent, reply = ask("gemini", gemini_reply(parts, model_version="gemini-x"))
    assert reply.text == "Сейчас" and reply.tool_calls[0].args == {"city": "Киев"} and reply.model == "gemini-x"
    assert [c.role for c in sent["contents"]] == ["model", "user", "model", "user"]
    assert len(sent["contents"][1].parts) == 3 and sent["config"].temperature == 0.7
    again, _ = ask("gemini", gemini_reply([]), messages=[TALK[1], reply.message])
    assert again["contents"][1].parts[2].thought_signature == b"s"


def test_gemini_problems():
    blocked = types.GenerateContentResponse(prompt_feedback={"block_reason": "SAFETY"})
    assert ask("gemini", blocked)[1].blocked
    assert ask("gemini", types.GenerateContentResponse())[1].empty


@pytest.mark.parametrize("name,reply,off", [
    ("openai", openai_reply({"content": '{"ok": true}'}), lambda s: s["tool_choice"] == "none"),
    ("anthropic", claude_reply([{"type": "text", "text": '{"ok": true}'}]), lambda s: s["tool_choice"] == {"type": "none"}),
    ("gemini", gemini_reply([types.Part(text='{"ok": true}')]), lambda s: s["config"].tool_config.function_calling_config.mode == "NONE")])
def test_shape_and_switched_off_tools(name, reply, off):
    sent, answer = ask(name, reply, schema=Shape, use_tools=False)
    assert parse_json(answer.text, Shape).ok and off(sent)
    # Like the summary request: no tools at all
    assert "tool_choice" not in ask(name, reply, tools=[])[0]


def test_choice_of_model():
    assert split_model("anthropic:claude-opus-5-6") == ("anthropic", "claude-opus-5-6")
    assert split_model("gemini-3.5-flash") == ("gemini", "gemini-3.5-flash")
    settings = {"gemini_api_model": "old", "light_model": "openai:small"}

    async def resolve():
        async def load():
            return settings
        llm = LLM(CONFIG, load, providers.create)
        first = [(p.name, m) for p, m in (await llm._resolve("main"), await llm._resolve(LIGHT))]
        settings["model"] = "anthropic:big"
        provider, model = await llm._resolve("main")
        return first + [(provider.name, model)], await llm.sees("video/mp4")
    names, sees_video = asyncio.run(resolve())
    assert names == [("gemini", "old"), ("openai", "small"), ("anthropic", "big")] and not sees_video


def test_missing_key_and_unknown_provider():
    empty = Config(_env_file=None, gemini_api_key="", openai_api_key="", anthropic_api_key="")
    for name in ("gemini", "openai", "anthropic", "nope"):
        with pytest.raises(ValueError):
            providers.create(name, empty)


@pytest.mark.parametrize("text", ['{"ok": true}', '```json\n{"ok": true}\n```', 'Вот: {"ok": true} готово'])
def test_json_from_text(text):
    assert parse_json(text, Shape).ok


def test_no_json():
    assert parse_json("нет", Shape) is None and parse_json('{"ok": ', Shape) is None and parse_json(None, Shape) is None
