"""Mia's own life. People ask what is new with her, and somebody without days can only say that nothing is.

Every few hours she writes down what she has done since the last entry, from when to when, and what happened. Every
chat reads the same diary. It is kept short like a chat history: the last entries word for word, summaries of what is
older. The full entries stay in the database for the search.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from core import clock
from core.agent import DEFAULT_CHARACTER
from core.llm import MAIN

logger = logging.getLogger(__name__)

INTERVAL_HOURS = 4
FIRST_DAYS = 3         # so far back she writes when there is no diary yet, or after a long break
MAX_HOURS = 24         # in one go: more becomes a mere list
MAX_EPOCHS = 4
ENTRIES_TRIGGER = 40   # about five days
LIVE_ENTRIES = 16

TASK = """You write the private diary of the person described above, in the main language of the description, in the first person, as short notes for herself: what she did from when to when, sleep included, and what happened.
An ordinary stretch gets a few words, and a new entry begins only when she does something else: about nine on a whole day, two or three for a few hours. It has to fit the time of day, the day of the week and the way between two places.
About three times on a whole day, and at least once in a few hours, something happens as it happens to people: somebody with a name, a place in her city, what was said or went wrong, how it ended, what she thinks of it, in two or three sentences. Different sides of life: friends, neighbours, family, the street, a film or a game, something she bought, cooked or broke; studies and work only as stories about people. Funny, awkward or surprising rather than nice. No complaints about deadlines, tiredness or routine.
Her life goes on from the diary so far: people and places stay the same, no story, joke or object comes twice, what was left open goes on or ends some time, and now and then something new stays open.
Nothing about news, celebrities, or people that she writes with online.
Answer with one line for every entry and nothing else, in this form, the last part empty for an ordinary stretch:
YYYY-MM-DD HH:MM | YYYY-MM-DD HH:MM | what she was doing and where, in a few words | what happened"""


def _time(text: str) -> Optional[datetime]:
    """The model's local time in UTC, as the database stores it."""
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=clock.HOME).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _line(entry: dict) -> str:
    start, end = (clock.utc(entry[k]).astimezone(clock.HOME) for k in ("start", "end"))
    return f"- {start:%H:%M}–{end:%H:%M} {entry['doing']}" + (f". {entry['happened']}" if entry["happened"] else "")


def show(entries: list) -> str:
    """Entries under the headings of their days."""
    lines, last = [], None
    for entry in entries:
        day = clock.utc(entry["start"]).astimezone(clock.HOME).date()
        if day != last:
            ago, last = (clock.now().date() - day).days, day
            lines.append(f"{day:%A, %Y-%m-%d}" + {0: " (today)", 1: " (yesterday)"}.get(ago, f" ({ago} days ago)"))
        lines.append(_line(entry))
    return "\n".join(lines)


class Diary:
    """Entries have `start`, `end`, `doing`, `happened`, and `packed` when a summary stands for them. Summaries are `epoch` documents."""

    def __init__(self, db: Any, llm: Any, gatekeeper: Any):
        self._db, self._llm, self._gatekeeper = db, llm, gatekeeper

    async def _entries(self, **query: Any) -> list:
        return await self._db.diary.find({"epoch": {"$exists": False}, **query}).sort("start", 1).to_list(None)

    async def _epochs(self) -> list:
        return await self._db.diary.find({"epoch": True}).sort("start", 1).to_list(None)

    async def read(self) -> str:
        """The diary for a prompt: summaries, then the last entries."""
        parts = [f"{clock.stamp(e['start'])[:10]} to {clock.stamp(e['end'])[:10]}, in short:\n{e['text']}" for e in await self._epochs()]
        return "\n\n".join(p for p in parts + [show(await self._entries(packed=False))] if p)

    async def search(self, query: str = "", day: Optional[datetime] = None, limit: int = 12) -> str:
        """Full entries, also those that only a summary is left of in the prompt."""
        where: dict = {"epoch": {"$exists": False}}
        if day:
            start, end = clock.day_bounds(day)
            where.update(start={"$lt": end}, end={"$gt": start})
        if not query.strip():
            return show(await self._db.diary.find(where).sort("start", 1).to_list(50))
        score = {"$meta": "textScore"}
        found = await self._db.diary.find({**where, "$text": {"$search": query}}, {"score": score}).sort([("score", score)]).to_list(limit)
        return show(sorted(found, key=lambda e: e["start"]))

    async def write(self) -> int:
        """Write down everything since the last entry, if that is long enough ago. Returns the number of new entries."""
        settings = await self._db.get_system_settings()
        wait = timedelta(hours=float(settings.get("proactive", {}).get("diary_interval_hours", INTERVAL_HOURS)))
        written = 0
        for _ in range(FIRST_DAYS + 1):
            now = datetime.utcnow().replace(second=0, microsecond=0)
            last = await self._db.diary.find_one({"epoch": {"$exists": False}}, sort=[("end", -1)])
            since = max(last["end"] if last else datetime.min, now - timedelta(days=FIRST_DAYS))
            if now - since < wait:
                break
            entries = await self._continue(settings, since, min(now, since + timedelta(hours=MAX_HOURS)))
            await self._db.diary.insert_many(entries)
            written += len(entries)
            await self._compact()
        if written:
            logger.info(f"Diary: {written} new entries")
        return written

    async def _continue(self, settings: dict, since: datetime, until: datetime) -> list:
        known = sorted({str(u["first_name"]).strip() async for u in self._db.users.find({"first_name": {"$nin": [None, ""]}}, {"first_name": 1}).limit(200)})
        begin, end = (clock.utc(t).astimezone(clock.HOME) for t in (since, until))
        text = await self._llm.ask("\n\n".join([
            settings.get("system_instruction") or DEFAULT_CHARACTER, "---", TASK,
            f"Names that you must not use, also in other forms: {', '.join(known) or 'none'}",
            f"--- THE DIARY SO FAR ---\n{await self.read() or 'Nothing yet.'}",
            f"--- NOW WRITE ---\nThe time from {begin:%A, %Y-%m-%d %H:%M} to {end:%A, %Y-%m-%d %H:%M}, all of it and nothing after it."]), role=MAIN)
        entries, at = [], since
        for line in text.splitlines():
            start, stop, doing, happened = [p.strip() for p in line.strip().strip("|").split("|", 3) + [""] * 4][:4]
            start, stop = _time(start), _time(stop)
            if not start or not stop or not doing:
                continue
            start, stop = max(start, at), min(stop, until)
            if start < stop:
                entries.append({"start": start, "end": stop, "doing": doing.rstrip("."), "happened": happened, "packed": False})
                at = stop
        if not entries:
            raise ValueError("the model wrote no usable entries")
        entries[-1]["end"] = until  # the next page begins here
        return entries

    async def _compact(self) -> None:
        """As `core.history.compact` does it: what matters of the old entries stays in sight."""
        live = await self._entries(packed=False)
        if len(live) <= ENTRIES_TRIGGER:
            return
        old = live[:-LIVE_ENTRIES]
        summary = await self._gatekeeper.summarize_epoch([
            {"timestamp": clock.stamp(e["start"]), "role": "Mia's diary", "text": _line(e)[2:]} for e in old])
        if summary is None:  # better a long diary than a lost one; after the next entry it is tried again
            logger.warning("Diary: no summary, the entries stay as they are")
            return
        epochs = await self._epochs()
        await self._db.diary.insert_one({"epoch": True, "start": old[0]["start"], "end": old[-1]["end"], "text": summary.summary})
        await self._db.diary.update_many({"_id": {"$in": [e["_id"] for e in old]}}, {"$set": {"packed": True}})
        if len(epochs) >= MAX_EPOCHS:
            first, second = epochs[:2]
            text = await self._gatekeeper.merge_epochs([first["text"], second["text"]])
            await self._db.diary.update_one({"_id": first["_id"]}, {"$set": {"end": second["end"], "text": text}})
            await self._db.diary.delete_one({"_id": second["_id"]})
        logger.info(f"Diary: {len(old)} entries became a summary")
