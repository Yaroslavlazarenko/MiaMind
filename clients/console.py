"""Talk to Mia in a terminal: python -m clients.console

The same core and tools as in Telegram, a different client. Scheduled tasks are not run here.
"""
import asyncio
import sys
import threading
import time
from typing import Callable, Iterable, Optional

from core import clock
from core.client import ChatClient, Incoming, Sent
from core.tools import Person


class ConsoleClient(ChatClient):
    name = "console"
    formatting = "Обычный текст без разметки, ссылки пиши полностью."

    def __init__(self, mia, person: str = "me", lines: Optional[Iterable] = None, show: Callable = print):
        self._mia = mia
        self._chat_id = f"{self.name}:{person}"
        self._lines = lines if lines is not None else sys.stdin
        self._show = show
        self._typed: asyncio.Queue = asyncio.Queue()
        self._last_id = int(time.time()) * 100  # so that ids keep growing after a restart

    def _next_id(self) -> int:
        self._last_id += 1
        return self._last_id

    async def run(self) -> None:
        self._show("Пиши Мии, выход: Ctrl+D")
        # Reading blocks, and a daemon thread does not hold up the end of the program
        threading.Thread(target=self._read, args=(asyncio.get_running_loop(),), daemon=True).start()
        while (line := await self._typed.get()) is not None:
            if text := line.strip():
                await self._mia.receive(self, self._chat_id, False, "", Incoming(
                    self._next_id(), Person(self._chat_id, "Гость"), text, text, timestamp=clock.stamp(clock.now())))
        await self._mia.wait(self._chat_id)

    def _read(self, loop: asyncio.AbstractEventLoop) -> None:
        for line in self._lines:
            loop.call_soon_threadsafe(self._typed.put_nowait, line)
        loop.call_soon_threadsafe(self._typed.put_nowait, None)

    async def stop(self) -> None:
        self._typed.put_nowait(None)

    async def deliver(self, chat, answer, reply_to=None):
        if answer.text:
            self._show(f"Мия: {answer.text}")
            yield Sent(self._next_id(), answer.text, clock.stamp(clock.now()))


if __name__ == "__main__":
    from main import run
    sys.exit(asyncio.run(run(["console"], background=False)))
