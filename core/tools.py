"""How tools are described and run. The tools themselves live in `connectors/` and in the clients.

    class Weather(Connector):
        name = "weather"

        @tool
        async def get_weather(self, ctx: Context, city: str) -> dict:
            \"\"\"Shown to the model, so say when to call it.\"\"\"
            return {"temperature": 21}

A tool returns a dictionary for the model, or a ToolResult when it also has pictures to show to the
model or something to send to the chat.
"""
import inspect
import logging
from abc import ABC
from dataclasses import dataclass, field
from typing import Annotated, Any, Awaitable, Callable, Optional, Union, get_args, get_origin, get_type_hints

from pydantic import BeforeValidator, TypeAdapter, ValidationError, WithJsonSchema, create_model

from core.llm import ToolSpec

logger = logging.getLogger(__name__)


# --- What Mia can send to a chat. Every client delivers these in its own way. ---

@dataclass
class Voice:
    data: bytes  # ogg/opus
    text: str


@dataclass
class Image:
    data: bytes
    prompt: str
    caption: str = ""


@dataclass
class Audio:
    title: str
    performer: str
    path: str = ""
    url: str = ""
    caption: str = ""
    generated: bool = False


@dataclass
class ClientAction:
    """Something only one client understands, such as a sticker or a reaction."""
    name: str
    args: dict


@dataclass
class ToolResult:
    response: dict
    media: list = field(default_factory=list)    # Media for the model to look at
    media_note: str = ""                         # what to tell the model about it
    outbox: list = field(default_factory=list)   # Voice, Image, Audio or ClientAction for the chat
    stop: bool = False                           # end the turn without a text answer
    silent: bool = False                         # when Mia talks aloud, there is nothing more to say about it


@dataclass
class Person:
    id: Any
    first_name: str = ""
    last_name: str = ""
    username: str = ""
    language: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.first_name or ''} {self.last_name or ''}".strip()


@dataclass
class Context:
    """The conversation a tool is called from."""
    chat: Any            # core.database.ChatContext
    db: Any
    llm: Any
    client: Any = None   # core.client.ChatClient
    jobs: Any = None     # core.jobs.Jobs
    accounts: Any = None  # core.accounts.Accounts
    groups: Any = None    # core.groups.Groups
    sender: Optional[Person] = None  # None when Mia acts on her own, for example on a schedule
    chat_title: str = ""
    message_id: Optional[int] = None
    timestamp: str = ""
    aloud: bool = False  # talking in a voice channel
    # Descriptions of avatars and the like, prepared by the client
    profile: dict = field(default_factory=dict)
    job: Any = None      # core.jobs.JobProgress when running as (or eligible to become) a background job

    @property
    def nearby(self) -> dict:
        """Other chats whose history and memory belong here too, as {id: name}, such as the voice channel beside a text channel or a linked group."""
        if not self.chat:
            return {}
        if self.groups:
            return self.groups.nearby(self.client, self.chat.id)
        return self.client.nearby(self.chat.id) if self.client else {}


def parse_id(value: Any) -> Any:
    """Telegram ids are numbers; ids of other clients are text such as `discord:42`."""
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    return int(text) if text.lstrip("-").isdigit() else text


UserId = Annotated[Union[int, str], BeforeValidator(parse_id), WithJsonSchema({"type": "string"})]


@dataclass
class Tool:
    spec: ToolSpec
    run: Callable[[Context, dict], Awaitable[Union[dict, ToolResult]]]
    connector: str = ""
    read_only: bool = False  # safe for the gatekeeper, which only looks things up
    web: bool = False        # finds or reads pages, used for Mia's own research
    in_chat: bool = True     # False: too slow for a conversation, only for work in the background
    in_voice: bool = False   # True: also while talking aloud. Few tools: the live model calls what it sees, asked or not. A background job has them all

    @property
    def name(self) -> str:
        return self.spec.name


def tool(function: Callable = None, **options: Any):
    """Mark a connector's method as a tool. Name, description and parameters come from the method."""
    def mark(f):
        f._tool_options = options
        return f
    return mark(function) if function else mark


def _plain_type(annotation: Any) -> Any:
    """Optional[X] -> X: a parameter that may be missing is simply not required."""
    if get_origin(annotation) is Union:
        rest = [a for a in get_args(annotation) if a is not type(None)]
        if len(rest) == 1:
            return rest[0]
    return annotation


def _make_tool(connector: "Connector", method: Callable) -> Tool:
    hints = get_type_hints(method, include_extras=True)
    params = list(inspect.signature(method).parameters.values())[1:]  # without ctx
    properties, required, fields = {}, [], {}
    for p in params:
        plain = _plain_type(hints[p.name])
        properties[p.name] = TypeAdapter(plain).json_schema()
        if p.default is inspect.Parameter.empty:
            required.append(p.name)
            fields[p.name] = (plain, ...)
        else:
            fields[p.name] = (Optional[plain], p.default)
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    model = create_model(f"{method.__name__}_args", **fields)

    async def run(ctx: Context, args: dict):
        # Models like to send null or "5": null means the default, numbers in quotes are fine
        try:
            checked = model.model_validate({k: v for k, v in args.items() if v is not None})
        except ValidationError as e:
            problems = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
            return {"error": f"Wrong arguments: {problems}"}
        return await method(ctx, **{name: getattr(checked, name) for name in fields})

    return Tool(ToolSpec(method.__name__, inspect.getdoc(method) or "", schema), run, connector.name,
                **method._tool_options)


class Connector(ABC):
    """A set of tools that belong together. Switch connectors on and off with CONNECTORS in `.env`."""
    name: str
    requires: str = ""  # "voice", "image", "audio" or "aloud": the client must be able to do it

    def __init__(self) -> None:
        methods = (getattr(self, n) for n in dir(type(self)) if hasattr(getattr(type(self), n), "_tool_options"))
        ordered = sorted(methods, key=lambda m: m.__func__.__code__.co_firstlineno)
        self._tools = [_make_tool(self, m) for m in ordered]

    async def tools(self) -> list:
        return self._tools

    async def prompt(self, ctx: Context) -> str:
        """Rules and facts for the system prompt, read before every answer.
        With `ctx.aloud` no word about tools that are not `in_voice`: the live model calls what it reads about."""
        return ""

    async def enrich(self, ctx: Context, batch: Any) -> None:
        """Add to incoming messages what the model cannot see by itself, such as the video behind a link."""

    async def close(self) -> None:
        """Release connections."""


class Toolbox:
    """The tools and prompts of all connectors that make sense in one conversation."""

    def __init__(self, connectors: list):
        self.connectors = connectors

    def _active(self, client: Any) -> list:
        own = list(getattr(client, "connectors", ()) or ())
        can_send = getattr(client, "can_deliver", frozenset())
        return own + [c for c in self.connectors if not c.requires or client is None or c.requires in can_send]

    async def tools(self, client: Any = None) -> dict:
        found: dict = {}
        for connector in self._active(client):
            try:
                for t in await connector.tools():
                    found.setdefault(t.name, t)
            except Exception as e:  # one broken connector must not silence Mia
                logger.error(f"Connector {connector.name} is unavailable: {e}")
        return found

    async def prompt(self, ctx: Context) -> str:
        texts = []
        for connector in self._active(ctx.client):
            try:
                texts.append((await connector.prompt(ctx)).strip())
            except Exception as e:
                logger.error(f"Connector {connector.name} could not add to the prompt: {e}")
        return "\n\n".join(t for t in texts if t)

    async def enrich(self, ctx: Context, batch: Any) -> None:
        for connector in self._active(ctx.client):
            try:
                await connector.enrich(ctx, batch)
            except Exception as e:
                logger.error(f"Connector {connector.name} could not read the messages: {e}", exc_info=True)

    async def close(self) -> None:
        for connector in self.connectors:
            await connector.close()


async def run_tool(tools: dict, ctx: Context, name: str, args: dict) -> ToolResult:
    """Run one call. A failure becomes an answer for the model, never an exception."""
    found = tools.get(name)
    if not found:
        return ToolResult({"error": f"Unknown tool: {name}"})
    logger.info(f"Tool {found.connector}.{name}: {str(args)[:300]}")
    try:
        result = await found.run(ctx, args)
    except Exception as e:
        logger.error(f"Tool {name} failed: {e}", exc_info=True)
        return ToolResult({"error": str(e) or type(e).__name__})
    return result if isinstance(result, ToolResult) else ToolResult(result)
