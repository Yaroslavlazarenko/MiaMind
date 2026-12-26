"""Is Mia spoken to, and has the person finished? A second live session listens beside the one that talks.

The model that talks answers everything: half a sentence, a cough, what people say to each other or on the phone. This one never answers anybody: it only thinks
aloud, nobody hears it, and its thought after each speech says what that was.
"""
import asyncio
import logging
from typing import Any, Optional

from core.live import LiveModel, LiveSession, Said

logger = logging.getLogger(__name__)

THOUGHT_SECONDS = 2.5  # nearly always it takes less than one
MAX_SILENT = 3       # times without a thought, then the session is replaced

TASK = """You are the attention of Mia, a companion who sits with people in a voice channel. You are not Mia. Nobody hears you, you only think aloud, and you never answer people. A card before every speech shows who speaks, who is there, what Mia has said just before, if anything, and which music is playing.
After every speech you have exactly one of three thoughts and say nothing else:

"не закончил" - the person has stopped in the middle and will go on: the sentence breaks off, they look for a word or hesitate: "Мия, а включи мне...", "я вот думаю, что завтра...", "как называется этот, ну...". This comes first, also when the speech is for Mia.

"к Мие" - the speech is complete and said to Mia:
- They say her name (Мия, Mia), also the name alone.
- They answer what Mia has said just before, take it up or want more of the same, without the name of another person.
- They ask for what only Mia does here: play, change, stop, turn down or turn up music, look something up, tell a story. While music is playing, short words like "стоп", "дальше", "тише", "потише", "громче", "погромче" are for her.
- They end a sentence for Mia that they had not finished before.
- Only one person is there with Mia: then questions, stories and remarks about their day are for her, also without her name.

"мимо" - it is not for Mia:
- People speak with each other. A question without a name is to the person who spoke before. They call another person by name or speak about Mia as "she".
- Somebody is on the phone or speaks with somebody in the room: "алло", "да, мам", "сейчас скину тебе файл".
- Somebody mutters to themselves, looks for something, swears at a thing, reads aloud or sings along.
- A cough, a laugh, a sigh, a noise, "хм", "угу" out of nowhere."""

YES, NO, MORE = "yes", "no", "more"
_SUPERSEDED = "superseded"
THOUGHTS = {"не законч": MORE, "мимо": NO, "к ми": YES}


class Attention:
    def __init__(self, model: LiveModel):
        self._model = model
        self._session: Optional[LiveSession] = None
        self._thought: Optional[asyncio.Future] = None  # about the last speech; None if it was not heard from its beginning
        self._text = ""
        self._ended = False
        self._silent = 0

    async def run(self) -> None:
        """Listen until cancelled. While there is no connection, nothing is decided."""
        failures = 0
        while True:
            try:
                session = await self._model.connect(TASK, [])
                try:
                    self._session, self._silent = session, 0
                    async for event in session.events():
                        failures = 0
                        if isinstance(event, Said):
                            self._think(event.text)
                finally:
                    self._forget()
                    await session.close()
            except Exception as e:
                logger.warning(f"The attention in a voice channel broke: {e!r}")
            failures += 1
            await asyncio.sleep(min(60, 2 ** failures))

    def _forget(self) -> None:
        self._session = None
        if self._thought and not self._thought.done():
            self._thought.set_result(None)
        self._thought = None

    def _think(self, text: str) -> None:
        if not self._ended or not self._thought or self._thought.done():
            return  # late thoughts about an earlier speech
        self._text += text.lower()
        for words, verdict in THOUGHTS.items():
            if words in self._text:
                self._thought.set_result(verdict)
                return

    async def _do(self, action: Any, *args: Any) -> None:
        try:
            await getattr(self._session, action)(*args)
        except Exception as e:  # the one who talks must not suffer from it
            logger.info(f"The attention does not hear any more: {e!r}")
            self._forget()

    async def begin(self, card: bytes) -> None:
        old = self._thought
        if self._session:
            self._thought, self._text, self._ended = asyncio.get_running_loop().create_future(), "", False
            if old and not old.done():
                old.set_result(_SUPERSEDED)  # superseded by a new turn: verdict() will follow the new thought
            await self._do("begin")
        elif old and not old.done():
            old.set_result(None)
        if self._session:
            await self._do("see", card)

    async def hear(self, pcm: bytes) -> None:
        if self._session and self._thought:
            await self._do("hear", pcm)

    async def end(self) -> None:
        if self._session and self._thought:
            self._ended = True
            await self._do("end")

    async def verdict(self) -> Optional[str]:
        """YES if the last speech was for Mia, NO, or MORE if it is not finished. None if nobody has listened."""
        for _ in range(4):
            thought = self._thought
            if not thought:
                return None
            try:
                verdict = await asyncio.wait_for(asyncio.shield(thought), THOUGHT_SECONDS)
            except asyncio.TimeoutError:
                self._silent += 1
                if self._silent >= MAX_SILENT and self._session:
                    logger.warning("The attention in a voice channel has no thoughts, opening a new one")
                    session = self._session
                    self._forget()
                    await session.close()
                return NO
            if verdict == _SUPERSEDED:
                if self._thought is not thought and self._thought is not None:
                    continue
                return NO
            self._silent = 0
            return verdict
        return NO
