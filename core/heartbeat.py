"""Notices when Mia hangs.

The event loop leaves a sign of life every few seconds. If it stops, a separate thread ends the program and Docker
starts it again. The container's health check (`python -m core.heartbeat`) looks at the same sign from outside.
"""
import asyncio
import faulthandler
import os
import sys
import threading
import time

PATH = "/tmp/mia_heartbeat"
INTERVAL = 15
MAX_AGE = 90       # the health check fails
HUNG_SECONDS = 120  # the program ends itself

_last = time.monotonic()


async def heartbeat_loop():
    global _last
    while True:
        _last = time.monotonic()
        with open(PATH, "w") as f:
            f.write(str(time.time()))
        await asyncio.sleep(INTERVAL)


def start_watchdog() -> None:
    """Also ends a shutdown that does not finish, because the signs of life stop with it."""
    global _last
    _last = time.monotonic()
    threading.Thread(target=_watch, name="watchdog", daemon=True).start()


def _watch() -> None:
    while (silent := time.monotonic() - _last) < HUNG_SECONDS:
        time.sleep(min(INTERVAL, HUNG_SECONDS - silent + 0.01))
    # Not through logging: the thread that hangs may hold its lock
    print(f"Mia has been hanging for {silent:.0f} seconds, ending. This is where:", file=sys.stderr, flush=True)
    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    os._exit(1)


def is_alive() -> bool:
    try:
        return time.time() - os.path.getmtime(PATH) < MAX_AGE
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if is_alive() else 1)
