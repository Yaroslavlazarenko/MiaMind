"""Playing songs in the voice channel that Mia is in."""
import asyncio
from typing import Literal, Optional, Union

from connectors.music.youtube import MusicService
from core.tools import Audio, Connector, Context, ToolResult, tool

NOT_THERE = {"error": "You are not in a voice channel here. Enter it first with `join_voice`, then call this again."}


class Jukebox(Connector):
    name = "jukebox"
    requires = "aloud"

    def __init__(self):
        super().__init__()
        self._service = MusicService()
        self._loading: dict = {}  # chat id -> the requests that are being loaded, by number
        self._number = 0

    async def prompt(self, ctx: Context) -> str:
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return ""
        now = stage.status()
        playing = f"Playing now: {now['playing']}." if now["playing"] else "No music is playing."
        return (f"--- MUSIC IN THE VOICE CHANNEL ---\n{playing} You can play any song aloud with `play_music` and control it with `control_music`. "
                "`send_music` only sends a file to the text chat.\n"
                "People want existing music: search and play it with `play_music`, also for a genre, a mood or folk songs. "
                "`generate_music` makes a new song with a neural network, takes minutes and often fails: only when they say expressly that you should generate or compose something.\n"
                "Words change nothing, only the tools do: every time people ask for a song, name another one or correct you, call `play_music` in the same turn, "
                "before you answer. The new song replaces the one that is playing; only if they want it later ('next', 'after this one', 'add to the queue'), use queue=True. "
                "If they only repeat a request whose song is loading or has just begun, do not call again: say that it is coming.")

    @tool
    async def play_music(self, ctx: Context, query: str, track_id: Optional[str] = None, queue: bool = False) -> Union[dict, ToolResult]:
        """Play a song aloud in the voice channel, for everybody there. Call it when somebody asks to put on music, a song or an artist. It starts at once, instead of what is playing now. For several songs call it once for each, from the second one on with queue=True.
        Finding and loading a song takes some seconds. No search is needed before: a title with the artist is enough. If they only name an artist, a mood or a genre, choose a well-known song yourself and say its title. This is the tool for every wish to hear something, never `generate_music`.
        Args:
            query: Always the artist AND the title of one song, e.g. 'Rammstein Du Hast'. Never only an artist. For things without an artist, such as folk songs, the words people would search for on YouTube.
            track_id: Optional. The exact ID from search_music, if they want a certain version.
            queue: False: now, instead of the song that is loading or playing. True: after it, only if they say so or ask for several songs.
        """
        if not ctx.client or not ctx.client.stage(ctx.chat.id):
            return NOT_THERE
        self._number += 1
        number, loading = self._number, self._loading.setdefault(ctx.chat.id, set())
        if not queue:
            loading.clear()  # what is still being loaded is not wanted any more
        loading.add(number)
        try:
            path, title, performer = await self._service.download_track(track_id=track_id, query=query, as_mp3=False)
            while any(n < number for n in loading):  # songs begin in the order in which they were asked for
                await asyncio.sleep(0.1)
        finally:
            wanted = number in loading
            loading.discard(number)
        if not wanted:
            return {"status": f"'{query}' is dropped: another song was asked for instead. Say nothing about it."}
        if not path:
            return {"error": f"Could not load '{query}'. Try other words, or search_music."}
        stage = ctx.client.stage(ctx.chat.id)  # Mia may have left meanwhile
        if not stage:
            return NOT_THERE
        try:
            place = stage.add(Audio(title=title, performer=performer, path=path), at_once=not queue)
        except ValueError as e:
            return {"error": str(e)}
        return ToolResult({"status": f"In the queue, songs before it: {place}" if place else "Playing now", "title": title, "performer": performer,
                           "instruction": "Say at most a few words about it: people want to hear the song."}, silent=True)

    @tool
    async def control_music(self, ctx: Context, action: Literal["listen", "pause", "resume", "skip", "stop", "repeat_on", "repeat_off", "volume", "status"],
                            volume: Optional[int] = None) -> Union[dict, ToolResult]:
        """Control the music in the voice channel, or see what is playing and what comes next.
        Args:
            action: listen: only if you have not understood somebody because of the music: it waits until they have repeated it and goes on by itself, never use resume after it; pause: only if they ask for it; resume; skip: the next song; stop: end the music and empty the queue; repeat_on and repeat_off: the same song again and again; volume: set the loudness; status: only look.
            volume: Only for the action volume: 1 to 100. 40 is usual. For 'louder' or 'quieter' change the present value by about 15.
        """
        stage = ctx.client.stage(ctx.chat.id) if ctx.client else None
        if not stage:
            return NOT_THERE
        if action == "volume":
            if volume is None:
                return {"error": "Say which volume, 1 to 100.", **stage.status()}
            stage.volume(volume)
        elif action in ("repeat_on", "repeat_off"):
            stage.repeat(action == "repeat_on")
        elif action == "listen":
            if not stage.listen():
                return {"error": "The music has just waited for nothing. Let it play and say nothing about it."}
            return {"status": "The music waits. Now ask in a few words what they said."}
        elif action != "status":
            getattr(stage, action)()
        return ToolResult(stage.status(), silent=action != "status")
