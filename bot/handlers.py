import logging
import asyncio
from typing import Optional
import httpx
from aiogram import Router, filters, F
from aiogram.types import Message, BufferedInputFile, MessageReactionUpdated, ReplyParameters
from aiogram.utils.chat_action import ChatActionSender
from core.database import ChatContext
from services.ai_service import get_ai_service
from services.gatekeeper_service import get_gatekeeper
from services.tts_service import get_tts_service
from services.media_service import MediaService
from services.transcription_service import get_transcription_service
from core.config import Config
from bot.web_admin import create_admin_session
from core.enums import GatekeeperAction, ToolName

import time
import random
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    ODESSA_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    ODESSA_TZ = timezone(timedelta(hours=3))

def _format_odessa_time(dt: datetime) -> str:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ODESSA_TZ).strftime("%Y-%m-%d %H:%M")
from services.avatar_service import AvatarService

logger = logging.getLogger(__name__)

TELEGRAM_HTML_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "tg-spoiler", "span", "a", "code", "pre", "blockquote"
}

def is_telegram_permission_error(exc: Exception) -> bool:
    """Check if the exception indicates the bot lacks rights to send in this chat."""
    err_str = str(exc).lower()
    return any(kw in err_str for kw in [
        "not enough rights", "forbidden", "blocked", "chat not found",
        "user is deactivated", "bot was kicked", "have no rights",
        "bot is not a member", "need administrator rights", "chat_write_forbidden"
    ])

_chat_permission_cache = {}

async def can_bot_send_messages(bot, chat_id: int) -> bool:
    """Check if the bot has permission to send messages in the specified chat (cached with TTL)."""
    now = time.time()
    if chat_id in _chat_permission_cache:
        can_send, expires = _chat_permission_cache[chat_id]
        if now < expires:
            return can_send

    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id)
        if member.status in ("kicked", "left"):
            can_send = False
        elif member.status == "restricted":
            can_send = bool(getattr(member, "can_send_messages", True))
        elif member.status == "administrator":
            can_send = getattr(member, "can_post_messages", True) is not False
        else:
            chat = await bot.get_chat(chat_id)
            if chat.permissions and getattr(chat.permissions, "can_send_messages", None) is False:
                can_send = False
            else:
                can_send = True
    except Exception as e:
        if is_telegram_permission_error(e):
            can_send = False
        else:
            can_send = True

    ttl = 60.0 if can_send else 180.0
    _chat_permission_cache[chat_id] = (can_send, now + ttl)
    return can_send

def split_and_balance_html(text: str) -> list[str]:
    """
    Split text by double newlines into chunks and ensure HTML tags are properly
    balanced across chunks, so Telegram parser never fails with unclosed/unexpected tags.
    """
    import re
    # Clean up literal "\n"
    text = text.replace("\\n", "\n")
    # Convert HTML break and paragraph tags into newlines
    text = re.sub(r'<\s*br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<\s*hr\s*/?>', '\n\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<\s*/p\s*>', '\n\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<\s*p\s*>', '', text, flags=re.IGNORECASE)
    # Normalize excessive newlines
    text = re.sub(r'\n{3,}', '\n\n', text)

    raw_parts = [p.strip() for p in text.split('\n\n') if p.strip()]
    if not raw_parts:
        return []

    tag_regex = re.compile(r'<\s*(/)?\s*([a-zA-Z0-9_-]+)(?:\s+([^>]*))?>')
    balanced_parts = []
    open_stack = []

    for i, part in enumerate(raw_parts):
        current_chunk = ''
        if open_stack:
            reopen = ''.join([ot for _, ot in open_stack])
            current_chunk = reopen

        current_chunk += part

        for match in tag_regex.finditer(part):
            is_closing, tag_name = match.group(1), match.group(2).lower()
            full_match = match.group(0)
            if tag_name not in TELEGRAM_HTML_TAGS:
                continue
            if is_closing:
                for idx in range(len(open_stack) - 1, -1, -1):
                    if open_stack[idx][0] == tag_name:
                        open_stack.pop(idx)
                        break
            else:
                if not full_match.endswith('/>'):
                    open_stack.append((tag_name, full_match))

        if open_stack and i < len(raw_parts) - 1:
            closing = ''.join([f'</{tn}>' for tn, _ in reversed(open_stack)])
            current_chunk += closing

        balanced_parts.append(current_chunk)

    return balanced_parts

# Simple in-memory cache for sticker sets to prevent Telegram API rate limits
sticker_cache = {}
STICKER_CACHE_TTL = 3600 # 1 hour

# Burst / per-chat single-worker queue structures
BURST_IDLE_SECONDS = 3.0
burst_timers = {}    # chat_id -> last monotonic timestamp
burst_queues = {}    # chat_id -> list of queued item dicts
_chat_workers = {}   # chat_id -> active asyncio.Task

# Generation lock per chat — kept as safety guard around chat processing
generation_locks = {}   # chat_id -> asyncio.Lock

def _get_generation_lock(chat_id: int) -> asyncio.Lock:
    """Return (creating if needed) the asyncio.Lock for a given chat_id."""
    if chat_id not in generation_locks:
        generation_locks[chat_id] = asyncio.Lock()
    return generation_locks[chat_id]

# Initialize the main router
router = Router()
ai_service = get_ai_service()
gatekeeper = get_gatekeeper()
tts_service = get_tts_service()
transcription_service = get_transcription_service()
config = Config()

MAX_EPOCHS = 4
HISTORY_TRIGGER = 150
LIVE_WINDOW = 30

async def trigger_summarization_if_needed(chat_context: ChatContext, gatekeeper):
    """History Optimization: Hierarchical epoch-based summarization.

    Instead of compressing everything into one blob, creates structured "epochs"
    with metadata (time range, participants, topics). Maintains up to MAX_EPOCHS
    epoch summaries plus a live window of recent messages.

    Target context budget: 100k tokens total.
    ~15-20k for system prompt + tools + world memory.
    ~10k for current turn.
    ~70k available for history ≈ 150 live messages + epoch summaries.
    Keep last LIVE_WINDOW messages intact for recent context quality.
    """
    # Separate live messages from epoch entries
    live_messages = [m for m in chat_context.history if not m.get("is_epoch")]
    existing_epochs = [m for m in chat_context.history if m.get("is_epoch")]

    if len(live_messages) <= HISTORY_TRIGGER:
        return

    logger.info(f"History has {len(live_messages)} live messages and {len(existing_epochs)} epochs. Triggering epoch summarization.")

    messages_to_summarize = live_messages[:-LIVE_WINDOW]
    messages_to_keep = live_messages[-LIVE_WINDOW:]

    # Epoch rollup: merge the two oldest epochs if we're at the limit
    if len(existing_epochs) >= MAX_EPOCHS:
        oldest_two = existing_epochs[:2]
        logger.info(f"Merging epochs {oldest_two[0].get('epoch_index', '?')} and {oldest_two[1].get('epoch_index', '?')}")
        merged_text = await gatekeeper.merge_epochs([e["text"] for e in oldest_two])

        merged_epoch = {
            "role": "system",
            "is_epoch": True,
            "epoch_index": oldest_two[0].get("epoch_index", 0),
            "epoch_start_date": oldest_two[0].get("epoch_start_date"),
            "epoch_end_date": oldest_two[1].get("epoch_end_date"),
            "participants": list(set(
                oldest_two[0].get("participants", []) +
                oldest_two[1].get("participants", [])
            )),
            "topics": list(set(
                oldest_two[0].get("topics", []) +
                oldest_two[1].get("topics", [])
            )),
            "message_count": (
                oldest_two[0].get("message_count", 0) +
                oldest_two[1].get("message_count", 0)
            ),
            "text": f"[MERGED CONTEXT EPOCHS]\n{merged_text}"
        }
        existing_epochs = [merged_epoch] + existing_epochs[2:]

    # Generate structured epoch summary
    epoch_summary = await gatekeeper.summarize_history_structured(messages_to_summarize)

    # Determine epoch index
    if existing_epochs:
        next_index = max(e.get("epoch_index", 0) for e in existing_epochs) + 1
    else:
        next_index = 1

    # Extract date range from messages
    first_ts = messages_to_summarize[0].get("timestamp", "?")
    last_ts = messages_to_summarize[-1].get("timestamp", "?")

    today_str = datetime.now(ODESSA_TZ).strftime("%Y-%m-%d")

    # Build the epoch entry
    topics_str = ", ".join(epoch_summary.topics) if epoch_summary.topics else "general conversation"
    new_epoch = {
        "role": "system",
        "is_epoch": True,
        "epoch_index": next_index,
        "epoch_start_date": today_str,
        "epoch_end_date": today_str,
        "participants": epoch_summary.participants or [],
        "topics": epoch_summary.topics or [],
        "message_count": len(messages_to_summarize),
        "text": f"[CONTEXT EPOCH {next_index} | Topics: {topics_str}]\n{epoch_summary.summary}"
    }

    new_history = existing_epochs + [new_epoch] + messages_to_keep
    await chat_context.replace_history(new_history)
    logger.info(f"Created epoch {next_index} from {len(messages_to_summarize)} messages. "
                f"History now: {len(existing_epochs)+1} epochs + {len(messages_to_keep)} live messages.")

async def _refresh_chat_context(db_manager, is_group: bool, ref_message: Message) -> ChatContext:
    """Reload fresh ChatContext from MongoDB so history includes all recent turns."""
    chat = ref_message.chat
    if is_group:
        doc = await db_manager.get_or_create_group(
            telegram_chat_id=chat.id,
            name=chat.title or "Unknown Group",
        )
        return ChatContext(db_manager, chat.id, True, doc)
    user = ref_message.from_user
    doc = await db_manager.get_or_create_user(
        telegram_id=chat.id,
        username=user.username if user else None,
        first_name=user.first_name if user else None,
        last_name=user.last_name if user else None,
    )
    return ChatContext(db_manager, chat.id, False, doc)


def _extract_photo_meta(message: Message) -> tuple[Optional[str], Optional[str]]:
    """Return ('photo', file_id) if the Telegram message carries a photo or image document."""
    if not message:
        return None, None
    if message.photo:
        return "photo", message.photo[-1].file_id
    if message.document and (message.document.mime_type or "").lower().startswith("image/"):
        return "photo", message.document.file_id
    return None, None


async def _handle_chat_batch(chat_id: int, chat_context: ChatContext, items: list[dict]):
    """Process one collected batch of buffered messages for a chat."""
    last_item = items[-1]
    last_message = last_item["message"]
    msg_timestamp = last_item["timestamp"]

    if len(items) == 1:
        combined_text = items[0]["text"]
    else:
        lines = []
        for it in items:
            t = it["text"]
            if not t:
                continue
            mid = it["message"].message_id
            ts = it["timestamp"]
            prefix = f"[MsgID: {mid}] [{ts}] " if ts else f"[MsgID: {mid}] "
            lines.append(f"{prefix}{t}")
        combined_text = "\n".join(lines)

    media_list = [it["media"] for it in items if it.get("media")]

    # Track user activity — resets proactive "awaiting_reply" flag
    try:
        await chat_context._db.mark_chat_activity(chat_id, chat_context.is_group)
    except Exception as e:
        logger.error(f"Failed to mark chat activity: {e}")

    lock = _get_generation_lock(chat_id)
    async with lock:
        if chat_context.is_group:
            if not await can_bot_send_messages(last_message.bot, chat_id):
                logger.info(f"Bot is muted/restricted in chat {chat_id}, skipping generation.")
                for it in items:
                    if it["db_text"]:
                        m_type, m_fid = _extract_photo_meta(it["message"])
                        await chat_context.add_message(
                            "user",
                            it["db_text"],
                            it["message"].message_id,
                            timestamp=it["timestamp"],
                            reactions=None,
                            media_type=m_type,
                            file_id=m_fid,
                        )
                return

        # Gatekeeper check BEFORE saving to history so the batch isn't duplicated
        if chat_context.is_group:
            action = await gatekeeper.decide(combined_text, chat_context)
        else:
            action = GatekeeperAction.RESPOND

        if action == GatekeeperAction.IGNORE:
            for it in items:
                if it["db_text"]:
                    m_type, m_fid = _extract_photo_meta(it["message"])
                    await chat_context.add_message(
                        "user",
                        it["db_text"],
                        it["message"].message_id,
                        timestamp=it["timestamp"],
                        reactions=None,
                        media_type=m_type,
                        file_id=m_fid,
                    )
            return

        async with ChatActionSender.typing(bot=last_message.bot, chat_id=last_message.chat.id):
            # Extract and visually analyze any TikTok links in the batch (or replied-to message)
            try:
                from services.tiktok_service import extract_tiktok_urls, get_tiktok_service
                tk_urls = extract_tiktok_urls(combined_text)
                if last_message.reply_to_message:
                    replied_raw = last_message.reply_to_message.text or last_message.reply_to_message.caption or ""
                    for r_url in extract_tiktok_urls(replied_raw):
                        if r_url not in tk_urls:
                            tk_urls.append(r_url)

                if tk_urls:
                    tiktok_svc = get_tiktok_service()
                    existing_media_bytes = sum(len(m.get("data", b"")) for m in media_list)
                    for tk_url in tk_urls[:2]:
                        tk_res = await tiktok_svc.analyze_url(
                            tk_url,
                            generate_summary=True,
                            transcription_service=transcription_service,
                        )
                        if tk_res:
                            author_name = tk_res.get("author") or "TikTok User"
                            handle = tk_res.get("author_handle")
                            author_label = f"{author_name} (@{handle})" if handle else author_name
                            dur = tk_res.get("duration") or 0
                            dur_str = f"{dur}с | " if dur else ""
                            title_str = f"Описание: \"{tk_res['title']}\"" if tk_res.get("title") else "Без описания"
                            music_str = f" | Музыка: {tk_res['music']}" if tk_res.get("music") else ""
                            desc = tk_res.get("description") or ""
                            tk_block = f"\n\n🎬 [TikTok от {author_label} | {dur_str}{title_str}{music_str}]"
                            if desc:
                                tk_block += f"\n🎬 [Содержание видео/карусели]: {desc}"

                            # Attach raw compressed video / slideshow images directly for Mia's multimodal vision
                            for m_item in tk_res.get("media_items") or []:
                                item_len = len(m_item.get("data", b""))
                                if existing_media_bytes + item_len <= 4.5 * 1024 * 1024:
                                    media_list.append(m_item)
                                    existing_media_bytes += item_len

                            combined_text = (combined_text + tk_block) if combined_text else tk_block.strip()
                            # Save summary block to matching item's db_text so future turns retain context
                            target_item = next((it for it in items if tk_url in (it.get("text") or "")), items[-1])
                            target_item["db_text"] = (
                                (target_item["db_text"] + tk_block) if target_item.get("db_text") else tk_block.strip()
                            )
                        else:
                            combined_text += (
                                f"\n\n[СИСТЕМА: Не удалось загрузить TikTok по ссылке {tk_url} "
                                "(видео может быть удалено, приватным или недоступным). "
                                "НЕ пытайся открывать его через check_url/fetch_web_page/ask_grok — просто естественно скажи, что ролик не открывается.]"
                            )
            except Exception as tk_err:
                logger.error(f"Error processing TikTok URLs in batch: {tk_err}", exc_info=True)

            if last_message.from_user:
                await chat_context._db.get_or_create_user(
                    telegram_id=last_message.from_user.id,
                    username=last_message.from_user.username,
                    first_name=last_message.from_user.first_name,
                    last_name=last_message.from_user.last_name,
                )

            bot_avatar_desc = await AvatarService.get_bot_avatar_description(
                bot=last_message.bot,
                db_manager=chat_context._db,
            )

            avatar_desc = await AvatarService.get_and_describe_avatar(
                bot=last_message.bot,
                user_id=last_message.from_user.id,
                db_manager=chat_context._db,
            )

            current_file_ids = []
            for it in items:
                _, m_fid = _extract_photo_meta(it["message"])
                if m_fid:
                    current_file_ids.append(m_fid)

            chat_title = last_message.chat.title if chat_context.is_group else "Private Chat"
            sender_info = {
                "user_id": last_message.from_user.id,
                "first_name": last_message.from_user.first_name,
                "last_name": last_message.from_user.last_name,
                "username": last_message.from_user.username,
                "language_code": last_message.from_user.language_code,
                "avatar_description": avatar_desc,
                "bot_avatar_description": bot_avatar_desc,
                "bot": last_message.bot,
                "chat_id": last_message.chat.id,
                "chat_title": chat_title,
                "message_id": last_message.message_id,
                "timestamp": msg_timestamp,
                "current_file_ids": current_file_ids,
            }

            pending_ids = []
            for it in items:
                if it["db_text"]:
                    mid = it["message"].message_id
                    m_type, m_fid = _extract_photo_meta(it["message"])
                    await chat_context.add_message(
                        "user",
                        it["db_text"],
                        mid,
                        timestamp=it["timestamp"],
                        reactions=None,
                        pending=True,
                        media_type=m_type,
                        file_id=m_fid,
                    )
                    pending_ids.append(mid)

            response_text, tool_calls = await ai_service.generate_response(
                combined_text, chat_context, media_list, sender_info
            )

            for mid in pending_ids:
                chat_context.confirm_message(mid)

        logger.info(
            f"AI returned: response_text={repr(response_text[:200]) if response_text else 'EMPTY'}, "
            f"tool_calls={len(tool_calls)}"
        )

        db_response_text = ""
        bot_msg_to_save = None
        requested_reply_id = None
        requested_reply_quote = ""

        from core.engine.tool_executor import ToolExecutorService
        db_response_text, bot_msg_to_save, requested_reply_id, requested_reply_quote, response_text = (
            await ToolExecutorService.execute_local_tools(
                last_message, chat_context, tool_calls, response_text
            )
        )

        if response_text:
            import html
            parts = split_and_balance_html(response_text)

            for i, part in enumerate(parts):
                bot_message = None
                try:
                    if requested_reply_id and i == 0:
                        try:
                            if requested_reply_quote:
                                reply_params = ReplyParameters(
                                    message_id=int(requested_reply_id),
                                    quote=requested_reply_quote,
                                )
                            else:
                                reply_params = ReplyParameters(message_id=int(requested_reply_id))

                            bot_message = await last_message.bot.send_message(
                                chat_id=last_message.chat.id,
                                text=part,
                                reply_parameters=reply_params,
                            )
                        except Exception as reply_err:
                            if is_telegram_permission_error(reply_err):
                                logger.error(f"Cannot send message to chat {last_message.chat.id}: {reply_err}")
                                _chat_permission_cache[last_message.chat.id] = (False, time.time() + 180.0)
                                break
                            logger.warning(
                                f"Failed to send with reply_to {requested_reply_id}, falling back to normal reply: {reply_err}"
                            )
                            requested_reply_id = None
                            if chat_context.is_group:
                                bot_message = await last_message.reply(part)
                            else:
                                bot_message = await last_message.answer(part)
                    elif chat_context.is_group and i == 0:
                        bot_message = await last_message.reply(part)
                    else:
                        bot_message = await last_message.answer(part)
                except Exception as e:
                    if is_telegram_permission_error(e):
                        logger.error(f"Cannot send message to chat {last_message.chat.id}: {e}")
                        _chat_permission_cache[last_message.chat.id] = (False, time.time() + 180.0)
                        break

                    logger.warning(f"Failed to send message chunk due to formatting error, retrying safely: {e}")
                    safe_part = html.escape(part)

                    try:
                        if chat_context.is_group and i == 0:
                            bot_message = await last_message.reply(safe_part)
                        else:
                            bot_message = await last_message.answer(safe_part)
                    except Exception as e2:
                        if is_telegram_permission_error(e2):
                            logger.error(f"Cannot send message to chat {last_message.chat.id}: {e2}")
                            _chat_permission_cache[last_message.chat.id] = (False, time.time() + 180.0)
                            break
                        logger.error(f"Failed to send even plain text fallback: {e2}")

                if bot_message:
                    bot_ts = _format_odessa_time(bot_message.date or datetime.now(timezone.utc))
                    await chat_context.add_message("model", part, bot_message.message_id, timestamp=bot_ts)

                if i < len(parts) - 1:
                    try:
                        await last_message.bot.send_chat_action(chat_id=last_message.chat.id, action="typing")
                    except Exception:
                        pass
                    await asyncio.sleep(1.0)

        if db_response_text and bot_msg_to_save:
            bot_ts = _format_odessa_time(getattr(bot_msg_to_save, "date", None) or datetime.now(timezone.utc))
            b_media_type, b_file_id = _extract_photo_meta(bot_msg_to_save)
            await chat_context.add_message(
                "model",
                db_response_text.strip(),
                bot_msg_to_save.message_id,
                timestamp=bot_ts,
                media_type=b_media_type,
                file_id=b_file_id,
            )

        await trigger_summarization_if_needed(chat_context, gatekeeper)


async def _process_chat_buffer(chat_id: int, db_manager, is_group: bool):
    """Single per-chat worker: coalesces incoming bursts and anything arriving mid-generation."""
    try:
        while True:
            while True:
                buf = burst_queues.get(chat_id)
                if not buf:
                    return
                elapsed = time.monotonic() - burst_timers.get(chat_id, 0.0)
                remaining = BURST_IDLE_SECONDS - elapsed
                if remaining <= 0.01:
                    break
                await asyncio.sleep(remaining)

            items = burst_queues.pop(chat_id, [])
            if not items:
                return

            try:
                fresh_context = await _refresh_chat_context(db_manager, is_group, items[-1]["message"])
                await _handle_chat_batch(chat_id, fresh_context, items)
            except Exception as e:
                logger.error(f"Error processing batch for chat {chat_id}: {e}", exc_info=True)
    finally:
        # Clean up worker entry; if a message raced in right after pop, respawn immediately
        current_task = asyncio.current_task()
        if _chat_workers.get(chat_id) is current_task:
            _chat_workers.pop(chat_id, None)
        if burst_queues.get(chat_id) and chat_id not in _chat_workers:
            _chat_workers[chat_id] = asyncio.create_task(_process_chat_buffer(chat_id, db_manager, is_group))


async def _enqueue_bot_turn(message: Message, chat_context: ChatContext, text: str, db_text: str, media: dict = None):
    """Enqueues the message into the per-chat coalescing buffer handled by a single worker."""
    # 0.1 Prepend username and forward info so the bot knows who is talking and if it's a forward
    sender_name = message.from_user.first_name if message.from_user else "Unknown"

    original_sender = None
    if getattr(message, "forward_origin", None):
        origin = message.forward_origin
        if origin.type == "user":
            original_sender = origin.sender_user.first_name
        elif origin.type == "hidden_user":
            original_sender = origin.sender_user_name
        elif origin.type == "chat":
            original_sender = origin.sender_chat.title
        elif origin.type == "channel":
            original_sender = origin.chat.title

    if original_sender:
        if chat_context.is_group:
            prefix_tag = f"[{sender_name} (forwarded from {original_sender})]: "
        else:
            prefix_tag = f"[(Forwarded from {original_sender})]: "
    else:
        prefix_tag = f"[{sender_name}]: " if chat_context.is_group else ""

    if text:
        text = f"{prefix_tag}{text}"
    elif prefix_tag:
        text = prefix_tag.strip()

    if db_text:
        db_text = f"{prefix_tag}{db_text}"
    elif prefix_tag:
        db_text = text

    # 0.2 Enrich text with reply/quote context
    if message.reply_to_message:
        replied_msg = message.reply_to_message
        replied_user = replied_msg.from_user.first_name if replied_msg.from_user else "Unknown"
        if replied_msg.from_user and replied_msg.from_user.id == message.bot.id:
            replied_user = "Mia"

        content = replied_msg.text or replied_msg.caption or f"[{replied_msg.content_type}]"
        if len(content) > 100:
            content = content[:97] + "..."

        if getattr(message, "quote", None):
            quote_text = message.quote.text
            if len(quote_text) > 100:
                quote_text = quote_text[:97] + "..."
            prefix = f"*[В ответ на {replied_user} (цитата: \"{quote_text}\")]*\n"
        else:
            prefix = f"*[В ответ на {replied_user}: \"{content}\"]*\n"

        text = f"{prefix}{text}" if text else prefix.strip()
        if db_text:
            db_text = f"{prefix}{db_text}"
        else:
            db_text = text

    chat_id = message.chat.id
    msg_timestamp = _format_odessa_time(message.date)

    burst_timers[chat_id] = time.monotonic()
    buf = burst_queues.setdefault(chat_id, [])
    buf.append({
        "message": message,
        "text": text,
        "db_text": db_text,
        "media": media,
        "timestamp": msg_timestamp,
    })

    worker = _chat_workers.get(chat_id)
    if worker is None or worker.done():
        _chat_workers[chat_id] = asyncio.create_task(
            _process_chat_buffer(chat_id, chat_context._db, chat_context.is_group)
        )

async def _get_server_ip() -> str:
    """Get the external IP address of the server."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get("https://api.ipify.org")
            return resp.text.strip()
    except Exception:
        return None

@router.message(filters.Command("admin"))
async def admin_command(message: Message, chat_context: ChatContext):
    # Check if the user is the authorized admin
    if message.from_user.id != config.admin_telegram_id:
        return

    token = create_admin_session()
    server_ip = await _get_server_ip()

    if server_ip:
        url = f"http://{server_ip}:{config.admin_port}/?token={token}"
        text = (
            f"🔐 <b>Admin Panel Access</b>\n\n"
            f"Here is your temporary, secure access link:\n\n"
            f'<a href="{url}">{url}</a>'
        )
    else:
        text = (
            f"🔐 <b>Admin Panel Access</b>\n\n"
            f"Could not detect server IP. Open manually:\n\n"
            f"<code>http://&lt;YOUR_SERVER_IP&gt;:{config.admin_port}/?token={token}</code>"
        )
    await message.answer(text, parse_mode="HTML")

@router.message(filters.Command("start", "help"))
async def start_command(message: Message, chat_context: ChatContext):
    # Depending on context, personalize greeting
    name = chat_context.doc.get('first_name', 'User') if not chat_context.is_group else chat_context.doc.get('name', 'Group')
    
    # Detect language
    lang = message.from_user.language_code or 'en'
    
    # Generate a more human-like, persona-driven greeting based on language
    if lang.startswith('ru'):
        if chat_context.is_group:
            text = f"Привет всем в {name}! Я Мия. Буду рада пообщаться, если понадоблюсь. )"
        else:
            text = f"Привет, {name}! Я Мия. Рада познакомиться. Рассказывай, что у тебя интересного, или просто давай поболтаем. )"
    elif lang.startswith('uk'):
        if chat_context.is_group:
            text = f"Привіт усім у {name}! Я Мія. Буду рада поспілкуватися, якщо знадоблюсь. )"
        else:
            text = f"Привіт, {name}! Я Мія. Рада познайомитися. Розповідай, що в тебе цікавого, або просто давай поспілкуємося. )"
    else:
        if chat_context.is_group:
            text = f"Hi everyone in {name}! I'm Mia. I'll be glad to chat if you need me. )"
        else:
            text = f"Hi, {name}! I'm Mia. Nice to meet you. Tell me what's interesting with you, or let's just chat. )"
            
    await message.answer(text)

@router.message(F.text & ~F.text.startswith("/"))
async def handle_text_message(message: Message, chat_context: ChatContext):
    if chat_context.is_disabled or not chat_context.responds_to("text"):
        return
    await _enqueue_bot_turn(message, chat_context, text=message.text, db_text=message.text)

@router.message(F.photo | F.video | F.document | F.voice | F.video_note | F.sticker)
async def handle_media_message(message: Message, chat_context: ChatContext):
    logger.info(f"Entered handle_media_message for update with content_type: {message.content_type}")
        
    media = None
    file_id = None
    file_size = 0
    mime_type = ""
    media_type_name = ""
    
    # Identify media type
    if message.photo:
        # Telegram sends multiple sizes sorted by quality. The last one is the highest quality.
        # Standard photos are heavily compressed by Telegram (usually < 1MB), so it's safe to take the last one.
        best_photo = message.photo[-1]
        
        file_id = best_photo.file_id
        file_size = best_photo.file_size or 0
        mime_type = "image/jpeg"
        media_type_name = "photo"
    elif message.video:
        file_id = message.video.file_id
        file_size = message.video.file_size
        mime_type = message.video.mime_type or "video/mp4"
        media_type_name = "video"
    elif message.voice:
        file_id = message.voice.file_id
        file_size = message.voice.file_size
        mime_type = message.voice.mime_type or "audio/ogg"
        media_type_name = "voice message"
    elif message.video_note:
        file_id = message.video_note.file_id
        file_size = message.video_note.file_size
        mime_type = "video/mp4"
        media_type_name = "video note"
    elif message.document:
        doc_mime = (message.document.mime_type or "").lower()
        doc_name = message.document.file_name or ""
        if doc_mime.startswith("image/"):
            file_id = message.document.file_id
            file_size = message.document.file_size or 0
            mime_type = doc_mime
            media_type_name = "image document"
        elif doc_mime == "application/pdf" or doc_name.lower().endswith(".pdf"):
            file_id = message.document.file_id
            file_size = message.document.file_size or 0
            mime_type = "application/pdf"
            media_type_name = "PDF document"
        else:
            # Unsupported document type — still record filename/caption so Mia doesn't see an empty message
            doc_label = doc_name or doc_mime or str(message.content_type)
            db_text = f"*(User sent an unsupported document: {doc_label})*"
            prompt_text = f"📄 [Файл: {doc_label} — неподдерживаемый формат]"
            if message.caption:
                db_text += f"\nCaption: {message.caption}"
                prompt_text += f"\n{message.caption}"

            await _enqueue_bot_turn(message, chat_context, text=prompt_text, media=None, db_text=db_text)
            return
    elif message.sticker:
        from services.sticker_service import StickerService
        from core.key_manager import get_key_manager

        # Analyze and cache the user's sticker on the fly
        desc = await StickerService.analyze_single_sticker(
            message.bot,
            chat_context._db,
            get_key_manager(),
            message.sticker
        )
        db_text = f"*(Пользователь отправил стикер: {desc})*"

        # Pass to bot logic in case we want it to react immediately to the sticker itself
        # This will also handle adding it to the DB with the correct username prefix
        await _enqueue_bot_turn(message, chat_context, text="", media=None, db_text=db_text)
        return
    else:
        # Ignore unsupported documents for AI analysis
        # But we still record that they sent something in the context
        db_text = f"*(User sent a {message.content_type})*"
        if message.caption:
            db_text += f"\nCaption: {message.caption}"

        await _enqueue_bot_turn(message, chat_context, text="", media=None, db_text=db_text)
        return

    # Process media
    text = ""
    doc_name = message.document.file_name if message.document else ""
    try:
        video_desc = ""
        if mime_type.startswith('image/'):
            media_bytes = await MediaService.process_image(message.bot, file_id, file_size)
            if media_bytes:
                media = {"mime_type": mime_type, "data": media_bytes}
                # Overwrite mime_type to jpeg since we compressed it
                media["mime_type"] = "image/jpeg"
        elif mime_type == "application/pdf":
            media_bytes = await MediaService.process_document(
                message.bot, file_id, file_size, max_size=MediaService.get_max_pdf_size()
            )
            if media_bytes:
                media = {"mime_type": "application/pdf", "data": media_bytes}
        else:
            media_bytes = await MediaService.process_audio_video(message.bot, file_id, file_size)
            if media_bytes:
                if (message.voice or message.video_note or message.video) and transcription_service.is_configured:
                    transcription = await transcription_service.transcribe_audio(media_bytes)
                    if transcription:
                        lang = message.from_user.language_code or 'en'
                        prefix = "🎤 [Голосовое]: " if lang.startswith('ru') else "🎤 [Голосове]: " if lang.startswith('uk') else "🎤 [Voice]: "
                        text = (text + f"\n{prefix}{transcription}").strip()

                if message.voice:
                    # Voice has no visual component for Gemini
                    if not text:
                        text = "🎤 [Пустое голосовое]" # Fallback
                    await _enqueue_bot_turn(message, chat_context, text=text, media=None, db_text=text)
                    return

                # Get visual description for video notes to save in history
                if message.video_note:
                    from services.sticker_service import StickerService
                    from core.key_manager import get_key_manager
                    video_desc = await StickerService.analyze_video_note(message.bot, get_key_manager(), file_id, db=chat_context._db)

                media = {"mime_type": mime_type, "data": media_bytes}

            # If video is too large for Gemini but we can still extract audio
            elif message.video and file_size > MediaService.get_max_media_size() and transcription_service.is_configured:
                logger.info(f"Video too large for Gemini ({file_size} bytes), extracting audio track...")
                audio_bytes = await MediaService.extract_audio_from_video(message.bot, file_id, file_size)
                if audio_bytes:
                    transcription = await transcription_service.transcribe_audio(audio_bytes)
                    if transcription:
                        text = f"[SYSTEM: Пользователь отправил видео, но оно слишком большое и ты не можешь его увидеть. Однако удалось извлечь аудиодорожку. Скажи пользователю что видео ты не увидела, но звук услышала. Вот транскрипция аудио:]\n🎤 [Аудио из видео]: {transcription}"
                        db_text = f"*(Пользователь отправил большое видео. FileID: {file_id}. Извлечена аудиодорожка)*\n🎤 [Аудио]: {transcription}"
                        if message.caption:
                            text += f"\nCaption: {message.caption}"
                            db_text += f"\nCaption: {message.caption}"
                        await _enqueue_bot_turn(message, chat_context, text=text, media=None, db_text=db_text)
                        return
    except Exception as e:
        logger.error(f"Error processing media: {e}")
        media = None
        video_desc = ""

    caption_or_audio = message.caption or text or ""
    if mime_type == "application/pdf":
        pdf_label = f"📄 [PDF: {doc_name}]" if doc_name else "📄 [PDF]"
        text = f"{pdf_label}\n{caption_or_audio}" if caption_or_audio else pdf_label
    else:
        text = caption_or_audio

    max_allowed_bytes = (
        MediaService.get_max_pdf_size()
        if mime_type == "application/pdf"
        else MediaService.get_max_media_size()
    )
    max_mb_label = f"{max_allowed_bytes / (1024 * 1024):.1f}".rstrip("0").rstrip(".")

    if not media:
        # In private chats, notify the user. In group chats, ONLY notify if the bot was explicitly addressed!
        should_notify = not chat_context.is_group or (
            message.caption and any(n in message.caption.lower() for n in ["миа", "мия", "mia", "@miamind_bot"])
        ) or (message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == message.bot.id)

        if file_size > max_allowed_bytes:
            if should_notify:
                text = f"[SYSTEM: The user attempted to send a {media_type_name}, but it was over the {max_mb_label}MB limit. Please inform the user playfully that the file is too large for you to process.]"
                db_text = f"*(User attempted to send a {media_type_name} but it was too large)*"
                await _enqueue_bot_turn(message, chat_context, text=text, media=None, db_text=db_text)
            else:
                logger.info(f"Group media {media_type_name} too large ({file_size} bytes) without bot mention. Silently skipping.")
        elif mime_type == "application/pdf" and should_notify:
            pdf_label = doc_name or "PDF"
            text = f"[SYSTEM: The user sent a PDF ({pdf_label}), but downloading it from Telegram failed. Please let them know it couldn't be loaded.]"
            db_text = f"*(User sent a PDF document ({pdf_label}), but download failed)*"
            await _enqueue_bot_turn(message, chat_context, text=text, media=None, db_text=db_text)
        return

    # How we store this interaction in the DB (text only, to save space!)
    doc_detail = f" ({doc_name})" if mime_type == "application/pdf" and doc_name else ""
    db_text = f"*(User sent a {media_type_name}{doc_detail}. FileID: {file_id}"
    if video_desc:
        db_text += f". Visuals: {video_desc}"
    db_text += ")*"

    if caption_or_audio:
        db_text += f"\nCaption/Audio: {caption_or_audio}"

    await _enqueue_bot_turn(message, chat_context, text=text, media=media, db_text=db_text)

@router.edited_message(F.text)
async def handle_edited_message(message: Message, chat_context: Optional[ChatContext] = None):
    """Handle edited user messages, updating context so Mia sees the edit time and prior text."""
    if not chat_context:
        return
    edit_date = message.edit_date or message.date
    edited_at_str = _format_odessa_time(edit_date)
    sender_name = message.from_user.first_name if message.from_user else "User"
    prefix = f"[{sender_name}]: " if chat_context.is_group else ""
    full_new_text = f"{prefix}{message.text}"
    
    old_text = await chat_context.update_user_message_text(message.message_id, full_new_text, edited_at_str)
    logger.info(f"Handled edited message {message.message_id} in chat {chat_context.id} at {edited_at_str}. Old text: '{old_text}' -> New: '{full_new_text}'")

@router.message_reaction()
async def handle_message_reaction(event: MessageReactionUpdated, chat_context: ChatContext):
    """Handle reaction updates on messages and sync them to history."""
    emojis = []
    for r in event.new_reaction:
        emoji = getattr(r, "emoji", None)
        if emoji:
            emojis.append(emoji)
        else:
            custom_id = getattr(r, "custom_emoji_id", None)
            if custom_id:
                emojis.append("⭐️")
                
    await chat_context.update_message_reactions(event.message_id, emojis if emojis else None)
    logger.debug(f"Updated reactions for message {event.message_id} in chat {chat_context.id}: {emojis}")
