"""Sending Mia's answers: text in several messages, voice, pictures, music, stickers, reactions."""
import asyncio
import html
import logging
import os
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile, Message, ReactionTypeEmoji, ReplyParameters
from aiogram.utils.chat_action import ChatActionSender

from clients.telegram.formatting import MAX_CAPTION, is_permission_error, reaction, split_html
from core import clock
from core.client import Answer, NotAllowed, NotDelivered, Sent, is_redundant_voice_text
from core.tools import Audio, ClientAction, Image, Voice

logger = logging.getLogger(__name__)

PAUSE = 1.0  # between messages, as if Mia were typing
MAX_WAIT = 30


def sent(message: Message, text: str) -> Sent:
    photo = message.photo[-1].file_id if message.photo else None
    return Sent(message.message_id, text, clock.stamp(message.date or datetime.now(timezone.utc)), photo)


def merge_caption(caption: str, text: str) -> tuple:
    """One picture should not come with two comments: put both into the caption if they fit. (caption, rest of the text)"""
    caption, text = caption.strip(), text.strip()
    if not text or text.lower() in caption.lower():
        return caption, ""
    if not caption or caption.lower() in text.lower():
        merged = text
    else:
        merged = f"{caption}\n\n{text}"
    return (merged, "") if len(merged) <= MAX_CAPTION else (caption, text)


class Delivery:
    """One answer on its way to one chat."""

    def __init__(self, bot: Bot, chat: Any, thread_id: Optional[int] = None):
        self._bot = bot
        self._chat = chat
        self._where = {"chat_id": chat.id, "message_thread_id": thread_id}
        self._done = 0
        self._failed: list = []

    async def run(self, answer: Answer, reply_to: Optional[int]) -> AsyncIterator[Sent]:
        text, quote = answer.text, ""
        for item in answer.outbox:
            result = None
            try:
                if isinstance(item, Voice):
                    result = await self._voice(item)
                    if is_redundant_voice_text(text, item.text):
                        text = ""
                elif isinstance(item, Image):
                    result, text = await self._image(item, text)
                elif isinstance(item, Audio):
                    result, text = await self._audio(item, text)
                elif isinstance(item, ClientAction) and item.name == "reply":
                    reply_to, quote = item.args["message_id"], item.args.get("quote") or ""
                    continue
                elif isinstance(item, ClientAction):
                    result = await self._action(item)
                else:
                    logger.warning(f"Telegram cannot send {type(item).__name__}")
                    continue
                self._done += 1
            except Exception as e:
                self._note_failure(e, type(item).__name__)
            if result:
                yield result

        parts = split_html(text)
        for i, part in enumerate(parts):
            try:
                message = await self._text(part, reply_to if i == 0 else None, quote)
            except Exception as e:
                self._note_failure(e, "text")
            else:
                self._done += 1
                yield sent(message, part)
            if i < len(parts) - 1:
                await self._show_typing()
                await asyncio.sleep(PAUSE)

        if self._failed and not self._done:
            raise NotDelivered(f"Telegram did not accept the answer: {self._failed[0]}")

    def _note_failure(self, error: Exception, what: str) -> None:
        if is_permission_error(error):
            raise NotAllowed(str(error)) from error
        logger.error(f"Could not send {what} to chat {self._chat.id}: {error}")
        self._failed.append(error)

    async def _text(self, text: str, reply_to: Optional[int], quote: str) -> Message:
        """Try as wished; then without the quote and the reply; then without formatting."""
        replies = [ReplyParameters(message_id=reply_to, quote=quote)] if reply_to and quote else []
        replies += [ReplyParameters(message_id=reply_to)] if reply_to else []
        plain = html.escape(html.unescape(text))
        attempts = [(text, r) for r in replies] + [(plain, r) for r in replies[-1:]] + [(text, None), (plain, None)]
        for number, (body, reply) in enumerate(attempts, 1):
            try:
                return await self._send_text(body, reply)
            except Exception as e:
                # Only a refused request is worth another form; a lost connection would send the text twice
                if is_permission_error(e) or number == len(attempts) or "bad request" not in str(e).lower():
                    raise
                logger.warning(f"Telegram refused a message, trying a simpler form: {e}")
        raise AssertionError("unreachable")

    async def _send_text(self, text: str, reply: Optional[ReplyParameters]) -> Message:
        try:
            return await self._bot.send_message(**self._where, text=text, reply_parameters=reply)
        except TelegramRetryAfter as e:  # too many messages at once: Telegram says how long to wait
            if e.retry_after > MAX_WAIT:
                raise
            await asyncio.sleep(e.retry_after)
            return await self._bot.send_message(**self._where, text=text, reply_parameters=reply)

    async def _with_caption(self, send: Any, caption: str) -> Message:
        """A caption with broken HTML is sent as plain text."""
        try:
            return await send(caption or None)
        except Exception as e:
            if not caption or is_permission_error(e) or "bad request" not in str(e).lower():
                raise
            logger.warning(f"Telegram refused a caption, sending it as plain text: {e}")
            return await send(html.escape(html.unescape(caption))[:MAX_CAPTION])

    async def _voice(self, voice: Voice) -> Sent:
        async with ChatActionSender.record_voice(bot=self._bot, **self._where):
            message = await self._bot.send_voice(**self._where, voice=BufferedInputFile(voice.data, "voice.ogg"))
        return sent(message, f"🎤 [Голосовое]: {voice.text}")

    async def _image(self, picture: Image, text: str) -> tuple:
        caption, rest = merge_caption(picture.caption, text)
        async with ChatActionSender.upload_photo(bot=self._bot, **self._where):
            message = await self._with_caption(lambda c: self._bot.send_photo(
                **self._where, photo=BufferedInputFile(picture.data, "image.jpg"), caption=c), caption)
        result = sent(message, "")
        file = f". FileID: {result.photo_id}" if result.photo_id else ""
        result.text = f"🎨 [Сгенерировано изображение{file}]: {picture.prompt}" + (f"\nCaption: {caption}" if caption else "")
        return result, rest

    async def _audio(self, audio: Audio, text: str) -> tuple:
        caption = audio.caption
        if audio.generated and not caption and len(text) <= MAX_CAPTION:
            caption, text = text, ""
        name = f"{audio.performer} - {audio.title}.mp3".replace("/", "_")
        file = FSInputFile(audio.path, filename=name) if audio.path and os.path.exists(audio.path) else audio.url
        if not file:
            raise FileNotFoundError(f"no sound file for {audio.title}")
        async with ChatActionSender.upload_voice(bot=self._bot, **self._where):
            message = await self._with_caption(lambda c: self._bot.send_audio(
                **self._where, audio=file, title=audio.title, performer=audio.performer, caption=c), caption)
        return sent(message, f"🎵 [Музыка]: {audio.performer} - {audio.title}"), text

    async def _action(self, action: ClientAction) -> Optional[Sent]:
        args = action.args
        if action.name == "reaction":
            emoji = reaction(args.get("emoji"))
            if not emoji:
                logger.warning(f"Telegram has no reaction {args.get('emoji')!r}")
                return None
            for message_id in args["message_ids"]:
                try:
                    await self._bot.set_message_reaction(self._chat.id, message_id, [ReactionTypeEmoji(emoji=emoji)])
                except Exception as e:  # an old or deleted message must not hold up the answer
                    logger.error(f"Could not react to message {message_id}: {e}")
        elif action.name == "edit":
            await self._bot.edit_message_text(chat_id=self._chat.id, message_id=args["message_id"], text=args["text"])
            await self._chat.edit_bot_message(args["message_id"], args["text"])
        elif action.name == "sticker":
            message = await self._bot.send_sticker(**self._where, sticker=args["file_id"])
            return sent(message, f"*(Отправила стикер: {args['about']})*")
        return None

    async def _show_typing(self) -> None:
        try:
            await self._bot.send_chat_action(**self._where, action="typing")
        except Exception:
            pass  # only decoration
