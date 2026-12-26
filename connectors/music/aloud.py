"""Playing songs in the voice channel that Mia is in."""
import asyncio
import logging
import os
from collections import deque
from typing import Literal, Optional, Union

from pydantic import BaseModel, Field

from connectors.music.youtube import MusicService
from core.llm import LIGHT
from core.tools import Audio, Connector, Context, ToolResult, tool

logger = logging.getLogger(__name__)

NOT_THERE = {"error": "You are not in a voice channel here. Enter it first with `join_voice`, then call this again."}
PICK_TIMEOUT_SECONDS = 6


class TrackPick(BaseModel):
    choice: int = Field(description="1-based index of the best matching real music track from the list, or 0 if none fit.")
    better_query: str = Field(default="", description="If choice is 0, a better YouTube search query (artist + song title) that fits the conversation. Empty otherwise.")
    reason: str = Field(default="", description="Short reason for the choice.")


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
        self._number = 0

    async def prompt(self, ctx: Context) -> str:
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return ""
        now = stage.status()
        playing = f"Playing now: {now['playing']}." if now["playing"] else "No music is playing."
        volume = f" Volume: {now['volume_percent']}%." if "volume_percent" in now else ""
        recent = [lbl for _, lbl in list(self._played.get(ctx.chat.id) or ())[-5:]]
        recent_line = f" Recently played (do NOT repeat unless asked by name): {', '.join(recent)}." if recent else ""
        return (f"--- MUSIC IN THE VOICE CHANNEL ---\n{playing}{volume}{recent_line} You can play any song aloud with `play_music` and control it with `control_music`.\n"
                "People want existing music: search and play it with `play_music`, also for a genre, a mood or folk songs. "
                "Composing a new song with a neural network takes minutes and often fails: only when they say expressly that you should generate or compose something.\n"
                "Words change nothing, only the tools do: every time people ask for a song, name another one or correct you, call `play_music` in the same turn, "
                "before you answer. The new song replaces the one that is playing; only if they want it later ('next', 'after this one', 'add to the queue'), use queue=True. When asked for another song, something new, or to change the music, ALWAYS pick a genuinely different artist and track — NEVER replay a song you already played unless they explicitly ask for it by name. "
                "To stop, pause, skip, or change volume, you MUST call `control_music` (e.g. action='stop', 'quieter', 'louder') — never say you stopped or changed music unless the tool succeeded. If the speaker card shows 'Играет музыка: ...', that song is STILL playing right now. "
                "If they only repeat a request whose song is loading or has just begun, do not call again: say that it is coming.")

    async def _ask_picker(self, ctx: Context, query: str, tracks: list, now_playing: str, played: deque) -> Optional[TrackPick]:
        recent_chat = []
        for m in (getattr(ctx.chat, "history", None) or [])[-8:]:
            text = (m.get("text") or "").replace("🎙 ", "", 1).strip()[:200]
            if text:
                recent_chat.append(f"[Мия]: {text}" if m.get("role") == "model" else text)
        recent_songs = [f"{lbl} ({vid})" for vid, lbl in list(played)[-8:]]
        candidates = "\n".join(
            f"{i}. [{t['track_id']}] {t['title']} — {t['uploader']} ({t['duration']})"
            for i, t in enumerate(tracks, 1)
        )
        prompt = (
            "You select the best REAL MUSIC TRACK to play in a Discord voice channel.\n"
            f"Requested query: {query}\n"
            f"Currently playing: {now_playing or 'nothing'}\n"
            f"Recently played in this call: {', '.join(recent_songs) if recent_songs else 'none'}\n\n"
            f"Recent conversation:\n{chr(10).join(recent_chat) if recent_chat else '(none)'}\n\n"
            f"Search results:\n{candidates}\n\n"
            "Rules:\n"
            "1. Pick ONLY a real music track (official audio, '- Topic', music video, cover, or song). "
            "NEVER pick podcasts, streamer reactions ('реакция', 'разбор', 'слушает', 'listens to'), interviews, news, talks, or 10+ minute videos unless people explicitly asked for a mix/concert/podcast.\n"
            "2. Use the conversation context: if people said 'не то', 'другую', 'поменяй', or want something else, DO NOT pick a track that is currently playing or in Recently played — pick a genuinely different fitting song from the list, or return choice=0 with better_query set to a different artist + song title.\n"
            "3. If the conversation describes a specific song (by lyrics/topic/vibe) and none of the results is actually that song, return choice=0 with better_query set to the real artist and title.\n"
            "4. Prefer studio/official audio over noisy live recordings when both are present.\n"
            "5. Return choice (1..N), or 0 if none fit."
        )
        try:
            return await asyncio.wait_for(ctx.llm.ask_json(TrackPick, prompt, role=LIGHT), timeout=PICK_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning(f"Music light picker failed for '{query}': {e!r}")
            return None

    async def _pick_track(self, ctx: Context, query: str, now_playing: str, played: deque) -> tuple[Optional[str], str]:
        """Use the light model to choose the best candidate from search results using conversation context."""
        if not ctx.llm:
            return None, query
        try:
            tracks = await self._service.search_music(query, limit=8)
        except Exception as e:
            logger.warning(f"Music search failed for '{query}': {e!r}")
            return None, query
        if not tracks:
            return None, query
        pick = await self._ask_picker(ctx, query, tracks, now_playing, played)
        if not pick:
            return None, query
        if 1 <= pick.choice <= len(tracks):
            chosen = tracks[pick.choice - 1]
            logger.info(f"Music picker chose [{chosen['track_id']}] {chosen['title']} ({pick.reason})")
            return chosen["track_id"], query
        retry_q = (pick.better_query or "").strip()
        if retry_q and retry_q.lower() != query.strip().lower():
            logger.info(f"Music picker rejected candidates for '{query}' ({pick.reason}), retrying with '{retry_q}'")
            try:
                tracks2 = await self._service.search_music(retry_q, limit=6)
            except Exception as e:
                logger.warning(f"Music retry search failed for '{retry_q}': {e!r}")
                return None, retry_q
            if tracks2:
                pick2 = await self._ask_picker(ctx, retry_q, tracks2, now_playing, played)
                if pick2 and 1 <= pick2.choice <= len(tracks2):
                    chosen = tracks2[pick2.choice - 1]
                    logger.info(f"Music picker retry chose [{chosen['track_id']}] {chosen['title']} ({pick2.reason})")
                    return chosen["track_id"], retry_q
            return None, retry_q
        return None, query

    @tool(in_voice=True)
    async def play_music(self, ctx: Context, query: str, track_id: Optional[str] = None, queue: bool = False) -> Union[dict, ToolResult]:
        """Play a song aloud in the voice channel, for everybody there. Call it when somebody asks to put on music, a song or an artist. It starts at once, instead of what is playing now. For several songs call it once for each, from the second one on with queue=True.
        Finding and loading a song takes some seconds. No search is needed before: a title with the artist is enough. If they only name an artist, a mood or a genre, choose a well-known song yourself and say its title. This is the tool for every wish to hear something.
        Args:
            query: Always the artist AND the title of one song, e.g. 'Rammstein Du Hast'. Never only an artist. For things without an artist, such as folk songs, the words people would search for on YouTube.
            track_id: Optional. The exact ID of a song that you have found before, if they want a certain version.
            queue: False: now, instead of the song that is loading or playing. True: after it, only if they say so or ask for several songs.
        """
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return NOT_THERE
        played = self._played.setdefault(ctx.chat.id, deque(maxlen=8))
        now_playing = (stage.status() or {}).get("playing") or ""
        self._number += 1
        number, loading = self._number, self._loading.setdefault(ctx.chat.id, set())
        if not queue:
            loading.clear()  # what is still being loaded is not wanted any more
        loading.add(number)
        try:
            chosen_id, effective_query = track_id, query
            if not chosen_id:
                chosen_id, effective_query = await self._pick_track(ctx, query, now_playing, played)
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
            return {"status": f"'{query}' is dropped: another song was asked for instead. Say nothing about it."}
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
        played.append((vid, f"{performer} - {title}"))
        result = {"status": f"In the queue, songs before it: {place}" if place else "Playing now", "title": title, "performer": performer,
                  "recently_played": [lbl for _, lbl in list(played)[-5:]],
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
            action: listen: only if you have not understood somebody because of the music: it waits until they have repeated it and goes on by itself, never use resume after it; pause: only if they ask for it; resume; skip: the next song; stop: end the music and empty the queue; repeat_on and repeat_off: the same song again and again; quieter: turn the music down from its current volume; louder: turn the music up from its current volume; volume: set an exact loudness 1 to 100 (only when a specific number is asked for); status: only look.
            volume: Only for action='volume': an exact percent from 1 to 100 (40 is usual). For 'quieter' or 'louder', use those actions instead of guessing a number.
        """
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return NOT_THERE
        if action == "volume":
            if volume is None:
                return {"error": "Say which volume, 1 to 100.", **stage.status()}
            stage.volume(volume)
        elif action in ("quieter", "louder"):
            current = stage.status().get("volume_percent", 40)
            stage.volume(_step_volume(current, quieter=action == "quieter"))
        elif action in ("repeat_on", "repeat_off"):
            stage.repeat(action == "repeat_on")
        elif action == "listen":
            if not stage.listen():
                return {"status": "Cannot pause the music again so soon."}
            return ToolResult({"status": "The music waits until they have repeated it; ask in a few words."}, silent=False)
        elif action in ("pause", "resume", "skip", "stop"):
            getattr(stage, action)()
        elif action != "status":
            return {"error": f"Unknown action: {action}"}
        return stage.status()
