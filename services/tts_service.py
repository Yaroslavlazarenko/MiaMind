import logging
import asyncio
import os
import re
import json
import base64
from typing import Optional
import httpx
import edge_tts
from core.config import Config

logger = logging.getLogger(__name__)

# Calibrated: female voices measure ~170-215 Hz, male voices ~105-130 Hz.
MALE_WINDOW_F0 = 148.0

class TTSService:
    VOICE_RU = "ru-RU-SvetlanaNeural"
    VOICE_UA = "uk-UA-PolinaNeural"
    VOICE_EN = "en-US-JennyNeural"
    VOICE_DE = "de-DE-KatjaNeural"

    DEFAULT_GEMINI_VOICE = "female"
    LONG_TEXT_THRESHOLD = 650
    CHUNK_TARGET_LEN = 550
    EDGE_CHUNK_TARGET_LEN = 1800
    EDGE_SILENCE_GAP_SEC = 0.15
    # Gemini web TTS ignores speechConfig.voiceName (verified: voiceName="TotallyNotAVoice" still
    # returns audio, and Fola/Puck produce statistically identical output), so the speaker is picked
    # model-side and varies between calls. We therefore generate the whole script in ONE request
    # (stable speaker inside a single generation) and reject takes whose median pitch is male.
    VOICE_MAX_ATTEMPTS = 3
    FEMALE_MIN_MEDIAN_F0 = 155.0
    MAX_MALE_WINDOW_RATIO = 0.12
    MIN_SECONDS_PER_CHAR = 0.035
    # gemini-live-1 (BidiGenerateContent) is the only Gemini path that actually applies
    # speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName (verified: Puck measures ~147 Hz vs
    # Fola ~187 Hz), and it reads the script verbatim, so long podcasts go through it.
    # Mia always goes through the universal-gateway `gemini-audio` alias: on the Live WebSocket
    # path the gateway resolves it to gemini-live-1 first (honours the voice), on HTTP it stays
    # gemini-audio. Keeping one alias name means routing changes never need a bot release.
    LIVE_MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-audio")
    LIVE_VOICE = os.environ.get("GEMINI_LIVE_VOICE", "Fola")
    LIVE_CHUNK_CHARS = 700
    LIVE_WS_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    # Edge-TTS is intermittently blocked from the Oracle IP directly, so retry through SOCKS tunnels.
    EDGE_TTS_PROXY_CHAIN = tuple(
        p.strip() for p in os.environ.get(
            "EDGE_TTS_PROXY_CHAIN", ",socks5://172.17.0.1:1086"
        ).split(",")
    )
    MALE_VOICE_HINTS = ("male", "man", "guy", "boy", "puck", "charon", "fenrir", "zephyr", "orus")

    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config()
        self.base_url = (self.config.gemini_base_url or "http://172.17.0.1:8080").rstrip("/")
        self.api_key = self.config.gemini_api_key

    @property
    def is_configured(self) -> bool:
        return True

    @classmethod
    def _is_male_hint(cls, voice_hint: Optional[str]) -> bool:
        return (voice_hint or "").lower().strip() in cls.MALE_VOICE_HINTS

    @classmethod
    def _build_single_speaker_style(cls, style: Optional[str], voice: Optional[str] = None, lang: str = "ru") -> str:
        """Build an explicit single-speaker directive in the target language so TTS never drifts in voice or language."""
        is_male = cls._is_male_hint(voice)
        if lang == "ru":
            anchor = (
                "Один диктор: ровный, естественный мужской голос от начала до конца. Не меняй голос и не переходи на другой язык."
                if is_male else
                "Один диктор: живой, естественный, выразительный женский голос (Мия). Озвучь весь текст строго по-русски этим же женским голосом, не меняй голос и не переходи на английский."
            )
        elif lang == "uk":
            anchor = (
                "Один диктор: рівний чоловічий голос від початку до кінця. Не змінюй голос і не переходь на іншу мову."
                if is_male else
                "Один диктор: живий, природний, виразний жіночий голос (Мія). Озвуч увесь текст суворо українською тим самим жіночим голосом."
            )
        elif lang == "de":
            anchor = (
                "Ein einziger Sprecher: gleichmäßige männliche Stimme, durchgehend auf Deutsch."
                if is_male else
                "Eine einzige Sprecherin: natürliche, lebendige weibliche Stimme (Mia), durchgehend auf Deutsch."
            )
        else:
            anchor = (
                "Single speaker only: maintain the exact same consistent male narrator voice throughout the entire audio."
                if is_male else
                "Single speaker only: young natural expressive female voice (Mia). Narrate the entire text in this exact female voice."
            )
        return f"{anchor} {style.strip()}" if (style and style.strip()) else anchor

    @classmethod
    def _split_text_into_chunks(cls, text: str, max_len: int = CHUNK_TARGET_LEN) -> list[str]:
        """Split long text into semantic paragraph/sentence chunks under max_len characters."""
        text = text.strip()
        if len(text) <= max_len:
            return [text] if text else []

        # First split by paragraphs (preserving natural topic breaks)
        paragraphs = [p.strip() for p in re.split(r"\n{2,}|\r?\n", text) if p.strip()]
        chunks: list[str] = []
        current = ""

        def _append_piece(piece: str):
            nonlocal current
            if not current:
                current = piece
            elif len(current) + 1 + len(piece) <= max_len:
                current = f"{current} {piece}"
            else:
                chunks.append(current)
                current = piece

        for para in paragraphs:
            if len(para) <= max_len:
                _append_piece(para)
                continue
            # Paragraph itself is too long -> split by sentences
            sentences = [s.strip() for s in re.split(r"(?<=[.!?…])\s+", para) if s.strip()]
            for sent in sentences:
                if len(sent) <= max_len:
                    _append_piece(sent)
                    continue
                # Sentence itself is too long -> split by commas/clauses/spaces
                words = sent.split()
                buf = ""
                for w in words:
                    if not buf:
                        buf = w
                    elif len(buf) + 1 + len(w) <= max_len:
                        buf = f"{buf} {w}"
                    else:
                        _append_piece(buf)
                        buf = w
                if buf:
                    _append_piece(buf)

        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _strip_stage_directions(text: str) -> str:
        """Remove Gemini TTS style directives like [Speak ...] and <sighs> for plain TTS fallbacks."""
        cleaned = re.sub(r"\[[^\]]*\]", " ", text)
        cleaned = re.sub(r"<[^>]*>", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned or text.strip()

    @staticmethod
    def _extract_stage_directions(text: str) -> tuple[str, Optional[str]]:
        """Extract [Style ...] into style metadata and remove all directives while preserving paragraph breaks."""
        style = None
        m = re.match(r"^\s*\[([^\]]+)\]\s*", text)
        if m:
            style = m.group(1).strip()
            clean = text[m.end():]
        else:
            clean = text
        clean = re.sub(r"\[[^\]]*\]", " ", clean)
        clean = re.sub(r"<[^>]*>", " ", clean)
        # Preserve paragraph breaks so chunking splits cleanly at semantic boundaries
        clean = re.sub(r"[ \t]+", " ", clean)
        clean = re.sub(r"\n{3,}", "\n\n", clean)
        clean = "\n".join(line.strip() for line in clean.splitlines()).strip()
        return (clean or text.strip()), style

    def detect_voice(self, text: str, language: str = "auto", voice_hint: Optional[str] = None) -> str:
        """Detect or map to the appropriate EdgeTTS voice based on language code or text analysis."""
        is_male = (voice_hint or "").lower().strip() in ("male", "man", "guy", "boy", "puck", "charon", "fenrir", "zephyr", "orus")
        lang = (language or "auto").lower().strip()
        if lang in ("en", "eng", "english"):
            return "en-US-GuyNeural" if is_male else self.VOICE_EN
        if lang in ("uk", "ua", "ukrainian"):
            return "uk-UA-OstapNeural" if is_male else self.VOICE_UA
        if lang in ("de", "ger", "german", "deutsch"):
            return "de-DE-ConradNeural" if is_male else self.VOICE_DE
        if lang in ("ru", "rus", "russian"):
            return "ru-RU-DmitryNeural" if is_male else self.VOICE_RU

        # Automatic detection based on characters and script
        latin_count = len(re.findall(r"[a-zA-Z]", text))
        cyrillic_count = len(re.findall(r"[а-яёА-ЯЁіІїЇєЄґҐ]", text))

        if latin_count > cyrillic_count:
            de_markers = re.findall(r"[äöüßÄÖÜ]", text)
            de_common_words = {"der", "die", "das", "und", "ich", "nicht", "hallo", "guten", "morgen", "tag", "wie", "geht", "es"}
            words = set(re.findall(r"\b[a-zA-ZäöüßÄÖÜ]+\b", text.lower()))
            if de_markers or (words & de_common_words):
                return "de-DE-ConradNeural" if is_male else self.VOICE_DE
            return "en-US-GuyNeural" if is_male else self.VOICE_EN

        # Cyrillic: check for Ukrainian specific letters
        ua_markers = {"і", "ї", "є", "ґ"}
        if any(ch in text.lower() for ch in ua_markers):
            return "uk-UA-OstapNeural" if is_male else self.VOICE_UA
        return "ru-RU-DmitryNeural" if is_male else self.VOICE_RU

    @staticmethod
    def clamp_speed(speed: Optional[float]) -> float:
        try:
            val = float(1.0 if speed is None else speed)
        except (TypeError, ValueError):
            return 1.0
        return max(0.5, min(2.0, val))

    async def generate_voice(self, text: str, language: str = "auto", voice: Optional[str] = None, speed: float = 1.0, instruction: Optional[str] = None) -> Optional[bytes]:
        """
        Generate voice audio bytes in Telegram native OGG/OPUS format through Gemini TTS.

        Key constraint discovered on the AI Studio side: `speechConfig.voiceConfig.prebuiltVoiceConfig
        .voiceName` is accepted but ignored (an invalid voice name still returns audio), so the
        speaker is chosen model-side and can differ from request to request. Consequences:
          * long scripts must NEVER be split into chunks — each chunk would be a separate request
            and could come back with a different speaker (this is what produced the male voice
            in the second half of the podcast);
          * each take is verified by median pitch, and a male take is regenerated.
        Edge-TTS remains only as a last-resort fallback when the gateway is unavailable.
        """
        clean_text, extracted_style = self._extract_stage_directions(text)
        if not clean_text:
            return None

        clamped_speed = self.clamp_speed(speed)
        detected_lang = self._detect_live_lang(clean_text)
        custom_instruction = (instruction or "").strip() or (extracted_style or "").strip() or None
        single_speaker_style = custom_instruction or self._build_single_speaker_style(None, voice=voice, lang=detected_lang)
        is_long = len(clean_text) > self.LONG_TEXT_THRESHOLD

        # 1. Long form audio -> Gemini Live: the only path where the requested voice is honoured,
        #    so every chunk is spoken by exactly the same speaker (no male-voice roulette).
        if is_long:
            try:
                pcm_bytes = await self._generate_live_pcm(clean_text, voice=voice, instruction=custom_instruction)
                if pcm_bytes:
                    seconds = len(pcm_bytes) / (24000 * 2)
                    min_seconds = len(clean_text) * self.MIN_SECONDS_PER_CHAR
                    if seconds < min_seconds:
                        raise Exception(
                            f"Live audio too short ({seconds:.1f}s for {len(clean_text)} chars)"
                        )
                    profile = await asyncio.to_thread(self.voice_profile, pcm_bytes)
                    if profile and (
                        profile["median"] < self.FEMALE_MIN_MEDIAN_F0
                        or profile["male_ratio"] > self.MAX_MALE_WINDOW_RATIO
                    ):
                        raise Exception(
                            f"Live audio has a male voice (median F0={profile['median']:.1f}Hz)"
                        )
                    logger.info(
                        f"✅ Live TTS ok: {seconds:.1f}s"
                        + (f", median F0={profile['median']:.1f}Hz" if profile else "")
                    )
                    ogg_bytes = await self._pcm_to_ogg(pcm_bytes, rate=24000, speed=clamped_speed)
                    if ogg_bytes:
                        return ogg_bytes
                    raise Exception("ffmpeg PCM->OGG conversion failed for Live audio")
            except Exception as e:
                logger.warning(
                    f"⚠️ Gemini Live TTS failed ({type(e).__name__}: {e}), falling back to gateway TTS"
                )

        # 2. Gateway Gemini TTS in a single request (stable speaker inside one generation)
        attempt = 0
        while attempt < self.VOICE_MAX_ATTEMPTS:
            attempt += 1
            try:
                pcm_bytes = await self._generate_gateway_audio(
                    clean_text, voice=voice, style=single_speaker_style
                )
                if not pcm_bytes:
                    raise Exception("Empty PCM returned from gateway")

                seconds = len(pcm_bytes) / (24000 * 2)
                min_seconds = len(clean_text) * self.MIN_SECONDS_PER_CHAR
                if seconds < min_seconds:
                    raise Exception(
                        f"Truncated audio ({seconds:.1f}s for {len(clean_text)} chars, expected >= {min_seconds:.1f}s)"
                    )

                profile = await asyncio.to_thread(self.voice_profile, pcm_bytes)
                if profile is None:
                    logger.info("🔍 Pitch check unavailable (numpy missing), accepting take as is")
                    female = True
                else:
                    female = (
                        profile["median"] >= self.FEMALE_MIN_MEDIAN_F0
                        and profile["male_ratio"] <= self.MAX_MALE_WINDOW_RATIO
                    )
                    logger.info(
                        f"🔍 Take {attempt}/{self.VOICE_MAX_ATTEMPTS}: {seconds:.1f}s, "
                        f"median F0={profile['median']:.1f}Hz, male windows={profile['male_ratio'] * 100:.0f}% "
                        f"-> {'female' if female else 'MALE / drifting, retrying'}"
                    )

                if not female:
                    if attempt < self.VOICE_MAX_ATTEMPTS:
                        continue
                    raise Exception(
                        f"All {self.VOICE_MAX_ATTEMPTS} takes came back with a male voice "
                        f"(last median F0={profile['median']:.1f}Hz, male windows={profile['male_ratio'] * 100:.0f}%)"
                    )

                ogg_bytes = await self._pcm_to_ogg(pcm_bytes, rate=24000, speed=clamped_speed)
                if ogg_bytes:
                    return ogg_bytes
                raise Exception("ffmpeg PCM->OGG conversion failed")
            except Exception as e:
                logger.warning(f"⚠️ Gateway TTS attempt {attempt} failed ({type(e).__name__}: {e})")

        # 2. Last resort: local Edge-TTS (deterministic, but a different vocal timbre)
        logger.warning("⚠️ Falling back to local Edge-TTS for this message")
        return await self._generate_edge_tts_ogg(clean_text, language=language, voice=voice, speed=clamped_speed)

    @staticmethod
    def voice_profile(pcm_bytes: bytes) -> Optional[dict]:
        """Pitch profile of 24kHz s16le PCM.

        Autocorrelation pitch track with octave correction (calibrated on real samples: a female
        Edge voice measures ~171 Hz, a male one ~110 Hz, Gemini TTS takes 172-202 Hz). Returns the
        overall median plus the share of 5s windows that sound male, so both a fully male take and
        a take that drifts into a male voice mid-way are detected.
        """
        try:
            import numpy as np
        except Exception:
            return None
        try:
            x = np.frombuffer(pcm_bytes, dtype="<i2").astype("float64") / 32768.0
            sr = 24000
            win, hop = int(0.045 * sr), int(0.01 * sr)
            if x.size < win * 4:
                return None
            min_lag, max_lag = int(sr / 400), int(sr / 70)
            window = np.hanning(win)
            nfft = 1 << int(np.ceil(np.log2(win * 2)))
            times, values = [], []
            for start in range(0, x.size - win, hop):
                frame = x[start:start + win]
                if float(np.mean(frame ** 2)) < 1e-4:
                    continue
                frame = (frame - frame.mean()) * window
                spec = np.fft.rfft(frame, nfft)
                acf = np.fft.irfft(spec * np.conj(spec))[:win]
                if acf[0] <= 0:
                    continue
                acf = acf / acf[0]
                seg = acf[min_lag:max_lag]
                if seg.size == 0:
                    continue
                lag = int(seg.argmax()) + min_lag
                if acf[lag] < 0.4:
                    continue
                # octave correction: prefer a shorter lag when its peak is nearly as strong
                for divisor in (2, 3):
                    cand = int(round(lag / divisor))
                    if cand >= min_lag and acf[cand] >= 0.85 * acf[lag]:
                        lag = cand
                        break
                times.append(start / sr)
                values.append(sr / lag)
            if len(values) < 10:
                return None

            times = np.asarray(times)
            values = np.asarray(values)
            block = int(5.0 / (hop / sr)) or 1
            male_windows = total_windows = 0
            for start in range(0, values.size, block):
                chunk = values[start:start + block]
                if chunk.size < 8:
                    continue
                total_windows += 1
                if float(np.median(chunk)) < MALE_WINDOW_F0:
                    male_windows += 1
            return {
                "median": float(np.median(values)),
                "male_ratio": (male_windows / total_windows) if total_windows else 0.0,
                "windows": total_windows,
            }
        except Exception as e:
            logger.warning(f"Pitch analysis failed ({type(e).__name__}: {e})")
            return None

    def _live_ws_url(self) -> str:
        base = (self.base_url or "").strip().rstrip("/")
        for suffix in ("/v1beta", "/v1"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        # The gateway reads the requested model from `?model=` and resolves aliases from it.
        return f"{base}{self.LIVE_WS_PATH}?model={self.LIVE_MODEL}"

    def _live_voice_name(self, voice: Optional[str]) -> str:
        raw = (voice or "").strip()
        low = raw.lower()
        if low in ("male", "man", "guy", "boy", "puck"):
            return "Puck"
        if low in ("female", "fem", "woman", "girl", "fola"):
            return "Fola"
        if raw and "Neural" not in raw and " " not in raw:
            return raw  # explicit prebuilt voice name, e.g. Aoede
        return self.LIVE_VOICE

    @staticmethod
    def _detect_live_lang(text: str) -> str:
        cyr = len(re.findall(r"[а-яёА-ЯЁіІїЇєЄґҐ]", text))
        lat = len(re.findall(r"[a-zA-Z]", text))
        if cyr > 0 and cyr >= lat * 0.5:
            return "uk" if any(ch in "іїєґІЇЄҐ" for ch in text) else "ru"
        if lat > 0 and (re.search(r"[äöüßÄÖÜ]", text) or len(set(re.findall(r"[a-zA-ZäöüßÄÖÜ]+", text.lower())) & {"der", "die", "das", "und", "ich", "nicht"}) >= 2):
            return "de"
        return "en"

    @staticmethod
    def _live_narrator_instruction(lang: str, strict: bool = False, custom_instruction: Optional[str] = None) -> str:
        prompts = {
            "ru": (
                "Ты — русскоязычный диктор озвучки. Читай текст пользователя вслух строго "
                "на русском языке, слово в слово, с естественной тёплой интонацией. "
                "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО переводить текст, отвечать на него, добавлять свои "
                "комментарии или переходить на английский язык и английский акцент. "
                "Даже если в тексте встречаются отдельные иностранные названия, бренды или домены, "
                "произноси их естественно внутри русской речи и немедленно продолжай по-русски. "
                "Говори одним и тем же женским голосом от начала до конца, не изображай других персонажей."
            ),
            "uk": (
                "Ти — україномовний диктор озвучування. Читай текст користувача вголос суворо "
                "українською мовою, слово в слово, з природною теплою інтонацією. "
                "КАТЕГОРИЧНО ЗАБОРОНЕНО перекладати текст, відповідати на нього, додавати коментарі "
                "або переходити на англійську мову чи англійський акцент. "
                "Говори одним і тим самим голосом від початку до кінця."
            ),
            "de": (
                "Du bist ein deutschsprachiger Sprecher. Lies den Text des Benutzers laut, wortwörtlich "
                "und ausschließlich auf Deutsch mit natürlicher Betonung vor. "
                "Es ist streng verboten, ins Englische zu wechseln oder zu übersetzen. "
                "Behalte durchgehend dieselbe Stimme bei."
            ),
            "en": (
                "You are a voice narrator. Read the user's text aloud verbatim "
                "word-for-word with natural warmth and expression. "
                "Do not add, translate, summarize or change any words. "
                "Never switch to another voice or impersonate other speakers."
            ),
        }
        strict_suffix = {
            "ru": " ВНИМАНИЕ: читай СТРОГО ПО-РУССКИ, без единого лишнего английского слова и без английского акцента!",
            "uk": " УВАГА: читай СУВОРО УКРАЇНСЬКОЮ, без жодного зайвого англійського слова!",
            "de": " ACHTUNG: Lies AUSSCHLIESSLICH AUF DEUTSCH, kein Wechsel ins Englische!",
            "en": "",
        }
        base = prompts.get(lang, prompts["en"])
        extra = (custom_instruction or "").strip()
        if extra:
            # If Mia wrote her own instruction in the target language (or a custom language like fr/es),
            # use it directly as the primary instruction; skip foreign English boilerplate on Cyrillic text.
            cyr_ex = len(re.findall(r"[а-яёА-ЯЁіІїЇєЄґҐ]", extra))
            lat_ex = len(re.findall(r"[a-zA-Z]", extra))
            if lang in ("ru", "uk") and lat_ex > cyr_ex:
                combined = base
            else:
                # Ensure verbatim narration guard is present while letting Mia's instruction lead
                if len(extra) >= 40:
                    combined = extra
                else:
                    combined = f"{extra} {base}"
        else:
            combined = base
        return combined + (strict_suffix.get(lang, "") if strict else "")

    @staticmethod
    def _check_live_language_drift(input_text: str, transcript: str, target_lang: str) -> Optional[str]:
        if not transcript or not transcript.strip() or target_lang == "en":
            return None
        in_cyr = len(re.findall(r"[а-яёА-ЯЁіІїЇєЄґҐ]", input_text))
        in_lat = len(re.findall(r"[a-zA-Z]", input_text))
        in_letters = in_cyr + in_lat
        out_cyr = len(re.findall(r"[а-яёА-ЯЁіІїЇєЄґҐ]", transcript))
        out_lat = len(re.findall(r"[a-zA-Z]", transcript))
        out_letters = out_cyr + out_lat
        if out_letters < 8:
            return None
        en_stops = {"the", "and", "that", "this", "with", "from", "have", "here", "sure", "okay", "hello", "today", "they", "what", "your", "about", "there", "which"}
        in_words = set(re.findall(r"[a-zA-Z]+", input_text.lower()))
        leaked_en = [w for w in re.findall(r"[a-zA-Z]+", transcript.lower()) if w in en_stops and w not in in_words]
        if target_lang in ("ru", "uk") and in_letters >= 8 and (in_cyr / in_letters) >= 0.65:
            in_lat_ratio = in_lat / in_letters
            out_lat_ratio = out_lat / out_letters
            if out_lat_ratio > max(0.18, in_lat_ratio + 0.10):
                return f"latin ratio jumped {in_lat_ratio:.0%} -> {out_lat_ratio:.0%}"
            if len(set(leaked_en)) >= 2:
                return f"unexpected English words: {sorted(set(leaked_en))[:5]}"
        elif target_lang == "de" and len(set(leaked_en)) >= 3:
            return f"unexpected English words in German: {sorted(set(leaked_en))[:5]}"
        return None

    async def _speak_live_chunk(self, text: str, voice_name: str, timeout: float, instruction: Optional[str] = None) -> bytes:
        """Open a Live session, ask it to narrate one chunk verbatim in its native language, and verify no English drift."""
        import base64
        import json

        import websockets

        target_lang = self._detect_live_lang(text)
        last_drift = ""
        for attempt in range(3):
            setup = {
                "setup": {
                    "model": f"models/{self.LIVE_MODEL}",
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}
                        },
                        "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                    },
                    "systemInstruction": {
                        "parts": [{"text": self._live_narrator_instruction(target_lang, strict=(attempt > 0), custom_instruction=instruction)}]
                    },
                    "outputAudioTranscription": {},
                }
            }

            pcm_parts: list[bytes] = []
            transcripts: list[str] = []
            ws = await websockets.connect(
                self._live_ws_url(),
                additional_headers={"x-goog-api-key": self.api_key},
                open_timeout=20,
                max_size=None,
            )
            try:
                await ws.send(json.dumps(setup, ensure_ascii=False))
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=20.0))
                if "error" in first:
                    raise Exception(f"Live setup failed: {first['error']}")

                await ws.send(json.dumps({
                    "clientContent": {
                        "turns": [{"role": "user", "parts": [{"text": text}]}],
                        "turnComplete": True,
                    }
                }, ensure_ascii=False))

                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise Exception(f"Live narration timed out after {timeout:.0f}s")
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        raise Exception(f"Live narration stalled after {timeout:.0f}s")
                    msg = json.loads(raw)
                    if "error" in msg:
                        raise Exception(f"Live error: {msg['error']}")
                    server = msg.get("serverContent") or {}
                    ot = server.get("outputTranscription") or {}
                    if isinstance(ot, dict) and ot.get("text"):
                        transcripts.append(str(ot["text"]))
                    for part in (server.get("modelTurn") or {}).get("parts", []):
                        data = part.get("inlineData", {}).get("data")
                        if data:
                            pcm_parts.append(base64.b64decode(data))
                    if server.get("turnComplete"):
                        break
            finally:
                try:
                    await ws.close()
                except Exception:
                    pass

            pcm_bytes = b"".join(pcm_parts)
            spoken = "".join(transcripts).strip()
            drift = self._check_live_language_drift(text, spoken, target_lang)
            if drift is None:
                return pcm_bytes
            last_drift = drift
            logger.warning(
                f"⚠️ Live chunk drifted into English (attempt {attempt + 1}/3, lang={target_lang}): {drift} | {spoken[:160]!r}"
            )

        raise Exception(f"Live narration drifted from {target_lang} into English after 3 attempts ({last_drift})")

    async def _generate_live_pcm(self, text: str, voice: Optional[str] = None, instruction: Optional[str] = None) -> bytes:
        """Narrate the whole script with one fixed Live voice, chunk by chunk."""
        voice_name = self._live_voice_name(voice)
        pieces = self._split_text_into_chunks(text, max_len=self.LIVE_CHUNK_CHARS)
        logger.info(f"🎙️ Gemini Live narration: {len(pieces)} chunk(s), voice={voice_name}, custom_instruction={bool(instruction)}")
        silence_gap = b"\x00" * int(24000 * 2 * 0.15)
        pcm_parts: list[bytes] = []
        for idx, piece in enumerate(pieces, start=1):
            timeout = max(120.0, len(piece) * 0.4)
            pcm = await self._speak_live_chunk(piece, voice_name, timeout, instruction=instruction)
            if not pcm:
                raise Exception(f"Empty Live audio for chunk {idx}/{len(pieces)}")
            logger.info(
                f"  Live chunk {idx}/{len(pieces)} ok ({len(piece)} chars -> {len(pcm) / 48000:.1f}s)"
            )
            if idx > 1:
                pcm_parts.append(silence_gap)
            pcm_parts.append(pcm)
        return b"".join(pcm_parts)

    async def _generate_gateway_audio(self, text: str, voice: Optional[str] = None, style: Optional[str] = None) -> Optional[bytes]:
        url = f"{self.base_url}/v1beta/models/gemini-audio:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
            "x-api-key": self.api_key
        }

        chosen_voice = voice or self.DEFAULT_GEMINI_VOICE
        part: dict = {"text": text}
        if style:
            part["speechMetadata"] = {"style": style}

        body: dict = {
            "contents": [{"parts": [part]}],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": chosen_voice
                    }
                }
            }
        }
        if style:
            body["systemInstruction"] = {"parts": [{"text": style}]}

        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code != 200:
                raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")

            data = resp.json()
            candidates = data.get("candidates", [])
            if not candidates:
                raise Exception("No candidates returned from gemini-audio")

            parts = candidates[0].get("content", {}).get("parts", [])
            for p in parts:
                if "inlineData" in p and "data" in p["inlineData"]:
                    b64_data = p["inlineData"]["data"]
                    return base64.b64decode(b64_data)

        return None

    async def _pcm_to_ogg(self, pcm_bytes: bytes, rate: int = 24000, speed: float = 1.0) -> Optional[bytes]:
        """Convert 16-bit linear PCM mono into Telegram native OGG (Opus codec)."""
        cmd = [
            "ffmpeg", "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
        ]
        if abs(speed - 1.0) > 0.01:
            cmd.extend(["-filter:a", f"atempo={speed:.3f}"])
        cmd.extend(["-c:a", "libopus", "-b:a", "32k", "-vbr", "on", "-f", "ogg", "pipe:1"])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        ogg_bytes, err = await proc.communicate(input=pcm_bytes)
        if proc.returncode != 0 or not ogg_bytes:
            logger.warning(f"ffmpeg PCM->OGG conversion failed ({proc.returncode}): {err.decode() if err else ''}")
            return None
        return ogg_bytes

    async def _edge_tts_chunk_to_pcm(self, text: str, voice_name: str, rate_str: str) -> bytes:
        """Synthesize one chunk with Edge-TTS (direct, then through the proxy chain) as 24kHz s16le mono PCM."""
        mp3_bytes = b""
        last_err: Optional[Exception] = None
        for proxy in self.EDGE_TTS_PROXY_CHAIN:
            for attempt in range(2):
                mp3_bytes = b""
                try:
                    kwargs = {"voice": voice_name, "rate": rate_str}
                    if proxy:
                        kwargs["proxy"] = proxy
                    comm = edge_tts.Communicate(text, **kwargs)
                    async for chunk in comm.stream():
                        if chunk.get("type") == "audio" and "data" in chunk:
                            mp3_bytes += chunk["data"]
                    if mp3_bytes:
                        break
                except Exception as e:
                    last_err = e
                    logger.warning(
                        f"EdgeTTS attempt {attempt + 1} via {proxy or 'direct'} failed ({type(e).__name__}: {e})"
                    )
                    await asyncio.sleep(0.4 if attempt == 0 else 0.0)
            if mp3_bytes:
                break

        if not mp3_bytes:
            raise last_err or Exception("EdgeTTS returned empty audio stream.")

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-i", "pipe:0", "-f", "s16le", "-ar", "24000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        pcm_bytes, err = await proc.communicate(input=mp3_bytes)
        if proc.returncode != 0 or not pcm_bytes:
            raise Exception(f"ffmpeg MP3->PCM failed ({proc.returncode}): {err.decode() if err else ''}")
        return pcm_bytes

    async def _generate_edge_tts_ogg(self, text: str, language: str = "auto", voice: Optional[str] = None, speed: float = 1.0) -> Optional[bytes]:
        """Deterministic single-voice synthesis. Edge-TTS is not autoregressive, so every chunk is
        guaranteed to use the exact same speaker/timbre regardless of what the script talks about."""
        clean_edge_text = self._strip_stage_directions(text)
        selected_voice = voice if (voice and "Neural" in voice) else self.detect_voice(clean_edge_text, language=language, voice_hint=voice)
        rate_pct = round((self.clamp_speed(speed) - 1.0) * 100)
        rate_str = f"{rate_pct:+d}%"
        logger.info(f"Generating EdgeTTS voice ({selected_voice}, rate={rate_str}) for text: {clean_edge_text[:50]}...")

        pieces = self._split_text_into_chunks(clean_edge_text, max_len=self.EDGE_CHUNK_TARGET_LEN)
        if len(pieces) > 1:
            logger.info(f"🎙️ Edge-TTS long form: {len(pieces)} chunks with voice {selected_voice}")

        silence_gap = b"\x00" * int(24000 * 2 * self.EDGE_SILENCE_GAP_SEC)
        pcm_parts: list[bytes] = []
        for idx, piece in enumerate(pieces, start=1):
            piece_pcm = await self._edge_tts_chunk_to_pcm(piece, selected_voice, rate_str)
            if idx > 1:
                pcm_parts.append(silence_gap)
            pcm_parts.append(piece_pcm)
            logger.info(f"  Edge chunk {idx}/{len(pieces)} ok ({len(piece)} chars -> {len(piece_pcm)} PCM bytes)")

        ogg_bytes = await self._pcm_to_ogg(b"".join(pcm_parts), rate=24000, speed=1.0)
        if not ogg_bytes:
            raise Exception("ffmpeg PCM->OGG failed for Edge-TTS audio")
        return ogg_bytes

# Global instance
_tts_service_instance = None

def get_tts_service() -> TTSService:
    global _tts_service_instance
    if _tts_service_instance is None:
        _tts_service_instance = TTSService(Config())
    return _tts_service_instance
