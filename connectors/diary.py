"""Mia's own life, so that she has something to tell when people ask what is new with her."""
from datetime import datetime

from core import clock
from core.tools import Connector, Context, tool


class DiaryPages(Connector):
    name = "diary"

    def __init__(self, diary):
        super().__init__()
        self._diary = diary

    async def prompt(self, ctx: Context) -> str:
        if not (pages := await self._diary.read()):
            return ""
        return ("--- YOUR OWN LIFE (your diary) ---\n"
                "This is what you have done and what is new with you. When people ask about you, or when it fits, tell from it: the stories and not the timetable, "
                "one at a time, in your own words, and not what you have told them already. Do not force it into a talk about something else. "
                "The last entry ends a while ago: what you have done since then has to fit it. `search_diary` finds older things in full.\n" + pages)

    @tool(in_voice=True)
    async def search_diary(self, ctx: Context, query: str = "", date: str = "") -> dict:
        """Look into your own diary: what you did, where you were, what happened to you and with whom. For older things than you see in your instructions, or for details.
        Args:
            query: Key words, such as a name, a place or a thing. Empty with a date: the whole day.
            date: Only this day, YYYY-MM-DD.
        """
        day = None
        if date.strip():
            try:
                day = datetime.strptime(date.strip(), "%Y-%m-%d").replace(tzinfo=clock.HOME)
            except ValueError:
                return {"error": f"'{date}' is not a date in YYYY-MM-DD format."}
        if not day and not query.strip():
            return {"error": "Give key words or a date."}
        return {"diary": await self._diary.search(query, day) or "Nothing about it in your diary."}
