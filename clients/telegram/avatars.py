"""What people's avatars and Mia's own look like. The model describes each one once, until it changes."""
import logging
from datetime import datetime
from typing import Any, Optional

from aiogram import Bot
from aiogram.types import PhotoSize

from clients.telegram import media
from core.llm import Media

logger = logging.getLogger(__name__)

OWN_FALLBACK = "Реалистичное зеркальное селфи девушки в гранж/альт стиле с темными волосами."
OWN_PROMPT = (
    "Ты — Миа Зарева (Mia Zareva), 22 года, из Одессы. Это ТВОЯ СОБСТВЕННАЯ аватарка профиля в Telegram. "
    "Опиши кратко и естественно от первого лица (что на ней изображено, в каком стиле, как ты выглядишь, прическа, одежда, вайб). "
    "Сделай это в 2-3 предложениях, без формализма, чтобы ты сама всегда помнила, как выглядишь на своей аватарке."
)
PROMPT = (
    "Ты — Мия Zareva (Mia Zareva), 22 года, из Одессы. Ты общаешься с пользователем в Telegram. "
    "Опиши эту аватарку пользователя в 2-3 коротких предложениях. Что на ней изображено, какой стиль, цвета, атмосфера? "
    "Пиши от первого лица (ты — Мия Zareva), как будто ты сама смотришь на неё. "
    "Будь дружелюбной и подмечай интересные детали."
)


class Avatars:
    def __init__(self, bot: Bot, db: Any, llm: Any):
        self._bot = bot
        self._db = db
        self._llm = llm

    async def latest(self, user_id: int) -> Optional[PhotoSize]:
        photos = (await self._bot.get_user_profile_photos(user_id, limit=1)).photos
        return photos[0][-1] if photos else None

    async def _describe(self, photo: PhotoSize, prompt: str) -> str:
        """A description, or an empty string: then the next message tries again."""
        data = await media.image(self._bot, photo.file_id)
        return await self._llm.ask(Media(data, "image/jpeg"), prompt, temperature=0.3) if data else ""

    async def own(self) -> str:
        try:
            photo = await self.latest(self._bot.id)
            if not photo:
                return "У тебя (Мия) пока нет установленной аватарки в профиле."
            settings = await self._db.get_system_settings()
            if settings.get("bot_avatar_file_unique_id") == photo.file_unique_id and settings.get("bot_avatar_description"):
                return settings["bot_avatar_description"]
            description = await self._describe(photo, OWN_PROMPT)
            if description:
                await self._db.update_system_settings({
                    "bot_avatar_file_unique_id": photo.file_unique_id, "bot_avatar_description": description,
                    "bot_avatar_updated_at": datetime.utcnow()})
            return description or OWN_FALLBACK
        except Exception as e:
            logger.error(f"Could not describe Mia's own avatar: {e}")
            return OWN_FALLBACK

    async def of(self, user_id: int) -> str:
        try:
            photo = await self.latest(user_id)
            if not photo:
                return "У пользователя нет аватарки (просто стандартная заглушка Telegram)."
            user = await self._db.users.find_one({"telegram_id": user_id}) or {}
            if user.get("avatar_file_unique_id") == photo.file_unique_id and user.get("avatar_description"):
                return user["avatar_description"]
            settings = await self._db.get_system_settings()
            description = await self._describe(photo, settings.get("avatar_prompt") or PROMPT)
            if description:
                await self._db.users.update_one({"telegram_id": user_id}, {"$set": {
                    "avatar_file_unique_id": photo.file_unique_id, "avatar_description": description,
                    "avatar_last_checked": datetime.utcnow()}})
            return description or "Аватарку не удалось рассмотреть."
        except Exception as e:
            logger.error(f"Could not describe the avatar of {user_id}: {e}")
            return "Не удалось рассмотреть аватарку из-за технической неполадки."
