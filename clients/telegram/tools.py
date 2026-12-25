"""Things that only exist in Telegram: reactions, replies to a message, edits, stickers."""
import random
from typing import List, Optional

from clients.telegram.stickers import sticker_packs
from core.tools import ClientAction, Connector, Context, ToolResult, tool


class TelegramTools(Connector):
    name = "telegram"

    def __init__(self, bot):
        super().__init__()
        self._bot = bot

    async def prompt(self, ctx: Context) -> str:
        return (
            "--- TELEGRAM ---\n"
            "If you want to reply to a specific message, use the `reply_to_message` tool silently instead of writing its ID.\n"
            "To send a sticker, you MUST first call `search_stickers(emotion, query)` to browse your catalog and find a `sticker_id`. "
            "Then call `send_specific_sticker(sticker_id)`. Never describe a sticker in your text instead.")

    @tool
    async def add_reaction(self, ctx: Context, emoji: str, message_ids: Optional[List[int]] = None) -> ToolResult:
        """Add a reaction emoji to one or more messages. Available reactions: 👍, 👎, ❤, 🔥, 🥰, 👏, 😁, 🤔, 🤯, 😱, 🤬, 😢, 🎉, 🤩, 🤮, 💩, 🙏, 👌, 🕊, 🤡, 🥱, 🥴, 😍, 🐳, ❤‍🔥, 🌚, 🌭, 💯, 🤣, ⚡, 🍌, 🏆, 💔, 🤨, 😐, 🍓, 🍾, 💋, 🖕, 😈, 😴, 😭, 🤓, 👻, 👨‍💻, 👀, 🎃, 🙈.
        Args:
            emoji: The emoji reaction to add.
            message_ids: A list containing 1 to 10 Telegram message IDs. If not specified, the reaction will be added to the current message.
        """
        targets = message_ids or ([ctx.message_id] if ctx.message_id else [])
        if not targets:
            return ToolResult({"error": "Say which message: there is no current one."})
        return ToolResult({"result": "Success"}, outbox=[ClientAction("reaction", {"emoji": emoji, "message_ids": targets})])

    @tool
    async def reply_to_message(self, ctx: Context, message_id: int, quote: str = "") -> ToolResult:
        """Reply to a specific message by its Telegram message ID. Use this when you want to reference or respond to a particular message from the chat history.
        Args:
            message_id: The Telegram message ID to reply to.
            quote: Optional. A specific text quote from the message to highlight exactly what you are replying to.
        """
        return ToolResult({"result": "Success"}, outbox=[ClientAction("reply", {"message_id": message_id, "quote": quote})])

    @tool
    async def edit_message(self, ctx: Context, message_id: int, new_text: str) -> ToolResult:
        """Отредактировать своё собственное ранее отправленное сообщение в Telegram.
        Используй ЭТОТ ИНСТРУМЕНТ ИСКЛЮЧИТЕЛЬНО для исправления опечаток, ошибок в словах, неверных цифр, сломанного форматирования или случайных оговорок в тексте сообщения.
        СТРОГО ЗАПРЕЩЕНО использовать редактирование для манипуляций, подмены контекста, стирания прошлых слов в спорах или изменения исходного смысла сказанного. Все изменения логируются в истории!
        Args:
            message_id: ID твоего собственного сообщения в Telegram, которое нужно исправить (из метки [MsgID: ...]).
            new_text: Исправленный полный текст сообщения.
        """
        return ToolResult({"result": "Success"}, outbox=[ClientAction("edit", {"message_id": message_id, "text": new_text})])

    @tool
    async def search_stickers(self, ctx: Context, emotion: str, query: str = "") -> dict:
        """Search your sticker catalog to find the exact ID of a sticker to send. Call this when you want to send a sticker but don't know the ID.
        Args:
            emotion: The primary emotion (e.g., 'happy', 'sad', 'angry').
            query: Optional textual description of what you are looking for.
        """
        packs = sticker_packs(await ctx.db.get_system_settings())
        emotion, query = emotion.lower(), query.lower()
        found = []
        async for s in ctx.db.stickers.find({"pack_name": {"$in": packs + ["user_discovered"]}}):
            description, emoji = s.get("description") or "", s.get("emoji") or ""
            if (emotion in description.lower() or emotion in emoji) and query in description.lower():
                found.append({"id": s["_id"], "emoji": emoji, "description": description})
        return {"matches": random.sample(found, min(10, len(found)))}

    @tool
    async def send_specific_sticker(self, ctx: Context, sticker_id: str) -> ToolResult:
        """Send an exact sticker from your catalog. 
        Args:
            sticker_id: The unique ID of the sticker.
        """
        sticker = await ctx.db.stickers.find_one({"_id": sticker_id})
        if not sticker or not sticker.get("file_id"):
            return ToolResult({"error": f"There is no sticker '{sticker_id}'. Find one with search_stickers."})
        return ToolResult({"result": "Success"}, outbox=[ClientAction(
            "sticker", {"file_id": sticker["file_id"], "about": sticker.get("description") or sticker.get("emoji") or ""})])

    @tool
    async def get_group_info(self, ctx: Context) -> dict:
        """Get real-time information about the current group chat, including the total number of members and a list of group administrators. This is only useful in group chats.
        """
        if not ctx.chat.is_group:
            return {"error": "Not a group chat."}
        admins = []
        for a in await self._bot.get_chat_administrators(ctx.chat.id):
            username = f" (@{a.user.username})" if a.user.username else ""
            admins.append(f"{a.user.full_name}{username} ({a.status})")
        return {"group_info": {
            "member_count": await self._bot.get_chat_member_count(ctx.chat.id), "administrators": admins,
            "note": "Telegram bot API does not allow fetching a full list of all regular members. You can only see the total count and the administrators."}}
