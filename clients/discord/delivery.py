"""Sending Mia's answers to Discord."""
import io
import logging
import os
from typing import Any, AsyncIterator, Optional

import discord

from core import clock
from core.client import Answer, NotAllowed, NotDelivered, Sent, is_redundant_voice_text
from core.tools import Audio, ClientAction, Image, Voice

logger = logging.getLogger(__name__)

MAX_TEXT = 2000
MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)


def split_text(text: str, limit: int = MAX_TEXT) -> list:
    """Parts that Discord accepts, cut where it hurts least."""
    parts, text = [], text.strip()
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", limit // 2, limit), text.rfind(" ", limit // 2, limit))
        cut = cut if cut > 0 else limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return parts + [text] if text else parts


def sent(message: discord.Message, text: str) -> Sent:
    picture = next((file_id(message, a) for a in message.attachments if (a.content_type or "").startswith("image/")), None)
    return Sent(message.id, text, clock.stamp(message.created_at), picture)


def file_id(message: discord.Message, attachment: Any) -> str:
    """Links to files expire, so a file is remembered by its message."""
    return f"{message.channel.id}-{message.id}-{attachment.id}"


async def deliver(channel: Any, answer: Answer, reply_to: Optional[int] = None) -> AsyncIterator[Sent]:
    text, done, problems = answer.text, 0, []
    reference = channel.get_partial_message(reply_to).to_reference(fail_if_not_exists=False) if reply_to else None

    async def post(record: str, content: str = "", file: Optional[discord.File] = None) -> Sent:
        nonlocal reference
        message = await channel.send(content or None, file=file, reference=reference, allowed_mentions=MENTIONS)
        reference = None
        return sent(message, record)

    for item in answer.outbox:
        result = None
        try:
            if isinstance(item, Voice):
                result = await post(f"🎤 [Голосовое]: {item.text}", file=discord.File(io.BytesIO(item.data), "mia.ogg"))
                if is_redundant_voice_text(text, item.text):
                    text = ""
            elif isinstance(item, Image):
                caption = text if not item.caption or item.caption in text else f"{item.caption}\n\n{text}".strip()
                caption, text = (caption, "") if len(caption) <= MAX_TEXT else (item.caption[:MAX_TEXT], text)
                result = await post(f"*(Отправила картинку: {item.prompt})*" + (f"\nCaption: {caption}" if caption else ""), caption,
                                    discord.File(io.BytesIO(item.data), "mia.png"))
            elif isinstance(item, Audio):
                limit = channel.guild.filesize_limit if getattr(channel, "guild", None) else 10 * 1024 * 1024
                record = f"🎵 [Музыка]: {item.performer} - {item.title}"
                if item.path and os.path.getsize(item.path) <= limit:
                    name = f"{item.performer} - {item.title}".replace("/", "_") + (os.path.splitext(item.path)[1] or ".mp3")
                    result = await post(record, item.caption[:MAX_TEXT], discord.File(item.path, name))
                elif item.url:
                    result = await post(record, f"{item.performer} - {item.title}\n{item.url}")
                else:
                    raise ValueError("the file is too large for this server")
            elif isinstance(item, ClientAction) and item.name == "reaction":
                await channel.get_partial_message(item.args["message_id"]).add_reaction(item.args["emoji"])
            else:
                logger.warning(f"Discord cannot send {type(item).__name__}")
                continue
            done += 1
        except Exception as e:
            problems.append(e)
            logger.warning(f"Could not send {type(item).__name__} to {channel}: {e!r}")
        if result:
            yield result

    for part in split_text(text):
        try:
            message = await post(part, part)
        except Exception as e:
            problems.append(e)
            logger.warning(f"Could not send a text to {channel}: {e!r}")
            continue
        done += 1
        yield message

    if problems and not done:
        if isinstance(problems[-1], discord.Forbidden):
            raise NotAllowed(str(problems[-1]))
        raise NotDelivered(str(problems[-1]))
