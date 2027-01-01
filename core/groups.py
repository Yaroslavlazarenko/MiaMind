"""Groups that belong together, such as a Telegram group and a channel of a Discord server.

Somebody who manages the one group asks for it there and gets a code in private; somebody who manages the other one types
it there. Nothing is merged: every group keeps its history and memory, and both are read together. Links are pairs: a group
that is linked with two others does not show them to each other.
"""
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from core.accounts import place

logger = logging.getLogger(__name__)

CODE_MINUTES = 15
LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # without those that look alike
MAX_TRIES_PER_DAY = 10  # of one person, to ask and to confirm


def _plain(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


class Groups:
    def __init__(self, mia: Any):
        self._mia = mia
        self._links = mia.db.db["group_links"]
        self._requests = mia.db.db["group_requests"]
        self._pairs: Optional[list] = None  # [{chat id: title, chat id: title}]

    async def load(self) -> None:
        if self._pairs is None:
            self._pairs = [dict(zip(p["members"], p["titles"])) for p in await self._links.find({}).to_list(None)]

    def linked(self, chat_id: Any) -> dict:
        return {i: f"{place(i).capitalize()} group {title}" for pair in self._pairs or [] if chat_id in pair
                for i, title in pair.items() if i != chat_id}

    async def has_open_code(self, chat_id: Any, text: str) -> bool:
        """True when text contains an active link code issued for another group."""
        plain = _plain(text)
        if len(plain) < 8:
            return False
        cutoff = datetime.utcnow() - timedelta(minutes=CODE_MINUTES)
        for req in await self._requests.find(
            {"open": True, "chat": {"$ne": chat_id}, "at": {"$gt": cutoff}},
            {"code": 1},
        ).to_list(None):
            code = req.get("code")
            if code and code in plain:
                return True
        return False

    def nearby(self, client: Any, chat_id: Any) -> dict:
        """Everything that may be known in this chat: channels beside it, linked groups, and the open channels beside those.
        A closed channel is known in another group only if exactly this channel was linked."""
        found = dict(client.nearby(chat_id)) if client else {}
        for here in [chat_id, *found]:
            for other, name in self.linked(here).items():
                found.setdefault(other, name)
                if home := self._mia.client_for(other):
                    found = {**home.nearby(other, only_open=True), **found}
        found.pop(chat_id, None)
        return found

    async def _allowed(self, chat_id: Any, sender: Any) -> str:
        """What is in the way, or an empty text."""
        client = self._mia.client_for(chat_id)
        # Without a person there is no private chat either: the id is that of the group then, and a code would be posted there
        if not client or not sender or sender.id == chat_id or not await client.manages(chat_id, sender):
            return ("Only somebody who manages this group may do that: an administrator in Telegram, on Discord a person who may manage the server. "
                    "An administrator who writes anonymously, in the name of the group or of a channel, has to write under their own name for this.")
        now = datetime.utcnow()
        await self._requests.delete_many({"at": {"$lt": now - timedelta(days=1)}})
        if await self._requests.count_documents({"by": sender.id}) >= MAX_TRIES_PER_DAY:
            return "Too many attempts today. Try again tomorrow."
        return ""

    async def request(self, chat_id: Any, title: str, sender: Any) -> str:
        """Send a code for this group to the person who asks. Returns what went wrong, or an empty text."""
        if problem := await self._allowed(chat_id, sender):
            return problem
        code = "".join(secrets.choice(LETTERS) for _ in range(8))
        await self._requests.update_many({"chat": chat_id}, {"$set": {"open": False}})  # older codes stop working
        try:
            await self._mia.client_for(chat_id).notify(sender.id, (
                f"Код, чтобы связать группу «{title}» с другой: {code}\n\n"
                f"Напиши его мне в той, второй группе в течение {CODE_MINUTES} минут. Там это должен сделать тот, кто ей управляет.\n\n"
                "После этого в обеих группах я буду помнить, о чём говорили в другой. Не показывай код посторонним."))
        except Exception as e:
            logger.info(f"Could not send a code for a group: {e!r}")
            return "The code could not be sent to this person in private. They have to write to you in a private chat first, then ask again here."
        await self._requests.insert_one({"_id": uuid.uuid4().hex, "by": sender.id, "chat": chat_id, "title": title, "code": code,
                                         "at": datetime.utcnow(), "open": True})
        return ""

    async def confirm(self, chat_id: Any, title: str, sender: Any, code: str, said: str) -> str:
        """Link this group with the one that the code was made for; `said` is the message of the sender.
        Returns what went wrong, or an empty text."""
        if problem := await self._allowed(chat_id, sender):
            return problem
        code = _plain(code)
        if not code or code not in _plain(said):
            # Otherwise a stranger could write the code of their own group and wait until an administrator says something
            return ("The code has to stand in the last message, written by the person who manages this group. "
                    "If somebody else wrote it, do not use it; if they did it themselves, ask them to send it once more, alone.")
        if (await self._requests.update_many({"code": code, "open": True, "chat": chat_id}, {"$set": {"open": False}})).modified_count:
            return ("This code was made for this very group and had to be typed in the other one. Everybody here has seen it, "
                    "so it does not work any more. Ask for a new one.")
        request = await self._requests.find_one_and_update(
            {"code": code, "open": True, "chat": {"$ne": chat_id}, "at": {"$gt": datetime.utcnow() - timedelta(minutes=CODE_MINUTES)}},
            {"$set": {"open": False}})
        if not request:
            await self._requests.insert_one({"_id": uuid.uuid4().hex, "by": sender.id, "at": datetime.utcnow(), "open": False})
            return "This code is wrong, used or too old."
        await self.load()
        other = request["chat"]
        if other not in self.linked(chat_id):
            await self._links.insert_one({"members": [other, chat_id], "titles": [request["title"], title], "at": datetime.utcnow()})
            self._pairs.append({other: request["title"], chat_id: title})
        logger.info(f"Linked a group of {place(other)} with one of {place(chat_id)}")
        await self._tell(other, f"Теперь эта группа связана с «{title}» ({place(chat_id).capitalize()}): я помню здесь, о чём говорят там, и наоборот. "
                                "Кто управляет группой, может попросить меня это отменить.")
        return ""

    async def separate(self, chat_id: Any, sender: Any) -> str:
        if problem := await self._allowed(chat_id, sender):
            return problem
        await self.load()
        others = self.linked(chat_id)
        if not others:
            return "This group is not linked with another one."
        await self._links.delete_many({"members": chat_id})
        self._pairs = [p for p in self._pairs if chat_id not in p]
        for other in others:
            await self._tell(other, "Эта группа больше не связана с другой: память снова раздельная.")
        return ""

    async def _tell(self, chat_id: Any, text: str) -> None:
        try:
            await self._mia.client_for(chat_id).notify(chat_id, text)
        except Exception as e:
            logger.warning(f"Could not write to a group of {place(chat_id)}: {e!r}")
