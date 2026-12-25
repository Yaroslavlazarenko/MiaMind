"""Puts Mia together: database, model, connectors, core and clients.

  python main.py               every client that has a token (or those in CLIENTS), with tasks and Mia's own initiative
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
from core.alerts import Alerts
from core.config import Config
from core.database import DatabaseManager
from core.gatekeeper import Gatekeeper
from core.heartbeat import heartbeat_loop, start_watchdog
from core.live import LiveModel
from core.llm import LIGHT, MAIN, LLM
from core.logger import setup_logging
from core.mia import Mia
from core.diary import Diary
from core.proactive import Proactive
from core.scheduler import Scheduler
from core.tools import Toolbox
from core.world_memory import WorldMemory
from providers.transcription import TranscriptionService

logger = logging.getLogger(__name__)


async def run(client_names: Optional[list] = None, background: bool = True) -> int:
    setup_logging(quiet=not background)
    if background:
        start_watchdog()
    config = Config()
    names = client_names or config.client_names()
    db = DatabaseManager(uri=config.mongo_uri, db_name=config.mongo_db_name)
    await db.connect()

    llm = LLM(config, db.get_system_settings, providers.create)
    toolbox = Toolbox([])
    gatekeeper = Gatekeeper(llm, toolbox)
    world_memory = WorldMemory(db, gatekeeper)
    diary = Diary(db, llm, gatekeeper)
    transcription = TranscriptionService(config)
    toolbox.connectors = connectors.create(connectors.Services(config, db, llm, transcription, world_memory, gatekeeper, diary))
    mia = Mia(db, llm, toolbox, gatekeeper, live=await _live(config, db))
    for name in names:
        mia.add_client(clients.create(name, config, mia, transcription))

    alerts = await _alerts(config, mia) if background else None

    for role in (MAIN, LIGHT):  # say so at once if a key is missing, not with the first message
        try:
            await llm.sees("image/jpeg", role)
        except ValueError as e:
            logger.critical(f"The {role} model cannot be used: {e}")

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    scheduler = Scheduler(mia, Proactive(mia, world_memory, diary), diary) if background else None
    helpers = [asyncio.create_task(heartbeat_loop())] if background else []
    if alerts:
        helpers.append(asyncio.create_task(alerts.run()))
    running = [asyncio.create_task(c.run(), name=c.name) for c in mia.clients.values()]
    stopping = asyncio.create_task(stop.wait())
    failed = False
    try:
        await mia.resume()
        if scheduler:
            await scheduler.start()
        # A client that ends on its own ends the program, so that Docker can start it again
        await asyncio.wait([*running, stopping], return_when=asyncio.FIRST_COMPLETED)
    finally:
        logger.info("Stopping")
        stopping.cancel()
        for helper in helpers:
            helper.cancel()
        if scheduler:
            await scheduler.stop()
        for client in mia.clients.values():
            await client.stop()
        for task in running:
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception as e:
                logger.critical(f"Client {task.get_name()} ended with an error: {e!r}")
                failed = True
        await mia.close()
        if alerts:
            await _say_goodbye(alerts, failed)
        for client in mia.clients.values():
            await client.close()
        await db.close()
    return 1 if failed else 0


async def _live(config: Config, db: DatabaseManager) -> Optional[LiveModel]:
    """The model for voice channels; needs a Gemini key, whichever model writes in chats."""
    settings = await db.get_system_settings()
    key = settings.get("gemini_api_key") or next(iter(config.get_all_api_keys()), "")
    if not key:
        return None
    from providers.live import GeminiLive
    return GeminiLive(key, settings.get("gemini_base_url") or config.gemini_base_url, config.live_model, config.live_voice)


async def _alerts(config: Config, mia: Mia) -> Optional[Alerts]:
    """Errors from the log go to the owner, if there is one."""
    chat_id = config.owner_chat.strip()
    if not chat_id:
        logger.warning("OWNER_CHAT is not set: nobody will be told about errors")
        return None
    chat_id = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
    client = mia.client_for(chat_id)
    if not client:
        logger.warning("The client of OWNER_CHAT is not running: nobody will be told about errors")
        return None
    settings = await mia.db.get_system_settings()
    secrets = [str(v) for k, v in [*config.model_dump().items(), *settings.items()] if any(w in k for w in ("key", "token", "mcp"))]
    alerts = Alerts(mia.db, lambda text: client.notify(chat_id, text), " ".join(secrets))
    logging.getLogger().addHandler(alerts)
    await alerts.started()
    return alerts


async def _say_goodbye(alerts: Alerts, failed: bool) -> None:
    logging.getLogger().removeHandler(alerts)
    try:
        await asyncio.wait_for(alerts.flush(), timeout=3)
        if not failed:
            await alerts.stopped()
    except Exception as e:
        logger.error(f"Could not finish the reports: {e}")


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
