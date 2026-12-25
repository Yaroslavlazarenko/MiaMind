"""Mia in Discord voice channels: coming, talking, leaving."""
import asyncio
import logging
import time
from typing import Any, Optional

import discord

from clients.discord.ears import RATE, Ears
from clients.discord.mouth import Mouth
from core.tools import Person
from core.voice_chat import VoiceChat

logger = logging.getLogger(__name__)

PIECE_SECONDS = 0.04
LEAD_SECONDS = 0.4           # silence put before speech: the model understands clipped first words better
TAIL_SECONDS = 0.8           # silence after speech before it counts as finished; shorter pauses belong to the phrase
ALONE_SECONDS = 60           # nobody else is in the channel
QUIET_SECONDS = 20 * 60      # nobody says anything
KEYS_SECONDS = 8             # to agree on the keys; a greeting before that would be lost
LISTEN_AGAIN_SECONDS = 60    # after the music has waited for nothing
BUSY_SECONDS = 20            # the music does not wait longer for a tool
RESTART = "you were restarted for technical reasons; nobody sent you away"
LOST_SECONDS = 45            # the connection is gone, or somebody has thrown Mia out


class Patience:
    """Lets the music go on after Mia has stopped it to hear somebody better."""

    def __init__(self, mouth: Mouth, chat: VoiceChat):
        self._mouth, self._chat = mouth, chat
        self._waiting = self._answered = False
        self._words, self._last, self._spoke_at = 0, 0.0, 0.0

    def step(self, now: float, speaking: bool) -> None:
        """Again and again. `speaking`: sound of people is coming in."""
        if not self._mouth.held:
            self._waiting = False
            return
        if not self._waiting:
            self._waiting, self._answered = True, False
            self._words, self._last, self._spoke_at = self._chat.words, now, now
        understood = self._chat.words != self._words
        if speaking:
            self._answered, self._last, self._spoke_at = False, now, now
        elif not self._mouth.is_empty:
            self._answered, self._last = understood, now  # before that it is her question
        elif self._chat.is_busy and now - self._spoke_at < BUSY_SECONDS:  # she looks for a song or the like
            self._last = now
        if now - self._last <= (1 if self._answered and not self._chat.asked else 4 if understood else 8):
            return
        if not understood:
            logger.info("The music waited, but nobody said a word")
            self._mouth.listen_from = now + LISTEN_AGAIN_SECONDS
        self._waiting = False
        self._mouth.go_on()


class Call:
    """One voice channel that Mia is in."""

    def __init__(self, mia: Any, client: Any, channel: discord.VoiceChannel, connection: Ears):
        self.channel, self.connection = channel, connection
        self.mouth = Mouth(connection)
        self.chat = VoiceChat(mia, mia.live, client, f"discord:{channel.id}", f"{channel.guild.name} / {channel.name}",
                              self.mouth, self.people)
        self._leaving = False
        self.ended = ""  # why, for Mia
        self.song = None  # what was playing then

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
                self.ended = "your voice broke down because of a technical problem"
                logger.critical(f"The conversation in {self.channel} ended: {result}")
            self.song = self.mouth.status()["playing"]
            self.mouth.close()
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
        patience = Patience(self.mouth, self.chat)
        now = time.monotonic()
        spoke_at, company_at, connected_at, quiet_since, next_at, left_at = 0.0, now, now, now, now, 0.0
        while not talking.done():
            next_at += PIECE_SECONDS
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))
            now = time.monotonic()
            next_at = max(next_at, now - 0.5)  # after a hiccup do not hurry through everything that was missed
            sound, speakers = self.connection.take(samples)
            patience.step(now, bool(speakers))
            if sound:
                if not spoke_at:
                    self.chat.quiet(bytes(int(RATE * LEAD_SECONDS) * 2))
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
            if self.mouth.has_music:  # people are listening
                quiet_since = now
            if self._leaving:  # after the goodbye is spoken
                left_at = left_at or now
                if (self.mouth.is_empty and now - left_at > 4) or now - left_at > 20:
                    self.ended = "you were asked to leave, or the conversation was over"
                    return
            if self.connection.is_connected():
                connected_at = now
            if now - connected_at > LOST_SECONDS:
                logger.info(f"The connection to {self.channel} is gone")
                self.ended = "the connection was lost, or somebody disconnected you"
                return
            if now - company_at > ALONE_SECONDS or now - max(self.chat.last_sound, quiet_since) > QUIET_SECONDS:
                logger.info(f"Leaving {self.channel}: nobody is talking")
                self.ended = ("you were alone there for a minute" if now - company_at > ALONE_SECONDS
                              else f"nobody had said anything for {QUIET_SECONDS // 60} minutes")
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
            await self.leave(guild_id, "you were called to another channel")
            connection = await channel.connect(cls=Ears, timeout=30, self_deaf=False)
        except Exception as e:
            logger.error(f"Could not enter {channel}: {e!r}")
            return f"Could not connect to the voice channel: {e or type(e).__name__}"
        finally:
            self._joining.discard(guild_id)
        call = Call(self._mia, self._client, channel, connection)
        await self._client.remember_call(guild_id, channel.name)
        task = asyncio.create_task(self._run(guild_id, call, occasion))
        self._calls[guild_id] = (call, task)
        task.add_done_callback(lambda t: self._ended(guild_id, t))
        logger.info(f"Entered the voice channel {channel}")
        return ""

    async def _run(self, guild_id: int, call: Call, occasion: str) -> None:
        try:
            await call.run(occasion)
        finally:
            await self._client.remember_call(guild_id, call.channel.name, call.ended or "of a technical problem", call.song)

    def _ended(self, guild_id: int, task: asyncio.Task) -> None:
        if self._calls.get(guild_id, (None, None))[1] is task:
            del self._calls[guild_id]
        if not task.cancelled() and task.exception():
            logger.error(f"A voice call broke: {task.exception()!r}")

    async def leave(self, guild_id: int, at_once: str = "") -> bool:
        """After a goodbye, or at once for the given reason."""
        call, task = self._calls.get(guild_id, (None, None))
        if not call:
            return False
        if at_once:
            call.ended = at_once
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            await call.leave()
        return True

    async def close(self) -> None:
        await asyncio.gather(*(self.leave(guild_id, RESTART) for guild_id in list(self._calls)))


def person(user: Any) -> Person:
    return Person(f"discord:{user.id}", user.display_name, "", user.name)
