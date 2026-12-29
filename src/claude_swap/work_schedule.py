"""The work schedule behind the ``cswap mcp`` schedule tools: read it, set
dates that differ from the weekly work days, clear them.

The schedule is two settings: ``autoswitch.workDays`` (the weekly pattern,
only read here) and ``autoswitch.workExceptions`` (the dates that differ, see
``worktime``). A write is one locked read-modify-write of that one key, so
other settings and other writers are safe. A write also drops exceptions
older than ``KEEP_PAST_DAYS``: no account's week reaches back that far.

Each function returns a dict with ``status`` ``ok``, or ``error`` with the
reason in ``error``; on an error nothing was written.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path

from claude_swap import budget_source, worktime
from claude_swap.exceptions import ConfigError
from claude_swap.settings import load_settings, load_work_exceptions, update_setting

KEY = "autoswitch.workExceptions"
KEEP_PAST_DAYS = 14
MAX_SPAN_DAYS = 92
MAX_AHEAD_DAYS = 366


def _error(message: object) -> dict:
    return {"status": "error", "error": f"{message}. Nothing was changed."}


def _stored(text: str | None) -> dict[date, worktime.Ranges]:
    try:
        return worktime.parse_exceptions(text)
    except ValueError as e:
        raise ValueError(
            f"the stored {KEY} is not valid ({e}); clear_work_schedule with everything=true resets it"
        ) from None


def _span(start: str, end: str | None) -> tuple[date, date]:
    first = worktime.parse_date(start)
    last = first if end is None else worktime.parse_date(end)
    if last < first:
        raise ValueError(f"end_date {last} is before start_date {first}")
    return first, last


def _schedule(root: Path, now: float, tz: tzinfo | None) -> dict:
    here = datetime.fromtimestamp(now, tz)
    zone = here.astimezone() if tz is None else here
    text, problem = load_work_exceptions(root), None
    try:
        exceptions = worktime.parse_exceptions(text)
    except ValueError as e:
        exceptions, problem = {}, f"the stored {KEY} is not valid and is ignored: {e}"
    out = {
        "status": "ok",
        "today": here.date().isoformat(),
        "weekday": worktime.DAY_WORDS[here.weekday()],
        "utcOffset": zone.strftime("%z"),
        "workDays": load_settings(root).work_days,
        "workExceptions": [
            {"date": day.isoformat(), "weekday": worktime.DAY_WORDS[day.weekday()],
             "work": worktime.format_work(ranges)}
            for day, ranges in sorted(exceptions.items())
        ],
    }
    if problem:
        out["warning"] = problem
    return out


def _advice(now: float) -> dict:
    full = budget_source.current_budget(now)
    return {"advice": full["advice"], "paceRatio": full["fleet"]["paceRatio"], "reason": full["reason"]}


def _write(root: Path, now: float, tz: tzinfo | None, change: Callable[[str | None], dict]) -> dict:
    keep_from = datetime.fromtimestamp(now, tz).date() - timedelta(days=KEEP_PAST_DAYS)

    def text(stored: str | None) -> str | None:
        kept = {day: r for day, r in change(stored).items() if day >= keep_from}
        return worktime.format_exceptions(kept)

    before = _advice(now)
    try:
        update_setting(root, KEY, text)
    except (ValueError, ConfigError, OSError) as e:
        return _error(e)
    return {**_schedule(root, now, tz), "before": before, "after": _advice(now)}


def get(root: Path, now: float | None = None, tz: tzinfo | None = None) -> dict:
    """The weekly days, every stored exception, and today's local date."""
    return _schedule(root, time.time() if now is None else now, tz)


def set_dates(root: Path, start: str, end: str | None, work: str,
              now: float | None = None, tz: tzinfo | None = None) -> dict:
    """Give every date from ``start`` to ``end`` (inclusive) the same ``work``."""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, tz).date()
    try:
        first, last = _span(start, end)
        ranges = worktime.parse_work(work)
        if (last - first).days >= MAX_SPAN_DAYS:
            raise ValueError(f"at most {MAX_SPAN_DAYS} dates in one call")
        if first < today - timedelta(days=KEEP_PAST_DAYS):
            raise ValueError(f"{first} is more than {KEEP_PAST_DAYS} days ago (today is {today})")
        if last > today + timedelta(days=MAX_AHEAD_DAYS):
            raise ValueError(f"{last} is more than {MAX_AHEAD_DAYS} days ahead (today is {today})")
    except ValueError as e:
        return _error(e)
    new = {first + timedelta(days=i): ranges for i in range((last - first).days + 1)}
    return _write(root, now, tz, lambda stored: {**_stored(stored), **new})


def clear(root: Path, start: str | None = None, end: str | None = None, everything: bool = False,
          now: float | None = None, tz: tzinfo | None = None) -> dict:
    """Return dates to the weekly pattern: ``start`` to ``end``, or all."""
    now = time.time() if now is None else now
    if everything:
        if start is not None or end is not None:
            return _error("give dates or everything=true, not both")
        return _write(root, now, tz, lambda _stored_text: {})
    if start is None:
        return _error("give start_date, or everything=true to clear all the dates")
    try:
        first, last = _span(start, end)
    except ValueError as e:
        return _error(e)
    return _write(root, now, tz, lambda stored: {
        day: r for day, r in _stored(stored).items() if not first <= day <= last
    })
