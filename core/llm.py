"""Mia talks to any language model through these types. Nothing here knows about Gemini, GPT or Claude:
the code for each of them lives in `providers/` and translates to and from its own API.

A model is written as `provider:model`, for example `anthropic:claude-opus-5-6` or `openai:gpt-4o`.
A name without a provider is a Gemini model, as in older settings.
"""
import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Type, TypeVar, Union

from pydantic import BaseModel

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

MAIN, LIGHT = "main", "light"


@dataclass
class Media:
    data: bytes
    mime: str


@dataclass
class ToolCall:
    name: str
    args: dict
    id: str = ""


@dataclass
class ToolReturn:
    call: ToolCall
    response: dict


Part = Union[str, Media, ToolCall, ToolReturn]


@dataclass
class Message:
    role: str  # "user" or "assistant"
    parts: list
    # The provider's own copy of an answer, (provider name, object). It is sent back unchanged,
    # because models attach hidden reasoning to their tool calls and want to see it again.
    native: Optional[tuple] = None


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict  # JSON schema


@dataclass
class Reply:
    message: Message
    text: str = ""
    tool_calls: list = field(default_factory=list)
    model: str = ""
    blocked: Optional[str] = None  # the reason, when the provider refused to answer
    empty: bool = False            # the service returned nothing at all, worth one more try


@dataclass
class Request:
    model: str
    messages: list
    system: str = ""
    tools: list = field(default_factory=list)
    use_tools: bool = True  # False: the tools stay visible, but the model must answer with text
    temperature: Optional[float] = None  # a wish: some providers no longer accept it
    schema: Optional[Type[BaseModel]] = None


class LLMProvider(ABC):
    name: str

    @abstractmethod
    async def generate(self, request: Request) -> Reply:
        """Ask the model. Raises an exception when the service is unavailable."""

    def sees(self, mime: str) -> bool:
        """Can this model look at such a file? Other files are replaced by a short note."""
        return mime.startswith("image/") or mime == "application/pdf"

    def configure(self, settings: dict) -> None:
        """Take over settings that were changed in the database while Mia is running."""


def split_model(spec: str) -> tuple:
    provider, sep, model = (spec or "").partition(":")
    return (provider.strip().lower(), model.strip()) if sep else ("gemini", provider.strip())


def parse_json(text: str, schema: Type[T]) -> Optional[T]:
    """Read an object from a model's answer, also when it is wrapped in a code block or in prose."""
    clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
    found = re.search(r"\{.*\}", clean, flags=re.S)
    try:
        return schema.model_validate(json.loads(found.group(0))) if found else None
    except ValueError:  # broken JSON or a wrong shape
        return None


class LLM:
    """Chooses the provider and the model for each request."""

    def __init__(self, config, load_settings: Callable, create_provider: Callable):
        self._config = config
        self._load_settings = load_settings
        self._create = create_provider
        self._providers: dict = {}

    async def _resolve(self, role: str) -> tuple:
        settings = await self._load_settings()
        if role == LIGHT:
            spec = settings.get("light_model") or self._config.light_model or \
                settings.get("gemini_gatekeeper_model") or self._config.gemini_gatekeeper_model
        else:
            spec = settings.get("model") or self._config.model or \
                settings.get("gemini_api_model") or self._config.gemini_api_model
        name, model = split_model(spec)
        if name not in self._providers:
            self._providers[name] = self._create(name, self._config)
        provider = self._providers[name]
        provider.configure(settings)
        return provider, model

    async def sees(self, mime: str, role: str = MAIN) -> bool:
        return (await self._resolve(role))[0].sees(mime)

    async def generate(self, messages: list, *, role: str = MAIN, **options: Any) -> Reply:
        provider, model = await self._resolve(role)
        return await provider.generate(Request(model=model, messages=messages, **options))

    async def ask(self, *parts: Part, role: str = MAIN, **options: Any) -> str:
        """One question, one text answer."""
        return (await self.generate([Message("user", list(parts))], role=role, **options)).text.strip()

    async def ask_json(self, schema: Type[T], *parts: Part, role: str = MAIN, **options: Any) -> Optional[T]:
        """One question, one answer of the given shape, or None."""
        return parse_json(await self.ask(*parts, role=role, schema=schema, **options), schema)
