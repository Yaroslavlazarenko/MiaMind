"""What the core expects from a place where Mia talks to people: Telegram, a website, Discord, a terminal."""
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import re
from typing import Any, AsyncIterator, Optional

from core.llm import Media
from core.tools import Audio, Context, Person


class NotAllowed(Exception):
    """Mia may not write to this chat: she was blocked, removed or muted."""


class NotDelivered(Exception):
    """Nothing reached the chat."""


@dataclass
class Incoming:
    """One message from a person."""
    message_id: int
    sender: Person
    text: str            # for the model now
    db_text: str         # for the history; may name a file instead of describing it
    timestamp: str = ""
    media: Optional[Media] = None
    photo_id: Optional[str] = None  # the client's id of an attached picture
    reply_text: str = ""            # the message this one answers
    again: bool = False             # a restart interrupted the answer; the history may have the message already


@dataclass
class Batch:
    """Messages that arrived together and get one answer."""
    items: list
    text: str = ""
    media: list = field(default_factory=list)


@dataclass
class Answer:
    text: str = ""
    outbox: list = field(default_factory=list)
    failed: bool = False  # the model could not answer; the text is an apology


def _normalize_for_voice_cmp(value: str) -> str:
    return re.sub(r"[^\w]+", " ", (value or "").lower()).strip()


def is_redundant_voice_text(text: str, voice_text: str) -> bool:
    """True if companion text only repeats what was already spoken in a voice note."""
    norm_text = _normalize_for_voice_cmp(text)
    if not norm_text:
        return True
    norm_voice = _normalize_for_voice_cmp(voice_text)
    return bool(norm_voice) and norm_text in norm_voice


@dataclass
class Sent:
    """A message that Mia has sent, for the history."""
    message_id: int
    text: str
    timestamp: str
    photo_id: Optional[str] = None


@dataclass
class File:
    data: bytes
    name: str = ""


class Stage(ABC):
    """A place where Mia can play music aloud, such as a voice channel that she is in."""

    @abstractmethod
    def add(self, song: Audio, at_once: bool = False) -> int:
        """Play a song after the others, or instead of the present one. Returns how many are before it."""

    @abstractmethod
    def listen(self) -> bool:
        """Let the music wait until somebody has repeated what Mia did not understand; it goes on by itself.
        False if that was no use a moment ago."""

    @abstractmethod
    def pause(self) -> None: ...

    @abstractmethod
    def resume(self) -> None: ...

    @abstractmethod
    def skip(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def repeat(self, enabled: bool) -> None: ...

    @abstractmethod
    def volume(self, percent: int) -> None: ...

    @abstractmethod
    def status(self) -> dict:
        """playing, paused, repeat, volume_percent, next"""


class ChatClient(ABC):
    """Chats of one client. Its chat ids are text that starts with its name, such as `discord:42`;
    only Telegram uses bare numbers, because its chats were here first."""
    name: str
    can_deliver: frozenset = frozenset()  # any of "voice", "image", "audio", "aloud"
    connectors: list = []                 # tools for the chats of this client
    everywhere: list = []                 # tools of this client for the chats of all clients
    formatting: str = "Answer in plain text."

    @abstractmethod
    async def run(self) -> None:
        """Receive messages until `stop` is called."""

    async def stop(self) -> None:
        """Take no more messages. Answers that are being written can still be sent."""

    async def close(self) -> None:
        """Release connections."""

    @abstractmethod
    def deliver(self, chat: Any, answer: Answer, reply_to: Optional[int] = None) -> AsyncIterator[Sent]:
        """Send an answer and yield every message as soon as it is out.
        Raises NotAllowed or NotDelivered if nothing could be sent."""

    async def notify(self, chat_id: Any, text: str) -> None:
        """Send a plain service message, for example to the owner. It is not part of the conversation."""
        raise NotDelivered("This client cannot send service messages")

    async def manages(self, chat_id: Any, person: Any) -> bool:
        """Whether this Person may decide things for a group."""
        return False

    async def can_send(self, chat_id: Any) -> bool:
        return True

    @asynccontextmanager
    async def typing(self, chat_id: Any):
        """Show that Mia is writing."""
        yield

    async def profile(self, ctx: Context) -> dict:
        """What Mia sees of the person and of herself: `avatar`, `own_avatar`."""
        return {}

    async def photo(self, photo_id: str, small: bool = False) -> Optional[bytes]:
        """A picture from the chat as JPEG; `small` is enough to remember what was on it."""
        return None

    async def file(self, file_id: str) -> File:
        raise NotDelivered("This client has no files")

    def nearby(self, chat_id: Any, only_open: bool = False) -> dict:
        """Other chats that everybody here may know about, as {chat id: name}: what was said there belongs to this chat too.
        `only_open` leaves out those that are closed for others."""
        return {}

    def stage(self, chat_id: Any) -> Optional[Stage]:
        """Where music for this chat can be heard now. Needs "aloud" in `can_deliver`."""
        return None

    async def avatar(self, owner_id: Any = None) -> Optional[bytes]:
        """The picture of a person or a chat; without an id, Mia's own."""
        return None
