"""Messages from Telegram that are still being read: downloaded, transcribed.

Telegram forgets a message as soon as Mia has fetched it, so until the core has it, it is kept in the database.
"""
import logging
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.types import Update

from core.inbox import MAX_RESTARTS

logger = logging.getLogger(__name__)


class Updates(BaseMiddleware):
    def __init__(self, db: Any):
        self._saved = db.db["telegram_updates"]

    async def __call__(self, handler: Any, update: Update, data: dict) -> Any:
        if not update.message:
            return await handler(update, data)
        try:
            await self._saved.update_one({"_id": update.update_id}, {
                "$set": {"update": update.model_dump_json(exclude_unset=True)}, "$setOnInsert": {"restarts": 0}}, upsert=True)
        except Exception as e:
            logger.error(f"Could not save a message from Telegram: {e}")
        try:
            result = await handler(update, data)
        except Exception:  # not when Mia is stopped: then the message is read again after the start
            await self._forget(update.update_id)
            raise
        await self._forget(update.update_id)
        return result

    async def _forget(self, update_id: int) -> None:
        try:
            await self._saved.delete_one({"_id": update_id})
        except Exception as e:
            logger.error(f"Could not remove a message that has been read: {e}")

    async def read_again(self, dispatcher: Dispatcher, bot: Bot) -> None:
        """Read what was interrupted by a restart."""
        for doc in await self._saved.find().sort("_id", 1).to_list(None):
            if doc["restarts"] >= MAX_RESTARTS:
                logger.error(f"Giving up on a message from Telegram: Mia stopped {MAX_RESTARTS} times while reading it")
                await self._forget(doc["_id"])
                continue
            await self._saved.update_one({"_id": doc["_id"]}, {"$inc": {"restarts": 1}})
            try:
                await dispatcher.feed_update(bot, Update.model_validate_json(doc["update"], context={"bot": bot}))
            except Exception as e:
                logger.error(f"Could not read a message again: {e}")
                await self._forget(doc["_id"])
