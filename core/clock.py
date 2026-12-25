"""Mia lives in Odessa; the database stores UTC."""
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

HOME = ZoneInfo("Europe/Kyiv")


def now() -> datetime:
    return datetime.now(HOME)


def utc(value: Optional[datetime]) -> Optional[datetime]:
    """MongoDB returns UTC times without a time zone."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def stamp(value: Optional[datetime]) -> str:
    """The way times are written in the history: local, 2026-12-25 18:04."""
    return utc(value).astimezone(HOME).strftime("%Y-%m-%d %H:%M") if value else ""


def day_bounds(day: datetime) -> tuple:
    """Start and end of a local day, in UTC without a time zone as the database wants them."""
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return tuple(d.astimezone(timezone.utc).replace(tzinfo=None) for d in (start, end))
