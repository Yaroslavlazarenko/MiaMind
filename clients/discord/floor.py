"""Who is speaking: passes the sound of people on to Mia one person after the other, each with a name."""
from typing import Any, Callable, Optional

from clients.discord.ears import RATE
from core.tools import Person

TAIL_SECONDS = 0.85    # silence after speech before it counts as finished; shorter pauses belong to the phrase
LONG_TAIL_SECONDS = 1.3  # the same for somebody who has been talking for longer: people think in between
LONG_SECONDS = 4      # what longer means
SWITCH_SECONDS = 0.4  # of silence, then somebody who has spoken at the same time gets the word
LONGEST_SECONDS = 15  # then the others get the word without a pause
MAX_WAITING = 20 * RATE * 2
SLICE = RATE // 10 * 2  # a tenth of a second of 16-bit sound


class Floor:
    def __init__(self, chat: Any, find: Callable[[int], Optional[Person]]):
        self._chat, self._find = chat, find
        self._waiting: dict = {}  # user id -> sound, in the order in which people began
        self._came_at: dict = {}
        self._current: Optional[int] = None
        self._since = 0.0

    def step(self, now: float, seconds: float, pieces: dict, unfinished: set) -> None:
        """Every `seconds`. `pieces`: new sound by user id; `unfinished`: people whose next piece is on its way."""
        for user_id, pcm in pieces.items():
            sound = self._waiting.setdefault(user_id, bytearray())
            sound += pcm
            del sound[:-MAX_WAITING]
            self._came_at[user_id] = now
        if self._current is None:
            if not self._waiting:
                return
            self._next(now)
        elif self._others() and now - self._since > LONGEST_SECONDS:
            self._pass_on()
            self._next(now)
        if self._pass_on() or self._current in unfinished:
            return
        pause = now - self._came_at[self._current]
        if pause >= SWITCH_SECONDS and self._others():
            self._next(now)
            self._pass_on()
        elif pause < (LONG_TAIL_SECONDS if now - self._since > LONG_SECONDS else TAIL_SECONDS):
            self._chat.quiet(bytes(int(RATE * seconds) * 2))
        else:
            self._chat.silence()
            self._current = None

    def _others(self) -> bool:
        return any(user_id != self._current for user_id in self._waiting)

    def _next(self, now: float) -> None:
        self._current, self._since = next(user_id for user_id in self._waiting if user_id != self._current), now

    def _pass_on(self) -> bool:
        """Send what the present speaker has said."""
        sound = self._waiting.pop(self._current, None)
        if not sound:
            return False
        person = self._find(self._current)
        for start in range(0, len(sound), SLICE):
            self._chat.hear(bytes(sound[start:start + SLICE]), person)
        return True
