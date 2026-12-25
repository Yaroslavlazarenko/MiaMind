"""Tells the owner when Mia cannot do her work: collects such errors from the log and sends them in one message,
without repeating itself.

Only `logger.critical` gets here: no answers, a key or limit, the database, a client. A tool that fails once is
`logger.error`: Mia sees that herself and finds another way."""
import asyncio
import hashlib
import logging
import re
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

COLLECT_SECONDS = 20
REPEAT_SECONDS = 6 * 3600  # the same error is not reported again for this long
MAX_LINES = 8
# aiogram repeats failed requests itself, and without Telegram there is no way to tell anybody
IGNORED = {__name__, "aiogram.dispatcher"}
SECRET = re.compile(r"(?i)(bearer\s+|key[=:]\s*|token[=:]\s*|/bot)[^\s&/'\"]+")


class Alerts(logging.Handler):
    def __init__(self, db: Any, send: Callable[[str], Awaitable], secrets: str = ""):
        """`secrets`: any text with keys in it; its long words never appear in a message."""
        super().__init__(logging.CRITICAL)
        self._state, self._send = db.db["status"], send
        self._secrets = sorted(set(re.findall(r"[\w.:-]{16,}", secrets)), key=len, reverse=True)
        self._waiting: dict = {}  # what it is about -> [text, how many times]
        self._told: dict = {}     # what it is about -> when the owner was told

    def emit(self, record: logging.LogRecord) -> None:
        if record.name not in IGNORED:
            self.add(f"{record.name}: {(record.getMessage().splitlines() or [''])[0]}")

    def add(self, text: str) -> None:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        text = SECRET.sub(r"\1***", text)[:350]
        # The same error about another chat or at another time is still the same error
        about = hashlib.sha256(re.sub(r"\w*\d\w*", "#", text).encode()).hexdigest()[:16]
        self._waiting.setdefault(about, [text, 0])[1] += 1

    async def run(self) -> None:
        try:
            self._told = {**((await self._state.find_one({"_id": "alerts"})) or {}).get("told", {}), **self._told}
        except Exception as e:
            logger.error(f"Could not read what was already reported: {e}")
        while True:
            await asyncio.sleep(COLLECT_SECONDS)
            await self.flush()

    async def flush(self) -> None:
        now = time.time()
        self._told = {about: at for about, at in self._told.items() if now - at < REPEAT_SECONDS}
        new = {about: entry for about, entry in self._waiting.items() if about not in self._told}
        self._waiting = {}
        if not new:
            return
        lines = [f"• {text}" + (f" (×{count})" if count > 1 else "") for text, count in list(new.values())[:MAX_LINES]]
        if len(new) > MAX_LINES:
            lines.append(f"…и ещё {len(new) - MAX_LINES}, смотри журнал")
        try:
            await self._send("⚠️ У Мии что-то сломалось\n\n" + "\n".join(lines))
        except Exception as e:
            logger.error(f"Could not tell the owner about errors: {e}")
            self._waiting = {**new, **self._waiting}
            return
        self._told.update(dict.fromkeys(new, now))
        try:
            await self._state.update_one({"_id": "alerts"}, {"$set": {"told": self._told}}, upsert=True)
        except Exception as e:
            logger.error(f"Could not save what was reported: {e}")

    async def started(self) -> None:
        """Note in the log if the last run did not end properly."""
        last = await self._state.find_one_and_update({"_id": "run"}, {"$set": {"stopped": False}}, upsert=True)
        if last and not last.get("stopped"):
            # Only for the log: Mia is back and there is nothing to do. scripts/watch.sh tells if it goes on
            logger.warning("The last run did not end properly: Mia crashed, hung or the server was restarted")

    async def stopped(self) -> None:
        await self._state.update_one({"_id": "run"}, {"$set": {"stopped": True}}, upsert=True)
