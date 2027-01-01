"""Playing songs in the voice channel that Mia is in."""
import asyncio
import difflib
import logging
import os
import random
import re
from collections import deque
from typing import Literal, Optional, Union

from pydantic import BaseModel, Field

from connectors.music.youtube import MusicService
from core.llm import LIGHT, MAIN
from core.tools import Audio, Connector, Context, ToolResult, tool

logger = logging.getLogger(__name__)

NOT_THERE = {"error": "You are not in a voice channel here. Enter it first with `join_voice`, then call this again."}
PICK_TIMEOUT_SECONDS = 15
MAX_PICK_ATTEMPTS = 2
PLAYED_HISTORY_LIMIT = 25
MUSIC_TASTE_TOPIC = "Музыкальные вкусы канала"

_VIDEO_NOISE_RE = re.compile(
    r"[\(\[][^)\]]*(?:official|audio|video|visuali[sz]er|lyric|clip|клип|аудио|премьер|live|cover|hd|4k|remaster)[^)\]]*[\)\]]",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\b(?:feat\.?|ft\.?|featuring)\b.*$", re.IGNORECASE)
_STOP_WORDS = frozenset({
    "official", "audio", "video", "visualiser", "visualizer", "music", "lyric", "lyrics",
    "clip", "track", "song", "hd", "4k", "remastered", "live", "cover", "feat", "ft",
    "and", "the", "песня", "трек", "музыка", "клип", "аудио", "официальный", "версия",
})
_REPEAT_REQUEST_RE = re.compile(
    r"\b(?:ещ[её]\s+раз|повтор\w*|снова|заново|верни(?:\s+обратно)?|ту\s+же|ту\s+песн\w*|эт[уо]\s+(?:песн\w*|трек)|"
    r"котор\w+\s+(?:я|мы|ты)\s+(?:просил|попросил|искал\w*|говорил\w*)|"
    r"прошл\w*|предыдущ\w*|до\s+этого|раньше|обратно|не\s+помнишь|включи\s+обратно)\b",
    re.IGNORECASE,
)
_VAGUE_QUERY_RE = re.compile(
    r"\b(?:музык\w*|песн\w*|трек\w*|вайб\w*|жанр\w*|что-?нибудь|подборк\w*|похожее|в\s+стиле|"
    r"какую-?то|другую|новую|music|song|track|vibe|genre|playlist|similar)\b",
    re.IGNORECASE,
)
_CLICHE_GROUPS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"djo", "end of beginning"}), frozenset({"djo", "джо", "joe", "osd", "осд", "beginning", "stranger"})),
    (frozenset({"miyagi", "мияги", "эндшпиль", "andy panda"}), frozenset({"miyagi", "мияги", "эндшпиль", "endspiel", "энди", "minor", "минор", "половина", "половинка"})),
    (frozenset({"billie eilish", "birds of a feather", "билли айлиш"}), frozenset({"billie", "билли", "eilish", "айлиш", "birds", "feather"})),
    (frozenset({"скриптонит", "skryptonite"}), frozenset({"скриптонит", "скрипт", "skryptonite", "положение"})),
    (frozenset({"weeknd", "blinding lights", "викенд", "уикенд"}), frozenset({"weeknd", "викенд", "уикенд", "weekend", "blinding"})),
    (frozenset({"macan", "макан"}), frozenset({"macan", "макан", "asphalt", "асфальт"})),
    (frozenset({"hammali", "navai", "хаммали", "наваи"}), frozenset({"hammali", "navai", "хаммали", "наваи", "птичка"})),
)


class TrackPick(BaseModel):
    choice: int = Field(description="1-based index of the best matching real music track from the list, or 0 if none fit.")
    better_query: str = Field(default="", description="If choice is 0, a better YouTube search query (artist + song title) that fits the conversation. Empty otherwise.")
    confidence: Literal["high", "medium", "low"] = Field(default="high", description="Confidence that the chosen track is the exact requested version.")
    reason: str = Field(default="", description="Short reason for the choice.")


class TrackSuggestion(BaseModel):
    suggestions: list[str] = Field(description="3 to 5 distinct real songs formatted as 'Artist - Title', varied in genre and era.")
    reason: str = Field(default="", description="Short reason for the selection.")


class TasteUpdate(BaseModel):
    should_update: bool = Field(default=False, description="True only if there is a concrete music like, dislike, vibe, or rule worth saving for future sessions.")
    notes: str = Field(default="", description="Merged concise Russian channel taste note (max 450 chars): 'Нравится: ... | Не заходит: ... | Вайб: ...'.")


def _tokens(text: str) -> list[str]:
    cleaned = _VIDEO_NOISE_RE.sub(" ", text or "")
    words = re.findall(r"[a-zа-яё0-9]+", cleaned.lower())
    filtered = [w for w in words if len(w) >= 2 and w not in _STOP_WORDS]
    return filtered or words


def _is_same_song(a: str, b: str) -> bool:
    ta, tb = set(_tokens(a)), set(_tokens(b))
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(shorter) >= 2 and shorter <= longer:
        return True
    overlap = len(ta & tb)
    return overlap >= 2 and overlap / len(shorter) >= 0.75


def _artist_label(label: str) -> str:
    for sep in (" — ", " - ", " – "):
        if sep in label:
            return label.split(sep, 1)[0].strip()
    return ""


def _recent_user_text(ctx: Context, limit: int = 8) -> str:
    history = getattr(ctx.chat, "history", None) or []
    lines = []
    for m in reversed(history):
        if m.get("role") == "user":
            txt = (m.get("text") or "").replace("🎙 ", "", 1).strip()
            if txt:
                lines.append(txt)
                if len(lines) >= limit:
                    break
    return " ".join(reversed(lines))


def _user_named_query(user_text: str, query: str) -> bool:
    if not user_text:
        return False
    ut_lower = user_text.lower()
    ut_tokens = set(_tokens(user_text))
    for markers, aliases in _CLICHE_GROUPS:
        q_lower = query.lower()
        if any(m in q_lower for m in markers):
            return any(a in ut_lower or a in ut_tokens for a in aliases)
    q_tokens = [t for t in _tokens(query) if len(t) >= 3]
    if any(t in ut_tokens for t in q_tokens):
        return True
    ut_long = [t for t in ut_tokens if len(t) >= 4]
    return any(
        difflib.SequenceMatcher(None, qt, ut).ratio() >= 0.75
        for qt in q_tokens if len(qt) >= 4
        for ut in ut_long
    )


def _is_cliche_query(query: str) -> bool:
    q_lower = (query or "").lower()
    return any(any(m in q_lower for m in markers) for markers, _ in _CLICHE_GROUPS)


def _matches_played_song(text: str, played: deque) -> Optional[str]:
    for _, lbl in played:
        if lbl and _is_same_song(text, lbl):
            return lbl
    return None


def _matches_recent_artist(query: str, played: deque, window: int = 8) -> Optional[str]:
    q_tokens = set(_tokens(query))
    if not q_tokens:
        return None
    for _, lbl in list(played)[-window:]:
        artist = _artist_label(lbl)
        if not artist or artist.lower() in ("artist", "youtube", "unknown"):
            continue
        a_tokens = [t for t in _tokens(_FEAT_RE.sub("", artist)) if len(t) >= 3]
        if a_tokens and all(t in q_tokens for t in a_tokens):
            return artist
    return None


def _step_volume(current: int, quieter: bool) -> int:
    if quieter:
        return max(1, current // 2) if current <= 15 else max(1, current - 15)
    return min(100, max(current * 2, current + 5)) if current < 10 else min(100, current + 15)


class Jukebox(Connector):
    name = "jukebox"
    requires = "aloud"

    def __init__(self):
        super().__init__()
        self._service = MusicService()
        self._loading: dict = {}  # chat id -> the requests that are being loaded, by number
        self._played: dict = {}   # chat id -> deque of (video_id, "performer - title")
        self._loaded_db: set = set()  # chats whose persisted history was already hydrated
        self._tastes: dict = {}   # chat id -> channel music taste note
        self._taste_locks: dict = {}
        self._taste_tasks: set[asyncio.Task] = set()
        self._number = 0

    def cached_taste(self, chat_id) -> str:
        return self._tastes.get(chat_id, "")

    async def _load_taste(self, ctx: Context) -> str:
        chat_id = ctx.chat.id
        if chat_id in self._tastes:
            return self._tastes[chat_id]
        db = getattr(ctx, "db", None)
        if not db or not hasattr(db, "recall_auto_memory"):
            return ""
        try:
            entry = await db.recall_auto_memory(chat_id, MUSIC_TASTE_TOPIC, also=getattr(ctx, "nearby", ()) or ())
            note = (entry.get("content") or "").strip() if entry else ""
            self._tastes[chat_id] = note
            return note
        except Exception as e:
            logger.warning(f"Could not load channel music taste for {chat_id}: {e!r}")
            return ""

    async def update_taste(self, ctx: Context, event: str) -> None:
        db = getattr(ctx, "db", None)
        if not ctx.llm or not db or not hasattr(db, "save_auto_memory"):
            return
        chat_id = ctx.chat.id
        lock = self._taste_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            current = await self._load_taste(ctx)
            recent_lines = []
            for m in (getattr(ctx.chat, "history", None) or [])[-12:]:
                txt = (m.get("text") or "").replace("🎙 ", "", 1).strip()[:200]
                if txt:
                    recent_lines.append(f"[Мия]: {txt}" if m.get("role") == "model" else txt)
            prompt = (
                "You maintain concise persistent notes about a Discord/chat channel's musical tastes.\n"
                f"Current saved notes: {current or '(none yet)'}\n"
                f"New event: {event}\n"
                f"Recent conversation:\n{chr(10).join(recent_lines) if recent_lines else '(none)'}\n\n"
                "Rules:\n"
                "- Set should_update=True ONLY if this event or conversation shows a clear preference, favorite artist/track/vibe, "
                "or a clear dislike/rejection/skip ('выключи', 'ерунда', 'не слушаем X', 'в стиле Y', 'люблю Z', or stopping a song right after it started).\n"
                "- Ignore neutral chatter or plain volume tweaks with no taste signal (should_update=False).\n"
                "- Merge new facts with Current saved notes — keep prior likes/dislikes unless explicitly changed.\n"
                "- Write `notes` concisely in Russian (under 450 chars), structured like:\n"
                "  Нравится: ... | Не заходит / не включать без просьбы: ... | Вайб: ..."
            )
            try:
                res = await asyncio.wait_for(ctx.llm.ask_json(TasteUpdate, prompt, role=LIGHT), timeout=PICK_TIMEOUT_SECONDS)
            except Exception as e:
                logger.warning(f"Channel music taste update failed for {chat_id}: {e!r}")
                return
            if not res or not res.should_update:
                return
            notes = (res.notes or "").strip()[:500]
            if not notes or notes == current:
                return
            owner = ctx.sender.id if ctx.sender and not getattr(ctx.chat, "is_group", True) else None
            try:
                await db.save_auto_memory(chat_id, owner, MUSIC_TASTE_TOPIC, notes)
                self._tastes[chat_id] = notes
                logger.info(f"Updated channel music taste for {chat_id}: {notes}")
            except Exception as e:
                logger.warning(f"Could not save channel music taste for {chat_id}: {e!r}")

    def schedule_taste_update(self, ctx: Context, event: str) -> None:
        db = getattr(ctx, "db", None)
        if not ctx.llm or not db or not hasattr(db, "save_auto_memory"):
            return
        task = asyncio.create_task(self.update_taste(ctx, event))
        self._taste_tasks.add(task)
        task.add_done_callback(self._taste_tasks.discard)

    async def _ensure_played(self, ctx: Context) -> deque:
        """Load persisted music history for this chat once, then keep it synced in memory."""
        played = self._played.setdefault(ctx.chat.id, deque(maxlen=PLAYED_HISTORY_LIMIT))
        db = getattr(ctx, "db", None)
        if db and ctx.chat.id not in self._loaded_db and hasattr(db, "get_recent_music"):
            self._loaded_db.add(ctx.chat.id)
            try:
                rows = await db.get_recent_music(ctx.chat.id, limit=PLAYED_HISTORY_LIMIT)
                seen_ids = {vid for vid, _ in played if vid}
                merged = deque(maxlen=PLAYED_HISTORY_LIMIT)
                for r in rows:
                    vid = r.get("track_id") or ""
                    lbl = f"{r.get('performer') or ''} - {r.get('title') or ''}".strip(" -")
                    if lbl and (not vid or vid not in seen_ids):
                        merged.append((vid, lbl))
                        if vid:
                            seen_ids.add(vid)
                for item in played:
                    merged.append(item)
                self._played[ctx.chat.id] = played = merged
            except Exception as e:
                logger.warning(f"Could not load music history for {ctx.chat.id}: {e!r}")
        return played

    async def _record_played(self, ctx: Context, played: deque, vid: str, performer: str, title: str, query: str) -> None:
        label = f"{performer} - {title}".strip(" -")
        played.append((vid, label))
        db = getattr(ctx, "db", None)
        if db and hasattr(db, "record_played_music"):
            try:
                await db.record_played_music(ctx.chat.id, vid, title, performer, query)
            except Exception as e:
                logger.warning(f"Could not persist music history for {ctx.chat.id}: {e!r}")

    async def _diversify_query(self, ctx: Context, query: str, played: deque, user_text: str) -> str:
        """When LiveSession picks a repeated track, recent artist, cliché default, or vague mood query, swap it for a fresh track."""
        if not ctx.llm or not query or _REPEAT_REQUEST_RE.search(user_text):
            return query
        vague = bool(_VAGUE_QUERY_RE.search(query))
        named = _user_named_query(user_text, query)
        if named and not vague:
            return query
        repeated_song = _matches_played_song(query, played)
        repeated_artist = _matches_recent_artist(query, played)
        cliche = _is_cliche_query(query)
        if not (vague or repeated_song or repeated_artist or cliche):
            return query
        reason = (
            "query is a general mood/genre/style description rather than a specific song" if vague
            else f"already played song '{repeated_song}'" if repeated_song
            else f"artist '{repeated_artist}' was just played" if repeated_artist
            else "overused default track"
        )
        recent_labels = [lbl for _, lbl in list(played)[-15:]]
        taste = await self._load_taste(ctx)
        taste_line = f"Channel music taste notes (MUST follow these likes & dislikes): {taste}\n" if taste else ""
        prompt = (
            "Pick 4 fresh, genuinely engaging real songs for a group of friends hanging out in a Discord voice channel.\n"
            f"The previous candidate '{query}' cannot be used because: {reason}.\n"
            f"{taste_line}"
            f"Recent user words: {user_text or '(none)'}\n"
            f"Already played recently (skip these songs and artists): {', '.join(recent_labels) if recent_labels else 'none'}\n"
            "Instructions:\n"
            "- Match the language, energy, or mood the user asked for (if they asked for Russian music or didn't specify, keep the vibe fitting without falling into gloomy slow acoustic stuff unless asked).\n"
            "- Respect Channel music taste notes: prioritize styles/vibes they enjoy and avoid artists or genres marked as disliked.\n"
            "- Spread your 4 picks across 4 completely different genres and eras (e.g., energetic rock, catchy synth-pop/dance, classic pop/funk hit, atmospheric electronic/alt) — avoid repeating the same subgenre or slow melancholic indie.\n"
            "- Return 4 distinct, well-known or memorable real tracks from 4 different artists not in 'Already played recently', formatted strictly as 'Artist - Title'."
        )
        try:
            picked = await asyncio.wait_for(ctx.llm.ask_json(TrackSuggestion, prompt, role=LIGHT), timeout=PICK_TIMEOUT_SECONDS)
            options = [
                s.strip() for s in (getattr(picked, "suggestions", None) or [])
                if s and s.strip() and not _matches_played_song(s, played) and not _is_cliche_query(s)
            ]
            if options:
                replacement = random.choice(options)
                logger.info(f"Music diversity replaced '{query}' ({reason}) -> '{replacement}'")
                return replacement
        except Exception as e:
            logger.warning(f"Music diversity picker failed for '{query}': {e!r}")
        return query

    async def prompt(self, ctx: Context) -> str:
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return ""
        now = stage.status()
        playing = f"Playing now: {now['playing']}." if now["playing"] else "No music is playing."
        volume = f" Volume: {now['volume_percent']}%." if "volume_percent" in now else ""
        played = await self._ensure_played(ctx)
        taste = await self._load_taste(ctx)
        recent = [lbl for _, lbl in list(played)[-10:]]
        recent_line = f" Recently played (skip these unless asked by name): {', '.join(recent)}." if recent else ""
        taste_line = f" Channel music taste notes (remembered): {taste}." if taste else ""
        return (f"--- MUSIC IN THE VOICE CHANNEL ---\n{playing}{volume}{recent_line}{taste_line} You can play any song aloud with `play_music` and control it with `control_music`.\n"
                "People want existing music: search and play it with `play_music`, also for a genre, a mood or folk songs. "
                "Composing a new song with a neural network takes minutes and often fails: only when they say expressly that you should generate or compose something.\n"
                "Words change nothing, only the tools do: every time people ask for a song, name another one or correct you, call `play_music` in the same turn, "
                "before you answer. The new song replaces the one that is playing; only if they want it later ('next', 'after this one', 'add to the queue'), use queue=True. "
                "When they ask generally for music ('другую', 'нормальную', 'вменяемую', 'русскую', a vibe or a mood), pick varied, charismatic music across different genres and eras (rock, synth-pop, electronic, funk, dance, pop classics, alt) matching their language and mood — always choosing a fresh artist and track they haven't heard recently. "
                "To stop, pause, skip, or change volume, you MUST call `control_music` (e.g. action='stop', 'quieter', 'louder') — never say you stopped or changed music unless the tool succeeded. If the speaker card shows 'Играет музыка: ...', that song is STILL playing right now. "
                "If they only repeat a request whose song is loading or has just begun, do not call again: say that it is coming. "
                "When `play_music` finishes after you already replied, stay quiet or acknowledge in 2-3 words at most — do NOT chatter about the track.")

    async def _search_candidates(self, query: str) -> list:
        """Run base and 'official audio' YouTube searches in parallel and deduplicate by track_id."""
        results = await asyncio.gather(
            self._service.search_music(query, limit=8),
            self._service.search_music(f"{query} official audio", limit=6),
            return_exceptions=True,
        )
        merged, seen = [], set()
        errors = []
        for res in results:
            if isinstance(res, Exception):
                errors.append(res)
                continue
            for track in res or []:
                tid = track.get("track_id")
                if tid and tid not in seen:
                    seen.add(tid)
                    merged.append(track)
        if not merged and errors:
            raise errors[0]
        return merged

    async def _ask_picker(
        self,
        ctx: Context,
        query: str,
        tracks: list,
        now_playing: str,
        played: deque,
        tried_queries: tuple[str, ...] = (),
        role: str = LIGHT,
    ) -> Optional[TrackPick]:
        recent_chat = []
        for m in (getattr(ctx.chat, "history", None) or [])[-8:]:
            text = (m.get("text") or "").replace("🎙 ", "", 1).strip()[:200]
            if text:
                recent_chat.append(f"[Мия]: {text}" if m.get("role") == "model" else text)
        recent_songs = [f"{lbl} ({vid})" for vid, lbl in list(played)[-15:]]
        taste = await self._load_taste(ctx)
        taste_block = f"Channel music taste notes: {taste}\n" if taste else ""
        candidates = "\n".join(
            f"{i}. [{t['track_id']}] {t['title']} — {t['uploader']} ({t['duration']})"
            for i, t in enumerate(tracks, 1)
        )
        tried_block = f"Already tried queries: {', '.join(tried_queries)}\n" if tried_queries else ""
        prompt = (
            "Your goal is to find and select the exact song people asked to play in the voice channel.\n"
            f"Current search query (assistant query; check Recent conversation for what people actually asked): {query}\n"
            f"{tried_block}"
            f"Currently playing: {now_playing or 'nothing'}\n"
            f"{taste_block}"
            f"Recently played (in this call & earlier sessions): {', '.join(recent_songs) if recent_songs else 'none'}\n\n"
            f"Recent conversation:\n{chr(10).join(recent_chat) if recent_chat else '(none)'}\n\n"
            f"Search results:\n{candidates}\n\n"
            "How to choose:\n"
            "- Pick the actual music track that best matches what people want in the conversation. "
            "Pay attention to specific requests (language such as Russian vs English, original version, cartoon/movie soundtrack, artist, cover, remix, live version, mood, or lyrics).\n"
            "- Prefer clean official/studio audio of the requested song over unrelated videos, talking/commentary, or unintended parodies/remixes.\n"
            "- Do NOT pick a different YouTube upload/visualiser/lyric video of a song that is already in Currently playing or Recently played, "
            "unless the user explicitly asked to replay that exact song.\n"
            "- If people asked for a different song ('не то', 'другую', 'поменяй', 'каждый день') or a different language/vibe than the candidates, "
            "you MUST return choice=0 and suggest a genuinely fresh Artist - Title that has not been played recently in better_query.\n"
            "- If none of the candidates is genuinely the requested song, return choice=0 and provide a better, different YouTube search query in better_query (not already tried). "
            "If you cannot suggest a useful new query, leave better_query empty.\n"
            "- Set confidence='high' only when the title, artist, and version clearly match the request; "
            "'medium' if it is a plausible match; 'low' if unsure.\n"
            "- Return choice (1..N), or 0 if none fit."
        )
        try:
            return await asyncio.wait_for(ctx.llm.ask_json(TrackPick, prompt, role=role), timeout=PICK_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning(f"Music picker ({role}) failed for '{query}': {e!r}")
            return None

    async def _pick_track(self, ctx: Context, query: str, now_playing: str, played: deque) -> tuple[Optional[str], str, str]:
        """Use parallel YouTube search + fast LIGHT picker (escalating to MAIN when unsure or retrying).

        Returns (track_id or None, effective_query, failure_reason).
        """
        current_query = (query or "").strip()
        tried: list[str] = []
        seen_lower: set[str] = set()
        last_reason = ""

        for attempt in range(1, MAX_PICK_ATTEMPTS + 1):
            if not current_query or current_query.lower() in seen_lower:
                break
            seen_lower.add(current_query.lower())
            tried.append(current_query)
            try:
                tracks = await self._search_candidates(current_query)
            except Exception as e:
                logger.warning(f"Music search failed for '{current_query}': {e!r}")
                last_reason = f"search failed: {e}"
                break
            if not tracks:
                last_reason = f"no search results for '{current_query}'"
                break
            user_text = _recent_user_text(ctx)
            if played and not _REPEAT_REQUEST_RE.search(user_text):
                played_ids = {vid for vid, _ in played if vid}
                fresh_tracks = [
                    t for t in tracks
                    if t.get("track_id") not in played_ids
                    and (not _matches_played_song(t.get("title", ""), played) or _user_named_query(user_text, t.get("title", "")))
                ]
                if fresh_tracks:
                    tracks = fresh_tracks
            role = LIGHT if attempt == 1 else MAIN
            pick = await self._ask_picker(
                ctx, current_query, tracks, now_playing, played, tried_queries=tuple(tried), role=role
            )
            if role == LIGHT and (not pick or pick.confidence == "low"):
                logger.info(
                    f"Music picker (light) unsure for '{current_query}' "
                    f"(choice={getattr(pick, 'choice', None)}, conf={getattr(pick, 'confidence', None)}), escalating to main"
                )
                escalated = await self._ask_picker(
                    ctx, current_query, tracks, now_playing, played, tried_queries=tuple(tried), role=MAIN
                )
                if escalated is not None:
                    pick = escalated
            if not pick:
                fallback = tracks[0]
                logger.warning(f"Music picker unavailable for '{current_query}', falling back to top search result [{fallback['track_id']}] {fallback['title']}")
                return fallback["track_id"], current_query, ""
            if 1 <= pick.choice <= len(tracks):
                chosen = tracks[pick.choice - 1]
                logger.info(
                    f"Music picker chose [{chosen['track_id']}] {chosen['title']} "
                    f"(attempt {attempt}/{MAX_PICK_ATTEMPTS}, conf={pick.confidence}, {pick.reason})"
                )
                return chosen["track_id"], current_query, ""
            last_reason = pick.reason or "no matching track in search results"
            retry_q = (pick.better_query or "").strip()
            if attempt >= MAX_PICK_ATTEMPTS or not retry_q or retry_q.lower() in seen_lower:
                logger.info(
                    f"Music picker found no match for '{query}' after {attempt} attempt(s) "
                    f"(last='{current_query}', reason='{last_reason}')"
                )
                break
            logger.info(
                f"Music picker rejected candidates for '{current_query}' ({last_reason}), "
                f"retrying ({attempt + 1}/{MAX_PICK_ATTEMPTS}) with '{retry_q}'"
            )
            current_query = retry_q

        return None, current_query or query, last_reason or "no matching track found"

    @tool(in_voice=True)
    async def play_music(self, ctx: Context, query: str, track_id: Optional[str] = None, queue: bool = False) -> Union[dict, ToolResult]:
        """Play a song aloud in the voice channel, for everybody there. Call it when somebody asks to put on music, a song or an artist. It starts at once, instead of what is playing now. For several songs call it once for each, from the second one on with queue=True.
        Finding and loading a song takes some seconds. No search is needed before: a title with the artist is enough. When they ask generally ('другую', 'русскую', 'в стиле X', 'что-нибудь классное'), vary genres, eras, and artists widely, or pass the mood/vibe description so a fresh track is chosen. This is the tool for every wish to hear something.
        Args:
            query: Either 'Artist - Title' of a specific song, or a mood/genre/language description when they did not name a track (e.g. 'бодрый русский рок', 'энергичный синти-поп 2000-х').
            track_id: Optional. The exact ID of a song that you have found before, if they want a certain version.
            queue: False: now, instead of the song that is loading or playing. True: after it, only if they say so or ask for several songs.
        """
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return NOT_THERE
        played = await self._ensure_played(ctx)
        user_text = _recent_user_text(ctx)
        now_playing = (stage.status() or {}).get("playing") or ""
        self._number += 1
        number, loading = self._number, self._loading.setdefault(ctx.chat.id, set())
        if not queue:
            loading.clear()  # what is still being loaded is not wanted any more
        loading.add(number)
        pick_error = ""
        try:
            chosen_id, effective_query = track_id, query
            if not chosen_id and ctx.llm:
                effective_query = await self._diversify_query(ctx, query, played, user_text)
                chosen_id, effective_query, pick_error = await self._pick_track(ctx, effective_query, now_playing, played)
            if not chosen_id and ctx.llm:
                path, title, performer = None, "", ""
            else:
                exclude_ids = {vid for vid, _ in played if vid} if not chosen_id else None
                kw = {"exclude_ids": exclude_ids} if exclude_ids else {}
                try:
                    path, title, performer = await self._service.download_track(track_id=chosen_id, query=effective_query, as_mp3=False, **kw)
                except TypeError:
                    path, title, performer = await self._service.download_track(track_id=chosen_id, query=effective_query, as_mp3=False)
                while any(n < number for n in loading):  # songs begin in the order in which they were asked for
                    await asyncio.sleep(0.1)
        finally:
            wanted = number in loading
            loading.discard(number)
        if not wanted:
            return ToolResult({"status": f"'{query}' is dropped: another song was asked for instead. Say nothing about it."}, silent=True)
        if pick_error:
            return {
                "error": (
                    f"Could not find a matching track for '{query}' ({pick_error}). "
                    "Be honest that you couldn't find the exact track and ask to clarify the artist or title."
                )
            }
        if not path:
            return {"error": f"Could not load '{query}'. Try other words."}
        stage = ctx.client.stage(ctx.chat.id)  # Mia may have left meanwhile
        if not stage:
            return NOT_THERE
        try:
            place = stage.add(Audio(title=title, performer=performer, path=path), at_once=not queue)
        except ValueError as e:
            return {"error": str(e)}
        vid = os.path.splitext(os.path.basename(path))[0]
        await self._record_played(ctx, played, vid, performer, title, effective_query)
        label = f"{performer} - {title}".strip(" -")
        self.schedule_taste_update(
            ctx,
            f"Started playing '{label}' (tool_query='{effective_query}', previous='{now_playing or 'none'}')",
        )
        result = {"status": f"In the queue, songs before it: {place}" if place else "Playing now", "title": title, "performer": performer,
                  "recently_played": [lbl for _, lbl in list(played)[-10:]],
                  "instruction": "Say at most a few words about it: people want to hear the song."}
        if "volume_percent" in (status := stage.status()):
            result["volume_percent"] = status["volume_percent"]
        return ToolResult(result, silent=True)

    @tool(in_voice=True)
    async def control_music(self, ctx: Context,
                            action: Literal["listen", "pause", "resume", "skip", "stop", "repeat_on", "repeat_off", "quieter", "louder", "volume", "status"],
                            volume: Optional[int] = None) -> Union[dict, ToolResult]:
        """Control the music in the voice channel, or see what is playing and what comes next.
        Args:
            action: listen: only if you have not understood somebody because of the music: it waits until they have repeated it and goes on by itself, never use resume after it; pause: only if they ask for it; resume; skip: the next song; stop: end the music and empty the queue; repeat_on and repeat_off: the same song again and again; volume: set loudness directly to a percentage from 1 to 100 (preferred whenever changing loudness — e.g. 'тише', 'громче', 'погромче', '3%', '25%'); quieter/louder: relative step from current volume when no percentage is chosen; status: only look.
            volume: Percent from 1 to 100 (25 is usual background loudness, 50 is loud). Always pass `volume` directly with action='volume' when adjusting loudness (especially when people ask to turn it up/down or give a number).
        """
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return NOT_THERE
        before_playing = (stage.status() or {}).get("playing") or ""
        if action == "volume":
            if volume is None:
                return {"error": "Say which volume, 1 to 100.", **stage.status()}
            stage.volume(volume)
        elif action in ("quieter", "louder"):
            current = stage.status().get("volume_percent", 25)
            stage.volume(volume if volume is not None else _step_volume(current, quieter=action == "quieter"))
        elif action in ("repeat_on", "repeat_off"):
            stage.repeat(action == "repeat_on")
        elif action == "listen":
            if not stage.listen():
                return {"status": "Cannot pause the music again so soon."}
            return ToolResult({"status": "The music waits until they have repeated it; ask in a few words."}, silent=False)
        elif action in ("pause", "resume", "skip", "stop"):
            getattr(stage, action)()
            if action in ("skip", "stop") and before_playing:
                self.schedule_taste_update(ctx, f"User ran control_music('{action}') while '{before_playing}' was playing")
        elif action != "status":
            return {"error": f"Unknown action: {action}"}
        status = stage.status()
        if action in ("volume", "quieter", "louder") and not status.get("playing"):
            return {**status, "note": "Volume updated, but NO song is playing right now."}
        return status
