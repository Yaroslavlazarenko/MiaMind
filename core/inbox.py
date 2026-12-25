"""Messages that Mia has taken but not answered yet. They are kept in the database, so a restart does not lose them."""
import logging
from dataclasses import asdict
from datetime import datetime
from typing import Any

from core.client import Incoming
from core.llm import Media
from core.tools import Person

logger = logging.getLogger(__name__)

MAX_RESTARTS = 3  # a message that was there at every crash may be the reason for them


class Inbox:
    def __init__(self, db: Any):
        self._saved = db.db["inbox"]

    @staticmethod
    def key(chat_id: Any, message_id: int) -> str:
        return f"{chat_id}:{message_id}"

    async def put(self, client: str, chat_id: Any, is_group: bool, title: str, message: Incoming) -> None:
        try:
            await self._saved.update_one({"_id": self.key(chat_id, message.message_id)}, {
                "$set": {"client": client, "chat_id": chat_id, "is_group": is_group, "title": title, "message": asdict(message)},
                "$setOnInsert": {"at": datetime.utcnow(), "restarts": 0}}, upsert=True)
        except Exception as e:  # it can still be answered, only not after a restart
            logger.critical(f"Could not save message {message.message_id} of chat {chat_id}: {e}")

    async def done(self, chat_id: Any, messages: list) -> None:
        try:
            await self._saved.delete_many({"_id": {"$in": [self.key(chat_id, m.message_id) for m in messages]}})
        except Exception as e:
            logger.error(f"Could not mark messages of chat {chat_id} as answered: {e}")

    async def unfinished(self, clients: list) -> list:
        """What was not answered before the restart, oldest first: (client, chat id, is group, title, message)."""
        found = []
        async for doc in self._saved.find({"client": {"$in": clients}}).sort([("at", 1), ("_id", 1)]):
            if doc["restarts"] >= MAX_RESTARTS:
                logger.critical(f"Giving up on message {doc['_id']}: Mia stopped {MAX_RESTARTS} times without answering it")
                await self._saved.delete_one({"_id": doc["_id"]})
                continue
            await self._saved.update_one({"_id": doc["_id"]}, {"$inc": {"restarts": 1}})
            fields = doc["message"]
            message = Incoming(**{
                **fields, "sender": Person(**fields["sender"]), "media": Media(**fields["media"]) if fields["media"] else None,
                "again": True})
            found.append((doc["client"], doc["chat_id"], doc["is_group"], doc["title"], message))
        return found
