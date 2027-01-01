"""A spoken conversation with a model: sound goes in and out all the time, nobody waits for a whole answer."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator, Union

from core.llm import ToolCall

RATE_IN = 16000   # what the model hears: 16-bit mono PCM
RATE_OUT = 24000  # what the model says: 16-bit mono PCM


@dataclass
class Sound:
    pcm: bytes


@dataclass
class Heard:
    """A piece of what people said, as text."""
    text: str


@dataclass
class Said:
    """A piece of what Mia is saying, as text."""
    text: str


class Interrupted:
    """Somebody started to speak: the rest of the sound must not be played."""


class TurnEnd:
    """Mia has finished speaking."""


Event = Union[Sound, Heard, Said, Interrupted, TurnEnd, ToolCall]


class LiveSession(ABC):
    """One connection. Services end it after some minutes; `core/voice_chat.py` then opens the next one."""

    @abstractmethod
    async def hear(self, pcm: bytes) -> None: ...

    @abstractmethod
    async def begin(self) -> None:
        """Somebody starts to speak. Sound only comes between `begin` and `end`."""

    @abstractmethod
    async def see(self, jpeg: bytes) -> None:
        """A picture between `begin` and `end`. Unlike text it is not answered before the speech is over."""

    @abstractmethod
    async def end(self) -> None:
        """Nobody is speaking any more: now the model may answer."""

    @abstractmethod
    async def tell(self, text: str) -> None:
        """Something Mia should react to that nobody said aloud."""

    @abstractmethod
    async def tool_result(self, call: ToolCall, response: dict) -> None: ...

    @abstractmethod
    def events(self) -> AsyncIterator[Event]:
        """Everything that comes from the model; ends when the connection does."""

    @abstractmethod
    async def close(self) -> None: ...


class LiveModel(ABC):
    @abstractmethod
    async def connect(self, system: str, tools: list, *, auto_vad: bool = False) -> LiveSession: ...
