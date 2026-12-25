"""Mia's stickers: a catalog with descriptions made by the model, so that she knows what she sends and receives."""
import asyncio
import logging
from typing import Any, Optional

from aiogram import Bot
from aiogram.types import Sticker
from pydantic import BaseModel, Field

from clients.telegram import media
from core.llm import Media

logger = logging.getLogger(__name__)

BATCH_ITEMS = 12
BATCH_BYTES = int(3.2 * media.MB)
MAX_STICKER_BYTES = int(3.5 * media.MB)
FROM_USERS = "user_discovered"  # the "pack" of stickers that people have sent


class StickerDescription(BaseModel):
    index: int = Field(description="The index of the sticker as provided in the prompt")
    description: str = Field(description="Visual description of the sticker and its emotion. E.g. 'A white cat wearing sunglasses, looking cool.'")


class StickerDescriptions(BaseModel):
    stickers: list[StickerDescription]


def sticker_packs(settings: dict) -> list:
    names = settings.get("sticker_set_names") or settings.get("sticker_set_name") or ""
    return [n.strip() for n in names.split(",") if n.strip()] or ["Animals"]


class Stickers:
    def __init__(self, bot: Bot, db: Any, llm: Any):
        self._bot = bot
        self._db = db
        self._llm = llm

    async def sync(self, settings: dict) -> None:
        """Describe new stickers of the chosen packs and forget packs that are no longer chosen."""
        packs = sticker_packs(settings)
        await self._db.stickers.delete_many({"pack_name": {"$nin": packs + [FROM_USERS]}})
        for name in packs:
            try:
                pack = await self._bot.get_sticker_set(name=name)
                known = {s["_id"] async for s in self._db.stickers.find({}, {"_id": 1})}
                new = [s for s in pack.stickers if s.file_unique_id not in known]
                if new:
                    logger.info(f"Sticker pack {name}: {len(new)} new stickers")
                    await self._describe_all(name, new)
            except Exception as e:
                logger.error(f"Could not read sticker pack {name}: {e}")

    async def describe(self, sticker: Sticker) -> str:
        """What is on a sticker that somebody has sent."""
        known = await self._db.stickers.find_one({"_id": sticker.file_unique_id})
        if known:
            return known.get("description") or f"[{sticker.emoji}] Sticker"
        picture = await self._picture(sticker)
        if not picture:
            return f"[{sticker.emoji}] Sticker"
        try:
            description = await self._llm.ask(
                "Provide a brief 1-sentence visual description of this character/sticker (image or short video) and what emotion they are expressing. "
                "Keep it concise. E.g., 'A white cat wearing sunglasses, looking cool.'", picture, temperature=0.2)
        except Exception as e:
            logger.error(f"Could not describe a sticker: {e}")
            description = ""
        if not description:
            return f"[{sticker.emoji}] Sticker"
        await self._save(sticker, FROM_USERS, description)
        return description

    async def _picture(self, sticker: Sticker) -> Optional[Media]:
        """The sticker itself, or its preview when it is animated in a way that the model cannot watch."""
        if sticker.is_video and await self._llm.sees("video/webm"):
            file_id, mime = sticker.file_id, "video/webm"
        elif sticker.is_animated or sticker.is_video:
            file_id, mime = sticker.thumbnail.file_id if sticker.thumbnail else None, ""
        else:
            file_id, mime = sticker.file_id, ""
        data = await media.download(self._bot, file_id, MAX_STICKER_BYTES) if file_id else None
        if not data:
            return None
        return Media(data, mime or ("image/webp" if data[8:12] == b"WEBP" else "image/jpeg"))

    async def _describe_all(self, pack: str, stickers: list) -> None:
        batch, size = [], 0
        for sticker in stickers:
            picture = await self._picture(sticker)
            if not picture:
                await self._save(sticker, pack, f"[{sticker.emoji}] Sticker (No description available)")
                continue
            if batch and (len(batch) >= BATCH_ITEMS or size + len(picture.data) > BATCH_BYTES):
                await self._describe_batch(pack, batch)
                batch, size = [], 0
                await asyncio.sleep(2.5)  # not too many requests at once
            batch.append((sticker, picture))
            size += len(picture.data)
        if batch:
            await self._describe_batch(pack, batch)

    async def _describe_batch(self, pack: str, batch: list) -> None:
        question: list = [
            "You are a helpful assistant helping a chatbot catalog its stickers. "
            "I will provide a sequence of items (images or short video clips). Before each item, I will provide its 'Sticker Index'. "
            "For each sticker, provide a brief 1-sentence visual description of what the character is doing and what emotion they are expressing. "
            "Return the descriptions in the requested JSON structure."]
        for index, (_, picture) in enumerate(batch):
            question += [f"Sticker Index: {index}", picture]
        result = await self._llm.ask_json(StickerDescriptions, *question, temperature=0.2)
        if not result:  # not saved, so the next start tries again
            logger.error(f"No descriptions for {len(batch)} stickers of pack {pack}")
            return
        for item in result.stickers:
            if 0 <= item.index < len(batch):
                await self._save(batch[item.index][0], pack, item.description)

    async def _save(self, sticker: Sticker, pack: str, description: str) -> None:
        await self._db.stickers.update_one({"_id": sticker.file_unique_id}, {"$set": {
            "file_id": sticker.file_id, "pack_name": pack, "emoji": sticker.emoji, "description": description}}, upsert=True)
