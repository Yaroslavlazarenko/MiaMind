"""Mia's tools. Each connector is a set of tools that belong together; the core only sees the list.

To add one, write a module with a `Connector` (see `core/tools.py`) and add it to FACTORIES.
CONNECTORS in `.env` limits the list; by default everything that is configured is on.
"""
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class Services:
    """What connectors may use."""
    config: Any
    db: Any
    llm: Any
    transcription: Any
    world_memory: Any
    gatekeeper: Any
    diary: Any


def _memory(s):
    from connectors.memory import Memory
    return Memory(s.gatekeeper)


def _groups(s):
    from connectors.groups import GroupTools
    return GroupTools()


def _accounts(s):
    from connectors.accounts import AccountTools
    return AccountTools()


def _research(s):
    from connectors.research import Research
    return Research(s.world_memory)


def _diary(s):
    from connectors.diary import DiaryPages
    return DiaryPages(s.diary)


def _tasks(s):
    from connectors.tasks import Tasks
    return Tasks()


def _background(s):
    from connectors.background import Background
    return Background()


def _history(s):
    from connectors.history import History
    return History()


def _media(s):
    from connectors.media import MediaTools
    return MediaTools()


def _voice(s):
    from connectors.voice import Voices
    return Voices(s.config)


def _images(s):
    from connectors.images import Images
    return Images(s.config)


def _music(s):
    from connectors.music import Music
    return Music()


def _jukebox(s):
    from connectors.music.aloud import Jukebox
    return Jukebox()


def _tiktok(s):
    from connectors.tiktok import TikTok
    return TikTok(s.llm, s.transcription)


def _telegram_search(s):
    from connectors.telegram_search import TelegramSearch
    return TelegramSearch(s.config)


def _mcp(s):
    from connectors.mcp import MCP
    return MCP(s.config, s.db)


# The order is the order in the prompt; when two tools share a name, the first one wins
FACTORIES = {"memory": _memory, "accounts": _accounts, "groups": _groups, "research": _research, "diary": _diary, "tasks": _tasks, "background": _background, "history": _history, "media": _media,
             "voice": _voice, "images": _images, "music": _music, "jukebox": _jukebox, "tiktok": _tiktok, "telegram_search": _telegram_search, "mcp": _mcp}


def create(services: Services) -> list:
    wanted = [n.strip() for n in services.config.connectors.split(",") if n.strip()] or list(FACTORIES)
    unknown = set(wanted) - set(FACTORIES)
    if unknown:
        raise ValueError(f"Unknown connectors: {', '.join(sorted(unknown))}. Known: {', '.join(FACTORIES)}")
    connectors = []
    for name in wanted:
        try:
            connectors.append(FACTORIES[name](services))
        except Exception as e:  # a missing key or library switches off one connector, not Mia
            logger.warning(f"Connector {name} is off: {e}")
    logger.info(f"Connectors: {', '.join(c.name for c in connectors)}")
    return connectors
