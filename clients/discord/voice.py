"""Mia in Discord voice channels: coming, talking, leaving."""
import asyncio
import logging
import threading
import time
from typing import Any, Optional

import discord
import numpy as np

from clients.discord.ears import RATE, Ears
from core.tools import Person
from core.voice_chat import VoiceChat

logger = logging.getLogger(__name__)

PIECE_SECONDS = 0.04
TAIL_SECONDS = 1.2           # silence after speech: this is how the model hears that somebody has finished
ALONE_SECONDS = 60           # nobody else is in the channel
QUIET_SECONDS = 20 * 60      # nobody says anything
KEYS_SECONDS = 8             # to agree on the keys; a greeting before that would be lost
LOST_SECONDS = 45            # the connection is gone, or somebody has thrown Mia out
FRAME = discord.opus.Encoder.FRAME_SIZE  # 20 ms, 48 kHz stereo


def to_stereo_48k(pcm: bytes) -> bytes:
    """What the live model says (24 kHz mono) as Discord wants it."""
    mono = np.frombuffer(pcm, dtype=np.int16).astype(np.int32)
    if not len(mono):
        return b""
    following = np.append(mono[1:], mono[-1])
    doubled = np.empty(len(mono) * 2, dtype=np.int32)
    doubled[0::2], doubled[1::2] = mono, (mono + following) // 2
    return np.repeat(doubled.astype(np.int16), 2).tobytes()


class Mouth(discord.AudioSource):
    """Sound that is still being made: plays what there is and waits a little for more."""
    WAIT_FRAMES = 25

    def __init__(self, connection: discord.VoiceClient):
        self._connection = connection
        self._sound = bytearray()
        self._lock = threading.Lock()
        self._waited = 0

    @property
    def is_empty(self) -> bool:
        return not self._sound

    def play(self, pcm: bytes) -> None:
        with self._lock:
            self._sound += to_stereo_48k(pcm)
        self._start()

    def _start(self) -> None:
        if self._connection.is_connected() and not self._connection.is_playing():
            self._waited = 0
            self._connection.play(self, after=self._ended, application="voip", signal_type="voice")

    def _ended(self, error: Optional[Exception]) -> None:
        if error:
            logger.error(f"Could not speak: {error!r}")
        elif self._sound:  # more came at the very last moment
            self._connection.loop.call_soon_threadsafe(self._start)

    def clear(self) -> None:
        with self._lock:
            self._sound.clear()

    def read(self) -> bytes:
        with self._lock:
            frame = bytes(self._sound[:FRAME])
            del self._sound[:FRAME]
        if frame:
            self._waited = 0
            return frame.ljust(FRAME, b"\0")
        self._waited += 1
        return bytes(FRAME) if self._waited < self.WAIT_FRAMES else b""


class Call:
    """One voice channel that Mia is in."""

    def __init__(self, mia: Any, client: Any, channel: discord.VoiceChannel, connection: Ears):
        self.channel, self.connection = channel, connection
        self._mouth = Mouth(connection)
        self.chat = VoiceChat(mia, mia.live, client, f"discord:{channel.id}", f"{channel.guild.name} / {channel.name}",
                              self._mouth, self.people)
        self._leaving = False

    def people(self) -> list:
        return [person(m) for m in self.connection.channel.members if not m.bot]

    async def run(self, occasion: str) -> None:
        self.connection.listen()
        await self._wait_for_keys()
        talking = asyncio.create_task(self.chat.run(occasion))
        try:
            await self._pass_sound(talking)
        finally:
            talking.cancel()
            result = (await asyncio.gather(talking, return_exceptions=True))[0]
            if isinstance(result, Exception):
                logger.error(f"The conversation in {self.channel} ended: {result}")
            logger.info(f"Left {self.channel}. Packets: {dict(self.connection.counts)}")
            await self.connection.disconnect(force=True)

    async def _wait_for_keys(self) -> None:
        until = time.monotonic() + KEYS_SECONDS
        while not self.connection.is_secure and time.monotonic() < until:
            await asyncio.sleep(0.1)
        if self.connection.is_secure:
            logger.info(f"The connection to {self.channel} is encrypted")
        else:
            logger.warning(f"No encryption keys for {self.channel} yet: nobody hears Mia until they come")

    async def leave(self) -> None:
        self._leaving = True

    async def _pass_sound(self, talking: asyncio.Task) -> None:
        samples = int(RATE * PIECE_SECONDS)
        now = time.monotonic()
        spoke_at, company_at, connected_at, next_at, left_at = 0.0, now, now, now, 0.0
        while not talking.done():
            next_at += PIECE_SECONDS
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))
            now = time.monotonic()
            next_at = max(next_at, now - 0.5)  # after a hiccup do not hurry through everything that was missed
            sound, speakers = self.connection.take(samples)
            if sound:
                names = {m.id: m.display_name for m in self.connection.channel.members}
                self.chat.hear(sound, [names[s] for s in speakers if s in names])
                spoke_at = now
            elif spoke_at and not speakers:
                if now - spoke_at < TAIL_SECONDS:
                    self.chat.quiet(bytes(samples * 2))
                else:
                    self.chat.silence()
                    spoke_at = 0.0
            self.connection.keep_alive()
            if any(not m.bot for m in self.connection.channel.members):
                company_at = now
            if self._leaving:  # after the goodbye is spoken
                left_at = left_at or now
                if (self._mouth.is_empty and now - left_at > 4) or now - left_at > 20:
                    return
            if self.connection.is_connected():
                connected_at = now
            if now - connected_at > LOST_SECONDS:
                logger.info(f"The connection to {self.channel} is gone")
                return
            if now - company_at > ALONE_SECONDS or now - self.chat.last_sound > QUIET_SECONDS:
                logger.info(f"Leaving {self.channel}: nobody is talking")
                return


class Voice:
    """All voice channels of the client, at most one on every server."""

    def __init__(self, mia: Any, client: Any):
        self._mia, self._client = mia, client
        self._calls: dict = {}  # guild id -> (Call, task)
        self._joining: set = set()

    def call(self, guild_id: int) -> Optional[Call]:
        return self._calls.get(guild_id, (None, None))[0]

    async def join(self, channel: Any, occasion: str = "") -> str:
        """Enter a channel. Returns what went wrong, or an empty text."""
        if not self._mia.live:
            return "Voice is not set up: a Gemini key is missing."
        if not isinstance(channel, discord.VoiceChannel):
            return "This is not a voice channel."
        rights = channel.permissions_for(channel.guild.me)
        if not (rights.view_channel and rights.connect and rights.speak):
            return f"You have no right to connect or speak in {channel.name}. Somebody has to change the permissions of the channel."
        guild_id = channel.guild.id
        current = self.call(guild_id)
        if current and current.connection.channel.id == channel.id:
            return ""
        if guild_id in self._joining:
            return "You are entering a channel on this server right now."
        self._joining.add(guild_id)
        try:
            await self.leave(guild_id, at_once=True)
            connection = await channel.connect(cls=Ears, timeout=30, self_deaf=False)
        except Exception as e:
            logger.error(f"Could not enter {channel}: {e!r}")
            return f"Could not connect to the voice channel: {e or type(e).__name__}"
        finally:
            self._joining.discard(guild_id)
        call = Call(self._mia, self._client, channel, connection)
        task = asyncio.create_task(call.run(occasion))
        self._calls[guild_id] = (call, task)
        task.add_done_callback(lambda t: self._ended(guild_id, t))
        logger.info(f"Entered the voice channel {channel}")
        return ""

    def _ended(self, guild_id: int, task: asyncio.Task) -> None:
        if self._calls.get(guild_id, (None, None))[1] is task:
            del self._calls[guild_id]
        if not task.cancelled() and task.exception():
            logger.error(f"A voice call broke: {task.exception()!r}")

    async def leave(self, guild_id: int, at_once: bool = False) -> bool:
        call, task = self._calls.get(guild_id, (None, None))
        if not call:
            return False
        if at_once:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            await call.leave()
        return True

    async def close(self) -> None:
        await asyncio.gather(*(self.leave(guild_id, at_once=True) for guild_id in list(self._calls)))


def person(user: Any) -> Person:
    return Person(f"discord:{user.id}", user.display_name, "", user.name)
