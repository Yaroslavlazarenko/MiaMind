"""Everything that is heard from Mia in a voice channel: her speech and music."""
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Optional

import discord
import numpy as np

from core.client import Stage
from core.tools import Audio

logger = logging.getLogger(__name__)

FRAME = discord.opus.Encoder.FRAME_SIZE  # 20 ms, 48 kHz stereo
MAX_QUEUE = 50
VOLUME = 25        # percent; songs are mastered much louder than a voice
UNDER_SPEECH = 0.3  # what is left of the music while Mia speaks
# With error correction, which discord.py switches on by itself, Opus treats everything as speech and spoils music
CODEC = {"application": "audio", "fec": False, "expected_packet_loss": 0.01}
FADE = 0.15        # how much of the way to the new loudness is made in one frame


def to_stereo_48k(pcm: bytes) -> bytes:
    """What the live model says (24 kHz mono) as Discord wants it."""
    mono = np.frombuffer(pcm, dtype=np.int16).astype(np.int32)
    if not len(mono):
        return b""
    following = np.append(mono[1:], mono[-1])
    doubled = np.empty(len(mono) * 2, dtype=np.int32)
    doubled[0::2], doubled[1::2] = mono, (mono + following) // 2
    return np.repeat(doubled.astype(np.int16), 2).tobytes()


class Mouth(discord.AudioSource, Stage):
    """Discord takes a frame from here every 20 ms, in a thread of its own, as long as there is something to hear."""
    WAIT_FRAMES = 25  # speech comes in pieces: wait a little for more
    OPEN_FRAMES = 500  # the first words after entering may take ten seconds

    def __init__(self, connection: discord.VoiceClient):
        self._connection = connection
        self._lock = threading.RLock()
        self._sound = bytearray()  # speech
        self._halted = False       # the rest of the speech waits
        self._waited = 0
        self._songs: deque = deque()  # the first one is playing
        self._source: Any = None      # the opened first song
        self._paused = self._repeat = self._closed = False
        self._volume, self._gain = VOLUME, 0.0
        self._offset_seconds = 0.0
        self._frames_played = 0
        self.held = False        # the music waits because Mia has not understood somebody
        self.listen_from = 0.0   # not before this time: it did not help the last time

    # --- speech ---

    @property
    def is_empty(self) -> bool:
        return not self._sound

    def open(self) -> None:
        """Send silence until the first words come: people's Discord needs a moment to begin playing somebody new."""
        self._start()
        self._waited = self.WAIT_FRAMES - self.OPEN_FRAMES

    def play(self, pcm: bytes) -> None:
        with self._lock:
            self._sound += to_stereo_48k(pcm)
        if not self._halted:
            self._start()

    def halt(self, on: bool) -> None:
        self._halted = on
        if self._sound and not on:
            self._start()

    def clear(self) -> None:
        with self._lock:
            self._sound.clear()
            self._halted = False

    # --- music ---

    @property
    def has_music(self) -> bool:
        return bool(self._songs) and not self._paused

    def add(self, song: Audio, at_once: bool = False) -> int:
        with self._lock:
            if len(self._songs) >= MAX_QUEUE:
                raise ValueError(f"The queue is full: {MAX_QUEUE} songs")
            if at_once and self._songs:
                self._close_song()
                self._songs[0] = song
                place = 0
            else:
                self._songs.append(song)
                place = len(self._songs) - 1
            if not place:
                self._paused = self._repeat = False
        self._start()
        return place

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        self._start()

    def listen(self) -> bool:
        if time.monotonic() < self.listen_from:
            return False
        self.held = True
        return True

    def go_on(self) -> None:
        """After `listen`."""
        with self._lock:
            self.held, self._gain = False, 0.0  # it comes back softly
        self._start()

    def skip(self) -> None:
        with self._lock:
            self._close_song()
            if self._songs:
                self._songs.popleft()
            self._paused = self._repeat = False
        self._start()

    def stop(self) -> None:
        with self._lock:
            self._close_song()
            self._songs.clear()
            self._paused = self._repeat = False

    def repeat(self, enabled: bool) -> None:
        self._repeat = enabled

    def volume(self, percent: int) -> None:
        self._volume = max(1, min(100, percent))

    def status(self) -> dict:
        with self._lock:
            songs = [f"{s.performer} - {s.title}" for s in self._songs]
        return {"playing": songs[0] if songs else None, "paused": self._paused, "repeat": self._repeat,
                "volume_percent": self._volume, "next": songs[1:]}

    def snapshot(self) -> Optional[dict]:
        """Serializable playback state so music can resume after a rejoin or channel switch."""
        with self._lock:
            if not self._songs:
                return None
            songs = [
                {
                    "title": s.title,
                    "performer": s.performer,
                    "path": s.path,
                    "url": s.url,
                    "caption": s.caption,
                    "generated": s.generated,
                }
                for s in self._songs
            ]
            offset = round(self._offset_seconds + self._frames_played * 0.02, 2)
            return {
                "songs": songs,
                "offset": offset,
                "paused": self._paused,
                "repeat": self._repeat,
                "volume": self._volume,
            }

    def restore(self, state: Optional[dict], *, start: bool = True) -> bool:
        """Restore playback state into an empty Mouth. Returns True if at least one track was restored."""
        if not state or not state.get("songs"):
            return False
        with self._lock:
            if self._closed or self._songs:
                return False
            kept_first = False
            for idx, item in enumerate(state["songs"]):
                path = item.get("path") or ""
                if not path or not os.path.exists(path):
                    continue
                self._songs.append(Audio(
                    title=item.get("title") or "",
                    performer=item.get("performer") or "",
                    path=path,
                    url=item.get("url") or "",
                    caption=item.get("caption") or "",
                    generated=bool(item.get("generated")),
                ))
                if idx == 0:
                    kept_first = True
            if not self._songs:
                return False
            self._volume = max(1, min(100, int(state.get("volume", VOLUME))))
            self._paused = bool(state.get("paused", False))
            self._repeat = bool(state.get("repeat", False))
            self._offset_seconds = max(0.0, float(state.get("offset", 0.0) or 0.0)) if kept_first else 0.0
            self._frames_played = 0
        if start:
            self._start()
        return True

    def close(self) -> None:
        """Mia leaves the channel."""
        self._closed = True
        self.clear()
        self.stop()

    def _close_song(self) -> None:
        source, self._source, self._gain = self._source, None, 0.0
        self._offset_seconds = 0.0
        self._frames_played = 0
        if source:
            source.cleanup()

    def _music(self) -> bytes:
        """The next frame of the song, or of the one after it."""
        while self._songs and not (self._paused or self.held):
            song = self._songs[0]
            opened = self._source is None
            try:
                if opened:
                    before = f"-ss {self._offset_seconds:.2f}" if self._offset_seconds >= 1.0 else None
                    self._source = discord.FFmpegPCMAudio(song.path, before_options=before, options="-vn -loglevel error")
                if frame := self._source.read():
                    self._frames_played += 1
                    return frame
            except Exception as e:
                logger.error(f"Could not play {song.title}: {e!r}")
            self._close_song()
            if opened:  # not a single frame: do not try it for ever
                logger.warning(f"Nothing to hear in {song.title}")
            if opened or not self._repeat:
                self._songs.popleft()
                self._repeat = False
        return b""

    # --- for Discord ---

    def _start(self) -> None:
        with self._lock:
            if not self._closed and self._connection.is_connected() and not self._connection.is_playing():
                self._waited = 0
                self._connection.play(self, after=self._ended, **CODEC)

    def _ended(self, error: Optional[Exception]) -> None:
        if error:
            logger.error(f"Could not play sound: {error!r}")
        elif (self._sound and not self._halted) or (self.has_music and not self.held):  # more came at the very last moment
            self._connection.loop.call_soon_threadsafe(self._start)

    def read(self) -> bytes:
        with self._lock:
            speech = b"" if self._halted else bytes(self._sound[:FRAME])
            del self._sound[:len(speech)]
            music = self._music()
            if not speech and not music:
                self._waited += 1
                return bytes(FRAME) if self._waited < self.WAIT_FRAMES else b""
            self._waited = 0
            if not music:
                return speech.ljust(FRAME, b"\0")
            wanted = (self._volume / 100) * (UNDER_SPEECH if speech else 1)
            self._gain += (wanted - self._gain) * FADE
            mixed = np.frombuffer(music.ljust(FRAME, b"\0"), dtype=np.int16) * self._gain
            if speech:
                mixed = mixed + np.frombuffer(speech.ljust(FRAME, b"\0"), dtype=np.int16)
            return np.clip(mixed, -32768, 32767).astype(np.int16).tobytes()
