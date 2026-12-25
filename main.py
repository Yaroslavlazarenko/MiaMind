"""Puts Mia together: database, model, connectors, core and clients.

  python main.py               the clients from CLIENTS (Telegram by default), with tasks and Mia's own initiative
  python -m clients.console    a chat in the terminal
"""
import asyncio
import logging
import signal
import sys
from typing import Optional

import clients
import connectors
import providers
from core.config import Config
from core.database import DatabaseManager
from core.gatekeeper import Gatekeeper
from core.heartbeat import heartbeat_loop
from core.llm import LIGHT, MAIN, LLM
from core.logger import setup_logging
from core.mia import Mia
from core.proactive import Proactive
from core.scheduler import Scheduler
from core.tools import Toolbox
from core.world_memory import WorldMemory
from providers.transcription import TranscriptionService

logger = logging.getLogger(__name__)


async def run(client_names: Optional[list] = None, background: bool = True) -> int:
    setup_logging(quiet=not background)
    config = Config()
    names = client_names or [n.strip() for n in config.clients.split(",") if n.strip()]
    db = DatabaseManager(uri=config.mongo_uri, db_name=config.mongo_db_name)
    await db.connect()

    llm = LLM(config, db.get_system_settings, providers.create)
    toolbox = Toolbox([])
    gatekeeper = Gatekeeper(llm, toolbox)
    world_memory = WorldMemory(db, gatekeeper)
    transcription = TranscriptionService(config)
    toolbox.connectors = connectors.create(connectors.Services(config, db, llm, transcription, world_memory, gatekeeper))
    mia = Mia(db, llm, toolbox, gatekeeper)
    for name in names:
        mia.add_client(clients.create(name, config, mia, transcription))

    for role in (MAIN, LIGHT):  # say so at once if a key is missing, not with the first message
        try:
            await llm.sees("image/jpeg", role)
        except ValueError as e:
            logger.error(f"The {role} model cannot be used: {e}")

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    scheduler = Scheduler(mia, Proactive(mia, world_memory)) if background else None
    # The container's health check watches the heartbeat
    heartbeat = asyncio.create_task(heartbeat_loop()) if background else None
    running = [asyncio.create_task(c.run(), name=c.name) for c in mia.clients.values()]
    stopping = asyncio.create_task(stop.wait())
    failed = False
    try:
        if scheduler:
            await scheduler.start()
        # A client that ends on its own ends the program, so that Docker can start it again
        await asyncio.wait([*running, stopping], return_when=asyncio.FIRST_COMPLETED)
    finally:
        logger.info("Stopping")
        stopping.cancel()
        if heartbeat:
            heartbeat.cancel()
        if scheduler:
            await scheduler.stop()
        for client in mia.clients.values():
            await client.stop()
        for task in running:
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception as e:
                logger.error(f"Client {task.get_name()} ended with an error: {e!r}")
                failed = True
        await mia.close()
        for client in mia.clients.values():
            await client.close()
        await db.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
