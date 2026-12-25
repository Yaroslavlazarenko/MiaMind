"""The chat history: turning it into messages for a model and keeping it short."""
import asyncio
import logging
import re
from typing import Any, Optional

from core import clock
from core.llm import Media, Message

logger = logging.getLogger(__name__)

MAX_EPOCHS = 4
HISTORY_TRIGGER = 150
LIVE_WINDOW = 30
MAX_PHOTO_BYTES = 3_500_000
PHOTO_MARKS = ("User sent a photo", "User sent a image document", "Сгенерировано изображение")


def image(data: bytes) -> Media:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return Media(data, "image/png")
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return Media(data, "image/webp")
    if data.startswith(b"GIF8"):
        return Media(data, "image/gif")
    return Media(data, "image/jpeg")


def photo_id(entry: dict) -> Optional[str]:
    """The client's id of the picture that a history entry stands for."""
    if entry.get("media_type") == "photo" and entry.get("file_id"):
        return str(entry["file_id"])
    text = entry.get("text") or ""
    if any(mark in text for mark in PHOTO_MARKS):
        found = re.search(r"FileID:\s*([A-Za-z0-9_-]{20,})", text)
        return found.group(1) if found else None
    return None


async def load_photos(history: list, client: Any, exclude: set, limit: int) -> dict:
    """The last pictures of the chat as {position in the history: Media}."""
    seen, wanted = set(exclude), []
    for index in range(len(history) - 1, -1, -1):
        entry = history[index]
        found = None if entry.get("pending") or entry.get("is_epoch") else photo_id(entry)
        if found and found not in seen and len(wanted) < limit:
            seen.add(found)
            wanted.append((index, found))
    if not wanted or client is None:
        return {}

    results = await asyncio.gather(*(client.photo(p, small=True) for _, p in wanted), return_exceptions=True)
    photos, total = {}, 0
    for (index, _), data in zip(wanted, results):
        if isinstance(data, bytes) and data and total + len(data) <= MAX_PHOTO_BYTES:
            photos[index] = image(data)
            total += len(data)
    if photos:
        logger.info(f"Attached {len(photos)} recent photo(s) to the context ({total // 1024} KB)")
    return photos


def _edit_note(entry: dict) -> str:
    edits = entry.get("edit_history")
    if not edits or not isinstance(edits, list):
        return ""
    last = edits[-1]
    when = last.get("edited_at_str") or clock.stamp(last.get("edited_at"))
    old, when = last.get("old_text", ""), f" в {when}" if when else ""
    if old and old != entry.get("text"):
        return f"[отредактировано{when}, было: \"{old}\"]"
    return f"[отредактировано{when}]" if when else ""


def to_messages(history: list, photos: Optional[dict] = None) -> list:
    """History entries as alternating user and assistant messages."""
    messages: list = []
    for index, entry in enumerate(history):
        if entry.get("pending"):  # part of the current turn, added separately
            continue
        text = entry.get("text", "")
        if entry.get("is_epoch"):
            topics = ", ".join(entry.get("topics", [])) or "general conversation"
            summary = f"[SYSTEM EPOCH SUMMARY #{entry.get('epoch_index', '?')} | Topics: {topics}]\n{text}"
            messages += [Message("user", [summary]), Message("assistant", ["[Acknowledged]"])]
            continue
        if not text:
            continue

        marks = []
        if entry.get("message_id"):
            marks.append(f"[MsgID: {entry['message_id']}]")
        if entry.get("timestamp"):
            marks.append(f"[{entry['timestamp']}]")
        reactions = [str(r) for r in entry.get("reactions") or [] if r]
        if reactions:
            marks.append(f"[реакции: {' '.join(reactions)}]")
        marks.append(_edit_note(entry))

        parts: list = [" ".join([m for m in marks if m] + [text])]
        if photos and index in photos:
            parts.append(photos[index])
        role = "user" if entry.get("role") == "user" else "assistant"
        if messages and messages[-1].role == role:
            messages[-1].parts.extend(parts)
        else:
            messages.append(Message(role, parts))
    return messages


async def compact(chat: Any, gatekeeper: Any) -> None:
    """Replace old messages with summaries ("epochs"), so that the context stays small.

    At most MAX_EPOCHS summaries are kept, plus the last LIVE_WINDOW messages word for word.
    """
    live = [m for m in chat.history if not m.get("is_epoch")]
    epochs = [m for m in chat.history if m.get("is_epoch")]
    if len(live) <= HISTORY_TRIGGER:
        return
    old, recent = live[:-LIVE_WINDOW], live[-LIVE_WINDOW:]

    if len(epochs) >= MAX_EPOCHS:
        first, second = epochs[:2]
        merged = await gatekeeper.merge_epochs([first["text"], second["text"]])
        epochs = [{
            **first,
            "epoch_end_date": second.get("epoch_end_date"),
            "participants": sorted(set(first.get("participants", []) + second.get("participants", []))),
            "topics": sorted(set(first.get("topics", []) + second.get("topics", []))),
            "message_count": first.get("message_count", 0) + second.get("message_count", 0),
            "text": f"[MERGED CONTEXT EPOCHS]\n{merged}",
        }] + epochs[2:]

    summary = await gatekeeper.summarize_epoch(old)
    if summary is None:  # better a long history than a lost one; the next message tries again
        logger.warning(f"Chat {chat.id}: no summary, the history stays as it is")
        return
    index = max((e.get("epoch_index", 0) for e in epochs), default=0) + 1
    today = clock.now().strftime("%Y-%m-%d")
    epoch = {
        "role": "system", "is_epoch": True, "epoch_index": index,
        "epoch_start_date": (old[0].get("timestamp") or today)[:10],
        "epoch_end_date": (old[-1].get("timestamp") or today)[:10],
        "participants": summary.participants, "topics": summary.topics, "message_count": len(old),
        "text": f"[CONTEXT EPOCH {index} | Topics: {', '.join(summary.topics) or 'general conversation'}]\n{summary.summary}",
    }
    await chat.replace_history(epochs + [epoch] + recent)
    logger.info(f"Chat {chat.id}: {len(old)} messages became epoch {index}")
