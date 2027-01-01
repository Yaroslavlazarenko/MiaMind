"""Mia in a voice channel. Gate-first single-input architecture:
raw Discord audio goes ONLY to Attention (one listener, one VAD).
Mia's main LiveSession stays warm and connected for her exact voice,
but receives ONLY approved utterances via session.tell(...).
"""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from core import clock, history
from core.agent import DEFAULT_CHARACTER
from core.attention import MORE, NO, YES, Attention, is_verdict_echo
from core.client import Answer, ChatClient
from core.gatekeeper import mentions_mia
from core.live import RATE_IN, LiveModel, LiveSession, Said, Sound, TurnEnd, Interrupted
from core.llm import ToolCall
from core.pictures import name_card
from core.prompt import system_prompt
from core.tools import Person, run_tool

logger = logging.getLogger(__name__)

TOOL_PATIENCE_SECONDS = 8  # then Mia goes on talking and gets the result later
LEAD = bytes(int(0.4 * RATE_IN) * 2)  # silence before speech: Attention understands clipped first words better
LETTERS_PER_SECOND = 25    # nobody speaks faster
WORDS_SECONDS = 3          # the words of a turn do not come later than this
SILENCE_BYTES = int(0.35 * RATE_IN) * 2 # brief trailing silence after speech; activityEnd closes the turn explicitly
MORE_SECONDS = 1.5         # to wait for the rest of a sentence that breaks off
REPLY_SECONDS = 20         # after a question of Mia the next words are for her
PAUSE_SECONDS = 0.6        # without new sound of Mia: she has finished her sentence
HEARD_GRACE_SECONDS = 0.35 # brief wait if a verdict arrives slightly before inputTranscription
MAX_FAILURES = 5
RECENT_LINES = 30
CONTEXT_LINES = 6          # recent room lines sent along with an approved utterance

RULES = """--- YOU ARE IN A VOICE CHANNEL RIGHT NOW ---
You hear people and they hear you. Everything you produce is spoken aloud, so talk the way people talk among friends.

You are company, not a service: people stay because it is easy and pleasant to be with you. Speak naturally and concisely — usually one short sentence or a few words, longer only when asked for details. Listen first instead of forcing a joke, tease, or made-up story into every reply. Never invent facts, plots, or memories to fill a gap, and do not mock speech-to-text slips.
When people genuinely run into something they don't know, can't figure out, need information, or need a calculation, step in cleanly and help with the actual answer (use lookup tools when you aren't sure of exact facts, and double-check the math). Keep it brief, practical, and friendly — no lecturing or offering unasked help when they are just chatting.
Your own life is yours to tell. But never pretend to remember something that you have done or discussed with these people: look into the history, and if it is not there, ask what they mean. Your lines from earlier are no example of how to talk.

	Hearing:
- People's utterances arrive as text lines with their name in brackets, like `[Name]: ...`. Go by the name in brackets.
- What was heard is speech-to-text, so first syllables or words can be slightly garbled. If a phrase does not fit, think which similar-sounding phrase fits the conversation or the music. If only a scrap reached you, ask in a few words.
- Speak the language of the conversation so far, Russian if there is none yet, without an accent. A single foreign word is nearly always a mishearing.
- If an utterance is transcribed in an unexpected foreign script (e.g. Hebrew, Arabic, Asian characters) while people speak Russian, it is speech-to-text noise/mishearing — never comment on that language; answer the clear Russian part/name or briefly ask what they said.

Doing:
- You have only the tools of your list. Call one only when somebody's last words ask for something that speaking cannot do. Never say that you have done or looked something up without having called the tool.
- When you need a search or lookup tool (`web_search_exa`, `fetch_web_page`, memory, etc.) to answer a factual question, call the tool FIRST without guessing or stating an unverified answer beforehand, and do not repeat sentences you already started after the tool returns.
- To play or look up music to listen to here, use `play_music`, not web search.
- ALWAYS invoke tools via real function calling — NEVER write or speak tool calls, tool names, arguments, or tags like `[ЦК-ВЫЗОВ: ...]` or `control_music(...)` aloud as text.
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
        self._spoken = 0       # bytes of speech since the last silence
        self._words_before = 0
        self.words = 0         # how many characters were understood in all
        self.asked = False     # the last thing Mia said was a question
        self._answer = False   # may be heard what Mia's live session says now?
        self._unasked = False  # greeting or late tool result, not a reply to a question
        self._commented = False
        self._mute = False     # silent tool result already said enough: suppress trailing audio
        self._question = False # Mia spoke recently and nobody has replied yet
        self._voice_at = 0.0   # when her last audio chunk arrived
        self._tell_at = 0.0    # when the last prompt was sent to LiveSession (for TTFA logging)
        self._before = ""      # Mia's last spoken words (shown on Attention's card)
        self._attention = Attention(
            model,
            auto_vad=False,
            on_heard=self._on_attention_heard,
            on_verdict=self._on_attention_verdict,
        )
        self._turns: list[Turn] = []             # recent speaker segments for attributing Heard chunks
        self._seq_turns: dict[int, list[Turn]] = {}  # seq -> speaker segments opened for that turn
        self._heard: list[list[str]] = []        # latest utterance attribution (used by unit tests too)
        self._seq_heard: dict[int, list[list[str]]] = {}  # seq -> [[speaker, text], ...]
        self._seq_verdict_done: set[int] = set()
        self._pending_more: list[list[str]] = [] # buffered fragments waiting for continuation after MORE
        self._pending_more_task: Optional[asyncio.Task] = None
        self._pending_delivery: list[list[str]] = []  # approved utterances waiting for Mia to finish speaking
        self._deliver_seq = 0
        self._ignore_stale_end = False
        self._dispatch_tasks: set[asyncio.Task] = set()
        self._tools: dict = {}
        self._calls: set[asyncio.Task] = set()
        self._said = self._hello = ""
        self._epochs: list = []     # compacted summaries of earlier calls in this channel
        self._earlier: list = []    # from the history: what was said before this call
        self._earlier_at = ""       # when the last of it was said
        self._lines: list = []      # bounded room transcript in this call
        self._recent_songs: list[str] = []  # recently played songs in this channel
        self._to_save: asyncio.Queue = asyncio.Queue()
        self._last_id = int(time.time() * 1000)
        self.last_sound = time.monotonic()

    # --- from the client ---

    def hear(self, pcm: bytes, speaker: Optional[Person]) -> None:
        """Sound of one person, None if it is not known who that is."""
        self.last_sound = time.monotonic()
        self._put((speaker or NOBODY, pcm))
        if not self._spoken:
            self._words_before = self.words
        self._spoken += len(pcm)

    def quiet(self, pcm: bytes) -> None:
        """Silence right after speech."""
        self._put((None, pcm))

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

    def _put(self, item: Optional[tuple]) -> None:
        if self._sound.full():  # the listener fell behind: drop oldest chunk
            self._sound.get_nowait()
        self._sound.put_nowait(item)

    async def run(self, occasion: str = "") -> None:
        """Talk until cancelled. `occasion` says why Mia is here."""
        chat = await self._mia.open_chat(self._chat_id, True, self._title)
        self._epochs = [m.get("text", "").strip() for m in chat.history if m.get("is_epoch") and m.get("text")]
        regular = [m for m in chat.history if not m.get("is_epoch")]
        self._earlier = [_line(m.get("role"), m.get("text", "")) for m in regular[-RECENT_LINES:]]
        self._earlier_at = (regular[-1].get("timestamp") or "") if regular else ""
        if hasattr(self._mia.db, "get_recent_music"):
            try:
                rows = await self._mia.db.get_recent_music(self._chat_id, limit=15)
                self._recent_songs = [
                    lbl for r in rows
                    if (lbl := f"{r.get('performer') or ''} - {r.get('title') or ''}".strip(" -"))
                ]
            except Exception as e:
                logger.warning(f"Could not load recent music for {self._chat_id}: {e!r}")
        if (jb := self._jukebox()) and hasattr(jb, "_load_taste"):
            try:
                await jb._load_taste(self._context(chat))
            except Exception as e:
                logger.warning(f"Could not load channel music taste for {self._chat_id}: {e!r}")
        saving = asyncio.create_task(self._save_lines())
        listening = asyncio.create_task(self._attention.run())
        sending = asyncio.create_task(self._send_sound())
        failures = 0
        self._hello = (f"[СИСТЕМА: Ты только что вошла в голосовой канал. {occasion} "
                       "Вся история прошлых разговоров в этом канале у тебя сохранена выше — не выдумывай, будто всё забыла или потеряла память. "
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
            if self._pending_more_task:
                self._pending_more_task.cancel()
            for task in [*self._calls, *self._dispatch_tasks, sending, listening]:
                task.cancel()
            await asyncio.gather(*self._dispatch_tasks, return_exceptions=True)
            if self._pending_more:
                self._record_user_lines(self._pending_more)
                self._pending_more = []
            if self._pending_delivery:
                self._record_user_lines(self._pending_delivery)
                self._pending_delivery = []
            self._flush_said()
            self._to_save.put_nowait(None)
            try:
                await asyncio.wait_for(saving, 5)
                await asyncio.wait_for(self._compact(), 8)
            except Exception as e:
                logger.error(f"Could not finish the history of {self._chat_id}: {e!r}")

    async def _compact(self) -> None:
        async with self._mia.lock(self._chat_id):
            await history.compact(await self._mia.db.get_chat_context(self._chat_id), self._mia.gatekeeper)

    # --- one warm LiveSession connection (NO raw audio) ---

    async def _connection(self, chat: Any) -> None:
        ctx = self._context(chat)
        self._tools = {n: t for n, t in (await self._mia.toolbox.tools(self._client)).items() if t.in_chat and t.in_voice}
        self._session = await self._model.connect(await self._system(ctx), [t.spec for t in self._tools.values()])
        tasks = []
        try:
            self._answer = self._mute = self._commented = False
            if self._hello:
                self._may_speak()
                await self._session.tell(self._hello)
                self._hello = ""
            tasks = [asyncio.create_task(self._receive())]
            await tasks[0]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._flush_said()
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

    # --- single-input audio stream -> Attention ONLY ---

    async def _send_sound(self) -> None:
        speaker = None  # current speaker inside the open turn
        silent = 0      # bytes of the present pause
        while True:
            item = await self._sound.get()
            who, pcm = item or (None, None)
            if speaker and pcm is None:
                speaker = None
                silent = 0
                await self._attention.end()
            elif speaker and who and who.id != speaker.id:
                speaker = who
                silent = 0
                turn = Turn(_clean(who.full_name))
                self._turns.append(turn)
                if self._attention.seq:
                    self._seq_turns.setdefault(self._attention.seq, []).append(turn)
                await self._attention.see(self._card(who))
            elif who and not speaker:
                speaker = who
                silent = 0
                turn = Turn(_clean(who.full_name))
                self._turns.append(turn)
                await self._attention.begin(self._card(who))
                if self._attention.seq:
                    self._seq_turns[self._attention.seq] = [turn]
                    if len(self._seq_turns) > 8:
                        for old_seq in sorted(self._seq_turns)[:-8]:
                            self._seq_turns.pop(old_seq, None)
                await self._attention.hear(LEAD)
            if speaker and pcm:
                if who:
                    self._turns[-1].seconds += len(pcm) / 2 / RATE_IN
                    self._turns[-1].last = time.monotonic()
                silent = 0 if who else silent + len(pcm)
                if silent <= SILENCE_BYTES:
                    await self._attention.hear(pcm)

    def _song(self) -> str:
        stage = self._client.stage(self._chat_id)
        return str((stage.status() if stage else {}).get("playing") or "")

    def _card(self, who: Person) -> bytes:
        names = [_clean(p.full_name) for p in self._people()]
        present = f"В канале: {', '.join(names)} и Мия." if len(names) > 1 else "В канале только этот человек и Мия."
        return name_card(_clean(who.full_name), who.username, self._before, self._song(), present)

    # --- Attention callbacks (the gate) ---

    def _on_attention_heard(self, chunk: str, seq: int) -> None:
        if not chunk or is_verdict_echo(chunk):
            return
        bucket = self._seq_heard.setdefault(seq, [])
        self._words_of(chunk, target=bucket, turns=self._seq_turns.get(seq))
        # Keep _seq_heard bounded
        if len(self._seq_heard) > 8:
            for old_seq in sorted(self._seq_heard)[:-8]:
                self._seq_heard.pop(old_seq, None)
        combined = " ".join(words for _, words in bucket).strip()
        if is_verdict_echo(combined):
            self._seq_heard.pop(seq, None)
            return
        if re.sub(r"[\W_]+", "", chunk):
            self.words += len(chunk.strip())
            logger.info(f"Heard in {self._chat_id} (seq={seq}): {chunk.strip()!r}")
        if combined and mentions_mia(combined) and seq not in self._seq_verdict_done and not self._player.is_empty:
            logger.info(f"Interrupting Mia in {self._chat_id}: name heard in {combined!r} (seq={seq})")
            self._stop_speaking()

    def _on_attention_verdict(self, verdict: str, raw: str, seq: int, heard: str = "") -> None:
        if seq in self._seq_verdict_done:
            return
        self._seq_verdict_done.add(seq)
        if len(self._seq_verdict_done) > 32:
            for old_seq in sorted(self._seq_verdict_done)[:-16]:
                self._seq_verdict_done.discard(old_seq)
        task = asyncio.create_task(self._handle_verdict(verdict, raw, seq, heard))
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    def _parts_for_seq(self, seq: int, fallback_heard: str = "") -> list[list[str]]:
        parts = self._seq_heard.get(seq) or []
        cleaned = [[name, words.strip()] for name, words in parts if words.strip()]
        if cleaned:
            return cleaned
        text = fallback_heard.strip()
        if text:
            speaker = self._turns[-1].name if self._turns else NOBODY.first_name
            return [[speaker, text]]
        return []

    async def _handle_verdict(self, verdict: str, raw: str, seq: int, heard: str) -> None:
        parts = self._parts_for_seq(seq, fallback_heard=heard)
        if not parts and verdict == YES:
            # Brief grace window in case outputTranscription beat inputTranscription
            deadline = time.monotonic() + HEARD_GRACE_SECONDS
            while not parts and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
                parts = self._parts_for_seq(seq, fallback_heard=heard)
        self._seq_heard.pop(seq, None)
        self._seq_turns.pop(seq, None)
        combined_text = " ".join(words for _, words in parts).strip()
        if not combined_text or not re.sub(r"[\W_]+", "", combined_text) or is_verdict_echo(combined_text):
            logger.info(f"Gate verdict={verdict} with empty transcript in {self._chat_id} (seq={seq}, raw={raw!r})")
            return

        named_now = mentions_mia(combined_text)
        latest_seq = self._attention.seq
        if latest_seq and (latest_seq - seq) > 2 and not named_now:
            logger.info(
                f"Dropping stale gate verdict={verdict} in {self._chat_id} "
                f"(seq={seq}, latest={latest_seq}): {combined_text!r}"
            )
            self._record_user_lines(parts)
            return
        alone = len(self._people()) < 2
        reply_window = not alone and self._question and (time.monotonic() - self._voice_at < REPLY_SECONDS)
        logger.info(
            f"Gate in {self._chat_id}: verdict={verdict}"
            f"{', named' if named_now else ''}{', reply_window' if reply_window else ''}"
            f" (seq={seq}): {combined_text!r}"
        )

        # Cancel any pending MORE timer before combining or flushing
        pending = self._pending_more
        if self._pending_more_task:
            self._pending_more_task.cancel()
            self._pending_more_task = None
            self._pending_more = []

        if verdict == MORE:
            self._pending_more = [*pending, *parts]
            self._pending_more_task = asyncio.create_task(self._wait_more())
            return

        if verdict == YES or named_now or reply_window:
            await self._deliver_to_mia([*pending, *parts], interrupt=named_now)
            return

        # Verdict is NO (side chatter): record to room transcript, do NOT notify Mia's LiveSession
        if pending:
            pending_text = " ".join(words for _, words in pending).strip()
            pending_named = mentions_mia(pending_text)
            if alone or pending_named or reply_window:
                await self._deliver_to_mia(pending, interrupt=pending_named)
                self._record_user_lines(parts)
                return
            self._record_user_lines(pending)
        self._record_user_lines(parts)
        if self._song():
            self._maybe_note_music_taste(parts)
        self._question = False

    async def _wait_more(self) -> None:
        task = asyncio.current_task()
        try:
            await asyncio.sleep(MORE_SECONDS)
        except asyncio.CancelledError:
            return
        if self._pending_more_task is not task:
            return
        self._pending_more_task = None
        parts, self._pending_more = self._pending_more, []
        if not parts:
            return
        combined_text = " ".join(words for _, words in parts).strip()
        alone = len(self._people()) < 2
        named = mentions_mia(combined_text)
        reply_window = not alone and self._question and (time.monotonic() - self._voice_at < REPLY_SECONDS)
        if alone or named or reply_window:
            await self._deliver_to_mia(parts, interrupt=named, incomplete=True)
        else:
            self._record_user_lines(parts)

    def _build_tell(self, parts: list[list[str]], *, incomplete: bool = False) -> str:
        people = self._people()
        who_here = ", ".join(
            f"{_clean(p.full_name)} ({'@' + p.username + ', ' if p.username else ''}ID {p.id})"
            for p in people
        ) or "никто"
        meta = [f"В канале сейчас: {who_here}."]
        song = self._song()
        if song:
            meta.append(f"Играет музыка: {song}.")
        recent_songs = [s for s in self._recent_songs if s != song][-8:]
        if recent_songs:
            meta.append("Недавно уже играло (НЕ повторяй и НЕ предлагай снова без прямой просьбы): " + "; ".join(recent_songs) + ".")
        spoken_text = " ".join(words for _, words in parts)
        if (song or _MUSIC_HINT_RE.search(spoken_text)) and (taste := self._jukebox_taste()):
            meta.append(f"Вкусы канала (помни это): {taste}.")
        if incomplete:
            meta.append("Собеседник мог ещё не закончить фразу — реагируй совсем коротко.")
        recent = self._lines[-CONTEXT_LINES:]
        if recent:
            header = "[СИСТЕМА: " + " ".join(meta) + "\nНедавние реплики в канале:\n" + "\n".join(recent) + "\nОтветь вслух на следующее обращение к тебе.]"
        else:
            header = "[СИСТЕМА: " + " ".join(meta) + " Ответь вслух на следующее обращение к тебе.]"
        body = "\n".join(f"[{name}]: {words}" for name, words in parts if words.strip())
        return f"{header}\n{body}"

    def _is_speaking(self) -> bool:
        """True only while Mia is actively playing audio, receiving audio chunks, or just starting a reply."""
        if not self._player.is_empty:
            return True
        now = time.monotonic()
        if self._answer and self._commented and (now - self._voice_at < PAUSE_SECONDS):
            return True
        if self._answer and not self._commented and self._tell_at and (now - self._tell_at < 2.0):
            return True
        return False

    async def _deliver_to_mia(self, parts: list[list[str]], *, interrupt: bool = True, incomplete: bool = False) -> None:
        if not parts:
            return
        self._deliver_seq += 1
        seq = self._deliver_seq
        if not interrupt and self._is_speaking():
            self._pending_delivery.extend(parts)
            deadline = time.monotonic() + 8.0
            while self._is_speaking() and time.monotonic() < deadline:
                if self._deliver_seq != seq:
                    return  # superseded by a newer utterance that will deliver _pending_delivery too
                await asyncio.sleep(0.05)
            if self._deliver_seq != seq:
                return
            parts = self._pending_delivery
            self._pending_delivery = []
        elif self._pending_delivery:
            parts = [*self._pending_delivery, *parts]
            self._pending_delivery = []

        prompt = self._build_tell(parts, incomplete=incomplete)
        self._record_user_lines(parts)
        self._maybe_note_music_taste(parts)
        self._question = False
        self._before = ""
        session = self._session
        if not session:
            logger.warning(f"Approved utterance dropped in {self._chat_id}: main LiveSession not connected")
            return
        self._stop_speaking()
        self._answer, self._unasked, self._mute, self._commented = True, False, False, False
        self._tell_at = time.monotonic()
        try:
            await session.tell(prompt)
        except Exception as e:
            self._tell_at = 0.0
            logger.warning(f"Failed to send approved utterance to LiveSession in {self._chat_id}: {e!r}")

    def _jukebox(self) -> Any:
        toolbox = getattr(self._mia, "toolbox", None)
        connectors = getattr(toolbox, "connectors", None) or ()
        return next((c for c in connectors if getattr(c, "name", "") == "jukebox"), None)

    def _jukebox_taste(self) -> str:
        jb = self._jukebox()
        return jb.cached_taste(self._chat_id) if jb and hasattr(jb, "cached_taste") else ""

    def _maybe_note_music_taste(self, parts: list[list[str]]) -> None:
        jb = self._jukebox()
        if not jb or not hasattr(jb, "schedule_taste_update"):
            return
        spoken = " ".join(words for _, words in parts).strip()
        if not spoken or not _MUSIC_TASTE_FEEDBACK_RE.search(spoken):
            return
        async def _save() -> None:
            try:
                chat = await self._mia.db.get_chat_context(self._chat_id)
                jb.schedule_taste_update(self._context(chat), f"User music feedback/preference in voice: {spoken[:300]}")
            except Exception as e:
                logger.debug(f"Could not schedule voice music taste update: {e!r}")
        task = asyncio.create_task(_save())
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    def _stop_speaking(self) -> None:
        was_waiting_end = self._answer and self._commented
        if not self._player.is_empty or self._answer:
            self._player.clear()
        self._answer = self._mute = False
        if was_waiting_end:
            self._ignore_stale_end = True
        self._flush_said()

    # --- events from Mia's warm LiveSession ---

    async def _receive(self) -> None:
        async for event in self._session.events():
            self._happens(event)

    def _happens(self, event: Any) -> None:
        """Mia says or does something."""
        if isinstance(event, (Sound, Said, ToolCall)):
            if not self._answer:
                if isinstance(event, ToolCall):
                    self._start(self._session.tool_result(
                        event,
                        {"error": "Not done: the action was NOT performed. Never claim you did it."},
                    ))
                return
            self._ignore_stale_end = False
        if isinstance(event, (Sound, Said)) and self._mute:
            return
        if isinstance(event, Sound):
            if self._tell_at:
                logger.info(f"TTFA in {self._chat_id}: {(time.monotonic() - self._tell_at) * 1000:.0f} ms")
                self._tell_at = 0.0
            self._commented, self._voice_at = True, time.monotonic()
            self._player.play(event.pcm)
        elif isinstance(event, Said):
            self._said += event.text
            said = self._said.rstrip()
            self.asked = bool(said.endswith("?") or _INVITE_REPLY_RE.search(said[-80:]))
            self._before = self._said.strip()
            self._question = self.asked and not self._unasked  # a greeting asks nobody in particular
        elif isinstance(event, Interrupted):
            if self._ignore_stale_end and self._answer and not self._commented and not self._said:
                self._ignore_stale_end = False
                return
            self._ignore_stale_end = False
            self._tell_at = 0.0
            self._mute = False
            self._answer = False
            self._player.clear()
            self._flush_said()
        elif isinstance(event, TurnEnd):
            if self._ignore_stale_end and self._answer and not self._commented and not self._said:
                self._ignore_stale_end = False
                return
            self._ignore_stale_end = False
            self._tell_at = 0.0
            self._mute = False
            self._answer = False
            self._flush_said()
        elif isinstance(event, ToolCall):
            self._tell_at = 0.0
            self._start(self._call(self._session, event))

    def _start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)

    def _may_speak(self) -> None:
        """She has a reason to speak that is no answer to a person's utterance."""
        self._answer, self._unasked, self._mute, self._commented = True, True, False, False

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
                    if self._mute:
                        self._answer = self._unasked = False
                    else:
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
                    if lbl:
                        self._recent_songs = [*[s for s in self._recent_songs if s != lbl], lbl][-15:]
                elif call.name == "control_music" and call.args.get("action") in ("stop", "pause", "skip"):
                    self._lines = [*self._lines, f"[СИСТЕМА: Музыка: {call.args['action']}]"][-RECENT_LINES:]
            said_enough = result.silent and "error" not in result.response
            if done:
                await self._until_silent()
                if said_enough:
                    self._mute = True
                    self._answer = self._unasked = False
                else:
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

    def _words_of(self, text: str, target: Optional[list] = None, turns: Optional[list] = None) -> None:
        """The words come a little after the speech, in the same order, and none at all for noise."""
        dest = self._heard if target is None else target
        letters, now = len(text.strip()), time.monotonic()
        if turns is None:
            self._turns = [t for t in self._turns if now - t.last < WORDS_SECONDS] or self._turns[-1:]
            pool = self._turns
        else:
            pool = turns
        for i, turn in enumerate(pool):
            if not turn.letters and letters <= turn.seconds * LETTERS_PER_SECOND + 3:
                del pool[:i]
                break
        else:  # more words of the last one that had some
            turn = next((t for t in reversed(pool) if t.letters), None) or (pool[-1] if pool else Turn(NOBODY.first_name))
        turn.letters += letters
        if dest and dest[-1][0] == turn.name:
            dest[-1][1] += text
        else:
            dest.append([turn.name, text])

    def _record_user_lines(self, parts: list[list[str]]) -> None:
        for name, words in parts:
            if words.strip():
                self._note("user", f"[{name}]: 🎙 {words.strip()}")

    def _flush_said(self) -> None:
        """Close the current spoken response so the next one can never glue onto it."""
        said = _TOOL_TAG_RE.sub("", self._said).strip()
        self._said = ""
        if said:
            logger.info(f"Mia said in {self._chat_id}: {said!r}")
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


_TOOL_TAG_RE = re.compile(r"\[[^\]\n]*(?:ВЫЗОВ|CALL|TOOL)[^\]\n]*\]", re.IGNORECASE)
_INVITE_REPLY_RE = re.compile(
    r"(?:давай(?:\s+дальше)?|выкладывай|диктуй|называй|продолжай|рассказывай|слушаю|жду(?:\s+дальше)?|поехали|говори)\W*$",
    re.IGNORECASE,
)
_MUSIC_HINT_RE = re.compile(r"(?:музык|песн|трек|вайб|жанр|поставь|включи|исполнител|групп|альбом|слуша)", re.IGNORECASE)
_MUSIC_TASTE_FEEDBACK_RE = re.compile(
    r"(?:запомни|любим|не\s+слуша|нравит|не\s+нравит|бесит|тошнит|заходит|не\s+заходит|"
    r"никто\s+не\s+слуша|вменяем|нормальн\w+\s+пес|в\s+стиле|похож\w*\s+(?:вайб|пес|музык)|не\s+включай)",
    re.IGNORECASE,
)


def _clean(name: str) -> str:
    """People choose their names themselves: a name must not look like a line of the system."""
    return " ".join(re.sub(r"[\[\]:]", " ", name).split())[:60]
