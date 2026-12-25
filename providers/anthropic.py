"""Anthropic (Claude), directly or through a gateway with the same API."""
import base64
import json

from anthropic import AsyncAnthropic, transform_schema

from core.llm import LLMProvider, Media, Message, Reply, Request, ToolCall, ToolReturn

MAX_TOKENS = 16000
IMAGES = ("image/jpeg", "image/png", "image/gif", "image/webp")


def _block(part) -> dict:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if isinstance(part, ToolCall):
        return {"type": "tool_use", "id": part.id, "name": part.name, "input": part.args}
    if isinstance(part, ToolReturn):
        return {"type": "tool_result", "tool_use_id": part.call.id, "is_error": bool(part.response.get("error")),
                "content": json.dumps(part.response, ensure_ascii=False, default=str)}
    if isinstance(part, Media) and (part.mime in IMAGES or part.mime == "application/pdf"):
        return {"type": "image" if part.mime in IMAGES else "document", "source": {
            "type": "base64", "media_type": part.mime, "data": base64.b64encode(part.data).decode()}}
    return {"type": "text", "text": f"[Здесь файл {part.mime}: эта модель не может его открыть]"}


def _message(message: Message) -> dict:
    if message.native and message.native[0] == "anthropic":
        return {"role": "assistant", "content": message.native[1]}
    return {"role": message.role, "content": [_block(p) for p in message.parts if p != ""]}


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(self, config):
        if not config.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set")
        self._client = AsyncAnthropic(api_key=config.anthropic_api_key, base_url=config.anthropic_base_url or None)
        # When a safety check refuses a request, Anthropic can pass it on to another of its models.
        # Gateways do not know this option.
        self._extra = {} if config.anthropic_base_url else {
            "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

    async def generate(self, request: Request) -> Reply:
        messages = [_message(m) for m in request.messages]
        if messages and messages[0]["role"] == "assistant":  # a conversation has to start with the user
            messages.insert(0, {"role": "user", "content": "[Начало сохранённой истории чата]"})
        # `temperature` is left out: current models refuse it
        options: dict = dict(self._extra)
        if request.system:
            options["system"] = request.system
        if request.tools:
            options["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                                for t in request.tools]
            options["tool_choice"] = {"type": "auto" if request.use_tools else "none"}
            options["cache_control"] = {"type": "ephemeral"}  # the next step of the tool loop repeats all of this
        if request.schema:
            options["output_config"] = {"format": {"type": "json_schema", "schema": transform_schema(request.schema)}}

        endpoint = self._client.beta.messages if self._extra else self._client.messages
        response = await endpoint.create(model=request.model, max_tokens=MAX_TOKENS, messages=messages, **options)

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            return Reply(Message("assistant", []), model=response.model,
                         blocked=str(getattr(details, "category", None) or "refusal"))
        text = "".join(b.text for b in response.content if b.type == "text")
        # With any other stop reason a call may be cut off in the middle
        calls = [ToolCall(b.name, dict(b.input or {}), b.id) for b in response.content if b.type == "tool_use"] \
            if response.stop_reason == "tool_use" else []
        # Sent back unchanged with the tool results, including the model's hidden thoughts
        native = ("anthropic", response.content) if response.content else None
        return Reply(Message("assistant", ([text] if text else []) + calls, native), text, calls, response.model,
                     empty=not text and not calls)
