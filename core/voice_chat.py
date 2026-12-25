"""Mia in a voice channel. The client brings sound and plays sound; everything else is the same for all clients:
the live model, her character and tools, the history, and going on when the connection ends."""
import asyncio
import json
import logging
import time
from typing import Any, Callable, Optional, Protocol

from core import clock, history
from core.agent import DEFAULT_CHARACTER
from core.client import Answer, ChatClient
from core.live import RATE_IN, Heard, Interrupted, LiveModel, LiveSession, Said, Sound, TurnEnd
from core.llm import ToolCall
from core.prompt import system_prompt
from core.tools import run_tool

logger = logging.getLogger(__name__)

TOOL_PATIENCE_SECONDS = 8  # then Mia goes on talking and gets the result later
INTERRUPT_BYTES = int(0.3 * RATE_IN) * 2
MAX_FAILURES = 5
RECENT_LINES = 30

RULES = """--- YOU ARE IN A VOICE CHANNEL RIGHT NOW ---
You hear people and they hear you. This is a live conversation, not a chat:
- Speak the way people talk: one to three short sentences, no lists, no links, no emojis, no markup, no stage directions.
- Speak the language of the conversation so far, Russian if there is none yet, without an accent. A single word in another language, like 'Sí' or 'Thank you', is nearly always a mishearing: never change the language because of it, only when people really speak whole sentences in another one.
- When there are several people, do not answer everything. Speak when you are addressed, asked, or have something really good to add. When they talk with each other, stay silent.
- If somebody interrupts you, stop and listen.
- What you hear is not perfect. The first syllable of a phrase is often lost, above all while music plays, and then words turn into other words that sound alike: 'олку' may be 'иголку', 'рачно' may be 'мрачно'. If a phrase does not fit the situation, do not take up the strange topic. Think which request that sounds similar would fit. While music is playing, a short phrase out of nowhere is nearly always about the music: another song or genre, stop, next, louder. If you are fairly sure, do it. If only a scrap has reached you, do not answer as if you had understood: ask in a few words what they said. If music is playing then, first call `control_music` with the action listen: the music waits until they have repeated it.
- You hear all people as one stream of sound and may mix up who is speaking. If it matters, ask.
- Links, pictures and long texts go to the text chat of this channel: use the tools for that and say aloud that you have sent it.
- Never say that you have looked something up, sent or saved it unless you have called the tool for it in this conversation. Weather, news, prices and the like: look them up first, or say honestly that you do not know.
- Music goes on while people speak. Never pause it only because somebody says something. If they want to listen, be silent.
- For anything long use `start_background_job`; the result comes to the text chat.
- When you are asked to leave or everybody says goodbye, say goodbye and call `leave_voice`.
Lines with [СИСТЕМА: ...] come from the system, nobody said them. Never read them aloud."""


class Player(Protocol):
    def play(self, pcm: bytes) -> None: ...
    def clear(self) -> None: ...


class VoiceChat:
    def __init__(self, mia: Any, model: LiveModel, client: ChatClient, chat_id: Any, title: str, player: Player,
                 people: Callable[[], list]):
        """`people` returns the Person objects that are in the channel now."""
        self._mia, self._model, self._client = mia, model, client
        self._chat_id, self._title = chat_id, title
        self._player, self._people = player, people
        self._sound: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._session: Optional[LiveSession] = None
        self._spoken = 0  # bytes of speech since the last silence
        self._words_before = 0
        self.words = 0      # how many characters were understood in all
        self.asked = False  # the last thing Mia said was a question
        self._tools: dict = {}
        self._calls: set = set()
        self._speakers: list = []   # who has spoken since the last answer
        self._heard = self._said = self._hello = ""
        self._lines: list = []      # for the next connection
        self._to_save: asyncio.Queue = asyncio.Queue()
        self._last_id = int(time.time() * 1000)
        self.last_sound = time.monotonic()

    # --- from the client ---

    def hear(self, pcm: bytes, speakers: list) -> None:
        """Sound from the channel and the names of those who are speaking."""
        self.last_sound = time.monotonic()
        self._speakers += [s for s in speakers if s not in self._speakers]
        self._put(pcm)
        if not self._spoken:
            self._words_before = self.words
        before, self._spoken = self._spoken, self._spoken + len(pcm)
        if before < INTERRUPT_BYTES <= self._spoken:  # somebody really speaks, it is not a cough: Mia falls silent
            self._player.clear()
            if self._said:
                self._end_turn()

    def quiet(self, pcm: bytes) -> None:
        """Silence right before or after speech."""
        self._put(pcm)

    def silence(self) -> None:
        """Everybody has stopped speaking."""
        if self._spoken:  # the text comes a little later
            asyncio.get_running_loop().call_later(4, self._report, self._spoken / RATE_IN / 2, self._words_before)
        self._spoken = 0
        self._put(None)

    @property
    def is_busy(self) -> bool:
        """A tool is working."""
        return bool(self._calls)

    def _report(self, seconds: float, words_before: int) -> None:
        logger.info(f"Speech of {seconds:.1f} s in {self._chat_id}: {self.words - words_before} characters understood")

    def _put(self, item: Optional[bytes]) -> None:
        if self._sound.full():  # the connection is down: old sound is of no use
            self._sound.get_nowait()
        self._sound.put_nowait(item)

    async def run(self, occasion: str = "") -> None:
        """Talk until cancelled. `occasion` says why Mia is here."""
        chat = await self._mia.open_chat(self._chat_id, True, self._title)
        self._lines = [f"{m.get('role')}: {m.get('text', '')[:300]}" for m in chat.history[-RECENT_LINES:]]
        saving = asyncio.create_task(self._save_lines())
        failures = 0
        self._hello = (f"[СИСТЕМА: Ты только что вошла в голосовой канал. {occasion} "
                       "Поздоровайся вслух одной короткой живой фразой.]")
        try:
            while True:
                started = time.monotonic()
                try:
                    await self._connection(chat)
                    logger.info(f"The live connection in {self._chat_id} ended, opening a new one")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"The live connection in {self._chat_id} broke: {e!r}")
                failures = 0 if time.monotonic() - started > 60 else failures + 1
                if failures >= MAX_FAILURES:
                    raise RuntimeError("The live model does not stay connected")
                await asyncio.sleep(min(10, failures * 2))
        finally:
            for call in list(self._calls):
                call.cancel()
            self._end_turn()
            self._to_save.put_nowait(None)
            try:
                await asyncio.wait_for(saving, 5)
                await asyncio.wait_for(self._compact(), 8)
            except Exception as e:
                logger.error(f"Could not finish the history of {self._chat_id}: {e!r}")

    async def _compact(self) -> None:
        async with self._mia.lock(self._chat_id):
            await history.compact(await self._mia.db.get_chat_context(self._chat_id), self._mia.gatekeeper)

    # --- one connection ---

    async def _connection(self, chat: Any) -> None:
        ctx = self._context(chat)
        self._tools = {n: t for n, t in (await self._mia.toolbox.tools(self._client)).items() if t.in_chat and t.in_voice}
        self._session = await self._model.connect(await self._system(ctx), [t.spec for t in self._tools.values()])
        tasks = []
        try:
            if self._hello:
                await self._session.tell(self._hello)
                self._hello = ""
            tasks = [asyncio.create_task(self._send_sound()), asyncio.create_task(self._receive())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            session, self._session = self._session, None
            await session.close()

    def _context(self, chat: Any) -> Any:
        people = self._people()
        # Private facts of a person may only be used when nobody else listens
        return self._mia.context(chat, self._client, sender=people[0] if len(people) == 1 else None, chat_title=self._title)

    async def _system(self, ctx: Any) -> str:
        settings = await self._mia.db.get_system_settings()
        parts = [await system_prompt(ctx, settings.get("system_instruction") or DEFAULT_CHARACTER), await self._mia.toolbox.prompt(ctx), RULES,
                 f"Channel: {self._title}. People here now: " + (", ".join(f"{p.full_name} (ID {p.id})" for p in self._people()) or "nobody")]
        if self._lines:
            parts.append("What was said and written here before:\n" + "\n".join(self._lines[-RECENT_LINES:]))
        return "\n\n".join(p for p in parts if p)

    async def _send_sound(self) -> None:
        speaking = False
        while True:
            pcm = await self._sound.get()
            if speaking != (pcm is not None):
                speaking = not speaking
                await (self._session.begin() if speaking else self._session.end())
            if pcm is not None:
                await self._session.hear(pcm)

    async def _receive(self) -> None:
        async for event in self._session.events():
            if isinstance(event, Sound):
                self._player.play(event.pcm)
            elif isinstance(event, Heard):
                self._heard += event.text
                self.words += len(event.text.strip())
                if len(self._heard) > 600 and not self._said:  # people talk with each other and Mia listens
                    self._end_turn()
            elif isinstance(event, Said):
                self._said += event.text
                self.asked = self._said.rstrip().endswith("?")
            elif isinstance(event, Interrupted):
                self._player.clear()
                self._end_turn()
            elif isinstance(event, TurnEnd):
                self._end_turn()
            elif isinstance(event, ToolCall):
                call = asyncio.create_task(self._call(self._session, event))
                self._calls.add(call)
                call.add_done_callback(self._calls.discard)

    # --- tools ---

    async def _call(self, session: LiveSession, call: ToolCall) -> None:
        try:
            chat = await self._mia.db.get_chat_context(self._chat_id)
            ctx = self._context(chat)
            running = asyncio.create_task(run_tool(self._tools, ctx, call.name, call.args))
            try:
                done, _ = await asyncio.wait([running], timeout=TOOL_PATIENCE_SECONDS)
                if not done:
                    await session.tool_result(call, {"status": "Still working on it. Go on talking, the result will follow."})
                result = await running
            finally:
                running.cancel()
            if done:
                await session.tool_result(call, result.response)
            elif self._session:
                found = json.dumps(result.response, ensure_ascii=False, default=str)[:8000]
                await self._session.tell(f"[СИСТЕМА: Готов результат {call.name}: {found} Расскажи о нём вслух, если это ещё к месту.]")
            if result.outbox:
                async with self._mia.lock(self._chat_id):
                    await self._mia.send(self._client, chat, Answer("", result.outbox))
        except Exception as e:
            logger.error(f"Tool {call.name} in {self._chat_id} failed: {e!r}")

    # --- history ---

    def _end_turn(self) -> None:
        """Write down what was said, as whole sentences and not in pieces."""
        heard, said = self._heard.strip(), self._said.strip()
        speakers, self._heard, self._said = ", ".join(self._speakers), "", ""
        if heard:
            self._speakers = []
            self._note("user", f"[{speakers or 'Кто-то'}]: 🎙 {heard}")
        if said:
            self._note("model", f"🎙 {said}")

    def _note(self, role: str, text: str) -> None:
        self._last_id += 1
        self._lines = [*self._lines, f"{role}: {text[:300]}"][-RECENT_LINES:]
        self._to_save.put_nowait((role, text, self._last_id))

    async def _save_lines(self) -> None:
        while line := await self._to_save.get():
            role, text, number = line
            try:
                async with self._mia.lock(self._chat_id):
                    chat = await self._mia.db.get_chat_context(self._chat_id)
                    await chat.add_message(role, text, number, timestamp=clock.stamp(clock.now()))
            except Exception as e:
                logger.error(f"Could not save what was said in {self._chat_id}: {e}")
