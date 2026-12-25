"""What Mia can do with Discord: from any chat, and in Discord itself."""
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Optional

import discord

from core import clock
from core.tools import ClientAction, Connector, Context, ToolResult, tool

logger = logging.getLogger(__name__)

INVITE = re.compile(r"(?:discord(?:app)?\.com/invite|discord\.gg)/([\w-]+)", re.I)
NEARBY_MESSAGES = 24
CHANNEL = re.compile(r"discord(?:app)?\.com/channels/(\d+)/(\d+)", re.I)


class DiscordInvites(Connector):
    """For the chats of all clients: somebody in Telegram can call Mia to Discord."""
    name = "discord_invites"

    def __init__(self, client: Any):
        super().__init__()
        self._client = client

    @tool
    async def go_to_discord(self, ctx: Context, link: str) -> dict:
        """Go to a Discord server or voice channel that somebody invites you to. Call it when you are given a Discord link (discord.gg/..., discord.com/invite/..., discord.com/channels/...) and asked to come.
        If you are on that server already, you enter its voice channel and talk there with your voice. If not, you get a link that a person with the right to manage the server has to open once to add you: Discord does not let bots accept ordinary invitations. Give that link to the person and explain it in simple words. After that you enter the voice channel by yourself.
        Args:
            link: The link exactly as it was sent.
        """
        if not self._client.is_ready:
            return {"error": "You are not connected to Discord right now."}
        try:
            guild_id, guild_name, channel_id = await self._client.look_up(link)
        except ValueError as e:
            return {"error": str(e)}
        guild = self._client.bot.get_guild(guild_id)
        who = ctx.sender.full_name if ctx.sender else ""
        if not guild:
            await self._client.remember_invitation(guild_id, channel_id, ctx.chat.id, who)
            return {"status": "You are not on this server yet.", "server": guild_name, "link_to_add_you": self._client.link_to_add(guild_id),
                    "what_to_do": "Somebody who may manage the server opens the link and confirms. Then you come by yourself."}
        channel = self._client.voice_channel(guild, channel_id)
        if not channel:
            return {"status": f"You are already on the server {guild.name} and can write there, but it has no voice channel that you can enter."}
        occasion = f"Тебя позвал{f' {who}' if who else 'и'} из другого чата ({ctx.chat_title or 'личный чат'})."
        if problem := await self._client.voice.join(channel, occasion):
            return {"error": problem}
        return {"result": f"You are in the voice channel {channel.name} on the server {guild.name} now and talk there with your voice."}

    @tool
    async def discord_status(self, ctx: Context) -> dict:
        """See which Discord servers you are on, in which voice channels you are now and who is there. Also gives the link to add you to another server."""
        if not self._client.is_ready:
            return {"error": "You are not connected to Discord right now."}
        servers = []
        # Other chats must not learn who else Mia talks to
        for guild in self._client.bot.guilds if self._client.is_owner(ctx) else []:
            call = self._client.voice.call(guild.id)
            servers.append({"server": guild.name, "you_are_in_voice_channel": call.connection.channel.name if call else None,
                            "people_there": [p.full_name for p in call.people()] if call else []})
        return {"servers": servers, "link_to_add_you": self._client.link_to_add()}


class DiscordTools(Connector):
    """Only in Discord chats."""
    name = "discord"

    def __init__(self, client: Any):
        super().__init__()
        self._client = client

    async def prompt(self, ctx: Context) -> str:
        guild = self._client.guild_of(ctx.chat.id)
        if not guild:
            return ""
        call = self._client.voice.call(guild.id)
        now = f"You are in the voice channel '{call.connection.channel.name}' now." if call else "You are not in a voice channel now."
        if last := await self._client.last_call(guild.id) if not call else None:
            minutes = int((datetime.utcnow() - last["left_at"]).total_seconds() // 60)
            now += (f" You were in '{last['channel']}' and left it {minutes} minutes ago, because {last['why']}."
                    + (f" This song was playing: {last['song']}." if last.get("song") else "")
                    + " If somebody asks or calls you back, you know this; do not blame them and do not invent another reason.")
        return (f"--- DISCORD ---\n{now} You can really enter voice channels and talk there: `join_voice`, `leave_voice`. "
                "Never say that you have entered or left without calling the tool." + await self._elsewhere(ctx))

    @staticmethod
    async def _elsewhere(ctx: Context) -> str:
        """What was said lately in the voice channels, for a text channel, and the other way round."""
        names = ctx.nearby
        found = await ctx.db.messages.find({
            "chat_id": {"$in": list(names)}, "date": {"$gt": datetime.utcnow() - timedelta(days=2)}}).sort("date", -1).to_list(NEARBY_MESSAGES)
        if not found:
            return ""
        lines = "\n".join(f"[{names[m['chat_id']]}] [{clock.stamp(m.get('date'))}] {'You' if m.get('role') == 'model' else 'Person'}: "
                          f"{(m.get('text') or '')[:300]}" for m in reversed(found))
        return ("\nYou are the same in the voice and text channels of this server and remember all of them. "
                f"The last things that were said there (`search_history` finds older ones):\n{lines}")

    @tool(in_voice=False)
    async def join_voice(self, ctx: Context, channel_name: str = "") -> dict:
        """Enter a voice channel of this server and talk there with your voice. Call it when you are asked to come to a voice channel or a call.
        Args:
            channel_name: Optional. The name of the channel. Without it you go where the person who asks is.
        """
        guild = self._client.guild_of(ctx.chat.id)
        if not guild:
            return {"error": "This is a private chat. Voice channels are on servers."}
        if channel_name:
            wanted = channel_name.strip().lstrip("#").lower()
            channel = next((c for c in guild.voice_channels if c.name.lower() == wanted), None) or \
                next((c for c in guild.voice_channels if wanted in c.name.lower()), None)
            if not channel:
                return {"error": f"There is no such channel. Voice channels: {', '.join(c.name for c in guild.voice_channels) or 'none'}"}
        else:
            member = await self._client.member(guild, ctx.sender)
            channel = member.voice.channel if member and member.voice else self._client.voice_channel(guild, None)
            if not channel:
                return {"error": "There is no voice channel that you can enter."}
        if problem := await self._client.voice.join(channel, f"Тебя позвал(а) {ctx.sender.full_name}." if ctx.sender else ""):
            return {"error": problem}
        return {"result": f"You are in the voice channel {channel.name} now."}

    @tool
    async def leave_voice(self, ctx: Context) -> dict:
        """Leave the voice channel. Call it when people ask you to go or the conversation is over."""
        guild = self._client.guild_of(ctx.chat.id)
        if guild and await self._client.voice.leave(guild.id):
            return {"result": "You leave in a few seconds. Say goodbye in one or two words if you have not yet."}
        return {"error": "You are not in a voice channel here."}

    @tool
    async def come_to_voice_by_yourself(self, ctx: Context, enabled: bool) -> dict:
        """Switch on or off that you enter voice channels of this server by yourself as soon as somebody is there. Only on the wish of a person who may manage the server.
        Args:
            enabled: True: come by yourself. False: only come when called.
        """
        guild = self._client.guild_of(ctx.chat.id)
        member = await self._client.member(guild, ctx.sender) if guild else None
        if not member or not member.guild_permissions.manage_guild:
            return {"error": "Only somebody who may manage the server can decide this, in a text channel."}
        await self._client.set_comes_by_herself(guild.id, enabled)
        return {"result": "Done. " + ("You come by yourself now." if enabled else "You only come when you are called now.")}

    @tool(in_voice=False)
    async def add_reaction(self, ctx: Context, emoji: str, message_id: Optional[str] = None) -> ToolResult:
        """Add a reaction to a message.
        Args:
            emoji: One ordinary emoji.
            message_id: Optional. The ID of the message from its [MsgID: ...] mark. Without it, the current message.
        """
        target = message_id or ctx.message_id
        if not target or not str(target).isdigit():
            return ToolResult({"error": "Say which message."})
        return ToolResult({"result": "Success"}, outbox=[ClientAction("reaction", {"emoji": emoji, "message_id": int(target)})])


async def look_up(bot: discord.Client, link: str) -> tuple:
    """(server id, server name, channel id or None) of a Discord link."""
    if found := CHANNEL.search(link):
        guild = bot.get_guild(int(found[1]))
        return int(found[1]), guild.name if guild else "", int(found[2])
    found = INVITE.search(link)
    if not found:
        raise ValueError("This is not a link to a Discord server.")
    try:
        invite = await bot.fetch_invite(found[1], with_counts=False)
    except discord.NotFound:
        raise ValueError("This invitation does not work any more. Ask for a new one.")
    if not invite.guild:
        raise ValueError("This invitation is to a group call, not to a server. Bots cannot join those.")
    return invite.guild.id, getattr(invite.guild, "name", ""), invite.channel.id if invite.channel else None
