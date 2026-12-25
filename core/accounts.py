"""One person with several accounts: Telegram and Discord, or two of the same kind.

The person asks for it in one private chat, Mia sends a code to the private chat of the other account, and the person
types it where they asked. That shows that both accounts are theirs. Nothing is merged: facts, notes and history stay
with the account they came from and are read together, only in private chats. So accounts can also be separated again.
"""
import hmac
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

logger = logging.getLogger(__name__)

CODE_MINUTES = 15
MAX_ATTEMPTS = 5
MAX_REQUESTS_PER_DAY = 5  # by one person, and to one person


def place(account_id: Any) -> str:
    """The client that an account belongs to."""
    return account_id.partition(":")[0] if isinstance(account_id, str) else "telegram"


class Accounts:
    def __init__(self, mia: Any):
        self._mia = mia
        self._db = mia.db
        self._requests = mia.db.db["link_requests"]

    async def others(self, account_id: Any) -> list:
        """The other accounts of the same person: [(id, client, nickname)]."""
        ids = [i for i in await self._db.accounts_of(account_id) if i != account_id]
        users = {u["telegram_id"]: u for u in await self._db.users.find(
            {"telegram_id": {"$in": ids}}, {"telegram_id": 1, "username": 1, "first_name": 1}).to_list(None)}
        return [(i, place(i), users.get(i, {}).get("username") or users.get(i, {}).get("first_name") or str(i)) for i in ids]

    async def request(self, account_id: Any, nickname: str, where: str) -> str:
        """Send a code to the other account. Returns what went wrong, or an empty text.

        Whether Mia knows the nickname is not told: otherwise anybody could find out who talks with her."""
        now = datetime.utcnow()
        await self._requests.delete_many({"at": {"$lt": now - timedelta(days=1)}})
        if await self._requests.count_documents({"by": account_id}) >= MAX_REQUESTS_PER_DAY:
            return "Too many attempts today. Try again tomorrow."
        target = await self._find(nickname, where, account_id)
        code = f"{secrets.randbelow(10 ** 6):06d}"
        # Older codes stop working
        await self._requests.update_many({"by": account_id}, {"$set": {"open": False}})
        too_often = target is not None and await self._requests.count_documents({"to": target}) >= MAX_REQUESTS_PER_DAY
        if target is not None and target in await self._db.accounts_of(account_id):
            return "These accounts belong together already."
        request = {"_id": uuid.uuid4().hex, "by": account_id, "to": target, "code": code, "at": now, "attempts": 0, "open": False}
        await self._requests.insert_one(request)
        if target is None or too_often:
            logger.info("A link was asked for, but there is nobody to send the code to")
            return ""
        me = await self._db.users.find_one({"telegram_id": account_id}) or {}
        who = me.get("username") or me.get("first_name") or "без имени"
        try:
            await self._mia.client_for(target).notify(target, (
                f"Кто-то с аккаунта «{who}» ({place(account_id).capitalize()}) говорит, что это ты, и хочет общую память со мной.\n\n"
                f"Если это правда ты, напиши мне там этот код: {code}\n\n"
                f"Код действует {CODE_MINUTES} минут. Если это не ты, просто ничего не делай и никому его не показывай: "
                "с ним станет видно то, что ты рассказывал(а) мне лично."))
        except Exception as e:
            logger.warning(f"Could not send a code to {place(target)}: {e!r}")
            return ""
        await self._requests.update_one({"_id": request["_id"]}, {"$set": {"open": True}})
        return ""

    async def _find(self, nickname: str, where: str, account_id: Any) -> Optional[Any]:
        name = re.sub(r"^https?://t\.me/", "", nickname.strip()).lstrip("@").strip()
        if not name or where not in self._mia.clients:
            return None
        found = await self._db.users.find(
            {"username": {"$regex": f"^{re.escape(name)}$", "$options": "i"}}, {"telegram_id": 1}).to_list(20)
        ids = [u["telegram_id"] for u in found if place(u["telegram_id"]) == where and u["telegram_id"] != account_id]
        return ids[0] if len(ids) == 1 else None

    async def confirm(self, account_id: Any, code: str) -> str:
        """Link the accounts if the code is right. Returns what went wrong, or an empty text."""
        request = await self._requests.find_one_and_update(
            {"by": account_id, "open": True, "attempts": {"$lt": MAX_ATTEMPTS},
             "at": {"$gt": datetime.utcnow() - timedelta(minutes=CODE_MINUTES)}},
            {"$inc": {"attempts": 1}})
        if not request:
            return "There is no valid code for this chat. The code has to be typed in the private chat where the link was asked for; ask for a new one."
        if not hmac.compare_digest(re.sub(r"\D", "", code), request["code"]):
            return "The code is wrong."
        await self._requests.update_one({"_id": request["_id"]}, {"$set": {"open": False}})
        await self._db.link_accounts(account_id, request["to"])
        logger.info(f"Linked an account of {place(account_id)} with one of {place(request['to'])}")
        await self._tell(request["to"], "Готово, теперь я знаю, что это тоже ты) Личная память у нас общая. Захочешь разделить — скажи.")
        return ""

    async def separate(self, account_id: Any) -> bool:
        """This account stands alone again. Everybody keeps what was told there."""
        others = [i for i, _, _ in await self.others(account_id)]
        if not others:
            return False
        await self._db.separate_account(account_id)
        for other in others:
            await self._tell(other, f"Аккаунт в {place(account_id).capitalize()} больше не связан с этим: личная память снова раздельная.")
        return True

    async def _tell(self, account_id: Any, text: str) -> None:
        try:
            await self._mia.client_for(account_id).notify(account_id, text)
        except Exception as e:
            logger.warning(f"Could not write to an account of {place(account_id)}: {e!r}")
