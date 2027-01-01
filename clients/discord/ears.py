"""Hearing people in a Discord voice channel.

discord.py can only speak. Here the packets that arrive are taken apart: transport encryption, then Discord's
end-to-end encryption (DAVE), then Opus. The keys for both come from discord.py's own connection.
"""
import logging
import struct
import threading
import time
from collections import Counter, defaultdict, deque
from typing import Any, Optional

import discord
import nacl.secret
import numpy as np
from discord.opus import Decoder, OpusError
from discord.voice_state import VoiceConnectionState

logger = logging.getLogger(__name__)

if not discord.opus.is_loaded():
    try:
        discord.opus.load_opus("libopus.so.0")
    except OSError:  # discord.py looks for it under other names when it is needed
        pass

try:
    import davey
except ImportError:  # discord.py refuses to connect without it anyway
    davey = None

try:
    from pysilero_vad import SileroVoiceActivityDetector
except ImportError:
    SileroVoiceActivityDetector = None

RATE = 16000
OPUS = 120                      # the payload type of speech; the others are video
SILENCE = b"\xf8\xff\xfe"       # sent at the end of speech, never encrypted end-to-end
MAX_BUFFER = 2 * RATE * 2       # two seconds of 16-bit sound per person
KEEPALIVE_SECONDS = 5
LATE_SECONDS = 0.08             # packets come every 20 ms; after this pause somebody has stopped speaking
VAD_CHUNK_BYTES = 1024          # 512 samples (32 ms) at 16 kHz mono, fixed by Silero VAD v6
VAD_START = 0.45                # speech probability to open the gate
VAD_KEEP = 0.30                 # hysteresis threshold so soft syllables stay open
VAD_MIN_SPEECH_CHUNKS = 2       # 64 ms consecutive speech before opening: rejects single clicks/pops
VAD_PREROLL_CHUNKS = 10         # ~320 ms before onset so first consonants/syllables are never clipped
VAD_HANGOVER_CHUNKS = 10        # ~320 ms tail after speech so word endings and brief pauses stay intact
VAD_RESET_SECONDS = 1.0         # silence gap after which RNN state and pre-roll are reset
VAD_AGC_TARGET_DB = -20.0
VAD_AGC_MAX_GAIN_DB = 18.0
VAD_AGC_FLOOR_DB = -68.0
VAD_AGC_PEAK_CEIL = 0.85


class SpeechGate:
    """Per-speaker Silero VAD gate with pre-roll and hangover.

    Rejects mic hiss, keyboard clicks, breathing and background noise without clipping word starts or endings.
    """

    def __init__(self, detector: Optional[Any] = None):
        self._detector = detector if detector is not None else (SileroVoiceActivityDetector() if SileroVoiceActivityDetector else None)
        self._pending = bytearray()
        self._preroll: deque = deque(maxlen=VAD_PREROLL_CHUNKS)
        self._active = False
        self._speech_run = 0
        self._hangover = 0
        self._last_at = 0.0
        self._agc_gain = 1.0

    def reset(self) -> None:
        self._pending.clear()
        self._preroll.clear()
        self._active = False
        self._speech_run = 0
        self._hangover = 0
        self._agc_gain = 1.0
        if self._detector is not None and hasattr(self._detector, "reset"):
            self._detector.reset()

    def _normalize_for_vad(self, chunk: bytes) -> bytes:
        x = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
        if x.size == 0:
            return chunk
        rms = float(np.sqrt(np.mean(x * x)) + 1e-9)
        cur_db = 20.0 * np.log10(rms)
        desired = (
            10.0 ** (min(VAD_AGC_MAX_GAIN_DB, max(0.0, VAD_AGC_TARGET_DB - cur_db)) / 20.0)
            if cur_db > VAD_AGC_FLOOR_DB
            else 1.0
        )
        peak = float(np.max(np.abs(x)) + 1e-9)
        desired = min(desired, VAD_AGC_PEAK_CEIL / peak)
        alpha = 1.0 if desired < self._agc_gain else 0.25
        self._agc_gain = (1.0 - alpha) * self._agc_gain + alpha * desired
        return (np.clip(x * self._agc_gain, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

    def push(self, pcm: bytes, now: Optional[float] = None) -> bytes:
        """Feed 16 kHz mono 16-bit PCM. Returns speech PCM to forward (empty bytes if suppressed)."""
        if self._detector is None:
            return pcm
        now = time.monotonic() if now is None else now
        if self._last_at and now - self._last_at > VAD_RESET_SECONDS:
            self.reset()
        self._last_at = now
        self._pending += pcm
        out = bytearray()
        while len(self._pending) >= VAD_CHUNK_BYTES:
            chunk = bytes(self._pending[:VAD_CHUNK_BYTES])
            del self._pending[:VAD_CHUNK_BYTES]
            prob = float(self._detector(self._normalize_for_vad(chunk)))
            if self._active:
                out += chunk
                if prob >= VAD_KEEP:
                    self._hangover = VAD_HANGOVER_CHUNKS
                elif self._hangover > 0:
                    self._hangover -= 1
                else:
                    self._active = False
                    self._speech_run = 0
            else:
                self._preroll.append(chunk)
                if prob >= VAD_START:
                    self._speech_run += 1
                    if self._speech_run >= VAD_MIN_SPEECH_CHUNKS:
                        self._active = True
                        self._hangover = VAD_HANGOVER_CHUNKS
                        for earlier in self._preroll:
                            out += earlier
                        self._preroll.clear()
                else:
                    self._speech_run = 0
        return bytes(out)


def to_mono_16k(pcm: bytes) -> np.ndarray:
    """48 kHz stereo, as Discord has it, to what the live model hears."""
    stereo = np.frombuffer(pcm, dtype=np.int16).reshape(-1, 2).astype(np.int32)
    mono = stereo.sum(axis=1) // 2
    return (mono[: len(mono) // 3 * 3].reshape(-1, 3).sum(axis=1) // 3).astype(np.int16)


def open_packet(data: bytes, key: bytes) -> Optional[tuple]:
    """(ssrc, payload) of a speech packet with the transport encryption removed; None for anything else."""
    if len(data) < 12 + 4 + 16 or data[0] >> 6 != 2 or data[1] & 0x7F != OPUS:
        return None
    ssrc = struct.unpack_from(">I", data, 8)[0]
    header = 12 + 4 * (data[0] & 0x0F)
    extra = 0
    if data[0] & 0x10:  # the start of the extension is readable, the rest is inside
        extra = 4 * struct.unpack_from(">H", data, header + 2)[0]
        header += 4
    nonce = data[-4:] + bytes(20)
    plain = nacl.secret.Aead(key).decrypt(data[header:-4], data[:header], nonce)
    if data[0] & 0x20:  # padding
        plain = plain[:-plain[-1]]
    return ssrc, plain[extra:]


class Ears(discord.VoiceClient):
    """A voice connection that also hears. `take` gives the sound of each person since the last call."""
    supported_modes = ("aead_xchacha20_poly1305_rtpsize",)  # the one that Discord always offers

    def __init__(self, client: discord.Client, channel: Any):
        self._lock = threading.Lock()
        self._people: dict = {}   # ssrc -> user id
        self._decoders: dict = {}
        self._sound: dict = defaultdict(bytearray)  # user id -> 16 kHz mono
        self._came_at: dict = {}  # user id -> time of the last packet
        self._gates: dict = {}    # speaker -> SpeechGate
        self._vad_factory: Optional[Any] = None
        self._reported: dict = {}
        self._pinged = 0.0
        self.counts: Counter = Counter()  # what became of the packets, for the log
        super().__init__(client, channel)

    def create_connection_state(self) -> VoiceConnectionState:
        return VoiceConnectionState(self, hook=self._on_voice_event)

    async def _on_voice_event(self, ws: Any, message: dict) -> None:
        data = message.get("d") or {}
        if message.get("op") == 5 and data.get("user_id"):
            self._people[data["ssrc"]] = int(data["user_id"])

    @property
    def is_secure(self) -> bool:
        """The keys are agreed on. Before that people do not hear Mia and she does not hear them."""
        return not self._connection.dave_protocol_version or self._connection.can_encrypt

    def listen(self) -> None:
        self._connection.add_socket_listener(self._on_packet)

    def _gate(self, speaker: int) -> SpeechGate:
        gates = self.__dict__.setdefault("_gates", {})
        gate = gates.get(speaker)
        if gate is None:
            factory = self.__dict__.get("_vad_factory")
            gate = SpeechGate(factory() if factory else None)
            gates[speaker] = gate
        return gate

    # --- in the thread of the connection ---

    def _on_packet(self, data: bytes) -> None:
        try:
            opened = open_packet(data, bytes(self.secret_key))
            if not opened or opened[1] == SILENCE or not opened[1]:
                return
            ssrc, payload = opened
            self.counts["speech"] += 1
            user_id, opus = self._remove_dave(ssrc, payload)
            if opus is None:
                self.counts["locked"] += 1
                return
            decoder = self._decoders.get(ssrc) or self._decoders.setdefault(ssrc, Decoder())
            mono = to_mono_16k(decoder.decode(opus, fec=False))
            speaker = user_id if user_id is not None else -ssrc
            sound = self._gate(speaker).push(mono.tobytes())
            if not sound:
                self.counts["quiet"] += 1
                return
            if not self.counts["heard"]:
                logger.info("The first speech is heard")
            self.counts["heard"] += 1
            with self._lock:
                self._came_at[speaker] = time.monotonic()
                buffer = self._sound[speaker]
                buffer += sound
                del buffer[:-MAX_BUFFER]
        except (OpusError, nacl.exceptions.CryptoError) as e:  # a lost piece of 20 ms, normal while keys change
            self._report("unreadable", f"Unreadable sound: {e!r}")
        except Exception as e:
            self._report("broken", f"Could not take a sound packet: {e!r}")

    def _remove_dave(self, ssrc: int, payload: bytes) -> tuple:
        """(user id, opus), or (None, None) if it cannot be read yet."""
        known = self._people.get(ssrc)
        state = self._connection
        session = state.dave_session
        if not state.dave_protocol_version or session is None:
            return known, payload
        if not session.ready:
            return None, None
        # Discord does not always say who an ssrc belongs to. Only the right person's key opens the packet
        others = [m.id for m in self.channel.members if m.id not in (known, self.user.id)] if known is None else []
        for user_id in ([known] if known is not None else others):
            try:
                opus = session.decrypt(user_id, davey.MediaType.audio, payload)
            except Exception as e:
                self._report("dave", f"Could not decrypt sound: {e!r}")
                continue
            self._people[ssrc] = user_id
            return user_id, opus
        return None, None

    def _report(self, kind: str, text: str) -> None:
        """Not for every packet: there are fifty of them in a second."""
        now = time.monotonic()
        if now - self._reported.get(kind, -60.0) >= 60:
            self._reported[kind] = now
            logger.info(text)

    # --- for the conversation ---

    def take(self, samples: int) -> tuple:
        """The next piece of sound of everybody who speaks, by user id, and the ids of those whose piece is still on its way."""
        size, pieces, unfinished, now = samples * 2, {}, set(), time.monotonic()
        with self._lock:
            for user_id, buffer in self._sound.items():
                if not buffer:
                    continue
                if len(buffer) >= size or now - self._came_at.get(user_id, 0.0) > LATE_SECONDS:
                    pieces[user_id] = bytes(buffer[:size])
                    del buffer[:size]
                else:
                    unfinished.add(user_id)
        return pieces, unfinished

    def keep_alive(self) -> None:
        """Who only listens sends nothing, and routers would close the way back."""
        if time.monotonic() - self._pinged > KEEPALIVE_SECONDS:
            self._pinged = time.monotonic()
            try:
                self._connection.send_packet(struct.pack(">Q", int(self._pinged)))
            except OSError:
                pass
