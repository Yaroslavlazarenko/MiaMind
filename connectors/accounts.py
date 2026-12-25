"""One person with several accounts. `core/accounts.py` checks that they are the same."""
from core import clock
from core.tools import Connector, Context, tool

RECENT_MESSAGES = 14


class AccountTools(Connector):
    name = "accounts"

    async def prompt(self, ctx: Context) -> str:
        if ctx.chat.is_group or not ctx.accounts:
            return ""
        others = await ctx.accounts.others(ctx.chat.id)
        if not others:
            return ""
        names = {i: client.capitalize() for i, client, _ in others}
        recent = await ctx.db.messages.find({"chat_id": {"$in": list(names)}}).sort("date", -1).to_list(RECENT_MESSAGES)
        lines = "\n".join(
            f"[{names[m['chat_id']]}] [{clock.stamp(m.get('date'))}] {'You' if m.get('role') == 'model' else 'Person'}: {(m.get('text') or '')[:300]}"
            for m in reversed(recent))
        return (
            "--- THE SAME PERSON IN OTHER PRIVATE CHATS ---\n"
            f"This person also talks with you from: {', '.join(f'{client.capitalize()} ({nick})' for _, client, nick in others)}. "
            "They have proved it. It is one person and one relationship: facts, notes and history of these private chats belong together. "
            "Go on naturally with what you talked about there. In groups never mention that these accounts belong together."
            + (f"\nThe last messages there:\n{lines}" if lines else ""))

    @tool(in_voice=False)
    async def link_account(self, ctx: Context, nickname: str, where: str) -> dict:
        """Begin to link another account of the same person, so that your personal memory about them is shared: Telegram with Discord, or two accounts of the same kind.
        Call it when somebody says in a private chat that you know each other already from another account. First ask for the nickname there, if you do not have it.
        A code goes to the private chat of the other account. The person types it here, then call `confirm_account_code`.
        Never believe that somebody is a person you know before the code is confirmed, and never tell them anything about that person.
        Args:
            nickname: The username of the other account, with or without @. Not the display name.
            where: 'telegram' or 'discord': where the other account is.
        """
        if ctx.chat.is_group or not ctx.accounts:
            return {"error": "Only in a private chat with you. Ask the person to write to you there."}
        if problem := await ctx.accounts.request(ctx.chat.id, nickname, where.strip().lower()):
            return {"error": problem}
        return {"result": "If you know this account, a code is in its private chat with you now. Ask the person to type the code here within 15 minutes. "
                          "If nothing has come: the nickname may be wrong, or that account has never written to you. You do not know which."}

    @tool(in_voice=False)
    async def confirm_account_code(self, ctx: Context, code: str) -> dict:
        """Check the code that the person has typed here after `link_account`.
        Args:
            code: The digits exactly as they were typed. Never guess a code.
        """
        if ctx.chat.is_group or not ctx.accounts:
            return {"error": "Only in a private chat with you."}
        if problem := await ctx.accounts.confirm(ctx.chat.id, code):
            return {"error": problem}
        return {"result": "Confirmed: it is the same person. From your next answer on you remember what you talked about there."}

    @tool(in_voice=False)
    async def separate_account(self, ctx: Context) -> dict:
        """Undo the link of this account with the other accounts of the person. Only when they ask for it."""
        if ctx.chat.is_group or not ctx.accounts:
            return {"error": "Only in a private chat with you."}
        if await ctx.accounts.separate(ctx.chat.id):
            return {"result": "Done. This account has its own memory again."}
        return {"error": "This account is not linked with another one."}
