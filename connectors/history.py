"""Looking things up in the full history of a chat, and staying silent when there is nothing to say."""
import logging
from datetime import datetime, timedelta
from typing import Optional

from core import clock
from core.tools import Connector, Context, ToolResult, tool

logger = logging.getLogger(__name__)

NEARBY_MESSAGES = 24


def _line(message: dict, ctx: Context) -> str:
    when = clock.stamp(message.get("date")) or "Unknown"
    chat_id = message.get("chat_id")
    if chat_id == ctx.chat.id:
        mark = f"[MsgID: {message.get('message_id', '?')}]"
    else:  # the message ids of other chats mean nothing here
        mark = f"[{ctx.nearby.get(chat_id) or 'other private chat with this person'}]"
    return f"{mark} [{when}] {message.get('role', 'unknown').upper()}: {message.get('text', '')}"


async def _chats(ctx: Context) -> dict:
    return {"$in": [*await ctx.db.accounts_of(ctx.chat.id), *ctx.nearby]}


class History(Connector):
    name = "history"

    async def prompt(self, ctx: Context) -> str:
        """What was said in the chats that belong to this one (epochs + live window, same as this chat)."""
        names = ctx.nearby
        if not names:
            return ""
        ids = list(names)
        sections: list[str] = []
        loaded_ids: set = set()

        for coll, id_field in ((getattr(ctx.db, "groups", None), "telegram_chat_id"),
                               (getattr(ctx.db, "users", None), "telegram_id")):
            if coll is None:
                continue
            docs = await coll.find({id_field: {"$in": ids}}, {id_field: 1, "history": 1}).to_list(len(ids))
            for doc in docs:
                cid = doc.get(id_field)
                history = doc.get("history") or []
                if cid not in names or not history:
                    continue
                loaded_ids.add(cid)
                label = names[cid]
                chat_lines: list[str] = []
                for entry in history:
                    if entry.get("pending"):
                        continue
                    text = (entry.get("text") or "").strip()
                    if not text:
                        continue
                    if entry.get("is_epoch"):
                        topics = ", ".join(entry.get("topics") or []) or "general"
                        idx = entry.get("epoch_index", "?")
                        chat_lines.append(f"[{label}] [EPOCH #{idx} | Topics: {topics}] {text}")
                    else:
                        when = entry.get("timestamp") or clock.stamp(entry.get("date")) or ""
                        who = "You" if entry.get("role") == "model" else "Person"
                        stamp = f" [{when}]" if when else ""
                        chat_lines.append(f"[{label}]{stamp} {who}: {text}")
                if chat_lines:
                    sections.append("\n".join(chat_lines))

        missing = [cid for cid in ids if cid not in loaded_ids]
        if missing:
            found = await ctx.db.messages.find(
                {"chat_id": {"$in": missing}}
            ).sort("date", -1).to_list(NEARBY_MESSAGES)
            if found:
                sections.append("\n".join(
                    f"[{names[m['chat_id']]}] [{clock.stamp(m.get('date'))}] "
                    f"{'You' if m.get('role') == 'model' else 'Person'}: {(m.get('text') or '')}"
                    for m in reversed(found)
                ))

        if not sections:
            return ""
        lines = "\n\n".join(sections)
        return ("--- CHATS THAT BELONG TO THIS ONE ---\nYou are the same here and in these chats and remember all of them. People there may have other names than here. "
                f"Their history (compacted into epochs when long, just like this chat; `search_history` finds specific older messages):\n{lines}")

    @tool(read_only=True, in_voice=True)
    async def search_history(self, ctx: Context, query: str, limit: int = 10) -> dict:
        """Search the full permanent chat history for specific keywords or phrases.
        Returns matching messages with their message ID [MsgID: ...] and timestamp [YYYY-MM-DD HH:MM].
        Args:
            query: The keyword or phrase to search for.
            limit: The maximum number of messages to return (default 10).
        """
        score = {"$meta": "textScore"}
        found = await ctx.db.messages.find(
            {"chat_id": await _chats(ctx), "$text": {"$search": query}}, {"score": score}
        ).sort([("score", score)]).to_list(max(1, min(limit, 100)))
        return {"matches": [_line(m, ctx) for m in found] or ["No matches found."]}

    @tool(read_only=True)
    async def get_history_by_date(self, ctx: Context, date: str = "", from_start: bool = False,
                                  days_ago: Optional[int] = None, limit: int = 20) -> dict:
        """Retrieve messages from chat history for a specific calendar date (e.g. '2026-05-24'), or from the very beginning of the chat (from_start=True), or by days_ago (0 for today, 1 for yesterday).
        Returns messages with their message ID [MsgID: ...] and timestamp [YYYY-MM-DD HH:MM].
        Args:
            date: Specific date in YYYY-MM-DD format (e.g. '2026-05-24'). Use this when you know or see the date in chat archive stats.
            from_start: If True, fetches the very first messages from the beginning of this chat history.
            days_ago: Number of days ago (0 for today, 1 for yesterday, etc.). Used if date is not specified.
            limit: The maximum number of messages to return (default 20, max 100).
        """
        query: dict = {"chat_id": await _chats(ctx)}
        if not from_start:
            day = clock.now() - timedelta(days=days_ago or 0)
            if date.strip():
                try:
                    day = datetime.strptime(date.strip(), "%Y-%m-%d").replace(tzinfo=clock.HOME)
                except ValueError:
                    return {"error": f"'{date}' is not a date in YYYY-MM-DD format."}
            start, end = clock.day_bounds(day)
            query["date"] = {"$gte": start, "$lt": end}
        # The first messages of the chat, or the last ones of the day; always shown in order
        found = await ctx.db.messages.find(query).sort("date", 1 if from_start else -1).to_list(max(1, min(limit, 100)))
        if not from_start:
            found.reverse()
        return {"history": [_line(m, ctx) for m in found] or ["No history found for this date."]}

    @tool
    async def ignore_message(self, ctx: Context, reason: str) -> ToolResult:
        """Call this tool if you realize you shouldn't respond to this message after all (e.g. you searched history and found nothing, or realized the users are talking to each other and you shouldn't intrude). This will silently cancel your response.
        Args:
            reason: The reason why you are choosing to ignore the message.
        """
        logger.info(f"Mia chose not to answer: {reason}")
        return ToolResult({"result": "Ignored"}, stop=True)
