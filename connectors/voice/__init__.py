"""Voice messages."""
import logging
from typing import Optional

from connectors.voice.service import TTSService
from core.tools import Connector, Context, ToolResult, Voice, tool

logger = logging.getLogger(__name__)


class Voices(Connector):
    name = "voice"
    requires = "voice"

    def __init__(self, config):
        super().__init__()
        self._speech = TTSService(config)

    async def prompt(self, ctx: Context) -> str:
        if ctx.aloud:
            return ""
        return (
            "If you want to send a voice message, you MUST call the `send_voice(text_to_speak)` tool. Do not simulate it in text. "
            "If you also need to attach links, sources, code, or written notes alongside a voice message, put ONLY that written part in your final text reply — "
            "it will be delivered right after the voice note; otherwise leave the final text empty instead of repeating what you spoke."
        )

    @tool
    async def send_voice(self, ctx: Context, text_to_speak: str, instruction: str = "", language: str = "auto",
                         voice: Optional[str] = "female", speed: float = 1.0) -> ToolResult:
        """Send a voice message instead of a text message. Use this when you want to feel more intimate, lively, conveying genuine emotion, whispering, narrating a podcast, or when the user asks for a voice note.

        IMPORTANT PROMPTING GUIDELINES FOR VOICE:
        1. Always write `instruction` IN THE EXACT SAME LANGUAGE as `text_to_speak`!
           This instruction is passed directly as the voice model's system instruction, so writing it in the target language keeps the voice, accent, and delivery 100% locked to that language (NEVER write English instructions for Russian/Ukrainian/German audio!).
           Examples:
           - Russian: instruction="Ты — диктор Мия. Прочитай текст вслух дословно, тёплым, живым и слегка игривым женским голосом, строго по-русски, без перевода и без перехода на английский язык. Не добавляй отсебятины."
           - Ukrainian: instruction="Ти — дикторка Мія. Прочитай текст вголос дослівно, теплим і жвавим жіночим голосом, суворо українською мовою, без перекладу й без переходу на англійську."
           - German: instruction="Du bist Sprecherin Mia. Lies den Text wortwörtlich mit warmer, lebendiger weiblicher Stimme ausschließlich auf Deutsch vor, ohne ins Englische zu wechseln."
           - English: instruction="You are Mia. Read the text aloud verbatim in a warm, lively, expressive female voice without adding extra commentary."
        2. Keep `text_to_speak` as clean spoken text in the target language. Do NOT put English tags like `[Speak in ...]` or `<laughs>` into Russian/Ukrainian/German text, as English tags cause the voice model to switch into English! Express tone, warmth, whispering, pauses, or emotion inside `instruction` (in the target language).
        3. Speech Speed: Use the numeric `speed` parameter (0.5 to 2.0, default 1.0) whenever you want slower/faster speech (e.g., `0.75`–`0.85` for slow clear pronunciation, `1.2`–`1.4` for faster delivery). Do NOT duplicate speed instructions inside `instruction`.

        Args:
            text_to_speak: Clean text to be spoken aloud verbatim.
            instruction: Voice/acting system instruction written STRICTLY in the same language as `text_to_speak` (tone, mood, narrator role, and strict verbatim single-speaker rule).
            language: Language hint ('auto', 'ru', 'uk', 'en', 'de', etc.).
            voice: Voice gender or name for speech synthesis. Defaults to 'female' (alias for Fola). Use 'male' (alias for Puck) for male speech. Concrete voices also supported: 'Aoede', 'Kore', 'Zephyr', 'Charon', 'Fenrir'.
            speed: Playback speed multiplier from 0.5 (half speed) to 2.0 (double speed). Default is 1.0.
        """
        try:
            sound = await self._speech.generate_voice(text_to_speak, language=language, voice=voice, speed=speed,
                                                      instruction=instruction.strip() or None)
        except Exception as e:
            logger.error(f"Could not make a voice message: {e}")
            sound = None
        if not sound:
            return ToolResult({
                "error": "Failed to generate voice message due to technical/environmental issues.",
                "instruction": "Do NOT try to send a voice message again. Generate a normal TEXT response explaining playfully why you can't record a voice right now (e.g., 'too noisy', 'lost my voice', 'microphone is broken').",
            })
        return ToolResult({
            "result": "Voice generated and enqueued for sending.",
            "instruction": (
                "The voice message is already generated and queued for delivery. Do NOT call send_voice again unless a separate second voice note is explicitly needed. "
                "Finish your response now: leave your final text empty unless you need to attach written links, sources, code, or details that were not spoken aloud "
                "(do NOT repeat the voice script or write filler like 'sent a voice')."
            ),
        }, outbox=[Voice(sound, text_to_speak)])
