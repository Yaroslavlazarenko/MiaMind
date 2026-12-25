import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import mia as mia_module  # noqa: E402
from core.client import ChatClient, NotAllowed, NotDelivered, Sent  # noqa: E402
from core.database import DatabaseManager  # noqa: E402
from core.gatekeeper import Gatekeeper  # noqa: E402
from core.llm import Message, Reply, ToolCall  # noqa: E402
from core.mia import Mia  # noqa: E402
from core.tools import Toolbox  # noqa: E402

URI = os.getenv("MONGO_TEST_URI")
needs_mongo = pytest.mark.skipif(not URI, reason="MONGO_TEST_URI is not set")


def say(text="", *calls, **more):
    """A reply of the fake model: text and tool calls as (name, arguments)."""
    calls = [ToolCall(name, args, f"call_{i}") for i, (name, args) in enumerate(calls)]
    return Reply(Message("assistant", ([text] if text else []) + calls), text, calls, "fake", **more)


class FakeLLM:
    """Answers with the given replies in order and repeats the last one. Keeps all requests."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies) or [say("Привет!")], []

    async def generate(self, messages, *, role="main", **options):
        self.requests.append(SimpleNamespace(messages=list(messages), role=role, **options))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def ask(self, *parts, **options):
        return (await self.generate([Message("user", list(parts))], **options)).text

    async def ask_json(self, schema, *parts, **options):
        from core.llm import parse_json
        return parse_json(await self.ask(*parts, schema=schema, **options), schema)

    async def sees(self, mime, role="main"):
        return True


class FakeClient(ChatClient):
    name = "fake"
    can_deliver = frozenset({"voice", "image", "audio"})

    def __init__(self, allowed=True, fail_after=None):
        self.sent, self.outbox, self.allowed, self.fail_after = [], [], allowed, fail_after

    async def run(self):
        pass

    async def can_send(self, chat_id):
        return self.allowed

    async def deliver(self, chat, answer, reply_to=None):
        self.outbox += answer.outbox
        for part in answer.text.split("\n\n") if answer.text else []:
            if self.allowed == "changed":
                raise NotAllowed("blocked")
            if self.fail_after is not None and len(self.sent) >= self.fail_after:
                if not self.sent:
                    raise NotDelivered("down")
                return
            self.sent.append(part)
            yield Sent(1000 + len(self.sent), part, "2026-01-01 10:00")


def with_mia(scenario, *replies, connectors=(), client=None):
    """Run `scenario(mia, client)` on an empty database."""
    async def run():
        db = DatabaseManager(URI, f"mia_test_{os.getpid()}")
        await db.client.drop_database(db.db.name)
        await db.connect()
        llm, toolbox = FakeLLM(*replies), Toolbox(list(connectors))
        mia, fake = Mia(db, llm, toolbox, Gatekeeper(llm, toolbox)), client or FakeClient()
        mia.add_client(fake)
        try:
            return await scenario(mia, fake)
        finally:
            await mia.close()
            await db.client.drop_database(db.db.name)
            await db.close()
    return asyncio.run(run())


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(mia_module, "QUIET_SECONDS", 0.05)
