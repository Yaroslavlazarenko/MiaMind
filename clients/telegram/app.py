"""The Telegram client: connects the bot with Mia's core."""
import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, Optional

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.chat_action import ChatActionSender

from clients.telegram import media
from clients.telegram.avatars import Avatars
from clients.telegram.delivery import Delivery
from clients.telegram.formatting import is_permission_error
from clients.telegram.incoming import Receiver
from clients.telegram.stickers import Stickers
from clients.telegram.tools import TelegramTools
from clients.telegram.updates import Updates
from core.client import Answer, ChatClient, File, NotAllowed
from core.tools import Context

logger = logging.getLogger(__name__)

NOBODY = {1087968824, 136817688, 777000}  # Telegram's own ids for people who write in the name of a group or a channel


class TelegramClient(ChatClient):
    name = "telegram"
    can_deliver = frozenset({"voice", "image", "audio"})
    formatting = (
        "(СТРОГО TELEGRAM HTML)\n"
        "- Используй теги Telegram HTML: <b>жирный заголовок</b>, <i>курсив</i>.\n"
        "- Ссылки на первоисточники делай СТРОГО через тег: <a href=\"URL\">Название источника</a> (никогда не пиши [текст](url) в Markdown!).\n"
        "- Пункты оформляй красиво через эмодзи или маркеры •."
    )

    def __init__(self, config: Any, mia: Any, transcription: Any):
        if not config.bot_token:
            raise ValueError("BOT_TOKEN is not set")
        self.bot = Bot(token=config.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
        self.handle = ""  # @username, known after the start
        self.connectors = [TelegramTools(self.bot)]
        self.stickers = Stickers(self.bot, mia.db, mia.llm)
        self.avatars = Avatars(self.bot, mia.db, mia.llm)
        self._db = mia.db
        self._dispatcher = Dispatcher()
        self._updates = Updates(mia.db)
        self._dispatcher.update.outer_middleware(self._updates)
        self._dispatcher.include_router(Receiver(self, mia, transcription).router)
        self._permissions: dict = {}  # chat id -> (allowed, valid until)
        self._threads: OrderedDict = OrderedDict()  # (chat id, message id) -> forum topic

    async def run(self) -> None:
        self.handle = f"@{(await self.bot.get_me()).username}"
        background = [asyncio.create_task(self.stickers.sync(await self._db.get_system_settings())),
                      asyncio.create_task(self._updates.read_again(self._dispatcher, self.bot))]
        try:
            logger.info(f"Listening to Telegram as {self.handle}")
            await self._dispatcher.start_polling(
                self.bot, handle_signals=False, close_bot_session=False, tasks_shutdown_timeout=2,
                allowed_updates=self._dispatcher.resolve_used_update_types())
        finally:
            for task in background:
                task.cancel()

    async def stop(self) -> None:
        try:
            await self._dispatcher.stop_polling()
        except RuntimeError:
            pass  # it had not started yet, or has ended already

    async def close(self) -> None:
        await self.bot.session.close()

    # --- sending ---

    def remember_thread(self, chat_id: int, message_id: int, thread_id: int) -> None:
        """Answers go to the forum topic that the question came from."""
        self._threads[(chat_id, message_id)] = thread_id
        while len(self._threads) > 1000:
            self._threads.popitem(last=False)

    async def deliver(self, chat: Any, answer: Answer, reply_to: Optional[int] = None):
        try:
            async for message in Delivery(self.bot, chat, self._threads.get((chat.id, reply_to))).run(answer, reply_to):
                yield message
        except NotAllowed:
            self._permissions[chat.id] = (False, time.monotonic() + 180)
            raise

    async def notify(self, chat_id: Any, text: str) -> None:
        await self.bot.send_message(chat_id, text, parse_mode=None)

    async def manages(self, chat_id: Any, person: Any) -> bool:
        if person.id in NOBODY:
            return False
        try:
            return (await self.bot.get_chat_member(chat_id=chat_id, user_id=person.id)).status in ("creator", "administrator")
        except Exception as e:
            logger.warning(f"Could not see who manages a group: {e!r}")
            return False

    async def can_send(self, chat_id: int) -> bool:
        allowed, until = self._permissions.get(chat_id, (True, 0.0))
        if time.monotonic() < until:
            return allowed
        try:
            member = await self.bot.get_chat_member(chat_id=chat_id, user_id=self.bot.id)
            if member.status in ("kicked", "left"):
                allowed = False
            elif member.status == "restricted":
                allowed = bool(getattr(member, "can_send_messages", True))
            elif member.status == "administrator":
                allowed = getattr(member, "can_post_messages", True) is not False
            else:
                permissions = (await self.bot.get_chat(chat_id)).permissions
                allowed = getattr(permissions, "can_send_messages", None) is not False
        except Exception as e:
            allowed = not is_permission_error(e)
        self._permissions[chat_id] = (allowed, time.monotonic() + (60 if allowed else 180))
        return allowed

    @asynccontextmanager
    async def typing(self, chat_id: int):
        async with ChatActionSender.typing(bot=self.bot, chat_id=chat_id):
            yield

    # --- pictures and files ---

    async def profile(self, ctx: Context) -> dict:
        own, avatar = await asyncio.gather(self.avatars.own(), self.avatars.of(ctx.sender.id))
        return {"own_avatar": own, "avatar": avatar}

    async def photo(self, photo_id: str, small: bool = False) -> Optional[bytes]:
        return await (media.small_image if small else media.image)(self.bot, photo_id)

    async def file(self, file_id: str) -> File:
        info = await self.bot.get_file(file_id)
        return File((await self.bot.download_file(info.file_path)).read(), info.file_path or "")

    async def avatar(self, owner_id: Any = None) -> Optional[bytes]:
        if isinstance(owner_id, int) and owner_id < 0:
            chat = await self.bot.get_chat(owner_id)
            photo_id = chat.photo.big_file_id if chat.photo else None
        else:
            found = await self.avatars.latest(owner_id or self.bot.id)
            photo_id = found.file_id if found else None
        return await media.image(self.bot, photo_id) if photo_id else None
