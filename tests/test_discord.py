import asyncio
import struct
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import discord
import numpy as np
import pytest
from discord.opus import Decoder, Encoder

from clients.discord import app, delivery, ears, floor, mouth, tools, voice
from conftest import needs_mongo, with_mia
from core.client import Answer, NotAllowed, NotDelivered
from core.tools import Audio, ClientAction, Image, Person, Voice

NOW = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
KEY = bytes(range(32))


# --- sound ---

def tone(seconds, rate=48000, channels=2, size=8000):
    wave = (np.sin(np.arange(int(seconds * rate)) * 2 * np.pi * 440 / rate) * size).astype(np.int16)
    return np.repeat(wave, channels).tobytes()


def packet(payload, ssrc=7, number=1, key=KEY, extension=b""):
    """Built by discord.py itself where it can."""
    speaker = NS(secret_key=key, _incr_nonce=number, checked_add=lambda *a: None)
    header = bytearray(struct.pack(">BBHII", 0x90 if extension else 0x80, 0x78, number, number * 960, ssrc))
    if extension:
        header += struct.pack(">HH", 0xBEDE, len(extension) // 4)
    return bytes(discord.VoiceClient._encrypt_aead_xchacha20_poly1305_rtpsize(speaker, header, extension + payload))


def test_packets():
    assert ears.open_packet(packet(b"opus!"), KEY) == (7, b"opus!")
    assert ears.open_packet(packet(b"opus!", extension=b"12345678"), KEY) == (7, b"opus!")
    assert ears.open_packet(b"\x80\xc8" + bytes(60), KEY) is None and ears.open_packet(b"x", KEY) is None  # reports, rubbish


def listening(members=(), dave=None):
    e = object.__new__(ears.Ears)
    e.__dict__.update(_people={}, _decoders={}, _came_at={}, _reported={}, _pinged=0.0, counts=ears.Counter())
    e._lock, e._sound = ears.threading.Lock(), ears.defaultdict(bytearray)
    e._connection = NS(secret_key=KEY, dave_protocol_version=1 if dave else 0, dave_session=dave, can_encrypt=bool(dave), user=NS(id=99))
    e.channel, e.client = NS(members=[NS(id=m) for m in members]), NS(user=NS(id=99))
    return e


class FakeDave:
    """Opens a packet only for the person who has sent it."""
    ready = True

    def decrypt(self, user_id, kind, data):
        if data[:2] != bytes([user_id, 0]):
            raise ValueError("wrong key")
        return data[2:]


def test_hearing_people(monkeypatch):
    monkeypatch.setattr(ears.Ears, "secret_key", property(lambda self: list(KEY)), raising=False)
    monkeypatch.setattr(ears.Ears, "user", property(lambda self: NS(id=99)), raising=False)
    encoder, sound = Encoder(), tone(0.4)
    frames = [encoder.encode(sound[i:i + 3840], 960) for i in range(0, len(sound), 3840)]
    e = listening(members=[99, 1, 2], dave=FakeDave())
    e._vad_factory = lambda: (lambda _: 1.0)  # 440 Hz sine wave is non-speech for Silero; test raw decode here
    for i, frame in enumerate(frames, 1):
        e._on_packet(packet(bytes([2, 0]) + frame, number=i))  # Discord has not said who this is
    e._on_packet(packet(ears.SILENCE, number=50))
    e._on_packet(packet(b"\x05\x05broken", number=51))
    heard = b""
    while pieces := e.take(640)[0]:
        assert list(pieces) == [2]
        heard += pieces[2]
    assert e.counts['heard'] > 0 and e.is_secure
    expected = ((int(0.4 * 16000 * 2) // ears.VAD_CHUNK_BYTES) * ears.VAD_CHUNK_BYTES // 1280) * 1280
    assert len(heard) == expected and e._people == {7: 2}
    wave = np.frombuffer(heard, dtype=np.int16)[2000:]
    assert 4000 < wave.max() < 9000 and abs(np.argmax(np.abs(np.fft.rfft(wave))) * 16000 / len(wave) - 440) < 10

    # Real Silero VAD suppresses low-level static AND loud white noise
    rng = np.random.default_rng(0)
    noisy_mono = (rng.normal(0, 500, size=16000)).astype(np.int16).tobytes()  # loud mic hiss/static
    gate = ears.SpeechGate()
    assert gate.push(noisy_mono, now=1.0) == b""

    # SpeechGate rejects single-chunk clicks, flushes pre-roll on onset, and keeps hangover tail
    probs = iter([0.05, 0.05, 0.70, 0.05, 0.10, 0.20, 0.80, 0.85, 0.10, 0.10])
    fake_gate = ears.SpeechGate(detector=lambda _: next(probs))
    chunks = [bytes([i]) * ears.VAD_CHUNK_BYTES for i in range(1, 11)]
    emitted = b""
    for i, ch in enumerate(chunks):
        out = fake_gate.push(ch, now=10.0 + i * 0.032)
        if i < 7:
            assert out == b""  # single click at i=2 is rejected; opens only at i=7 (2nd consecutive speech chunk)
        emitted += out
    assert emitted == b"".join(chunks)  # full pre-roll + speech + hangover with zero clipped start


def test_speech_gate_agc():
    def rms_db(pcm_bytes):
        x = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        return float(20.0 * np.log10(np.sqrt(np.mean(x * x)) + 1e-9))

    def sine_chunk(target_db):
        amp = 32768.0 * (10.0 ** (target_db / 20.0)) * np.sqrt(2.0)
        wave = (np.sin(np.arange(512) * 2 * np.pi * 440 / 16000) * amp).astype(np.int16)
        return wave.tobytes()

    # Quiet signal (-62 dBFS, above floor) is boosted for VAD while output PCM stays byte-identical
    quiet = sine_chunk(-62.0)
    seen = []
    probs = iter([0.1, 0.8, 0.8, 0.8])
    gate = ears.SpeechGate(detector=lambda c: (seen.append(c), next(probs))[1])
    emitted = b"".join(gate.push(quiet, now=1.0 + i * 0.032) for i in range(4))
    assert emitted == quiet * 4  # pre-roll + active speech are untouched raw PCM
    assert gate._agc_gain > 1.0
    assert rms_db(seen[-1]) > rms_db(quiet) + 10.0
    assert seen[-1] != quiet

    # reset() restores unity gain
    gate.reset()
    assert gate._agc_gain == 1.0

    # Signal below VAD_AGC_FLOOR_DB (-68 dBFS) is NOT boosted
    floor_gate = ears.SpeechGate(detector=lambda _: 0.0)
    very_quiet = sine_chunk(-75.0)
    norm_very_quiet = floor_gate._normalize_for_vad(very_quiet)
    assert floor_gate._agc_gain == 1.0
    assert rms_db(norm_very_quiet) <= rms_db(very_quiet) + 0.5

    # Peak safety: spike chunk is capped by VAD_AGC_PEAK_CEIL (no clipping)
    spike = np.full(512, 20, dtype=np.int16)
    spike[0] = 20000
    spike_bytes = spike.tobytes()
    peak_gate = ears.SpeechGate(detector=lambda _: 0.0)
    peak_gate._agc_gain = 10.0 ** (ears.VAD_AGC_MAX_GAIN_DB / 20.0)  # start at max boost
    norm_spike = np.frombuffer(peak_gate._normalize_for_vad(spike_bytes), dtype=np.int16)
    assert np.max(np.abs(norm_spike)) <= int(ears.VAD_AGC_PEAK_CEIL * 32768) + 2
    assert peak_gate._agc_gain < 10.0 ** (ears.VAD_AGC_MAX_GAIN_DB / 20.0)

    # With real Silero VAD, loud white noise stays suppressed
    if ears.SileroVoiceActivityDetector is not None:
        rng = np.random.default_rng(42)
        noise = rng.normal(0, 500, size=16000).astype(np.int16).tobytes()
        assert ears.SpeechGate().push(noise, now=2.0) == b""


def test_encryption_library_fits():
    """From 0.2 on davey waits for calls that discord.py 2.7.1 does not make, and everything stays silent."""
    assert discord.__version__ != "2.7.1" or not hasattr(ears.davey.DaveSession, "execute_transition")


def test_people_are_heard_separately():
    e = listening()
    e._sound[1] += np.full(320, 30000, dtype=np.int16).tobytes()
    e._came_at[1] = time.monotonic()
    assert e.take(640) == ({}, {1})  # half a piece: the other half is on its way
    e._sound[1] += np.full(320, 30000, dtype=np.int16).tobytes()
    e._sound[2] += np.full(640, 30000, dtype=np.int16).tobytes()
    pieces, unfinished = e.take(640)
    assert {user: len(pcm) for user, pcm in pieces.items()} == {1: 1280, 2: 1280} and not unfinished and e.take(640) == ({}, set())


def test_one_speaker_after_the_other():
    log = []
    chat = NS(hear=lambda pcm, who: log.append((who.first_name if who else None, len(pcm))), quiet=lambda pcm: log.append("quiet"),
              silence=lambda: log.append("end"))
    f, now, piece = floor.Floor(chat, {1: Person("discord:1", "Оля"), 2: Person("discord:2", "Ян")}.get), 100.0, bytes(1280)

    def go(seconds, *who):
        nonlocal now
        for _ in range(round(seconds / 0.04)):
            now += 0.04
            f.step(now, 0.04, {w: piece for w in who}, set())
        found = [e if isinstance(e, str) else e[0] for e in log]
        log.clear()
        return [e for i, e in enumerate(found) if not i or e != found[i - 1]]
    assert go(1) == [] and go(0.4, 1) == ["Оля"]
    assert go(0.4, 1, 2) == ["Оля"]     # both speak: Ян is kept for later
    assert go(0.52) == ["quiet", "Ян", "quiet"] and go(0.6) == ["quiet", "end"]
    go(5, 1)
    assert go(0.8) == ["quiet"] and go(0.4) == ["quiet", "end"]  # people who tell something may think in between
    assert go(0.2, 2) == ["Ян"] and go(0.2) == ["quiet"] and go(0.4, 1) == ["quiet", "Оля"]
    assert go(16, 1, 2)[-2:] == ["Оля", "Ян"]  # nobody has to wait for ever
    assert go(3)[-1] == "end" and go(0.1, 7) == [None]


def test_speaking():
    started = []
    connection = NS(is_connected=lambda: True, is_playing=lambda: bool(started), play=lambda source, **k: started.append(k),
                    loop=NS(call_soon_threadsafe=lambda f: f()))
    speaking = mouth.Mouth(connection)
    speaking.play(tone(0.05, rate=24000, channels=1))
    speaking.play(tone(0.05, rate=24000, channels=1))
    assert len(started) == 1 and not speaking.is_empty
    frames = []
    while frame := speaking.read():
        frames.append(frame)
    assert len(frames) == 5 + speaking.WAIT_FRAMES - 1 and all(len(f) == 3840 for f in frames)
    Decoder().decode(Encoder().encode(frames[0], 960))
    speaking.play(b"\1\0" * 5000)
    speaking.clear()
    assert speaking.is_empty
    speaking.open()
    assert all(speaking.read() == bytes(3840) for _ in range(speaking.OPEN_FRAMES - 1)) and not speaking.read()  # silence until the first words


class Speaker:
    """Takes frames like Discord does, but only when the test wants it."""
    def __init__(self):
        self.source, self.after, self.loop = None, None, NS(call_soon_threadsafe=lambda f: f())

    def is_connected(self):
        return True

    def is_playing(self):
        return self.source is not None

    def play(self, source, after, **codec):
        self.source, self.after, self.codec = source, after, codec

    def frames(self, count):
        found = []
        while len(found) < count and self.source:
            if frame := self.source.read():
                found.append(np.frombuffer(frame, dtype=np.int16))
            else:
                self.source = None
                self.after(None)
        return found


def song(tmp_path, name, seconds=0.4):
    import wave
    with wave.open(str(tmp_path / f"{name}.wav"), "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(48000)
        f.writeframes(tone(seconds, size=20000))
    return Audio(name, "x", path=str(tmp_path / f"{name}.wav"))


def test_music(tmp_path):
    speaker = Speaker()
    m = mouth.Mouth(speaker)
    assert m.add(song(tmp_path, "one", 8)) == 0 and m.add(song(tmp_path, "two")) == 1
    loud = max(f.max() for f in speaker.frames(40)[-10:])
    assert 2800 < loud < 3500 and m.status()["playing"] == "x - one" and m.status()["next"] == ["x - two"]
    encoder = Encoder(**{"bitrate": 128, "bandwidth": "full", "signal_type": "auto", **speaker.codec})
    assert all(encoder.encode(f.tobytes(), 960)[0] >> 3 >= 16 for f in speaker.frames(20))  # the music mode of Opus
    m.play(bytes(24000))  # half a second of speech, silent here to measure the music
    assert max(f.max() for f in speaker.frames(24)[-5:]) < loud * 0.4
    speaker.frames(10)
    assert m.listen()
    assert speaker.frames(100)[-1].max() == 0 and not speaker.is_playing() and m.has_music and not m.status()["paused"]
    m.play(bytes(24000))  # Mia can answer meanwhile
    assert speaker.frames(20)[-1].max() == 0
    m.go_on()
    assert speaker.frames(60)[-1].max() > 2500
    m.play(b"\0\x40" * 24000)  # a second of speech
    speaker.frames(5)
    m.halt(True)
    left = len(m._sound)
    assert speaker.frames(60)[-1].max() < 5000 and len(m._sound) == left and not m.is_empty  # only the music
    m.halt(False)
    assert speaker.frames(5)[-1].max() > 16000 and len(m._sound) < left
    m.clear()
    m.pause()
    assert speaker.frames(100)[-1].max() == 0 and not speaker.is_playing() and not m.has_music
    m.resume()
    assert speaker.frames(20)[-1].max() > 2500
    m.volume(25)
    assert speaker.frames(30)[-1].max() < loud * 0.5
    m.volume(80)
    assert speaker.frames(30)[-1].max() > loud * 3
    m.skip()
    assert m.status()["playing"] == "x - two" and speaker.frames(5)
    m.repeat(True)
    speaker.frames(60)
    assert m.has_music
    m.repeat(False)
    speaker.frames(100)
    assert not m.has_music and not speaker.is_playing()

    m.add(Audio("broken", "x", path=str(tmp_path / "nothing")))
    m.add(song(tmp_path, "three"))
    assert speaker.frames(5) and m.status()["playing"] == "x - three"
    m.add(song(tmp_path, "four"), at_once=True)
    assert m.status()["playing"] == "x - four" and not m.status()["next"]
    m.close()
    assert m._source is None and not m.has_music


def test_music_waits_until_mia_has_understood():
    m, chat = NS(held=False, is_empty=True, listen_from=0.0), NS(words=5, asked=False, is_busy=False)
    m.go_on = lambda: setattr(m, "held", False)
    patience, now = voice.Patience(m, chat), 100.0

    def go(seconds, speaking=False, she=False):
        nonlocal now
        m.is_empty = not she
        for _ in range(round(seconds / voice.PIECE_SECONDS)):
            now += voice.PIECE_SECONDS
            patience.step(now, speaking)
        return m.held
    assert not go(5, speaking=True)  # speech alone does not stop the music
    m.held = True
    assert go(2, she=True) and go(6) and go(2, speaking=True)  # "what did you say?", and somebody repeats it
    chat.words, chat.is_busy = 20, True
    assert go(8)
    chat.is_busy = False
    assert go(2, she=True) and go(0.8) and not go(0.5) and not m.listen_from
    m.held = True
    assert go(7) and not go(2) and m.listen_from > now  # nobody has said a word


@needs_mongo
def test_call_passes_sound_and_ends(monkeypatch):
    class Talk:
        last_sound = time.monotonic()
        words, asked, is_busy = 0, False, False

        def __init__(self, *_):
            self.log = []

        async def run(self, occasion):
            await asyncio.sleep(60)

        def hear(self, pcm, speaker):
            self.log.append(speaker.first_name)

        def quiet(self, pcm):
            self.log.append("quiet")

        def silence(self):
            self.log.append("silence")
    monkeypatch.setattr(voice, "VoiceChat", Talk)
    monkeypatch.setattr(floor, "TAIL_SECONDS", 0.2)
    monkeypatch.setattr(voice, "ALONE_SECONDS", 0.4)

    async def scenario(mia, _):
        olya, gone = NS(id=1, bot=False, display_name="Оля", name="o"), []
        e = listening()
        channel = NS(id=5, name="Общий", guild=NS(name="Сервер", id=3), members=[olya, NS(id=99, bot=True, display_name="Mia")])

        async def disconnect(force):
            gone.append(force)
        e.channel = channel
        e.listen, e.keep_alive, e.is_connected, e.is_playing, e.disconnect = (lambda: None), (lambda: None), (lambda: True), (lambda: True), disconnect
        call = voice.Call(mia, None, channel, e)
        task = asyncio.create_task(call.run(""))
        e._sound[1] += bytes(640 * 2 * 2)
        await asyncio.sleep(0.6)
        assert call.chat.log[:3] == ["Оля", "Оля", "quiet"] and call.chat.log[-1] == "silence" and call.people()[0].id == "discord:1"
        assert not task.done()
        channel.members = [NS(id=99, bot=True)]
        await asyncio.wait_for(task, 2)
        assert gone == [True]
    with_mia(scenario)


# --- text ---

class Channel:
    def __init__(self, *errors, guild=None):
        self.id, self.guild, self.posts, self.errors, self.reactions = 5, guild, [], list(errors), []

    async def send(self, content=None, file=None, reference=None, allowed_mentions=None):
        if self.errors and (error := self.errors.pop(0)):
            raise error
        self.posts.append((content, file.filename if file else None, reference))
        files = [NS(id=9, content_type="image/png")] if file and file.filename.endswith("png") else []
        return NS(id=100 + len(self.posts), created_at=NOW, attachments=files, channel=self)

    def get_partial_message(self, number):
        async def add_reaction(emoji):
            self.reactions.append((number, emoji))
        return NS(to_reference=lambda **_: number, add_reaction=add_reaction)


def deliver(channel, answer, reply_to=None):
    async def collect():
        return [s async for s in delivery.deliver(channel, answer, reply_to)]
    return asyncio.run(collect())


def test_delivery(tmp_path):
    channel = Channel()
    sent = deliver(channel, Answer("слово " * 700), 3)
    assert len(sent) == 3 and all(len(p[0]) <= 2000 for p in channel.posts) and [p[2] for p in channel.posts] == [3, None, None]
    song = tmp_path / "a.mp3"
    song.write_bytes(b"x")
    channel = Channel()
    sent = deliver(channel, Answer("Держи", [Image(b"x", "кот"), ClientAction("reaction", {"emoji": "🔥", "message_id": 3}),
                                            Audio("Песня", "Кто/то", path=str(song)), Audio("Б", "А", url="http://x")]))
    assert [p[:2] for p in channel.posts] == [("Держи", "mia.png"), (None, "Кто_то - Песня.mp3"), ("А - Б\nhttp://x", None)]
    assert sent[0].photo_id == "5-101-9" and channel.reactions == [(3, "🔥")]
    channel = Channel()
    assert deliver(channel, Answer("Привет!", [Voice(b"x", "привет")]))[0].text.endswith("привет") and len(channel.posts) == 1
    channel = Channel()
    sent_voice = deliver(channel, Answer("Ссылки: https://t.me/a/1", [Voice(b"x", "привет")]))
    assert [s.text for s in sent_voice] == ["🎤 [Голосовое]: привет", "Ссылки: https://t.me/a/1"] and len(channel.posts) == 2


def test_delivery_trouble():
    forbidden = discord.Forbidden(NS(status=403, reason="no"), "Missing Permissions")
    with pytest.raises(NotAllowed):
        deliver(Channel(forbidden), Answer("а"))
    with pytest.raises(NotDelivered):
        deliver(Channel(OSError("down")), Answer("а"))
    assert delivery.split_text("") == [] and delivery.split_text("а" * 4001) == ["а" * 2000, "а" * 2000, "а"]


class Mia:
    """Takes what the client passes on."""
    live = object()

    def __init__(self, db):
        self.db, self.got = db, []

    async def open_chat(self, chat_id, group, title="", sender=None):
        return NS(is_disabled=False, responds_to=lambda kind: True)

    async def receive(self, client, chat_id, group, title, message):
        self.got.append((chat_id, group, title, message))


def make_client(db, owner="42"):
    mia = Mia(db)
    client = app.DiscordClient(NS(discord_token="x", owner_chat=owner), mia, NS(is_configured=True, transcribe_audio=speech))
    client.bot._connection.user = NS(id=99, display_name="Mia")
    client.bot._connection.application_id = 123
    return client, mia


async def speech(data):
    return "слышу"


def message(content="", guild=NS(id=3, name="Сервер"), files=(), **more):
    fields = {"id": 1, "content": content, "clean_content": content, "guild": guild, "channel": NS(id=5, name="общий", guild=guild),
              "author": NS(id=7, bot=False, display_name="Оля", name="olya"), "type": discord.MessageType.default, "reference": None,
              "created_at": NOW, "attachments": list(files), "stickers": []}
    return NS(**{**fields, **more})


def attachment(kind, name="a", data=b"data", size=10):
    async def read():
        return data
    return NS(id=9, content_type=kind, filename=name, size=size, read=read)


@needs_mongo
def test_messages_reach_the_core():
    from io import BytesIO

    from PIL import Image as Picture
    picture = BytesIO()
    Picture.new("RGB", (10, 10)).save(picture, "PNG")

    async def scenario(real, _):
        client, mia = make_client(real.db)
        for m in (message("Мия, привет"), message("лично", guild=None), message("бот", author=NS(id=8, bot=True)),
                  message("вот", files=[attachment("image/png", data=picture.getvalue())]), message(files=[attachment("audio/ogg")]),
                  message(files=[attachment("video/mp4", size=10 ** 8)]), message(files=[attachment("text/plain", "a.txt", "текст".encode())])):
            await client.on_message(m)
        plain, private, photo, sound, large, text = mia.got
        assert plain[:3] == ("discord:5", True, "Сервер / общий") and plain[3].text == "[Оля]: Мия, привет" and plain[3].timestamp == "2026-01-01 12:00"
        assert private[:3] == ("discord:7", False, "") and private[3].text == "лично" and private[3].sender.id == "discord:7"
        assert photo[3].photo_id == "5-1-9" and photo[3].media.mime == "image/jpeg" and "FileID: 5-1-9" in photo[3].db_text
        assert sound[3].text == sound[3].db_text == "[Оля]: 🎤 [Голосовое]: слышу" and "too large" in large[3].text and "текст" in text[3].text
        await client.close()
    with_mia(scenario)


# --- invitations ---

class Server:
    def __init__(self, *channels):
        self.id, self.name, self.me, self.voice_channels = 3, "Сервер", "me", list(channels)

    def get_channel(self, number):
        return next((c for c in self.voice_channels if c.id == number), None)


def voice_channel(number, name, people=0, enter=True):
    rights = NS(view_channel=True, connect=enter, speak=enter)
    fake = type("FakeVoice", (discord.VoiceChannel,), {
        "members": property(lambda self: [NS(bot=False, id=i) for i in range(people)]), "permissions_for": lambda self, who: rights})
    f = object.__new__(fake)
    f.id, f.name = number, name
    return f


@needs_mongo
def test_called_to_discord_from_another_chat(monkeypatch):
    async def scenario(mia, telegram):
        client = app.DiscordClient(NS(discord_token="x", owner_chat="42"), mia, None)
        client.bot._connection.application_id = 123
        joined, server = [], Server(voice_channel(10, "Пусто"), voice_channel(11, "Общий", people=2), voice_channel(12, "Закрыт", 9, False))

        async def join(channel, occasion=""):
            joined.append((channel.name, occasion))
            return ""

        async def look_up(link):
            return 3, "Сервер", 10 if "voice" in link else 77
        guilds = {}
        monkeypatch.setattr(app.DiscordClient, "is_ready", True)
        client.voice.join, client.look_up, client.bot.get_guild = join, look_up, guilds.get
        toolbox = {t.name: t for t in await client.everywhere[0].tools()}
        ctx = mia.context(await mia.open_chat("fake:g", True, "Группа"), telegram, sender=Person("fake:1", "Оля"), chat_title="Группа")

        async def call(link):
            return await toolbox["go_to_discord"].run(ctx, {"link": link})
        first = await call("https://discord.gg/abc")
        assert "client_id=123" in first["link_to_add_you"] and "guild_id=3" in first["link_to_add_you"] and not joined
        await client.on_new_server(server)  # somebody has opened the link
        assert joined[0][0] == "Общий" and "Оля" in joined[0][1] and "Сервер" in telegram.sent[0]
        await client.on_new_server(server)  # nobody has called now
        assert len(joined) == 1 and len(telegram.sent) == 1
        guilds[3] = server
        assert "Пусто" in (await call("https://discord.gg/voice"))["result"] and "Общий" in (await call("https://discord.gg/abc"))["result"]
        assert (await toolbox["discord_status"].run(ctx, {}))["servers"] == []  # only the owner sees where she is

        member = NS(bot=False, guild=NS(id=3), display_name="Ян")
        await client.on_voice_state(member, NS(channel=None), NS(channel=server.voice_channels[1]))
        assert len(joined) == 3
        await client.set_comes_by_herself(3, True)
        await client.on_voice_state(member, NS(channel=None), NS(channel=server.voice_channels[1]))
        assert len(joined) == 4
        await client.close()
    with_mia(scenario)


def test_links():
    async def fetch(code, with_counts):
        if code == "old":
            raise discord.NotFound(NS(status=404, reason="no"), "Unknown Invite")
        return NS(guild=NS(id=3, name="С") if code != "dm" else None, channel=NS(id=4))
    bot = NS(fetch_invite=fetch, get_guild=lambda n: None)

    def look_up(link):
        return asyncio.run(tools.look_up(bot, link))
    assert look_up("заходи https://discord.gg/a-B1") == (3, "С", 4) == look_up("discord.com/invite/x")
    assert look_up("https://discord.com/channels/3/8") == (3, "", 8)
    for wrong in ("https://discord.gg/old", "https://discord.gg/dm", "https://example.com"):
        with pytest.raises(ValueError):
            look_up(wrong)


@needs_mongo
def test_wrong_token_does_not_stop_mia(monkeypatch):
    async def refuse(self, token):
        raise discord.LoginFailure("Improper token")
    monkeypatch.setattr(app.Bot, "start", refuse)

    async def scenario(mia, _):
        client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
        running = asyncio.create_task(client.run())
        await asyncio.sleep(0.1)
        assert not running.done()
        await client.stop()
        await asyncio.wait_for(running, 1)
        await client.close()
    with_mia(scenario)


@needs_mongo
def test_stops_while_connected(monkeypatch):
    """Otherwise every restart looks like a crash."""
    closed = asyncio.Event()

    async def start(self, token):
        await closed.wait()

    async def close(self):
        closed.set()
    monkeypatch.setattr(app.Bot, "start", start)
    monkeypatch.setattr(app.Bot, "close", close)

    async def scenario(mia, _):
        client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
        running = asyncio.create_task(client.run())
        await asyncio.sleep(0.05)
        await client.stop()
        await asyncio.wait_for(running, 1)
        assert not client._connection.done()  # the last answers can still be sent
        await asyncio.wait_for(client.close(), 1)
        assert client._connection.done()
    with_mia(scenario)


@needs_mongo
def test_knows_why_she_left(monkeypatch):
    class Call:
        def __init__(self, mia, client, channel, connection):
            self.channel, self.connection, self.ended, self.song, self.chat = channel, connection, "", None, None

        async def run(self, occasion):
            try:
                await asyncio.sleep(0.05 if self.channel.name == "Тихий" else 60)
                self.ended = "you were alone there for a minute"
            finally:
                self.song = "x - Du Hast"

    async def connect(self, **_):
        return NS(channel=self)
    monkeypatch.setattr(voice, "Call", Call)

    async def scenario(mia, _):
        mia.live = object()

        def start():
            client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
            client.bot._connection.user = NS(id=99, display_name="Mia")
            client.guild_of = lambda chat: NS(id=3)
            client.nearby = lambda chat: {}
            return client

        async def knows(client):
            ctx = mia.context(await mia.open_chat("discord:5", True, "С"), client)
            return await client.connectors[0].prompt(ctx)

        def channel(name):
            c = voice_channel(len(name), name)
            type(c).guild, type(c).connect = NS(id=3, me="me", name="С"), connect
            return c
        client = start()
        assert "left it" not in await knows(client)
        assert await client.voice.join(channel("Тихий")) == "" and "'Тихий' now" in await knows(client)
        await asyncio.sleep(0.2)
        text = await knows(client)
        assert "'Тихий'" in text and "alone there" in text and "Du Hast" in text and "0 minutes ago" in text
        await client.voice.join(channel("Общий"))
        assert "left it" not in await knows(client)
        await client.stop()  # an ordinary restart
        assert "restarted" in await knows(start())
        await client.voice.join(channel("Общий"))
        crashed = start()  # nothing was written down at the end
        await crashed.on_ready()
        assert "restarted" in await knows(crashed)
        await client.voice.close()
    with_mia(scenario)


@needs_mongo
def test_voice_and_text_channels_share_the_memory():
    from connectors.history import History
    from connectors.memory import Memory
    from core.tools import run_tool

    def channel(kind, number, name, closed_for=None):
        rights = NS(view_channel=closed_for is None, connect=True)
        fake = type("Fake", (kind,), {"permissions_for": lambda self, who: rights, "overwrites": {"role": closed_for} if closed_for else {}, "guild": None})
        c = object.__new__(fake)
        c.id, c.name = number, name
        return c
    talk, chat, staff_talk, staff_chat = (channel(discord.VoiceChannel, 1, "Общий"), channel(discord.TextChannel, 2, "чат"),
                                          channel(discord.VoiceChannel, 3, "Админы", "staff"), channel(discord.TextChannel, 4, "админы", "staff"))
    guild = NS(id=9, default_role="all", voice_channels=[talk, staff_talk], text_channels=[chat, staff_chat])
    for c in (talk, chat, staff_talk, staff_chat):
        type(c).guild = guild

    async def scenario(mia, _):
        client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
        client.bot.get_channel = {c.id: c for c in (talk, chat, staff_talk, staff_chat)}.get
        assert set(client.nearby("discord:2")) == {"discord:1"} and set(client.nearby("discord:1")) == {"discord:2"}
        assert set(client.nearby("discord:4")) == {"discord:1", "discord:3"} and set(client.nearby("discord:3")) == {"discord:2", "discord:4"}
        assert client.nearby(7) == {}
        assert set(client.nearby("discord:4", only_open=True)) == {"discord:1"} and set(client.nearby("discord:3", only_open=True)) == {"discord:2"}
        olya, connectors = Person("discord:7", "Оля"), [client.connectors[0], Memory(mia.gatekeeper), History()]

        async def ctx(number):
            return mia.context(await mia.open_chat(f"discord:{number}", True, "С", olya), client, sender=olya, chat_title="С")

        async def call(number, name, **args):
            tools = {t.name: t for c in connectors for t in await c.tools()}
            return (await run_tool(tools, await ctx(number), name, args)).response

        async def prompt(number):
            context = await ctx(number)
            return "\n".join([await c.prompt(context) for c in connectors])
        await (await ctx(1)).chat.add_message("user", "[Оля]: 🎙 завтра едем на рыбалку", 1)
        await (await ctx(3)).chat.add_message("user", "[Оля]: 🎙 секретный план", 2)
        await call(1, "save_user_fact", user_id="discord:7", fact="любит карпов")
        await call(1, "save_memory", topic="Рыбалка", content="выезд в шесть")
        text = await prompt(2)
        missing = [w for w in ("рыбалку", "voice channel Общий", "любит карпов", "выезд в шесть") if w not in text]
        assert not missing, missing
        assert all(w in text for w in ("рыбалку", "voice channel Общий", "любит карпов", "выезд в шесть")) and "секретный" not in text
        assert "рыбалку" in (await call(2, "search_history", query="рыбалку"))["matches"][0]
        assert "No matches" in (await call(2, "search_history", query="секретный"))["matches"][0]
        assert "секретный" in await prompt(4)
        await call(3, "save_memory", topic="Рыбалка", content="без Яна")  # the same topic in a closed channel stays there
        assert "без Яна" in str(await call(3, "recall_memory", topic="рыбалка")) and "без Яна" in await prompt(4)
        assert "без Яна" not in await prompt(1) + await prompt(2) and "в шесть" in str(await call(2, "recall_memory", topic="Рыбалка"))
        await client.close()
    with_mia(scenario)


@needs_mongo
def test_rejoins_voice_channel_after_restart_and_crash(monkeypatch):
    class Call:
        def __init__(self, mia, client, channel, connection):
            self.channel, self.connection, self.ended, self.song, self.chat = channel, connection, "", None, None

        async def run(self, occasion):
            await asyncio.sleep(60)

    async def connect(self, **_):
        return NS(channel=self)

    monkeypatch.setattr(voice, "Call", Call)

    async def scenario(mia, _):
        mia.live = object()
        people_count = [1]
        rights = NS(view_channel=True, connect=True, speak=True)
        fake_cls = type("FakeVoice", (discord.VoiceChannel,), {
            "members": property(lambda self: [NS(bot=False, id=i) for i in range(people_count[0])]),
            "permissions_for": lambda self, who: rights,
        })
        channel = object.__new__(fake_cls)
        channel.id, channel.name = 777, "Основной"
        guild = NS(id=3, me="me", name="Сервер", voice_channels=[channel], get_channel=lambda cid: channel if cid == 777 else None)
        type(channel).guild, type(channel).connect = guild, connect

        def start():
            client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
            client.bot._connection.user = NS(id=99, display_name="Mia")
            client.bot.get_guild = lambda gid: guild if gid == 3 else None
            client.bot._connection._guilds = {3: guild}
            return client

        # 1. Clean restart rejoins occupied channel
        c1 = start()
        assert await c1.voice.join(channel) == ""
        await c1.stop()

        c2 = start()
        await c2.on_ready()
        assert c2.voice.call(3) and c2.voice.call(3).channel.id == 777

        # 2. Unclean crash (left_at is None) also rejoins on startup
        await c2._servers.update_one({"_id": 3}, {"$set": {"call": {"channel": "Основной", "channel_id": 777, "left_at": None, "why": ""}}})
        c3 = start()
        await c3.on_ready()
        assert c3.voice.call(3) and c3.voice.call(3).channel.id == 777

        # 3. Empty channel is NOT rejoined after restart
        await c3.stop()
        people_count[0] = 0
        c4 = start()
        await c4.on_ready()
        assert c4.voice.call(3) is None

        # 4. Voluntary leave is NOT rejoined even when channel is occupied
        people_count[0] = 1
        await c4.remember_call(3, "Основной", "you were asked to leave, or the conversation was over", channel_id=777)
        c5 = start()
        await c5.on_ready()
        assert c5.voice.call(3) is None

        await c2.voice.close()
        await c3.voice.close()

    with_mia(scenario)


def test_mouth_snapshot_and_restore_resumes_from_offset(tmp_path):
    speaker = Speaker()
    m1 = mouth.Mouth(speaker)
    first = song(tmp_path, "first", 4.0)
    second = song(tmp_path, "second", 1.0)
    assert m1.add(first) == 0 and m1.add(second) == 1
    m1.volume(42)
    m1.repeat(True)
    assert len(speaker.frames(60)) == 60  # 1.2s played
    snap = m1.snapshot()
    assert snap and snap["volume"] == 42 and snap["repeat"] is True and snap["paused"] is False
    assert snap["offset"] >= 1.1
    assert [s["title"] for s in snap["songs"]] == ["first", "second"]

    speaker2 = Speaker()
    m2 = mouth.Mouth(speaker2)
    assert m2.restore(snap) is True
    assert m2.status() == {"playing": "x - first", "paused": False, "repeat": True, "volume_percent": 42, "next": ["x - second"]}
    # Restored playback starts from ~1.2s offset and does not repeat forever once repeat is disabled
    m2.repeat(False)
    rem = 0
    while speaker2.frames(1):
        rem += 1
    # 2.8s of first (~140 frames) + 1.0s of second (~50 frames) = ~190 frames (would be ~250 if restarted from 0s)
    assert 150 <= rem <= 215, rem


@needs_mongo
def test_rejoin_and_channel_switch_preserve_playing_music(monkeypatch, tmp_path):
    first = song(tmp_path, "track1", 2.0)

    class Call:
        def __init__(self, mia, client, channel, connection):
            self.channel, self.connection, self.ended, self.song, self.chat = channel, connection, "", None, None
            self.mouth = mouth.Mouth(Speaker())
            self.music = None
            self.pending_music = None

        async def run(self, occasion):
            if self.pending_music:
                self.mouth.restore(self.pending_music)
                self.pending_music = None
            try:
                await asyncio.sleep(60)
            finally:
                self.song = self.mouth.status()["playing"]
                self.music = self.mouth.snapshot() if self.ended in voice.KEEP_MUSIC_REASONS else None
                self.mouth.close()

    async def connect(self, **_):
        return NS(channel=self)

    monkeypatch.setattr(voice, "Call", Call)

    async def scenario(mia, _):
        mia.live = object()
        rights = NS(view_channel=True, connect=True, speak=True)
        members = [NS(bot=False, id=1)]
        ch1 = object.__new__(type("FakeV1", (discord.VoiceChannel,), {
            "members": property(lambda self: members),
            "permissions_for": lambda self, who: rights,
        }))
        ch1.id, ch1.name = 701, "Основной"
        ch2 = object.__new__(type("FakeV2", (discord.VoiceChannel,), {
            "members": property(lambda self: members),
            "permissions_for": lambda self, who: rights,
        }))
        ch2.id, ch2.name = 702, "Музыка"
        guild = NS(
            id=3, me="me", name="Сервер",
            voice_channels=[ch1, ch2],
            get_channel=lambda cid: ch1 if cid == 701 else ch2 if cid == 702 else None,
        )
        type(ch1).guild, type(ch1).connect = guild, connect
        type(ch2).guild, type(ch2).connect = guild, connect

        def start():
            client = app.DiscordClient(NS(discord_token="x", owner_chat=""), mia, None)
            client.bot._connection.user = NS(id=99, display_name="Mia")
            client.bot.get_guild = lambda gid: guild if gid == 3 else None
            client.bot._connection._guilds = {3: guild}
            return client

        # 1. Music playing in ch1 -> switching to ch2 keeps music playing
        c1 = start()
        assert await c1.voice.join(ch1) == ""
        c1.voice.call(3).mouth.add(first)
        c1.voice.call(3).mouth.volume(55)
        assert await c1.voice.join(ch2) == ""
        await asyncio.sleep(0.02)
        assert c1.voice.call(3).mouth.status()["playing"] == "x - track1"
        assert c1.voice.call(3).mouth.status()["volume_percent"] == 55

        # 2. Restart -> automatic rejoin restores the same music and volume
        await c1.stop()
        c2 = start()
        await c2.on_ready()
        await asyncio.sleep(0.02)
        rejoined = c2.voice.call(3)
        assert rejoined and rejoined.channel.id == 702
        assert rejoined.mouth.status()["playing"] == "x - track1"
        assert rejoined.mouth.status()["volume_percent"] == 55

        # 3. Crash (left_at is None with saved music) -> automatic rejoin restores music too
        saved_snap = rejoined.mouth.snapshot()
        await c2._servers.update_one({"_id": 3}, {"$set": {"call": {
            "channel": "Музыка", "channel_id": 702, "left_at": None, "why": "", "music": saved_snap,
        }}})
        c3 = start()
        await c3.on_ready()
        await asyncio.sleep(0.02)
        assert c3.voice.call(3).mouth.status()["playing"] == "x - track1"

        await c2.voice.close()
        await c3.voice.close()

    with_mia(scenario)


