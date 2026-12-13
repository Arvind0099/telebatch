"""One clock for everything people read.

Times are stored as Unix seconds (UTC by definition) everywhere: SQLite,
MongoDB, the log ring, the JSON API. They become text only on the way out,
here, in the zone of the TIMEZONE setting: log lines, bot messages, file
names. The dashboard gets the zone's name and formats in the browser.
Changing the zone touches no data, so old and new rows always agree.

    clock.stamp(ts)              '13 Dec 2026, 14:05 IST'   (people)
    clock.fmt(ts, "%Y-%m-%d")    '2026-12-13'               (names, logs)
    clock.day_start(ts)          local midnight as Unix seconds (per-day buckets)

Read the zone when you use it (these functions do): never copy it into a
constant. Stdlib only and no telebatch imports, so config.py and log.py can
use it.
"""
from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC_NAMES = frozenset({"", "utc", "etc/utc", "z", "gmt", "etc/gmt"})
NONE = "–"  # shown for a missing or impossible time
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9_+\-/]{0,63}")
_BAD = (OverflowError, OSError, ValueError, TypeError)

_name = "UTC"
_zone: tzinfo = UTC


def resolve(name: str | None) -> tuple[str, tzinfo]:
    """(canonical name, zone) for a tz database name, or ValueError with a
    hint for people. Abbreviations are refused, never guessed: IST is India,
    Israel or Ireland."""
    text = (name or "").strip()
    if text.lower() in UTC_NAMES:
        return "UTC", UTC  # needs no tz database
    hint = (f"unknown time zone {text!r}. Use a tz database name such as Asia/Kolkata, Europe/London "
            f"or America/New_York (abbreviations like IST or EST are ambiguous)")
    if not _SHAPE.fullmatch(text):
        raise ValueError(hint)
    try:
        zone = ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):  # unknown, "../x", a folder like "America"
        raise ValueError(hint) from None
    return zone.key, zone


def set_zone(name: str | None) -> str:
    """Use this zone from now on (ValueError if it is unknown)."""
    global _name, _zone
    _name, _zone = resolve(name)
    return _name


def name() -> str:
    return _name


def zone() -> tzinfo:
    return _zone


def local(ts: float | None = None) -> datetime:
    """An aware datetime in the zone; None means now. May raise on odd input."""
    return datetime.fromtimestamp(time.time() if ts is None else float(ts), _zone)


def fmt(ts: float | None = None, pattern: str = "%Y-%m-%d %H:%M") -> str:
    """strftime in the zone; None means now. Never raises."""
    try:
        return local(ts).strftime(pattern)
    except _BAD:
        return NONE


def _offset(moment: datetime) -> str:
    minutes = round((moment.utcoffset() or timedelta(0)).total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{hours:02d}:{rest:02d}"


def _at(ts: float | None) -> datetime:
    try:
        return local(ts)
    except _BAD:
        return local()


def offset(ts: float | None = None) -> str:
    """'UTC+05:30' at that moment (DST included)."""
    return _offset(_at(ts))


def label(ts: float | None = None) -> str:
    """The zone's abbreviation at that moment ('IST', 'CEST'), or the offset
    where the abbreviation is only a number ('-03' becomes 'UTC-03:00')."""
    moment = _at(ts)
    short = moment.tzname() or ""
    return short if short[:1].isalpha() else _offset(moment)


def stamp(ts: float | None) -> str:
    """'13 Dec 2026, 14:05 IST' for people; '–' for no time."""
    if not ts:
        return NONE
    try:
        moment = local(ts)
    except _BAD:
        return NONE
    return f"{moment.day} {_MONTHS[moment.month - 1]} {moment.year}, {moment:%H:%M} {label(ts)}"


def day_start(ts: float | None = None) -> float:
    """Unix seconds of local midnight of that day. Per-day buckets use these,
    never ts // 86400 or SQLite's date(ts, 'unixepoch') (both are UTC days)."""
    moment = _at(ts)
    return datetime(moment.year, moment.month, moment.day, tzinfo=_zone).timestamp()


def next_day(ts: float | None = None) -> float:
    """Local midnight after that moment (days are 23 to 25 hours long)."""
    return day_start(day_start(ts) + 26 * 3600)


def describe() -> dict:
    """For the dashboard and APIs: the zone now. Times themselves stay numbers."""
    return {"zone": _name, "label": label(), "offset": offset(), "now": time.time()}
