"""Reading Telegram messages: turns every kind of message into text and media for the core."""
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message, MessageReactionUpdated

from clients.telegram import media
from core import clock
from core.client import Incoming
from core.gatekeeper import mentions_mia
from core.llm import Media
from core.tools import Person

logger = logging.getLogger(__name__)

GREETINGS = {
    "ru": ("Привет, {}! Я Мия. Рада познакомиться. Рассказывай, что у тебя интересного, или просто давай поболтаем. )",
           "Привет всем в {}! Я Мия. Буду рада пообщаться, если понадоблюсь. )"),
    "uk": ("Привіт, {}! Я Мія. Рада познайомитися. Розповідай, що в тебе цікавого, або просто давай поспілкуємося. )",
           "Привіт усім у {}! Я Мія. Буду рада поспілкуватися, якщо знадоблюсь. )"),
    "en": ("Hi, {}! I'm Mia. Nice to meet you. Tell me what's interesting with you, or let's just chat. )",
           "Hi everyone in {}! I'm Mia. I'll be glad to chat if you need me. )"),
}
VOICE_MARKS = {"ru": "🎤 [Голосовое]", "uk": "🎤 [Голосове]", "en": "🎤 [Voice]"}


@dataclass
class Attachment:
    file_id: str
    size: int
    mime: str
    kind: str  # for the history: "photo", "video", ...
    name: str = ""

    @property
    def limit(self) -> int:
        return media.MAX_PDF_BYTES if self.mime == "application/pdf" else media.MAX_MEDIA_BYTES


def attachment(m: Message) -> Optional[Attachment]:
    if m.photo:
        return Attachment(m.photo[-1].file_id, m.photo[-1].file_size or 0, "image/jpeg", "photo")
    if m.video:
        return Attachment(m.video.file_id, m.video.file_size or 0, m.video.mime_type or "video/mp4", "video")
    if m.voice:
        return Attachment(m.voice.file_id, m.voice.file_size or 0, m.voice.mime_type or "audio/ogg", "voice message")
    if m.video_note:
        return Attachment(m.video_note.file_id, m.video_note.file_size or 0, "video/mp4", "video note")
    if m.document:
        d, mime, name = m.document, (m.document.mime_type or "").lower(), m.document.file_name or ""
        if mime.startswith("image/"):
            return Attachment(d.file_id, d.file_size or 0, mime, "image document", name)
        if mime == "application/pdf" or name.lower().endswith(".pdf"):
            return Attachment(d.file_id, d.file_size or 0, "application/pdf", "PDF document", name)
    return None


def person(m: Message) -> Person:
    u = m.from_user
    if not u:
        return Person(m.chat.id, m.chat.title or "Unknown")
    return Person(u.id, u.first_name or "", u.last_name or "", u.username or "", u.language_code or "")


def language(m: Message) -> str:
    code = (m.from_user.language_code if m.from_user else "") or "en"
    return code[:2] if code[:2] in GREETINGS else "en"


def _short(text: str) -> str:
    return text if len(text) <= 100 else text[:97] + "..."


def _is_group(m: Message) -> bool:
    return m.chat.type != "private"


def _forwarded_from(m: Message) -> str:
    origin = m.forward_origin
    if not origin:
        return ""
    if origin.type == "user":
        return origin.sender_user.first_name
    if origin.type == "hidden_user":
        return origin.sender_user_name
    return (origin.sender_chat if origin.type == "chat" else origin.chat).title or ""


def introduction(m: Message, own_id: int) -> str:
    """Who is writing, and what the message answers."""
    quote = ""
    replied = m.reply_to_message
    # In a forum every message "replies" to the one that opened the topic
    if replied and not replied.forum_topic_created:
        author = "Mia" if replied.from_user and replied.from_user.id == own_id else \
            replied.from_user.first_name if replied.from_user else "Unknown"
        if m.quote:
            quote = f"*[В ответ на {author} (цитата: \"{_short(m.quote.text)}\")]*\n"
        else:
            quote = f"*[В ответ на {author}: \"{_short(replied.text or replied.caption or f'[{replied.content_type}]')}\"]*\n"
    name, origin = person(m).first_name, _forwarded_from(m)
    if origin:
        return quote + (f"[{name} (forwarded from {origin})]: " if _is_group(m) else f"[(Forwarded from {origin})]: ")
    return quote + (f"[{name}]: " if _is_group(m) else "")


class Receiver:
    def __init__(self, client: Any, mia: Any, transcription: Any):
        self._client = client
        self._mia = mia
        self._speech = transcription
        self._seen: dict = {}
        self.router = Router()
        self.router.message.register(self.on_start, Command("start", "help"))
        self.router.message.register(self.on_text, F.text & ~F.text.startswith("/"))
        self.router.message.register(
            self.on_media, F.photo | F.video | F.document | F.voice | F.video_note | F.sticker)
        self.router.edited_message.register(self.on_edit, F.text)
        self.router.message_reaction.register(self.on_reaction)

    # --- helpers ---

    def _is_repeated(self, m: Message) -> bool:
        """Telegram can deliver a message twice, for example around a restart."""
        now = time.monotonic()
        self._seen = {k: t for k, t in self._seen.items() if now - t < 120}
        key = (m.chat.id, m.message_id)
        repeated = key in self._seen
        self._seen[key] = now
        return repeated

    async def _chat(self, m: Message) -> Any:
        return await self._mia.open_chat(m.chat.id, _is_group(m), m.chat.title or "", person(m))

    async def _pass_on(self, m: Message, text: str, db_text: str, picture: Optional[Media] = None) -> None:
        intro = introduction(m, self._client.bot.id)
        if m.is_topic_message and m.message_thread_id:
            self._client.remember_thread(m.chat.id, m.message_id, m.message_thread_id)
        replied = m.reply_to_message
        file = attachment(m)
        await self._mia.receive(self._client, m.chat.id, _is_group(m), m.chat.title or "", Incoming(
            message_id=m.message_id, sender=person(m), timestamp=clock.stamp(m.date),
            text=f"{intro}{text}".strip(), db_text=f"{intro}{db_text}".strip(), media=picture,
            photo_id=file.file_id if file and file.kind in ("photo", "image document") else None,
            reply_text=(replied.text or replied.caption or "") if replied else ""))

    # --- handlers ---

    async def on_start(self, m: Message) -> None:
        name = m.chat.title if _is_group(m) else person(m).first_name
        await self._chat(m)
        await m.answer(GREETINGS[language(m)][_is_group(m)].format(media.escape(name or "")))

    async def on_text(self, m: Message) -> None:
        if self._is_repeated(m):
            return
        chat = await self._chat(m)
        if not chat.is_disabled and chat.responds_to("text"):
            await self._pass_on(m, m.text, m.text)

    async def on_media(self, m: Message) -> None:
        if self._is_repeated(m) or (await self._chat(m)).is_disabled:
            return
        if m.sticker:
            about = f"*(Пользователь отправил стикер: {await self._client.stickers.describe(m.sticker)})*"
            return await self._pass_on(m, about, about)
        file = attachment(m)
        if not file:
            return await self._on_unknown_document(m)
        try:
            await (self._on_recording(m, file) if file.mime.startswith(("audio/", "video/")) else self._on_picture(m, file))
        except Exception as e:
            logger.error(f"Could not read a {file.kind}: {e}", exc_info=True)
            await self._on_unreadable(m, file)

    async def _on_unknown_document(self, m: Message) -> None:
        name = m.document.file_name or m.document.mime_type or "document"
        caption = m.caption or ""
        await self._pass_on(m, f"📄 [Файл: {name} — неподдерживаемый формат]\n{caption}",
                      f"*(User sent an unsupported document: {name})*" + (f"\nCaption: {caption}" if caption else ""))

    async def _on_picture(self, m: Message, file: Attachment) -> None:
        """Photos, pictures sent as files and PDF documents."""
        pdf = file.mime == "application/pdf"
        if pdf:
            data = await media.download(self._client.bot, file.file_id, file.limit)
        else:
            data = await media.image(self._client.bot, file.file_id)
        if not data:
            return await self._on_unreadable(m, file)
        label = (f"📄 [PDF: {file.name}]" if file.name else "📄 [PDF]") if pdf else ""
        await self._pass_on(m, f"{label}\n{m.caption or ''}".strip(), self._record(m, file),
                      Media(data, file.mime if pdf else "image/jpeg"))

    async def _on_recording(self, m: Message, file: Attachment) -> None:
        """Voice messages, videos and round videos: what is said, and what is seen if the model can watch it."""
        bot = self._client.bot
        data = await media.download(bot, file.file_id, file.limit)
        if not data:
            sound = await media.sound_of_video(bot, file.file_id, file.size) if m.video and self._speech.is_configured else None
            speech = await self._speech.transcribe_audio(sound) if sound else None
            if not speech:
                return await self._on_unreadable(m, file)
            caption = f"\nCaption: {m.caption}" if m.caption else ""
            return await self._pass_on(
                m, "[SYSTEM: Пользователь отправил видео, но оно слишком большое и ты не можешь его увидеть. Однако удалось извлечь аудиодорожку. "
                   f"Скажи пользователю что видео ты не увидела, но звук услышала. Вот транскрипция аудио:]\n🎤 [Аудио из видео]: {speech}{caption}",
                f"*(Пользователь отправил большое видео. FileID: {file.file_id}. Извлечена аудиодорожка)*\n🎤 [Аудио]: {speech}{caption}")

        speech = await self._speech.transcribe_audio(data) if self._speech.is_configured else None
        said = f"{VOICE_MARKS[language(m)]}: {speech}" if speech else ""
        if m.voice:
            text = said or "🎤 [Пустое голосовое]"
            return await self._pass_on(m, text, text)
        # Both what was written and what was said
        text = "\n".join(t for t in (m.caption, said) if t)
        visuals = await self._describe_note(data) if m.video_note else ""
        await self._pass_on(m, text, self._record(m, file, text, visuals), Media(data, file.mime))

    async def _describe_note(self, data: bytes) -> str:
        llm = self._mia.llm
        if not await llm.sees("video/mp4"):
            return ""
        try:
            return await llm.ask(
                "Provide a brief 1-sentence visual description of what you see in this round video message (video note). "
                "Describe the person, their facial expression, surroundings, or what they are doing. Ignore audio.",
                Media(data, "video/mp4"), temperature=0.2)
        except Exception as e:
            logger.error(f"Could not describe a video note: {e}")
            return ""

    @staticmethod
    def _record(m: Message, file: Attachment, text: Optional[str] = None, visuals: str = "") -> str:
        """The line for the history. The FileID lets Mia open the file again later."""
        name = f" ({file.name})" if file.mime == "application/pdf" and file.name else ""
        seen = f". Visuals: {visuals}" if visuals else ""
        text = m.caption if text is None else text
        return f"*(User sent a {file.kind}{name}. FileID: {file.file_id}{seen})*" + (f"\nCaption/Audio: {text}" if text else "")

    async def _on_unreadable(self, m: Message, file: Attachment) -> None:
        replied = m.reply_to_message.from_user if m.reply_to_message else None
        to_mia = mentions_mia(m.caption or "", self._client.handle) or (replied and replied.id == self._client.bot.id)
        if _is_group(m) and not to_mia:
            logger.info(f"Could not read a {file.kind} in group {m.chat.id}; nobody asked Mia about it")
            return
        if file.size > file.limit:
            megabytes = f"{file.limit / 1024 / 1024:.1f}".removesuffix(".0")
            await self._pass_on(
                m, f"[SYSTEM: The user attempted to send a {file.kind}, but it was over the {megabytes}MB limit. Please inform the user playfully that the file is too large for you to process.]",
                f"*(User attempted to send a {file.kind} but it was too large)*")
        else:
            await self._pass_on(
                m, f"[SYSTEM: The user sent a {file.kind} ({file.name or 'no name'}), but downloading it from Telegram failed. Please let them know it couldn't be loaded.]",
                f"*(User sent a {file.kind} ({file.name or 'no name'}), but download failed)*")

    async def on_edit(self, m: Message) -> None:
        chat = await self._chat(m)
        text = f"[{person(m).first_name}]: {m.text}" if _is_group(m) else m.text
        edited = datetime.fromtimestamp(m.edit_date, timezone.utc) if m.edit_date else m.date
        await chat.update_user_message_text(m.message_id, text, clock.stamp(edited))

    async def on_reaction(self, event: MessageReactionUpdated) -> None:
        group = event.chat.type != "private"
        chat = await self._mia.open_chat(event.chat.id, group, event.chat.title or "")
        emojis = [getattr(r, "emoji", None) or "⭐️" for r in event.new_reaction]
        await chat.update_message_reactions(event.message_id, emojis or None)
