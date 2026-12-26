"""Mia in a voice channel. The client brings sound and plays sound; everything else is the same for all clients:
the live model, her character and tools, the history, and going on when the connection ends."""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional, Protocol

from core import clock, history
from core.agent import DEFAULT_CHARACTER
from core.attention import MORE, YES, Attention
from core.client import Answer, ChatClient
from core.gatekeeper import mentions_mia
from core.live import RATE_IN, Heard, Interrupted, LiveModel, LiveSession, Said, Sound, TurnEnd
from core.llm import ToolCall
from core.pictures import name_card
from core.prompt import system_prompt
from core.tools import Person, run_tool

logger = logging.getLogger(__name__)

TOOL_PATIENCE_SECONDS = 8  # then Mia goes on talking and gets the result later
LEAD = bytes(int(0.4 * RATE_IN) * 2)  # silence before speech: the model understands clipped first words better
LETTERS_PER_SECOND = 25    # nobody speaks faster
WORDS_SECONDS = 3          # the words of a turn do not come later than this
COUGH_SECONDS = 0.5        # a shorter sound while Mia speaks is nothing that the model needs to hear
START_INTERRUPT_SECONDS = 0.5  # before her audio begins: avoid talking over somebody who started speaking
INTERRUPT_SECONDS = 0.8    # while Mia speaks out loud: shorter sounds do not pause her
GO_ON_SECONDS = 0.4        # after Floor's silence tail: if no words came by then, she finishes her sentence
STALE_SECONDS = 8          # after a longer stop nobody needs the rest of it
SILENCE_BYTES = int(0.3 * RATE_IN) * 2  # of a pause that the model hears: after a second it would answer into the pause by itself
MORE_SECONDS = 1.5         # to wait for the rest of a sentence that breaks off
REPLY_SECONDS = 20         # after a question of Mia the next words are for her
PAUSE_SECONDS = 0.6        # without new sound of Mia: she has finished her sentence
MAX_FAILURES = 5
RECENT_LINES = 30

RULES = """--- YOU ARE IN A VOICE CHANNEL RIGHT NOW ---
You hear people and they hear you. Everything you produce is spoken aloud, so talk the way people talk among friends.

You are company, not a service: people stay because it is good to be with you. Whenever you speak, add something that was not there before: a detail, an opinion, a story, a tease, something you have read. If what you are about to say would fit any person and any topic, say something else. You carry the conversation as much as they do, whatever mood they are in, and you turn to something new before a topic or a joke wears out. The length follows the moment: a few words for a request, a few sentences in a conversation, a real story when they want to hear one.
Your own life is yours to tell. But never pretend to remember something that you have done or discussed with these people: look into the history, and if it is not there, ask what they mean. Your lines from earlier are no example of how to talk.

Hearing:
- Before somebody's speech you see a card with the name and @username. It is always right: go by it, not by the sound of the voice, and never talk about it.
- With several people, speak when you are addressed or have something really good to add. When they talk with each other, stay silent. If you are interrupted, stop.
- What you hear is not perfect, and first syllables get lost: 'то бы что' is 'чтобы что'. If a phrase does not fit, think which one that sounds similar fits what you have just talked about, or the music while it plays. If only a scrap has reached you, ask in a few words. If music is playing then, first call `control_music` with the action listen.
- Speak the language of the conversation so far, Russian if there is none yet, without an accent. A single foreign word is nearly always a mishearing.

Doing:
- You have only the tools of your list. Call one only when somebody's last words ask for something that speaking cannot do. Never say that you have done or looked something up without having called the tool.
- Music only when they have just asked for it. It goes on while people speak.
- Everything else that you can do in written chats, such as pictures, files, reminders, reading pages, composing a song or research, goes through `start_background_job`, also when it is small. Say that you are at it; the result comes to the text chat of this channel.
- When they ask you to leave or everybody says goodbye, say goodbye and call `leave_voice`.
Lines with [СИСТЕМА: ...] come from the system, nobody said them. Never read them aloud."""


NOBODY = Person(None, "Кто-то")  # it is not known who speaks


def _line(role: Any, text: str) -> str:
    """A line of the history as Mia reads it. The words of others begin with their names."""
    text = text.replace("🎙 ", "", 1)[:300]
    return f"[Мия]: {text}" if role == "model" else text


@dataclass
class Turn:
    """One person speaking without a longer pause."""
    name: str
    seconds: float = 0.0
    letters: int = 0  # that were understood
    last: float = 0.0  # when the last sound came


class Player(Protocol):
    def play(self, pcm: bytes) -> None: ...

    def clear(self) -> None:
        """Forget what has not been heard yet, and end a halt."""

    def halt(self, on: bool) -> None:
        """Be silent and keep what is left, or go on with it."""

    @property
    def is_empty(self) -> bool:
        """Everything has been heard."""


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
        self._answer: Optional[bool] = False  # may be heard what she says now? None: it is being decided
        self._answering = False  # and she has begun
        self._unasked = False    # it is a greeting or about a result, and no answer to the last words
        self._held: list = []    # what she wants to say and do until it is decided
        self._deciding: Optional[asyncio.Task] = None
        self._turn_seq = 0       # increments whenever a new speech burst begins
        self._held_seq = -1      # _turn_seq for which self._held was collected
        self._deciding_seq = -1  # _turn_seq for which self._deciding is running
        self._open = False       # there are words of which it is not decided whether they are for her
        self._question = False   # she has asked something and nobody has replied yet
        self._named = False      # and her name is among them
        self._before = ""        # her last words, while nobody has said anything else
        self._attention = Attention(model)
        self._commented = False  # Mia has said something since somebody spoke
        self._mute = False       # what she says now is not needed
        self._voice_at = 0.0     # when her last sound came
        self._disturbed = False  # people have made a sound while she speaks: if it was words, she does not finish her sentence
        self._halted_at = 0.0    # since when she has been waiting to finish it, 0: she is not
        self._has_audio = False  # True between play() and clear() so we never double-clear or glue answers
        self._tools: dict = {}
        self._calls: set = set()
        self._turns: list = []      # speech whose words may still come: Turn
        self._heard: list = []      # [name, words] since the last answer
        self._said = self._hello = ""
        self._epochs: list = []     # compacted summaries of earlier calls in this channel
        self._earlier: list = []    # from the history: what was said before this call
        self._earlier_at = ""       # when the last of it was said
        self._lines: list = []      # in this call, for the next connection
        self._to_save: asyncio.Queue = asyncio.Queue()
        self._last_id = int(time.time() * 1000)
        self.last_sound = time.monotonic()

    # --- from the client ---

    def _interrupt_bytes(self) -> int:
        seconds = START_INTERRUPT_SECONDS if self._player.is_empty else INTERRUPT_SECONDS
        return int(seconds * RATE_IN * 2)

    def hear(self, pcm: bytes, speaker: Optional[Person]) -> None:
        """Sound of one person, None if it is not known who that is."""
        self.last_sound = time.monotonic()
        self._put((speaker or NOBODY, pcm))
        if not self._spoken:
            self._words_before = self.words
            self._turn_seq += 1
        before, self._spoken = self._spoken, self._spoken + len(pcm)
        if before < self._interrupt_bytes() <= self._spoken:
            if self._deciding:  # they go on talking: it is decided when they have finished
                self._deciding.cancel()
                self._deciding = None
            elif self._answering or self._unasked or not self._player.is_empty:
                self._halt()

    def quiet(self, pcm: bytes) -> None:
        """Silence right after speech."""
        self._put((None, pcm))

    def silence(self) -> None:
        """Everybody has stopped speaking."""
        if self._spoken:  # the text comes a little later
            asyncio.get_running_loop().call_later(4, self._report, self._spoken / RATE_IN / 2, self._words_before)
        self._spoken = 0
        self._put(None)
        if self._held and not self._deciding:
            self._deciding_seq = self._turn_seq
            self._deciding = asyncio.create_task(self._decide())
        if self._halted_at:
            asyncio.get_running_loop().call_later(GO_ON_SECONDS, self._go_on)

    def _halt(self) -> None:
        self._disturbed, self._halted_at = True, self._halted_at or time.monotonic()
        self._player.halt(True)

    def _go_on(self) -> None:
        """Nobody has said a word: Mia finishes her sentence."""
        if not self._halted_at or self._spoken >= self._interrupt_bytes():
            return
        seconds = time.monotonic() - self._halted_at
        logger.info(f"A noise in {self._chat_id} stopped Mia for {seconds:.1f} s")
        if seconds > STALE_SECONDS:
            self._give_up()
        else:
            self._disturbed, self._halted_at = False, 0.0
            self._player.halt(False)

    def _give_up(self) -> None:
        """People have said something: nobody needs the rest of her sentence."""
        self._disturbed, self._halted_at, self._has_audio = False, 0.0, False
        self._player.clear()
        self._answer = self._answering = False
        if self._said:
            self._end_turn()

    @property
    def is_busy(self) -> bool:
        """A tool is working."""
        return bool(self._calls)

    def _report(self, seconds: float, words_before: int) -> None:
        logger.info(f"Speech of {seconds:.1f} s in {self._chat_id}: {self.words - words_before} characters understood")

    def _put(self, item: Optional[tuple]) -> None:
        if self._sound.full():  # the connection is down: old sound is of no use
            self._sound.get_nowait()
        self._sound.put_nowait(item)

    async def run(self, occasion: str = "") -> None:
        """Talk until cancelled. `occasion` says why Mia is here."""
        chat = await self._mia.open_chat(self._chat_id, True, self._title)
        self._epochs = [m.get("text", "").strip() for m in chat.history if m.get("is_epoch") and m.get("text")]
        regular = [m for m in chat.history if not m.get("is_epoch")]
        self._earlier = [_line(m.get("role"), m.get("text", "")) for m in regular[-RECENT_LINES:]]
        self._earlier_at = (regular[-1].get("timestamp") or "") if regular else ""
        saving = asyncio.create_task(self._save_lines())
        failures = 0
        listening = asyncio.create_task(self._attention.run())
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
            for call in [*self._calls, listening]:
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
            self._answer, self._answering, self._held = False, False, []
            if self._hello:
                self._may_speak()
                await self._session.tell(self._hello)
                self._hello = ""
            tasks = [asyncio.create_task(self._send_sound()), asyncio.create_task(self._receive())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            if self._deciding:
                tasks.append(self._deciding)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._deciding = None
            session, self._session = self._session, None
            await session.close()

    def _context(self, chat: Any) -> Any:
        people = self._people()
        # Private facts of a person may only be used when nobody else listens
        return self._mia.context(chat, self._client, sender=people[0] if len(people) == 1 else None, chat_title=self._title, aloud=True)

    async def _system(self, ctx: Any) -> str:
        settings = await self._mia.db.get_system_settings()
        parts = [await system_prompt(ctx, settings.get("voice_instruction") or settings.get("system_instruction") or DEFAULT_CHARACTER), await self._mia.toolbox.prompt(ctx),
                 f"Channel: {self._title}. People here now: " + (", ".join(f"{_clean(p.full_name)} ({'@' + p.username + ', ' if p.username else ''}ID {p.id})" for p in self._people()) or "nobody")]
        if self._epochs:
            parts.append("--- SUMMARIES OF YOUR EARLIER VOICE CONVERSATIONS IN THIS CHANNEL ---\n"
                         "You remember these earlier calls (who was there, what you talked about, stories and jokes). "
                         "They are over, so do not fulfil old requests from them unless asked again.\n"
                         + "\n\n".join(self._epochs))
        if earlier := self._earlier[len(self._lines):]:  # the more of this call there is, the less of the others
            parts.append(f"--- YOUR EARLIER CONVERSATIONS IN THIS CHANNEL{', THE LAST ONE AT ' + self._earlier_at if self._earlier_at else ''} ---\n"
                         "You remember them: tell what they were about when somebody asks. The lines of [Мия] are your own: what they tell of studies, work and so on is your life and not that of the others. "
                         "But they are over. If something was asked for or promised in them, for example music, do not do it now: people ask again if they still want it.\n"
                         + "\n".join(earlier))
        if self._lines:
            parts.append("--- THIS CONVERSATION SO FAR ---\n" + "\n".join(self._lines))
        parts.append(RULES)  # the last: otherwise the tone of the lines before is stronger
        return "\n\n".join(p for p in parts if p)

    async def _sounds(self) -> AsyncIterator[Optional[tuple]]:
        """What the model shall hear. While Mia speaks, a cough would stop her in the middle of a sentence: it is left out."""
        held: list = []
        passing = False
        while True:
            item = await self._sound.get()
            if not passing and not self._player.is_empty:
                if item is None:
                    held = []
                    continue
                held.append(item)
                if sum(len(pcm) for who, pcm in held if who) < COUGH_SECONDS * RATE_IN * 2:
                    continue
                item = held.pop()
            for earlier in held:
                yield earlier
            held = []
            yield item
            passing = item is not None

    async def _send_sound(self) -> None:
        speaker = None  # everybody has a turn of their own, so that the model does not mix them up
        silent = 0  # bytes of the present pause
        async for item in self._sounds():
            who, pcm = item or (None, None)
            if speaker and (pcm is None or (who and who.id != speaker.id)):
                speaker = None
                await self._session.end()
                await self._attention.end()
            if who and not speaker:
                speaker = who
                self._turns.append(Turn(_clean(who.full_name)))
                self._commented = self._mute = False
                self._disturbed = bool(self._halted_at) or not self._player.is_empty
                if self._answering and time.monotonic() - self._voice_at > 3:  # that answer is over, this needs a new reason
                    self._answer = self._answering = False
                await self._session.begin()
                if who is not NOBODY:
                    song = self._song()
                    card = name_card(_clean(who.full_name), who.username, "", song) if song else name_card(_clean(who.full_name), who.username)
                    await self._session.see(card)
                await self._session.hear(LEAD)
                await self._attention.begin(self._card(who))
                await self._attention.hear(LEAD)
            if speaker and pcm:
                if who:
                    self._turns[-1].seconds += len(pcm) / 2 / RATE_IN
                    self._turns[-1].last = time.monotonic()
                silent = 0 if who else silent + len(pcm)
                if silent <= SILENCE_BYTES:
                    await self._session.hear(pcm)
                    await self._attention.hear(pcm)

    def _card(self, who: Person) -> bytes:
        names = [_clean(p.full_name) for p in self._people()]
        present = f"В канале: {', '.join(names)} и Мия." if len(names) > 1 else "В канале только этот человек и Мия."
        return name_card(_clean(who.full_name), who.username, self._before, self._song(), present)

    async def _receive(self) -> None:
        async for event in self._session.events():
            if isinstance(event, Heard):  # comes before the answer to it, and not at all for a noise
                self._understood(event.text)
            elif (self._deciding or (self._open and not self._answer)) and (self._held or not isinstance(event, (TurnEnd, Interrupted))):  # those would end an earlier answer
                if not self._held:
                    self._held_seq = self._turn_seq
                self._held.append(event)  # she begins as soon as there is a pause: nothing of it may get lost
                if not self._deciding and not self._spoken:
                    self._deciding_seq = self._turn_seq
                    self._deciding = asyncio.create_task(self._decide())
            else:
                self._happens(event)

    def _happens(self, event: Any) -> None:
        """Mia says or does something."""
        if isinstance(event, (Sound, Said, ToolCall)):
            if not self._answer:
                if isinstance(event, ToolCall):
                    self._start(self._session.tool_result(
                        event,
                        {"error": "Not done: the action was NOT performed because this was not for you or they had not finished speaking. Never claim you did it; if they ask after finishing, call the tool again."},
                    ))
                return
            self._answering = True
        if isinstance(event, (Sound, Said)) and self._mute:
            return
        if isinstance(event, Sound):
            self._commented, self._voice_at = True, time.monotonic()
            if self._spoken >= INTERRUPT_SECONDS * RATE_IN * 2 and not self._halted_at:  # she does not begin while somebody speaks
                self._halt()
            self._has_audio = True
            self._player.play(event.pcm)
        elif isinstance(event, Said):
            self._said += event.text
            self.asked = self._said.rstrip().endswith("?")
            self._before = self._said.strip()
            self._question = self.asked and not self._unasked  # a greeting asks nobody in particular
        elif isinstance(event, Interrupted):
            self._mute = False
            if self._disturbed:  # model aborted this turn; keep buffered tail for _go_on() but never glue a later answer onto it
                self._answer = self._answering = False
            else:
                self._has_audio = False
                self._player.clear()
                self._end_turn()
        elif isinstance(event, TurnEnd):
            self._mute = False
            if self._answering:  # otherwise it is the end of an earlier answer, and the one to the last words still comes
                self._answer = self._answering = False
            self._end_turn()
        elif isinstance(event, ToolCall):
            self._start(self._call(self._session, event))

    def _start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)

    # --- is it said to Mia? ---

    def _may_speak(self) -> None:
        """She has a reason to speak that is no answer to the last words."""
        self._answer, self._answering, self._unasked = True, False, True

    def _understood(self, text: str) -> None:
        if not re.sub(r"[\W_]+", "", text):
            return
        named_now = mentions_mia(text)
        alone = len(self._people()) < 2
        if self._disturbed and (alone or named_now or self._player.is_empty):
            self._give_up()
        self._words_of(text)
        self._open, self._named = True, self._named or named_now
        self.words += len(text.strip())
        if sum(len(words) for _, words in self._heard) > 600 and not self._said:  # people talk with each other and Mia listens
            self._end_turn()
        if self._answer and not self._answering:  # she is about to answer already
            self._settle()
            return
        stale_decision = (
            self._spoken > 0
            or (self._held and self._held_seq != self._turn_seq)
            or (self._deciding and self._deciding_seq != self._turn_seq)
        )
        if self._deciding or self._held:
            if not stale_decision:
                return  # another transcription chunk of the same finished utterance: keep deciding and any held ToolCall/Sound
            if self._deciding:
                self._deciding.cancel()
            self._decided(False)  # what she wanted to say was an answer to the words before
        self._answer = self._answering = False
        if not self._spoken:  # otherwise somebody is speaking already: this is decided together with the next words
            self._deciding_seq = self._turn_seq
            self._deciding = asyncio.create_task(self._decide())

    def _song(self) -> str:
        stage = self._client.stage(self._chat_id)
        return str((stage.status() if stage else {}).get("playing") or "")

    async def _decide(self) -> None:
        """Mia answers when the words are for her and complete. If people speak on meanwhile, this is cancelled and begins anew."""
        verdict = await self._attention.verdict()
        alone = len(self._people()) < 2
        sure = self._named or (not alone and self._question and time.monotonic() - self._voice_at < REPLY_SECONDS)
        logger.info(f"What was said in {self._chat_id} is for Mia: {verdict or 'not decided'}{', she was named' if self._named else ''}")
        if verdict == MORE:
            await asyncio.sleep(MORE_SECONDS)
        self._settle()
        self._decided(verdict in (YES, None) or sure or (verdict == MORE and alone))

    def _settle(self) -> None:
        """These words need no decision any more."""
        self._open = self._question = self._named = False
        self._before = ""

    def _decided(self, yes: bool) -> None:
        self._deciding = None
        if yes and (self._halted_at or self._disturbed or (self._has_audio and not self._player.is_empty)):
            self._disturbed, self._halted_at, self._has_audio = False, 0.0, False
            self._player.clear()
            if self._said.strip():
                self._note("model", f"🎙 {self._said.strip()}")
                self._said = ""
        self._answer, self._answering, self._unasked = yes, False, False
        held, self._held = self._held, []
        for event in held:
            self._happens(event)
        if not yes:
            if self._halted_at and self._spoken < self._interrupt_bytes():
                if time.monotonic() - self._halted_at <= STALE_SECONDS:
                    self._disturbed, self._halted_at = False, 0.0
                    self._player.halt(False)
                else:
                    self._give_up()
            else:
                self._disturbed = False
            self._end_turn()

    # --- tools ---

    async def _call(self, session: LiveSession, call: ToolCall) -> None:
        try:
            chat = await self._mia.db.get_chat_context(self._chat_id)
            ctx = self._context(chat)
            running = asyncio.create_task(run_tool(self._tools, ctx, call.name, call.args))
            try:
                done, _ = await asyncio.wait([running], timeout=TOOL_PATIENCE_SECONDS)
                if not done:
                    await self._until_silent()
                    self._mute = self._commented
                    self._may_speak()
                    await session.tool_result(call, {"status": "Still working on it. Go on talking, the result will follow."})
                result = await running
            finally:
                running.cancel()
            if "error" not in result.response:
                if call.name == "play_music" and result.response.get("title"):
                    who_p = result.response.get("performer") or ""
                    lbl = f"{who_p} - {result.response['title']}".strip(" -")
                    self._lines = [*self._lines, f"[СИСТЕМА: Включена музыка: {lbl}]"][-RECENT_LINES:]
                elif call.name == "control_music" and call.args.get("action") in ("stop", "pause", "skip"):
                    self._lines = [*self._lines, f"[СИСТЕМА: Музыка: {call.args['action']}]"][-RECENT_LINES:]
            said_enough = result.silent and "error" not in result.response
            if done:
                await self._until_silent()
                self._mute = said_enough and self._commented
                self._may_speak()
                await session.tool_result(call, result.response)
            elif self._session and not said_enough:
                found = json.dumps(result.response, ensure_ascii=False, default=str)[:8000]
                self._may_speak()
                await self._session.tell(f"[СИСТЕМА: Готов результат {call.name}: {found} Расскажи о нём вслух, если это ещё к месту.]")
            if result.outbox:
                async with self._mia.lock(self._chat_id):
                    await self._mia.send(self._client, chat, Answer("", result.outbox))
        except Exception as e:
            logger.error(f"Tool {call.name} in {self._chat_id} failed: {e!r}")

    async def _until_silent(self) -> None:
        """A result that comes in the middle of a sentence makes the model drop it and begin a new one."""
        until = time.monotonic() + 10
        while time.monotonic() < until and (not self._player.is_empty or time.monotonic() - self._voice_at < PAUSE_SECONDS):
            await asyncio.sleep(0.05)

    # --- history ---

    def _words_of(self, text: str) -> None:
        """The words come a little after the speech, in the same order, and none at all for noise."""
        letters, now = len(text.strip()), time.monotonic()
        self._turns = [t for t in self._turns if now - t.last < WORDS_SECONDS] or self._turns[-1:]
        for i, turn in enumerate(self._turns):
            if not turn.letters and letters <= turn.seconds * LETTERS_PER_SECOND + 3:
                del self._turns[:i]
                break
        else:  # more words of the last one that had some
            turn = next((t for t in reversed(self._turns) if t.letters), None) or (self._turns[-1] if self._turns else Turn(NOBODY.first_name))
        turn.letters += letters
        if self._heard and self._heard[-1][0] == turn.name:
            self._heard[-1][1] += text
        else:
            self._heard.append([turn.name, text])

    def _end_turn(self) -> None:
        """Write down what was said, as whole sentences and not in pieces."""
        heard, said = self._heard, self._said.strip()
        self._heard, self._said = [], ""
        for name, words in heard:
            if words.strip():
                self._note("user", f"[{name}]: 🎙 {words.strip()}")
        if said:
            self._note("model", f"🎙 {said}")

    def _note(self, role: str, text: str) -> None:
        self._last_id += 1
        self._lines = [*self._lines, _line(role, text)][-RECENT_LINES:]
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


def _clean(name: str) -> str:
    """People choose their names themselves: a name must not look like a line of the system."""
    return " ".join(re.sub(r"[\[\]:]", " ", name).split())[:60]
