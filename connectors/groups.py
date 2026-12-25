"""Groups with a common memory. `core/groups.py` checks who may link them."""
from core.tools import Connector, Context, tool

ONLY_GROUPS = {"error": "This works only in a group or on a server, not in a private chat."}


class GroupTools(Connector):
    name = "groups"

    @tool(in_voice=False)
    async def link_group(self, ctx: Context) -> dict:
        """Begin to link this group with another one, so that you share the context of both: a Telegram group with a channel of a Discord server, or two groups of the same kind.
        Call it in the first of the two groups when somebody asks for it. You send that person a code in private; it has to be typed in the other group, where you call `confirm_group_code`.
        """
        if not ctx.chat.is_group or not ctx.groups:
            return ONLY_GROUPS
        if problem := await ctx.groups.request(ctx.chat.id, ctx.chat_title, ctx.sender):
            return {"error": problem}
        return {"result": "The person has a code in the private chat with you now. They or somebody else who manages the other group type it to you there within 15 minutes. "
                          "Say this, and that everybody in both groups can then learn from you what was said in the other one. You do not know the code."}

    @tool(in_voice=False)
    async def confirm_group_code(self, ctx: Context, code: str) -> dict:
        """Link this group with another one, with the code of eight letters and digits that the person who manages this group has just typed here.
        Args:
            code: The code exactly as it was typed. Never guess a code.
        """
        if not ctx.chat.is_group or not ctx.groups:
            return ONLY_GROUPS
        message = ctx.message_id and await ctx.db.messages.find_one({"chat_id": ctx.chat.id, "message_id": ctx.message_id, "role": "user"})
        said = (message or {}).get("text") or ""
        if problem := await ctx.groups.confirm(ctx.chat.id, ctx.chat_title, ctx.sender, code, said):
            return {"error": problem}
        return {"result": f"Linked with: {', '.join(ctx.groups.linked(ctx.chat.id).values())}. From your next answer on you know in both groups what was said in the other one."}

    @tool(in_voice=False)
    async def separate_group(self, ctx: Context) -> dict:
        """Undo the links of this group with others. Only when somebody who manages it asks for it."""
        if not ctx.chat.is_group or not ctx.groups:
            return ONLY_GROUPS
        if problem := await ctx.groups.separate(ctx.chat.id, ctx.sender):
            return {"error": problem}
        return {"result": "Done. This group has its own memory again."}
