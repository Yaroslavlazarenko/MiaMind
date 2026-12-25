"""OpenAI (GPT) and every service that offers the same Chat Completions API."""
import base64
import json
import logging

from openai import AsyncOpenAI

from core.llm import LLMProvider, Media, Message, Reply, Request, ToolCall, ToolReturn

logger = logging.getLogger(__name__)


def _content(part) -> dict:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    data = base64.b64encode(part.data).decode()
    if part.mime.startswith("image/"):
        return {"type": "image_url", "image_url": {"url": f"data:{part.mime};base64,{data}"}}
    if part.mime == "application/pdf":
        return {"type": "file", "file": {"filename": "document.pdf", "file_data": f"data:{part.mime};base64,{data}"}}
    return {"type": "text", "text": f"[Здесь файл {part.mime}: эта модель не может его открыть]"}


def _messages(message: Message) -> list:
    """One message of ours can be several here: every tool result is a message of its own."""
    if message.role == "assistant":
        out: dict = {"role": "assistant", "content": "\n".join(p for p in message.parts if isinstance(p, str)) or None}
        calls = [p for p in message.parts if isinstance(p, ToolCall)]
        if calls:
            out["tool_calls"] = [{"id": c.id, "type": "function", "function": {
                "name": c.name, "arguments": json.dumps(c.args, ensure_ascii=False)}} for c in calls]
        return [out]
    results = [{"role": "tool", "tool_call_id": p.call.id, "content": json.dumps(p.response, ensure_ascii=False, default=str)}
               for p in message.parts if isinstance(p, ToolReturn)]
    rest = [_content(p) for p in message.parts if isinstance(p, (str, Media))]
    return results + ([{"role": "user", "content": rest}] if rest else [])


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self, config):
        if not config.openai_api_key:
            raise ValueError("OPENAI_API_KEY is not set")
        self._client = AsyncOpenAI(api_key=config.openai_api_key, base_url=config.openai_base_url or None)

    async def generate(self, request: Request) -> Reply:
        messages = [{"role": "system", "content": request.system}] if request.system else []
        for m in request.messages:
            messages += _messages(m)
        # `temperature` is left out: the reasoning models refuse it
        options: dict = {}
        if request.tools:
            options["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}} for t in request.tools]
            options["tool_choice"] = "auto" if request.use_tools else "none"
        if request.schema:
            options["response_format"] = {"type": "json_schema", "json_schema": {
                "name": request.schema.__name__, "schema": request.schema.model_json_schema()}}

        response = await self._client.chat.completions.create(model=request.model, messages=messages, **options)
        if not response.choices:
            return Reply(Message("assistant", []), model=response.model or request.model, empty=True)
        choice = response.choices[0]
        text = choice.message.content or ""
        refusal = getattr(choice.message, "refusal", None)
        if refusal or choice.finish_reason == "content_filter":
            return Reply(Message("assistant", []), model=response.model, blocked=refusal or "content filter")
        calls = []
        for c in choice.message.tool_calls or []:
            if c.type != "function":
                continue
            try:
                args = json.loads(c.function.arguments or "{}")
            except ValueError:  # cut off or badly written: the tool will answer what is missing
                logger.warning(f"Unreadable arguments for {c.function.name}")
                args = {}
            calls.append(ToolCall(c.function.name, args if isinstance(args, dict) else {}, c.id))
        return Reply(Message("assistant", ([text] if text else []) + calls), text, calls, response.model or request.model,
                     empty=not text and not calls)
