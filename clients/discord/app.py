"""The Discord client: text channels, private messages and voice channels, with the same core as everywhere."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Optional

import discord

from clients.discord import tools
from clients.discord.delivery import deliver, file_id
from clients.discord.voice import RESTART, Voice, person
from core import clock
from core.client import Answer, ChatClient, File, Incoming, NotAllowed
from core.llm import Media
from core.pictures import CLOSE, RECENT, shrink
from core.tools import Context

logger = logging.getLogger(__name__)

MB = 1024 * 1024
MAX_MEDIA, MAX_PDF, MAX_PICTURE = int(4.5 * MB), 14 * MB, 25 * MB
INVITATION_HOURS = 48
REJOIN_MINUTES = 30
RIGHTS = discord.Permissions(
    view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True,
    read_message_history=True, add_reactions=True, connect=True, speak=True, use_voice_activation=True)


class Bot(discord.Client):
    """Passes events on to DiscordClient."""

    def __init__(self, client: "DiscordClient"):
        intents = discord.Intents.default()
        intents.message_content = True  # has to be switched on in the Developer Portal as well
        super().__init__(intents=intents)
        self._client = client

    async def on_ready(self) -> None:
        await self._client.on_ready()

    async def on_message(self, message: discord.Message) -> None:
        await self._client.on_message(message)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.content != after.content:
            await self._client.on_edit(after)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._client.on_new_server(guild)

    async def on_voice_state_update(self, member: discord.Member, before: Any, after: Any) -> None:
        await self._client.on_voice_state(member, before, after)

    async def on_error(self, event: str, *args: Any, **kwargs: Any) -> None:
        logger.exception(f"Could not handle {event} from Discord")


class DiscordClient(ChatClient):
    name = "discord"
    can_deliver = frozenset({"voice", "image", "audio", "aloud"})
    formatting = (
        "Discord Markdown: **жирный**, *курсив*, `код`, списки через «- ». Никаких HTML-тегов. "
        "Ссылки пиши так: [название](<URL>). Пиши коротко, как в обычном чате.")

    def __init__(self, config: Any, mia: Any, transcription: Any):
        if not config.discord_token:
            raise ValueError("DISCORD_TOKEN is not set")
        self._token, self._mia, self._speech = config.discord_token, mia, transcription
        self._owner = config.owner_chat.strip()
        self._invitations, self._servers = mia.db.db["discord_invitations"], mia.db.db["discord_servers"]
        self._stopped = asyncio.Event()
        self._connection: Optional[asyncio.Task] = None
        self._rejoined_on_ready = False
        self.handle = ""
        self.bot = Bot(self)
        self.voice = Voice(mia, self)
        self.connectors = [tools.DiscordTools(self)]
        self.everywhere = [tools.DiscordInvites(self)]

    @property
    def is_ready(self) -> bool:
        return self.bot.is_ready()

    async def run(self) -> None:
        """Never ends by itself: trouble with Discord must not stop Mia's other clients."""
        pause = 30
        while not self._stopped.is_set():
            self._connection = asyncio.create_task(self.bot.start(self._token))
            stopped = asyncio.create_task(self._stopped.wait())
            try:
                await asyncio.wait([self._connection, stopped], return_when=asyncio.FIRST_COMPLETED)
                if self._stopped.is_set():  # the connection stays for the last answers, until close()
                    return
                self._connection.result()
            except discord.LoginFailure:
                logger.critical("Discord does not accept DISCORD_TOKEN. Mia goes on without Discord")
                await self._stopped.wait()
            except discord.PrivilegedIntentsRequired:
                logger.critical("Switch on 'Message Content Intent' for the bot in the Discord Developer Portal and restart Mia")
                await self._stopped.wait()
            except Exception as e:
                logger.critical(f"The connection to Discord broke: {e!r}")
            finally:
                stopped.cancel()
            if not self._stopped.is_set():
                try:
                    await asyncio.wait_for(self._stopped.wait(), pause)
                except asyncio.TimeoutError:
                    pause = min(pause * 2, 900)
                    self.bot = Bot(self)

    async def stop(self) -> None:
        self._stopped.set()
        await self.voice.close()

    async def close(self) -> None:
        await self.bot.close()
        if self._connection:
            await asyncio.gather(self._connection, return_exceptions=True)

    async def on_ready(self) -> None:
        self.handle = f"@{self.bot.user.display_name}"
        now = datetime.utcnow()
        rejoin_cutoff = now - timedelta(minutes=REJOIN_MINUTES)
        rejoin_targets = []
        # Calls that nobody has ended: Mia crashed while she was in them. This also comes after a reconnect, when calls go on
        for server in await self._servers.find({"call.channel": {"$exists": True}}).to_list(None):
            call = server.get("call") or {}
            guild_id = server["_id"]
            if self.voice.call(guild_id):
                continue
            was_crashed = call.get("left_at") is None
            was_restarted = call.get("why") == RESTART and call.get("left_at") and call["left_at"] >= rejoin_cutoff
            if was_crashed:
                await self.remember_call(
                    guild_id, call["channel"], RESTART, song=call.get("song"),
                    channel_id=call.get("channel_id"), music=call.get("music"),
                )
            if not self._rejoined_on_ready and (was_crashed or was_restarted):
                rejoin_targets.append((guild_id, call))
        self._rejoined_on_ready = True
        for guild_id, call in rejoin_targets:
            await self._rejoin_call(guild_id, call)
        logger.info(f"Listening to Discord as {self.bot.user} on {len(self.bot.guilds)} server(s)")

    async def _rejoin_call(self, guild_id: int, call: dict) -> None:
        if not self._mia.live or self.voice.call(guild_id):
            return
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        cid = call.get("channel_id")
        channel = guild.get_channel(cid) if cid else None
        if not isinstance(channel, discord.VoiceChannel):
            channel = next((c for c in guild.voice_channels if c.name == call.get("channel")), None)
        if not isinstance(channel, discord.VoiceChannel):
            return
        if not any(not m.bot for m in channel.members):
            return
        logger.info(f"Rejoining voice channel {channel.name} on {guild.name} after restart")
        if problem := await self.voice.join(
            channel,
            "Тебя только что перезагрузили по техническим причинам, и ты сразу вернулась обратно в этот канал.",
            music=call.get("music"),
        ):
            logger.warning(f"Could not rejoin voice channel {channel.name} on {guild.name}: {problem}")

    # --- messages ---

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        group = message.guild is not None
        sender, title = person(message.author), _title(message.channel)
        chat_id = _chat_id(message)
        chat = await self._mia.open_chat(chat_id, group, title, sender)
        if chat.is_disabled or not chat.responds_to("text"):
            return
        text, db_text, media, photo_id = await self._read(message)
        if not db_text:
            return
        intro, replied = await self._introduction(message)
        await self._mia.receive(self, chat_id, group, title, Incoming(
            message_id=message.id, sender=sender, timestamp=clock.stamp(message.created_at), text=f"{intro}{text}".strip(),
            db_text=f"{intro}{db_text}".strip(), media=media, photo_id=photo_id, reply_text=replied))

    async def _introduction(self, message: discord.Message) -> tuple:
        """Who is writing and what is answered: (text before the message, the message that is answered)."""
        quote = replied = ""
        if message.reference and message.reference.message_id:
            original = message.reference.resolved
            if not isinstance(original, discord.Message):
                try:
                    original = await message.channel.fetch_message(message.reference.message_id)
                except discord.HTTPException:
                    original = None
            if original:
                replied = original.clean_content or "[файл]"
                author = "Mia" if original.author.id == self.bot.user.id else original.author.display_name
                quote = f"*[В ответ на {author}: \"{replied if len(replied) <= 100 else replied[:97] + '...'}\"]*\n"
        return quote + (f"[{message.author.display_name}]: " if message.guild else ""), replied

    async def _read(self, message: discord.Message) -> tuple:
        """(text for the model, text for the history, media, id of the picture)"""
        text = message.clean_content.strip()
        if message.stickers:
            text = f"{text}\n*(Пользователь отправил стикер: {', '.join(s.name for s in message.stickers)})*".strip()
        if not message.attachments:
            return text, text, None, None
        file = message.attachments[0]
        kind, known = (file.content_type or "").partition(";")[0], file_id(message, file)
        more = f"\n*(и ещё файлов: {len(message.attachments) - 1}, FileID: " + ", ".join(
            file_id(message, a) for a in message.attachments[1:]) + ")*" if len(message.attachments) > 1 else ""
        limit = MAX_PICTURE if kind.startswith("image/") else MAX_PDF if kind == "application/pdf" else MAX_MEDIA
        record = f"*(User sent {'a photo' if kind.startswith('image/') else f'a file {file.filename}'}. FileID: {known})*\n{text}".strip() + more
        if file.size > limit:
            note = f"[SYSTEM: The file {file.filename} is too large for you to open. Say so playfully.]"
            return f"{note}\n{text}{more}", record, None, None
        try:
            data = await file.read()
        except discord.HTTPException as e:
            logger.warning(f"Could not load a file from Discord: {e}")
            return f"[SYSTEM: The file {file.filename} could not be loaded.]\n{text}{more}", record, None, None
        if kind.startswith("image/"):
            picture = await self._shrink(data, CLOSE, MAX_MEDIA)
            return f"{text}{more}".strip(), record, Media(picture, "image/jpeg") if picture else None, known
        if kind.startswith(("audio/", "video/")):
            speech = await self._speech.transcribe_audio(data) if self._speech.is_configured else None
            said = f"🎤 [Голосовое]: {speech}" if speech else "🎤 [Запись без речи]"
            if kind.startswith("audio/"):
                both = f"{text}\n{said}".strip() + more
                return both, both, None, None
            return f"{text}\n{said}".strip() + more, f"{record}\n{said}", Media(data, kind), None
        if kind == "application/pdf":
            return f"📄 [PDF: {file.filename}]\n{text}{more}", record, Media(data, kind), None
        if kind.startswith("text/") or kind == "application/json":
            return f"📄 [Файл: {file.filename}]\n{data[:20000].decode('utf-8', 'replace')}\n{text}{more}", record, None, None
        return f"📄 [Файл: {file.filename} — неподдерживаемый формат]\n{text}{more}", record, None, None

    @staticmethod
    async def _shrink(data: bytes, forms: tuple, limit: int) -> Optional[bytes]:
        try:
            return await asyncio.to_thread(shrink, data, forms, limit)
        except Exception as e:
            logger.warning(f"Could not read a picture: {e}")
            return None

    async def on_edit(self, message: discord.Message) -> None:
        if message.author.bot or not message.content:
            return
        chat = await self._mia.open_chat(_chat_id(message), message.guild is not None, _title(message.channel), person(message.author))
        intro = f"[{message.author.display_name}]: " if message.guild else ""
        await chat.update_user_message_text(message.id, intro + message.clean_content, clock.stamp(message.edited_at or message.created_at))

    # --- servers and voice channels ---

    async def look_up(self, link: str) -> tuple:
        return await tools.look_up(self.bot, link)

    def link_to_add(self, guild_id: Optional[int] = None) -> str:
        server = {"guild": discord.Object(guild_id), "disable_guild_select": True} if guild_id else {}
        return discord.utils.oauth_url(self.bot.application_id, permissions=RIGHTS, scopes=("bot",), **server)

    def guild_of(self, chat_id: Any) -> Optional[discord.Guild]:
        channel = self.bot.get_channel(_number(chat_id)) if str(chat_id).startswith("discord:") else None
        return getattr(channel, "guild", None)

    def nearby(self, chat_id: Any, only_open: bool = False) -> dict:
        """The voice channels of the server for a text channel, and the text channels for a voice channel.
        A closed channel is only known where the same people come in."""
        here = self.bot.get_channel(_number(chat_id)) if str(chat_id).startswith("discord:") else None
        guild = getattr(here, "guild", None)
        if not guild:
            return {}
        here = getattr(here, "parent", None) or here  # a thread

        def known_here(channel: Any) -> bool:
            rights = channel.permissions_for(guild.default_role)
            is_open = rights.view_channel and (rights.connect or not isinstance(channel, discord.VoiceChannel))
            return is_open or (not only_open and channel.overwrites == here.overwrites)
        voice = isinstance(here, discord.VoiceChannel)
        return {f"discord:{c.id}": f"{'text' if voice else 'voice'} channel {c.name}"
                for c in (guild.text_channels if voice else guild.voice_channels) if known_here(c)}

    def stage(self, chat_id: Any) -> Any:
        guild = self.guild_of(chat_id)
        call = self.voice.call(guild.id) if guild else None
        return call.mouth if call else None

    async def member(self, guild: discord.Guild, sender: Any) -> Optional[discord.Member]:
        """The person as a member of the server."""
        if not sender:
            return None
        user_id = _number(sender.id)
        in_voice = next((m for c in guild.voice_channels for m in c.members if m.id == user_id), None)
        try:
            return in_voice or guild.get_member(user_id) or await guild.fetch_member(user_id)
        except discord.HTTPException:
            return None

    def is_owner(self, ctx: Context) -> bool:
        return bool(self._owner) and str(ctx.chat.id) == self._owner

    def voice_channel(self, guild: discord.Guild, channel_id: Optional[int]) -> Optional[discord.VoiceChannel]:
        """The channel of an invitation; if that is a text channel, the voice channel with the most people."""
        def may_enter(channel: Any) -> bool:
            rights = channel.permissions_for(guild.me)
            return rights.view_channel and rights.connect and rights.speak
        asked = guild.get_channel(channel_id) if channel_id else None
        if isinstance(asked, discord.VoiceChannel):
            return asked
        return max((c for c in guild.voice_channels if may_enter(c)), key=lambda c: sum(not m.bot for m in c.members), default=None)

    async def remember_invitation(self, guild_id: int, channel_id: Optional[int], chat_id: Any, who: str) -> None:
        await self._invitations.replace_one({"_id": guild_id}, {
            "channel_id": channel_id, "chat_id": chat_id, "who": who, "at": datetime.utcnow()}, upsert=True)

    async def on_new_server(self, guild: discord.Guild) -> None:
        logger.info(f"Added to the Discord server {guild.name}")
        invitation = await self._invitations.find_one_and_delete({"_id": guild.id})
        if not invitation or datetime.utcnow() - invitation["at"] > timedelta(hours=INVITATION_HOURS):
            return
        channel = self.voice_channel(guild, invitation["channel_id"])
        occupied = channel and (channel.id == invitation["channel_id"] or any(not m.bot for m in channel.members))
        problem = await self.voice.join(channel, f"Тебя только что добавили на сервер, позвал(а) {invitation['who'] or 'друг'}.") if occupied else ""
        text = f"Я уже на сервере «{guild.name}»" + (f", захожу в голосовой «{channel.name}»)" if occupied and not problem else ". Позови, когда соберётесь в голосовом)")
        other = self._mia.client_for(invitation["chat_id"])
        if other:
            async with self._mia.lock(invitation["chat_id"]):
                await self._mia.send(other, await self._mia.db.get_chat_context(invitation["chat_id"]), Answer(text))

    async def set_comes_by_herself(self, guild_id: int, enabled: bool) -> None:
        await self._servers.update_one({"_id": guild_id}, {"$set": {"comes_by_herself": enabled}}, upsert=True)

    async def remember_call(self, guild_id: int, channel: str, ended: str = "", song: Optional[str] = None,
                            channel_id: Optional[int] = None, music: Optional[dict] = None) -> None:
        """Mia has entered a voice channel or, with a reason, left it."""
        try:
            doc = {"channel": channel, "left_at": datetime.utcnow() if ended else None, "why": ended, "song": song}
            if channel_id is not None:
                doc["channel_id"] = channel_id
            if music is not None:
                doc["music"] = music
            await self._servers.update_one({"_id": guild_id}, {"$set": {"call": doc}}, upsert=True)
        except Exception as e:
            logger.error(f"Could not remember a voice call: {e!r}")

    async def update_call_music(self, guild_id: int, music: Optional[dict]) -> None:
        """Persist current music queue and position while Mia is in the channel."""
        try:
            await self._servers.update_one(
                {"_id": guild_id, "call.left_at": None},
                {"$set": {"call.music": music, "call.song": (f"{music['songs'][0]['performer']} - {music['songs'][0]['title']}".strip(" -") if music and music.get("songs") else None)}},
            )
        except Exception as e:
            logger.debug(f"Could not update live call music: {e!r}")

    async def last_call(self, guild_id: int) -> dict:
        """The last voice call that is over, if it was today."""
        call = (await self._servers.find_one({"_id": guild_id}) or {}).get("call") or {}
        return call if call.get("left_at") and datetime.utcnow() - call["left_at"] < timedelta(days=1) else {}

    async def on_voice_state(self, member: discord.Member, before: Any, after: Any) -> None:
        if member.bot or not after.channel or after.channel == before.channel or self.voice.call(member.guild.id):
            return
        settings = await self._servers.find_one({"_id": member.guild.id}) or {}
        if settings.get("comes_by_herself"):
            await self.voice.join(after.channel, f"Сюда зашёл(зашла) {member.display_name}, и ты решила присоединиться.")

    # --- for the core ---

    async def _channel(self, chat_id: Any) -> Any:
        if not self.is_ready:
            await asyncio.wait_for(self.bot.wait_until_ready(), 30)
        number = _number(chat_id)
        if found := self.bot.get_channel(number):
            return found
        try:
            person_there = self.bot.get_user(number)
            if not person_there:
                try:
                    return await self.bot.fetch_channel(number)
                except discord.NotFound:
                    person_there = await self.bot.fetch_user(number)
            return person_there.dm_channel or await person_there.create_dm()
        except (discord.Forbidden, discord.NotFound) as e:
            raise NotAllowed(str(e))

    async def deliver(self, chat: Any, answer: Answer, reply_to: Optional[int] = None):
        async for message in deliver(await self._channel(chat.id), answer, reply_to):
            yield message

    async def notify(self, chat_id: Any, text: str) -> None:
        await (await self._channel(chat_id)).send(text[:2000])

    async def manages(self, chat_id: Any, person: Any) -> bool:
        guild = self.guild_of(chat_id)
        member = await self.member(guild, person) if guild else None
        return bool(member and member.guild_permissions.manage_guild)

    async def can_send(self, chat_id: Any) -> bool:
        try:
            channel = await self._channel(chat_id)
        except NotAllowed:
            return False
        guild = getattr(channel, "guild", None)
        if not guild:
            return True
        rights = channel.permissions_for(guild.me)
        return rights.send_messages_in_threads if isinstance(channel, discord.Thread) else rights.view_channel and rights.send_messages

    @asynccontextmanager
    async def typing(self, chat_id: Any):
        async with (await self._channel(chat_id)).typing():
            yield

    async def file(self, known: str) -> File:
        channel_id, message_id, attachment_id = (int(n) for n in known.split("-"))
        message = await (await self._channel(channel_id)).fetch_message(message_id)
        attachment = next(a for a in message.attachments if a.id == attachment_id)
        return File(await attachment.read(), attachment.filename)

    async def photo(self, photo_id: str, small: bool = False) -> Optional[bytes]:
        try:
            data = (await self.file(photo_id)).data
        except Exception as e:
            logger.info(f"A picture from Discord is gone: {e!r}")
            return None
        return await self._shrink(data, RECENT if small else CLOSE, 900 * 1024 if small else MAX_MEDIA)

    async def avatar(self, owner_id: Any = None) -> Optional[bytes]:
        user = await self.bot.fetch_user(_number(owner_id)) if owner_id else self.bot.user
        return await user.display_avatar.with_size(512).with_static_format("png").read()


def _number(value: Any) -> int:
    return int(str(value).rpartition(":")[2])


def _chat_id(message: discord.Message) -> str:
    """A private chat has the id of the person, as in Telegram: what is told there stays between the two."""
    return f"discord:{message.channel.id if message.guild else message.author.id}"


def _title(channel: Any) -> str:
    guild = getattr(channel, "guild", None)
    return f"{guild.name} / {channel.name}" if guild else ""
