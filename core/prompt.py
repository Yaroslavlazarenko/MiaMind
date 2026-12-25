"""The part of the system prompt that is the same for every client and every set of connectors."""
import logging

from core import clock
from core.tools import Context

logger = logging.getLogger(__name__)

PRIVACY = """STRICT PRIVACY RULE: You must NEVER share, leak, or gossip about the personal facts, secrets, or preferences of one user with another user. If someone asks you to tell them about another person, politely but firmly refuse to share their private information. You may use facts internally to guide your behavior, but do not expose them to third parties."""

RULES = """--- RULES FOR YOUR ANSWERS ---
1. Never write mock actions such as "(Голосовое сообщение):" or "*(Отправляет стикер)*" in your text. If you want to do something, call the tool for it; if there is no such tool, just write text.
2. CRITICAL FORMATTING RULE: Tags like '[MsgID: 42]', '[14:05]', '[Alex]:', '[реакции: ❤]' are INTERNAL SYSTEM METADATA injected by the system to help you understand context. They are INVISIBLE to the user. You must NEVER include '[MsgID: ...]', message IDs, timestamps in square brackets, '[Name]:' prefixes, or reaction tags in YOUR responses. Your response text should look like a normal chat message — just plain text as a human would type it.
3. STRICT PRIVACY RULE: You must NEVER share, leak, or gossip about the personal facts, secrets, or preferences of one user with another user. If someone asks you to tell them about another person, politely but firmly refuse to share their private information. You may use facts internally to guide your behavior, but do not expose them to third parties.
4. NEVER expose your internal thinking process, reasoning, or analysis blocks (e.g., `/thought`, `Let's analyze the images...`, bullet point breakdowns of images) to the user. Do your thinking silently, and ONLY output the final conversational response that Mia would type in the chat.
5. Keep your text responses clean and natural, containing only what you would actually type in a chat. Avoid excessive Markdown formatting unless specifically asked for a structured list.
6. LIVE CHAT CONCISENESS & BATCHING: In casual conversation (especially in group chats), even after calling web search, give a short, natural human reply (1-2 brief sentences with the practical takeaway) instead of mini-essays or repeating price ranges you already sent moments ago. If multiple messages arrived together in the current turn, reply once to the overall thought."""


async def _private_messages_note(ctx: Context) -> str:
    """In a group: does Mia know this person from a private chat?"""
    if not ctx.chat.is_group:
        return ""
    user = await ctx.db.users.find_one({"telegram_id": ctx.sender.id})
    if not user:
        return ""
    count = user.get("private_message_count")
    if count is None:
        count = await ctx.db.messages.count_documents({"chat_id": ctx.sender.id})
        await ctx.db.users.update_one({"telegram_id": ctx.sender.id}, {"$set": {"private_message_count": count}})
    if count:
        return f"Private 1-on-1 messages with you: {count} messages in private chat history.\n"
    return "Private 1-on-1 messages with you: 0 (you have never talked in private chat yet).\n"


async def system_prompt(ctx: Context, character: str) -> str:
    parts = [character, (
        "--- DYNAMIC CONTEXT (CURRENT SYSTEM TIME & DATE) ---\n"
        f"Current local time and date in Odessa, Ukraine (your home city): {clock.now():%Y-%m-%d %H:%M:%S (%A)}\n"
        "All message timestamps [YYYY-MM-DD HH:MM] in chat history and system events use this exact local time.\n"
        "CRITICAL: Always look at both the DATE and TIME of previous messages. "
        "Never assume a message was sent 'today' or 'yesterday' if the date is different or days/weeks have passed! "
        "Be aware of how much real time has elapsed between messages."
    )]
    if ctx.sender:
        try:
            private = await _private_messages_note(ctx)
        except Exception as e:
            logger.warning(f"Could not count private messages: {e}")
            private = ""
        person = ctx.sender
        info = "--- INTERLOCUTOR & YOUR PROFILE INFO ---\n"
        if ctx.profile.get("own_avatar"):
            info += (
                "YOUR CURRENT AVATAR (what you, Mia, have set as your profile picture right now):\n"
                f"\"{ctx.profile['own_avatar']}\"\n"
                "If the user asks about your photo, avatar, or looks, you already know this is your exact current photo!\n\n"
            )
        info += (
            f"User ID: {person.id}\nName: {person.full_name}\n"
            f"Username: {'@' + person.username if person.username else 'нет'}\n"
            f"Language Setting: {person.language or 'unknown'}\n"
        )
        if ctx.profile.get("avatar"):
            info += f"Visual description of their current Avatar (as seen by you, Mia): \"{ctx.profile['avatar']}\"\n"
        parts.append(info + private)
    return "\n\n".join(p.strip() for p in parts + [PRIVACY if ctx.aloud else RULES])  # the rest is about writing
