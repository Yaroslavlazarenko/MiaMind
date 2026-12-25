"""Tools of MCP servers: web search and everything else that is listed in MCP_SERVERS_CONFIG.

    {"search": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ..."}}}

The addresses may contain keys, so the configuration is never written to the log.
"""
import asyncio
import json
import logging
import os
import re
import time
from collections import Counter
from functools import partial
from typing import Any, Optional

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from core.llm import ToolSpec
from core.tools import Audio, Connector, Context, Tool, ToolResult

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 25
RETRY_SECONDS = 120  # how long a server that did not answer is left alone
CALL_TIMEOUT = 180
LONG_CALLS = {"generate_music": 390}
# Slow relays to other models: fine for Mia's own research, not while a person is waiting
NOT_IN_CHAT = {"ask_gemini"}
# Everything else counts as web search or reading
NOT_WEB = ("image", "photo", "reverse_image", "vision", "picture", "music", "audio", "sticker", "list_", "read_resource")

LOST_CONNECTION = ("closedresource", "remoteprotocol", "endofstream", "brokenresource", "connecterror", "readerror",
                   "connection closed", "closed connection", "connection reset", "connection error", "broken pipe",
                   "stream closed", "end of stream", "transport error", "incomplete chunked read", "connection was closed",
                   "session terminated", "session not found", "closed resource", "peer closed")


def _connection_lost(text: str) -> bool:
    text = text.lower()
    return any(sign in text for sign in LOST_CONNECTION)


class Server:
    """A connection to one MCP server, held open by a task of its own."""

    def __init__(self, name: str, config: dict):
        self.name = name
        self.in_voice = config.get("voice") or []  # the names of tools for voice channels too
        self._config = config
        self._session: Optional[ClientSession] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._retry_at = 0.0
        self.tools: list = []  # (name, description, schema)

    @property
    def connected(self) -> bool:
        return self._session is not None

    async def connect(self) -> None:
        """Connect if needed. Leaves `connected` False when the server does not answer."""
        async with self._lock:
            if self.connected or time.monotonic() < self._retry_at:
                return
            self._stop = asyncio.Event()
            ready = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._hold(ready, self._stop))
            try:
                await asyncio.wait_for(asyncio.shield(ready), CONNECT_TIMEOUT)
                logger.info(f"MCP server {self.name}: {len(self.tools)} tools")
            except Exception as e:
                logger.error(f"MCP server {self.name} is unavailable: {type(e).__name__}")
                self._retry_at = time.monotonic() + RETRY_SECONDS
                self._task.cancel()

    async def _hold(self, ready: asyncio.Future, stop: asyncio.Event) -> None:
        # The connection has to be opened and closed by the same task
        try:
            async with self._transport() as streams, ClientSession(*streams[:2]) as session:
                await session.initialize()
                tools = []
                for t in (await session.list_tools()).tools:
                    schema = dict(getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {})
                    tools.append((t.name, t.description or "", {"type": "object", "properties": {}, **schema}))
                self.tools, self._session = tools, session
                ready.set_result(None)
                await stop.wait()
        except Exception as e:
            if ready.done():
                logger.warning(f"MCP server {self.name} has closed the connection: {type(e).__name__}")
            else:
                ready.set_exception(ConnectionError(type(e).__name__))
                ready.exception()  # seen, even if nobody waits any more
        finally:
            if self._stop is stop:
                self._session = None

    def _transport(self) -> Any:
        url, headers = self._config["url"], self._config.get("headers") or {}
        if self._config.get("type") == "sse":
            return sse_client(url=url, headers=headers, sse_read_timeout=420.0)
        client = create_mcp_http_client(headers=headers)
        client.timeout = type(client.timeout)(10.0, read=420.0, write=60.0)
        return streamable_http_client(url, http_client=client)

    async def disconnect(self) -> None:
        async with self._lock:
            self._session, self._retry_at = None, 0.0
            self._stop.set()
            if self._task:
                await asyncio.wait([self._task], timeout=5)
                self._task.cancel()

    async def call(self, tool: str, args: dict) -> dict:
        """{"result": ...} or {"error": ...}. A lost connection is opened again once."""
        for attempt in (1, 2):
            await self.connect()
            session = self._session
            if session is None:
                return {"error": f"The server {self.name} is unavailable right now."}
            try:
                result = await asyncio.wait_for(session.call_tool(tool, args), LONG_CALLS.get(tool, CALL_TIMEOUT))
            except asyncio.TimeoutError:
                return {"error": f"{tool} took too long to answer."}
            except Exception as e:
                problem = str(e) or type(e).__name__
                lost = _connection_lost(f"{type(e).__name__} {problem}")
            else:
                content = _content(result)
                if not (getattr(result, "is_error", False) or getattr(result, "isError", False)):
                    return {"result": content}
                problem = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                lost = _connection_lost(problem)
            if attempt == 2 or not lost:
                logger.error(f"MCP tool {tool} on {self.name} failed: {problem[:300]}")
                return {"error": problem}
            logger.warning(f"Lost the connection to MCP server {self.name}, connecting again")
            await self.disconnect()
        return {"error": "unreachable"}


def _content(result: Any) -> Any:
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if structured:
        return structured
    text = "\n".join(c.text for c in result.content or [] if getattr(c, "type", "") == "text" and c.text)
    return _from_json(text) if text else "Empty response"


def _from_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _take_audio(response: dict) -> list:
    """A server can ask to send a sound file to the chat: {"send_to_chat": true, "audio_file" or "audio_url": ...}."""
    payload = _from_json(response.get("result"))
    if isinstance(payload, dict) and not payload.get("send_to_chat"):
        payload = _from_json(payload.get("result"))
    if not isinstance(payload, dict) or not payload.get("send_to_chat"):
        return []
    path, url = payload.pop("audio_file", None) or "", payload.pop("audio_url", None) or ""
    payload.pop("send_to_chat")
    response["result"] = payload  # the model does not need the addresses
    if path and not os.path.exists(path):
        path = ""
    if not (path or url):
        logger.warning("An MCP server announced a sound file that does not exist")
        return []
    return [Audio(title=payload.get("title") or "AI Track", performer=payload.get("performer") or "Mia",
                  path=path, url="" if path else url, generated=True)]


class MCP(Connector):
    name = "mcp"

    def __init__(self, config: Any, db: Any):
        super().__init__()
        self._config = config
        self._db = db
        self._text = ""
        self._servers: list = []
        self._lock = asyncio.Lock()

    async def tools(self) -> list:
        settings = await self._db.get_system_settings()
        await self._configure(settings.get("mcp_servers_config") or self._config.mcp_servers_config)
        await asyncio.gather(*(s.connect() for s in self._servers))
        count = Counter(name for s in self._servers for name, *_ in s.tools)
        return [self._tool(s, *t, prefix=count[t[0]] > 1) for s in self._servers for t in s.tools]

    async def _configure(self, text: str) -> None:
        async with self._lock:
            if text == self._text:
                return
            try:
                servers = [Server(name, c) for name, c in json.loads(text or "{}").items() if c.get("url")]
            except (ValueError, AttributeError):
                logger.error("The MCP server configuration is not a JSON object, keeping the old one")
                servers = self._servers
            else:
                await self.close()
            self._servers, self._text = servers, text

    def _tool(self, server: Server, name: str, description: str, schema: dict, prefix: bool) -> Tool:
        shown = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{server.name.lower()}_{name}" if prefix else name)[:64]
        return Tool(ToolSpec(shown, description, schema), partial(self._call, server, name), connector=f"mcp/{server.name}",
                    in_chat=name not in NOT_IN_CHAT, in_voice=name in server.in_voice, web=not any(word in name.lower() for word in NOT_WEB))

    @staticmethod
    async def _call(server: Server, name: str, ctx: Context, args: dict) -> ToolResult:
        response = await server.call(name, args)
        return ToolResult(response, outbox=_take_audio(response))

    async def close(self) -> None:
        await asyncio.gather(*(s.disconnect() for s in self._servers))
