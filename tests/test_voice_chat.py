"""The spoken conversation, with a live model that is played by the test."""
import asyncio

from conftest import needs_mongo, with_mia
from core import voice_chat
from core.live import Heard, Interrupted, LiveModel, LiveSession, Said, Sound, TurnEnd
from core.llm import ToolCall
from core.tools import Connector, Image, Person, ToolResult, tool
from core.voice_chat import VoiceChat


class FakeSession(LiveSession):
    def __init__(self):
        self.heard, self.told, self.results, self.coming, self.marks, self.closed = b"", [], [], asyncio.Queue(), [], False

    async def hear(self, pcm):
        self.heard += pcm

    async def begin(self):
        self.marks.append("begin")

    async def end(self):
        self.marks.append("end")

    async def tell(self, text):
        self.told.append(text)

    async def tool_result(self, call, response):
        self.results.append((call.name, response))

    async def events(self):
        while (event := await self.coming.get()) is not None:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        self.closed = True


class FakeModel(LiveModel):
    def __init__(self):
        self.sessions, self.systems, self.tools = [], [], []

    async def connect(self, system, tools):
        self.systems.append(system)
        self.tools = [t.name for t in tools]
        self.sessions.append(FakeSession())
        return self.sessions[-1]


class FakePlayer:
    def __init__(self):
        self.sound, self.cleared = b"", 0

    def play(self, pcm):
        self.sound += pcm

    def clear(self):
        self.cleared += 1


class Things(Connector):
    name = "things"

    @tool
    async def draw(self, ctx, what: str) -> ToolResult:
        """Draw."""
        return ToolResult({"result": "ok"}, outbox=[Image(b"x", what)])

    @tool
    async def think(self, ctx) -> dict:
        """Slow."""
        await asyncio.sleep(0.3)
        return {"answer": 42}

    @tool(in_voice=False)
    async def mute(self, ctx) -> dict:
        """Not here."""


@needs_mongo
def test_conversation(monkeypatch):
    monkeypatch.setattr(voice_chat, "TOOL_PATIENCE_SECONDS", 0.1)

    async def scenario(mia, client):
        model, player = FakeModel(), FakePlayer()
        talk = VoiceChat(mia, model, client, "fake:v", "Сервер / Общий", player, lambda: [Person("fake:1", "Оля"), Person("fake:2", "Ян")])
        task = asyncio.create_task(talk.run("Тебя позвала Оля."))
        await asyncio.sleep(0.2)
        first, = model.sessions
        assert "Тебя позвала Оля" in first.told[0] and model.tools == ["draw", "think"]
        assert "VOICE CHANNEL" in model.systems[0] and "Оля (ID fake:1), Ян (ID fake:2)" in model.systems[0]

        talk.silence()  # nobody has spoken yet
        talk.hear(b"a", ["Оля"])
        talk.quiet(b"b")
        talk.silence()
        for event in (Heard("Мия, "), Heard("привет"), Sound(b"12"), Said("Привет, "), Said("Оля"), TurnEnd(),
                      Sound(b"3"), Said("А ещё"), Interrupted(), ToolCall("draw", {"what": "кот"}, "a"), ToolCall("think", {}, "b")):
            first.coming.put_nowait(event)
        await asyncio.sleep(0.2)
        assert first.heard == b"ab" and first.marks == ["begin", "end"] and player.sound == b"123" and player.cleared == 1
        assert first.results[0] == ("draw", {"result": "ok"}) and "Still working" in str(first.results[1])
        assert [i.prompt for i in client.outbox] == ["кот"]
        cleared = player.cleared
        talk.hear(bytes(6000), ["Ян"])
        assert player.cleared == cleared
        talk.hear(bytes(6000), ["Ян"])
        talk.hear(bytes(6000), ["Ян"])
        assert player.cleared == cleared + 1  # speaking for a while interrupts Mia, once
        talk._speakers.clear()
        await asyncio.sleep(0.3)
        assert "42" in first.told[1]

        first.coming.put_nowait(RuntimeError("the connection broke"))  # and Mia goes on
        await asyncio.sleep(2.3)
        assert first.closed and len(model.sessions) == 2 and not model.sessions[1].told
        assert "Привет, Оля" in model.systems[1] and not task.done()
        model.sessions[1].coming.put_nowait(Heard("пока"))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        chat = await mia.db.get_chat_context("fake:v")
        assert [m["text"] for m in chat.history] == ["[Оля]: 🎙 Мия, привет", "🎙 Привет, Оля", "🎙 А ещё", "[Кто-то]: 🎙 пока"]
        assert chat.is_group and model.sessions[1].closed
    with_mia(scenario, connectors=[Things()])


@needs_mongo
def test_model_that_never_connects(monkeypatch):
    monkeypatch.setattr(voice_chat, "MAX_FAILURES", 1)

    class Down(LiveModel):
        async def connect(self, system, tools):
            raise OSError("down")

    async def scenario(mia, client):
        talk = VoiceChat(mia, Down(), client, "fake:v", "x", FakePlayer(), list)
        result, = await asyncio.wait_for(asyncio.gather(talk.run(), return_exceptions=True), 5)
        assert "does not stay connected" in str(result)
    with_mia(scenario)
