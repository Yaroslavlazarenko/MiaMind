"""Shows the container health check that the event loop is alive, without opening a port.

The Dockerfile runs `python -m core.heartbeat`, which fails when the file is older than MAX_AGE seconds.
"""
import asyncio
import os
import sys
import time

PATH = "/tmp/mia_heartbeat"
INTERVAL = 15
MAX_AGE = 90


async def heartbeat_loop():
    while True:
        with open(PATH, "w") as f:
            f.write(str(time.time()))
        await asyncio.sleep(INTERVAL)


def is_alive() -> bool:
    try:
        return time.time() - os.path.getmtime(PATH) < MAX_AGE
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if is_alive() else 1)
