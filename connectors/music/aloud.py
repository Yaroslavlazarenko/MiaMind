"""Playing songs in the voice channel that Mia is in."""
from typing import Literal, Optional

from connectors.music.youtube import MusicService
from core.tools import Audio, Connector, Context, tool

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
                "before you answer. If they correct or replace the song that is loading or playing ('no, Du Hast', 'I meant ...', 'another one'), use at_once=True.")

    @tool
    async def play_music(self, ctx: Context, query: str, track_id: Optional[str] = None, at_once: bool = False) -> dict:
        """Play a song aloud in the voice channel, for everybody there. Call it when somebody asks to put on music, a song or an artist. For several songs call it once for each. If something is playing already, the song waits in the queue.
        Finding and loading a song takes some seconds. No search is needed before: a title with the artist is enough. If they only name an artist, a mood or a genre, choose a well-known song yourself and say its title. This is the tool for every wish to hear something, never `generate_music`.
        Args:
            query: Always the artist AND the title of one song, e.g. 'Rammstein Du Hast'. Never only an artist. For things without an artist, such as folk songs, the words people would search for on YouTube.
            track_id: Optional. The exact ID from search_music, if they want a certain version.
            at_once: True: instead of the song that is loading or playing now, also when they correct you. False: after it.
        """
        if not ctx.client or not ctx.client.stage(ctx.chat.id):
            return NOT_THERE
        self._number += 1
        number, loading = self._number, self._loading.setdefault(ctx.chat.id, set())
        if at_once:
            loading.clear()  # what is still being loaded is not wanted any more
        loading.add(number)
        try:
            path, title, performer = await self._service.download_track(track_id=track_id, query=query, as_mp3=False)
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
            place = stage.add(Audio(title=title, performer=performer, path=path), at_once)
        except ValueError as e:
            return {"error": str(e)}
        return {"status": f"In the queue, songs before it: {place}" if place else "Playing now", "title": title, "performer": performer,
                "instruction": "Say at most a few words about it: people want to hear the song."}

    @tool
    async def control_music(self, ctx: Context, action: Literal["pause", "resume", "skip", "stop", "repeat_on", "repeat_off", "volume", "status"],
                            volume: Optional[int] = None) -> dict:
        """Control the music in the voice channel, or see what is playing and what comes next.
        Args:
            action: pause; resume; skip: the next song; stop: end the music and empty the queue; repeat_on and repeat_off: the same song again and again; volume: set the loudness; status: only look.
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
        elif action != "status":
            getattr(stage, action)()
        return stage.status()
