"""Is Mia spoken to, and has the person finished? A second live session listens beside the one that talks.

The model that talks answers everything: half a sentence, a cough, what people say to each other or on the phone. This one never answers anybody: it only thinks
aloud, nobody hears it, and its thought after each speech says what that was.
"""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core.live import Heard, Interrupted, LiveModel, LiveSession, Said, TurnEnd

logger = logging.getLogger(__name__)

THOUGHT_SECONDS = 4.0       # nearly always it takes less than two, allow headroom for spikes
PREV_VERDICT_WAIT = 0.85    # brief wait for the previous turn's Said (450-680 ms measured) before activityStart
STALE_TURN_SECONDS = 4.0    # retire ended turns that never got a verdict so they cannot shift later verdicts
MAX_PENDING_TURNS = 2       # cap unresolved turns waiting in FIFO queue during rapid bursts
TAIL_PROSE_WINDOW = 4.0     # ignore rambling prose leaking into an empty next turn before TurnEnd (+4s)
EARLY_VERDICT_GRACE = 0.75   # after client activityEnd, wait briefly for a final Said when new speech followed early verdict
EARLY_NO_NEW_WORDS_GRACE = 0.15  # short drain window when no new Heard followed early verdict
MAX_SILENT = 3              # times without a thought, then the session is replaced

TASK = """You are the silent attention classifier for Mia, a companion in a voice channel. You are NOT Mia. Nobody hears you, you never answer people, never explain, never chat, and never repeat what was said. A card before every speech shows who speaks, who is there, what Mia has said just before, if anything, and which music is playing. Several people may speak in a row within one turn, each preceded by their own card.

After every speech output ONLY ONE of these exact three labels and NOTHING else (no quotes, no dash, no commentary):
к Мие
мимо
не закончил

Rules (apply in this exact order):

1. "не закончил" - the person (or speakers together) clearly stopped in the middle and will go on right away: the sentence breaks off, they look for a word or hesitate: "Мия, а включи мне...", "я вот думаю, что завтра...", "как называется этот, ну...". This comes first, also when the speech is for Mia or when a second speaker adds a piece but the shared thought is still incomplete.

2. "мимо" - it is NOT clearly addressed to Mia:
- Even when only one Discord user is connected, other people may be in the same room, on the phone, or on another voice app/game chat — default to "мимо" when in doubt!
- People speak casually, swear, think aloud, or react to their game without asking a clear question or needing help/info/calculations ("у меня вылетело", "у вас кулдаун", "щас пойду", "давай, давай", "я могу стрелу делать", "что мне надо? камень", "ну пока подвисает", "не подавись", "спасибо, солнышко").
- People explicitly address another person by name ("Спасибо, Диме", "Да, Михаил", "Олег, сделай 12 слитков"), or talk between themselves.
- Foreign-language gibberish or noise transcripts ("după cafea", "¿Cuántas personas?", "etéreo", "chefe").
- Short filler, fragments, or ambiguous lines without Mia's name ("да", "хорошо", "скажи скажи", "завели приложение").
- Somebody is on the phone or speaks with somebody in the room: "алло", "да, мам", "сейчас скину тебе файл".
- Somebody mutters to themselves, reads aloud, sings along, coughs, laughs, sighs, or says "хм", "угу" out of nowhere.

3. "к Мие" - the speech is complete and clearly addressed to Mia:
- They say her name (Мия, Mia), also the name alone.
- A second speaker adds to, clarifies, or finishes the first speaker's thought or request to Mia — treat it as one combined address to Mia.
- They directly answer a specific question Mia just asked, or reply directly to what she just said.
- They ask a clear question for information/advice/help or need a calculation/lookup ("какое животное летает в Икарусе?", "где взять экстрактор семян?", "мне надо две по 900") — as long as it is NOT aimed at another specific person by name.
- They ask for what Mia does here (play, change, stop, turn down or turn up music, look something up, calculate, tell a story). While music is playing, short words like "стоп", "дальше", "тише", "потише", "громче", "погромче" are for her.
- They finish a sentence for Mia that they had not finished before."""

YES, NO, MORE = "yes", "no", "more"
_SUPERSEDED = "superseded"
THOUGHTS = {"не законч": MORE, "мимо": NO, "к ми": YES}
VERDICT_ECHOES = frozenset({"к мие", "к міє", "к миі", "к миї", "мимо", "не закончил", "не закінчив"})

_VERDICT_RE = re.compile(r"не\s+законч\w*|мимо|к\s+ми[еиї]")
_CLAUSE_SPLIT_RE = re.compile(r"[.,;:!?—–]+")
_NEG_BEFORE_RE = re.compile(r"\bне\b")
_NEG_AFTER_RE = re.compile(r"^\s*[,—–-]?\s*не\s+(?:относ|адрес|направ|име|про\b|к\b|для\b)")
_CLEAN_LABEL_RE = re.compile(
    r'^[\s"\'«»„“—–\-.,:;!?]*(?:не\s+законч\w*|мимо|к\s+ми[еиї])[\s"\'«»„“—–\-.,:;!?]*$'
)


def parse_verdict(text: str) -> Optional[str]:
    """Extract verdict from Attention's output, skipping negated 'не ... к Мие' phrases.

    When a rambling output contains multiple labels, prefers the last non-negated one.
    """
    low = (text or "").lower().strip()
    if not low:
        return None
    matches: list[str] = []
    for m in _VERDICT_RE.finditer(low):
        token = m.group(0)
        if token.startswith("к "):
            prefix = _CLAUSE_SPLIT_RE.split(low[max(0, m.start() - 32):m.start()])[-1]
            suffix = low[m.end():m.end() + 24]
            if _NEG_BEFORE_RE.search(prefix) or _NEG_AFTER_RE.match(suffix):
                continue
            matches.append(YES)
        elif token.startswith("мимо"):
            matches.append(NO)
        else:
            matches.append(MORE)
    return matches[-1] if matches else None


def is_clean_verdict(text: str) -> bool:
    """True when text is a standalone verdict label without extra commentary."""
    return bool(_CLEAN_LABEL_RE.match((text or "").lower().strip()))


def is_verdict_echo(text: str) -> bool:
    """True when inputTranscription merely echoes one of Attention's own verdict phrases."""
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip() in VERDICT_ECHOES


@dataclass
class _Turn:
    seq: int
    future: asyncio.Future
    text: str = ""
    heard: str = ""
    ended: bool = False
    opened_at: float = field(default_factory=time.monotonic)
    ended_at: float = 0.0
    early_verdict: Optional[str] = None
    early_raw: str = ""
    early_heard_len: int = 0
    early_task: Optional[asyncio.Task] = None


class Attention:
    def __init__(
        self,
        model: LiveModel,
        *,
        auto_vad: bool = False,
        on_heard: Optional[Callable[[str, int], None]] = None,
        on_verdict: Optional[Callable[[str, str, int, str], None]] = None,
    ):
        self._model = model
        self._auto_vad = auto_vad
        self._on_heard = on_heard
        self._on_verdict = on_verdict
        self._session: Optional[LiveSession] = None
        self._thought: Optional[asyncio.Future] = None  # latest turn's future; None if disconnected
        self._thought_seq = 0
        self._seq = 0
        self._seq_event: Optional[asyncio.Event] = None
        self._turns: deque[_Turn] = deque()  # turns awaiting a verdict, oldest first
        self._silent = 0
        self._last_resolved_at = 0.0

    @property
    def _active_turn(self) -> Optional[_Turn]:
        return self._turns[-1] if self._turns else None

    @property
    def _pending_turn(self) -> Optional[_Turn]:
        return self._turns[0] if self._turns else None

    def _event(self) -> asyncio.Event:
        if self._seq_event is None:
            self._seq_event = asyncio.Event()
        return self._seq_event

    def _notify_seq(self) -> None:
        if self._seq_event is not None:
            self._seq_event.set()

    @property
    def seq(self) -> int:
        """Monotonic id of the latest turn opened with begin()."""
        return self._seq

    @property
    def is_ready(self) -> bool:
        """True when a live attention session is connected and listening."""
        return self._session is not None

    async def run(self) -> None:
        """Listen until cancelled. While there is no connection, nothing is decided."""
        failures = 0
        while True:
            try:
                session = await self._model.connect(TASK, [], auto_vad=self._auto_vad)
                try:
                    self._session, self._silent = session, 0
                    async for event in session.events():
                        failures = 0
                        if isinstance(event, Heard):
                            self._hear_text(event.text)
                        elif isinstance(event, Said):
                            self._think(event.text)
                        elif isinstance(event, (TurnEnd, Interrupted)):
                            if (
                                self._last_resolved_at > 0.0
                                and (pending := self._pending_turn) is not None
                                and not pending.heard.strip()
                                and pending.early_verdict is None
                            ):
                                pending.text = ""
                            self._last_resolved_at = 0.0
                finally:
                    self._forget()
                    await session.close()
            except Exception as e:
                logger.warning(f"The attention in a voice channel broke: {e!r}")
            failures += 1
            await asyncio.sleep(min(60, 2 ** failures))

    def _cancel_early(self, turn: _Turn) -> None:
        if turn.early_task is not None:
            turn.early_task.cancel()
            turn.early_task = None

    def _forget(self) -> None:
        self._session = None
        self._thought_seq = 0
        self._seq = 0
        self._last_resolved_at = 0.0
        for turn in self._turns:
            self._cancel_early(turn)
            if not turn.future.done():
                turn.future.set_result(None)
        self._turns.clear()
        if self._thought and not self._thought.done():
            self._thought.set_result(None)
        self._thought = None
        self._notify_seq()

    def _resolve_turn(self, turn: _Turn, verdict: str, raw: str) -> None:
        self._cancel_early(turn)
        if turn.future.done():
            return
        try:
            self._turns.remove(turn)
        except ValueError:
            pass
        heard = turn.heard.strip()
        self._silent = 0
        self._last_resolved_at = time.monotonic()
        logger.info("Attention verdict=%s raw=%r heard=%r seq=%d", verdict, raw, heard, turn.seq)
        turn.future.set_result(verdict)
        if self._on_verdict:
            self._on_verdict(verdict, raw, turn.seq, heard)

    def _retire_turn(self, turn: _Turn) -> None:
        self._cancel_early(turn)
        try:
            self._turns.remove(turn)
        except ValueError:
            pass
        if not turn.future.done():
            turn.future.set_result(None)

    def _hear_text(self, text: str) -> None:
        turn = self._active_turn
        if not text or turn is None:
            return  # no active turn
        if is_verdict_echo(text):
            logger.debug("Ignoring attention verdict echo in Heard: %r (seq=%d)", text, turn.seq)
            return
        if is_verdict_echo(turn.heard + text):
            logger.debug("Ignoring split attention verdict echo in Heard: %r (seq=%d)", turn.heard + text, turn.seq)
            turn.heard = ""
            return
        turn.heard += text
        if self._on_heard:
            self._on_heard(text, turn.seq)

    def _is_stale_tail_prose(self, turn: _Turn, raw: str) -> bool:
        """True when trailing prose from the previous model turn leaks into an empty new turn."""
        return (
            self._last_resolved_at > 0.0
            and (time.monotonic() - self._last_resolved_at) < TAIL_PROSE_WINDOW
            and not turn.heard.strip()
            and not is_clean_verdict(raw)
        )

    def _prune_stale_turns(self, *, force_max_pending: bool = False) -> Optional[LiveSession]:
        """Retire ended turns that never got a verdict so they cannot shift later verdicts."""
        now = time.monotonic()
        timed_out = 0
        while self._turns:
            head = self._turns[0]
            if head.future.done():
                self._turns.popleft()
                continue
            if not head.ended:
                break
            age = now - (head.ended_at or head.opened_at)
            too_old = age >= STALE_TURN_SECONDS
            too_deep = force_max_pending and len(self._turns) >= MAX_PENDING_TURNS
            if not too_old and not too_deep:
                break
            if head.early_verdict is not None:
                logger.info(
                    "Attention flushing stale early verdict=%s seq=%d (age=%.1fs)",
                    head.early_verdict, head.seq, age,
                )
                self._resolve_turn(head, head.early_verdict, head.early_raw)
            else:
                had_words = bool(head.heard.strip())
                logger.warning(
                    "Attention retiring stale turn seq=%d (age=%.1fs, queue=%d, heard=%r)",
                    head.seq, age, len(self._turns), head.heard.strip(),
                )
                self._retire_turn(head)
                if had_words:
                    timed_out += 1
        if timed_out:
            self._silent += timed_out
            if self._silent >= MAX_SILENT and self._session:
                logger.warning(
                    "The attention in a voice channel missed %d verdicts, opening a new one",
                    self._silent,
                )
                session = self._session
                self._forget()
                return session
        return None

    def _think(self, text: str) -> None:
        if dead := self._prune_stale_turns():
            asyncio.create_task(dead.close())
            return
        turn = self._pending_turn
        if turn is None or turn.future.done():
            return  # no turn waiting for a verdict
        turn.text += text.lower()
        raw = turn.text.strip()
        verdict = parse_verdict(raw)
        if verdict is None:
            return
        if self._is_stale_tail_prose(turn, raw):
            logger.debug("Ignoring stale tail prose from previous turn: %r (seq=%d)", raw, turn.seq)
            turn.text = ""
            return
        if turn.early_verdict is not None and len(turn.heard.strip()) <= turn.early_heard_len:
            if not turn.ended or not is_clean_verdict(raw):
                logger.debug(
                    "Ignoring trailing Said after early verdict=%s raw=%r (seq=%d)",
                    turn.early_verdict, raw, turn.seq,
                )
                turn.text = ""
                return
        if not self._auto_vad and not turn.ended:
            # Server cut the segment early (e.g. >1.05s internal pause) before our activityEnd.
            # Keep the turn open so trailing speech/verdict still attaches cleanly, and clear text
            # so a later Said cannot concatenate onto this one.
            turn.early_verdict = verdict
            turn.early_raw = raw
            turn.early_heard_len = len(turn.heard.strip())
            turn.text = ""
            logger.info(
                "Attention early verdict=%s raw=%r heard=%r seq=%d (awaiting activityEnd)",
                verdict, raw, turn.heard.strip(), turn.seq,
            )
            return
        self._resolve_turn(turn, verdict, raw)

    async def _flush_early_verdict(self, turn: _Turn) -> None:
        try:
            short = min(EARLY_VERDICT_GRACE, EARLY_NO_NEW_WORDS_GRACE)
            had_new = len(turn.heard.strip()) > turn.early_heard_len
            await asyncio.sleep(EARLY_VERDICT_GRACE if had_new else short)
            if not had_new and not turn.future.done() and len(turn.heard.strip()) > turn.early_heard_len:
                extra = max(0.0, EARLY_VERDICT_GRACE - short)
                if extra:
                    await asyncio.sleep(extra)
        except asyncio.CancelledError:
            return
        if turn.future.done() or turn.early_verdict is None:
            return
        logger.info("Attention flushing early verdict=%s seq=%d after grace", turn.early_verdict, turn.seq)
        self._resolve_turn(turn, turn.early_verdict, turn.early_raw)

    async def _wait_previous_turn(self, prev: _Turn) -> None:
        """Briefly wait for an ended turn's Said before sending the next activityStart.

        Prevents the server from truncating Said #1 when START #2 follows too quickly (<~500 ms).
        Does NOT wait for turnComplete (+4.0 s).
        """
        try:
            await asyncio.wait_for(asyncio.shield(prev.future), PREV_VERDICT_WAIT)
        except asyncio.TimeoutError:
            if prev.future.done():
                return
            if prev.early_verdict is not None:
                logger.info(
                    "Attention flushing early verdict=%s seq=%d before next activityStart",
                    prev.early_verdict, prev.seq,
                )
                self._resolve_turn(prev, prev.early_verdict, prev.early_raw)
            elif not prev.heard.strip():
                # Likely silent/noise turn with no server response; retire so it cannot steal the next turn's Said.
                logger.debug("Attention retiring silent turn seq=%d before next activityStart", prev.seq)
                self._retire_turn(prev)

    async def _do(self, action: Any, *args: Any) -> None:
        try:
            await getattr(self._session, action)(*args)
        except Exception as e:  # the one who talks must not suffer from it
            logger.info(f"The attention does not hear any more: {e!r}")
            self._forget()

    async def begin(self, card: bytes) -> None:
        if not self._session:
            if self._thought and not self._thought.done():
                self._thought.set_result(None)
            return

        if dead := self._prune_stale_turns():
            await dead.close()
            return

        prev = self._active_turn
        if not self._auto_vad and prev is not None and prev.ended and not prev.future.done():
            await self._wait_previous_turn(prev)
            if not self._session:
                return

        if dead := self._prune_stale_turns(force_max_pending=not self._auto_vad):
            await dead.close()
            return

        if self._auto_vad:
            old = self._thought
            if old and not old.done():
                old.set_result(_SUPERSEDED)
                self._retire_turn_by_future(old)
        elif prev is not None and not prev.ended:
            # Defensive: caller opened a new turn without ending the previous one.
            prev.ended = True
            prev.ended_at = prev.ended_at or time.monotonic()

        self._seq += 1
        turn = _Turn(seq=self._seq, future=asyncio.get_running_loop().create_future())
        self._turns.append(turn)
        self._thought = turn.future
        self._thought_seq = turn.seq
        self._notify_seq()

        if not self._auto_vad:
            await self._do("begin")
        if self._session:
            await self._do("see", card)

    def _retire_turn_by_future(self, future: asyncio.Future) -> None:
        for turn in list(self._turns):
            if turn.future is future:
                self._cancel_early(turn)
                self._turns.remove(turn)
                return

    async def see(self, card: bytes) -> None:
        """Show a new speaker card within the same open turn without resetting the thought."""
        if self._session and self._active_turn is not None:
            await self._do("see", card)

    async def hear(self, pcm: bytes) -> None:
        if self._session and self._active_turn is not None:
            await self._do("hear", pcm)

    async def end(self) -> None:
        turn = self._active_turn
        if not self._session or turn is None or turn.ended:
            return
        turn.ended = True
        turn.ended_at = time.monotonic()
        if not self._auto_vad:
            await self._do("end")
        if turn.early_verdict is not None and not turn.future.done() and turn.early_task is None:
            turn.early_task = asyncio.create_task(self._flush_early_verdict(turn))

    async def _timeout_verdict(self, *, reason: str, min_seq: Optional[int] = None) -> str:
        self._silent += 1
        active = self._pending_turn
        heard = active.heard.strip() if active else ""
        logger.warning(
            "Attention verdict timeout (%s, silent=%d/%d, min_seq=%s, thought_seq=%d, seq=%d, heard=%r)",
            reason, self._silent, MAX_SILENT, min_seq, self._thought_seq, self._seq, heard,
        )
        if self._silent >= MAX_SILENT and self._session:
            logger.warning("The attention in a voice channel has no thoughts, opening a new one")
            session = self._session
            self._forget()
            await session.close()
        return NO

    async def verdict(self, min_seq: Optional[int] = None) -> Optional[str]:
        """YES if the last speech was for Mia, NO, or MORE if it is not finished. None if nobody has listened.

        When `min_seq` is given, never returns a verdict from an earlier turn (`_thought_seq < min_seq`).
        """
        deadline = time.monotonic() + THOUGHT_SECONDS
        for _ in range(4):
            if not self._session:
                return None
            if min_seq is not None and self._thought_seq < min_seq:
                event = self._event()
                while self._session is not None and self._thought_seq < min_seq:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return await self._timeout_verdict(reason="waiting_for_min_seq", min_seq=min_seq)
                    event.clear()
                    if self._session is None or self._thought_seq >= min_seq:
                        break
                    try:
                        await asyncio.wait_for(event.wait(), remaining)
                    except asyncio.TimeoutError:
                        return await self._timeout_verdict(reason="waiting_for_min_seq", min_seq=min_seq)
                if not self._session:
                    return None
            thought = self._thought
            if not thought:
                return None
            if min_seq is not None and self._thought_seq < min_seq:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return await self._timeout_verdict(reason="waiting_for_thought", min_seq=min_seq)
            try:
                verdict = await asyncio.wait_for(asyncio.shield(thought), remaining)
            except asyncio.TimeoutError:
                return await self._timeout_verdict(reason="waiting_for_thought", min_seq=min_seq)
            if verdict == _SUPERSEDED:
                if self._thought is not thought and self._thought is not None:
                    deadline = time.monotonic() + THOUGHT_SECONDS
                    continue
                logger.warning(
                    "Attention verdict superseded without successor (min_seq=%s, thought_seq=%d, seq=%d)",
                    min_seq, self._thought_seq, self._seq,
                )
                return NO
            self._silent = 0
            return verdict
        logger.warning(
            "Attention verdict exhausted retries (min_seq=%s, thought_seq=%d, seq=%d)",
            min_seq, self._thought_seq, self._seq,
        )
        return NO
