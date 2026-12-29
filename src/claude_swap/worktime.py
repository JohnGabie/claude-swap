"""Work time: the days of the week the user works, and the seconds of a span
that fall on them.

Pure functions: no I/O and no clock reads. The caller passes POSIX seconds
and a ``tzinfo``. ``tz`` None means the machine's local zone, read again for
each instant (``datetime.fromtimestamp(t)``), so a change of offset (summer
time) moves the day borders where the calendar puts them.

``days`` is a frozenset of weekday numbers (0 = Monday .. 6 = Sunday), or
``None`` for all days. The setting ``autoswitch.workDays`` holds the days as
text; ``parse_days`` reads it and ``format_days`` writes its normal form:
``"all"`` for seven days, else the days in order Monday to Sunday, a run of
three or more consecutive days as ``a-b`` and other days as single words,
joined by ``,`` (``mon-fri``, ``mon,wed,fri``, ``mon-wed,fri``).

Exceptions (``autoswitch.workExceptions``) replace the weekly pattern on
single dates: a date that is off, a full day, or time ranges of that day.
``WorkCalendar`` holds the days and the exceptions; every function here that
takes ``days`` also takes a calendar. ``parse_exceptions`` reads the setting
and ``format_exceptions`` writes its normal form, dates in order, ranges
joined by ``+``: ``2026-12-30=00:00-12:00+18:00-22:00,2026-12-31=off``.
``build_calendar`` joins the two settings.

A work share is the part of an account's week that has passed, counted in
work time only. The week of an account with next weekly reset ``R`` is
``[R - 168 h, R)``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from functools import cached_property

DAY_WORDS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ALL_DAYS = "all"
WEEK_S = 168 * 3600.0
DAY_H = 24.0
# A run of this many consecutive days or more is written as a range.
MIN_RANGE_RUN = 3
DAY_MIN = 24 * 60
OFF = "off"
FULL_DAY = "on"

# Time ranges of one day, in minutes from local midnight: in order, apart.
Ranges = tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class WorkCalendar:
    """The weekly ``days`` (None = all days) and the dates that differ.

    ``exceptions`` holds ``(date, ranges)`` in date order. No range means the
    date is off. An exception replaces the weekly pattern of its date.
    """

    days: frozenset[int] | None
    exceptions: tuple[tuple[date, Ranges], ...]

    @cached_property
    def by_date(self) -> dict[date, Ranges]:
        return dict(self.exceptions)


# What every ``days`` argument accepts.
WorkDays = frozenset[int] | WorkCalendar | None


def _day(word: str, text: str) -> int:
    try:
        return DAY_WORDS.index(word.strip())
    except ValueError:
        raise ValueError(f"unknown day {word.strip()!r} in {text!r}") from None


def parse_days(text: str | None) -> frozenset[int] | None:
    """Read a work-days text. ``None`` (a missing setting) means all days.

    Forms: ``all``, a range ``mon-fri``, a list ``mon,wed,fri`` or a mix
    ``mon-wed,fri``; case and spaces around words are ignored. A range runs
    forward from Monday to Sunday and does not wrap (``fri-mon`` is refused).
    The one exception is the whole text ``sun-sat``, the week in Sunday-first
    order; inside a list it wraps like any other range. Seven days read as
    ``None``. A bad text, or a value that is neither a text nor ``None``,
    raises ``ValueError``.
    """
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError(f"work days must be a text, got {type(text).__name__}")
    lowered = text.strip().lower()
    if lowered == ALL_DAYS:
        return None
    if [end.strip() for end in lowered.split("-")] == ["sun", "sat"]:
        return None
    days: set[int] = set()
    for part in lowered.split(","):
        ends = part.split("-")
        if len(ends) == 1:
            days.add(_day(ends[0], text))
        elif len(ends) == 2:
            first, last = _day(ends[0], text), _day(ends[1], text)
            if first > last:
                raise ValueError(f"the range {part.strip()!r} wraps the week")
            days.update(range(first, last + 1))
        else:
            raise ValueError(f"bad range {part.strip()!r} in {text!r}")
    return None if len(days) == len(DAY_WORDS) else frozenset(days)


_TIME = re.compile(r"([0-9]{2}):([0-9]{2})")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_date(text: str) -> date:
    """Read ``YYYY-MM-DD``; ``ValueError`` for anything else."""
    word = text.strip() if isinstance(text, str) else ""
    try:
        if _DATE.fullmatch(word):
            return date.fromisoformat(word)
    except ValueError:
        pass
    raise ValueError(f"bad date {text!r}: use YYYY-MM-DD")


def _minutes(word: str) -> int:
    match = _TIME.fullmatch(word.strip())
    if match:
        total = int(match[1]) * 60 + int(match[2])
        if int(match[2]) < 60 and total <= DAY_MIN:
            return total
    raise ValueError(f"bad time {word.strip()!r}: use HH:MM from 00:00 to 24:00")


def parse_work(text: str) -> Ranges:
    """Read the work of one date: ``off``, ``on`` (the full day) or ranges
    ``HH:MM-HH:MM`` joined by ``+``. Ranges that touch or overlap join."""
    word = text.strip().lower() if isinstance(text, str) else ""
    if word == OFF:
        return ()
    if word == FULL_DAY:
        return ((0, DAY_MIN),)
    ranges = []
    for part in word.split("+"):
        ends = part.split("-")
        if len(ends) != 2:
            raise ValueError(f"bad work time {text!r}: use off, on or HH:MM-HH:MM")
        first, last = _minutes(ends[0]), _minutes(ends[1])
        if first >= last:
            raise ValueError(
                f"the range {part.strip()!r} must end after it starts; "
                "put the part after midnight on the next date"
            )
        ranges.append((first, last))
    joined: list[tuple[int, int]] = []
    for first, last in sorted(ranges):
        if joined and first <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], last))
        else:
            joined.append((first, last))
    return tuple(joined)


def format_work(ranges: Ranges) -> str:
    """The normal form of the work of one date."""
    if not ranges:
        return OFF
    if ranges == ((0, DAY_MIN),):
        return FULL_DAY
    return "+".join(
        f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}" for a, b in ranges
    )


def parse_exceptions(text: str | None) -> dict[date, Ranges]:
    """Read a work-exceptions text. ``None`` (a missing setting) has none;
    ``ValueError`` for a bad text or a date given twice."""
    if text is None:
        return {}
    if not isinstance(text, str):
        raise ValueError(f"work exceptions must be a text, got {type(text).__name__}")
    out: dict[date, Ranges] = {}
    for part in text.split(","):
        day_text, equals, work = part.partition("=")
        if not equals:
            raise ValueError(f"bad exception {part.strip()!r}: use YYYY-MM-DD=off|on|HH:MM-HH:MM")
        day = parse_date(day_text)
        if day in out:
            raise ValueError(f"the date {day} is given twice")
        out[day] = parse_work(work)
    return out


def format_exceptions(exceptions: dict[date, Ranges]) -> str | None:
    """The normal form of ``exceptions``; ``None`` for none."""
    return ",".join(f"{d}={format_work(r)}" for d, r in sorted(exceptions.items())) or None


def with_exceptions(days: frozenset[int] | None, exceptions: dict[date, Ranges]) -> WorkDays:
    """``days`` itself with no exception, so its figures stay the same."""
    if not exceptions:
        return days
    return WorkCalendar(days, tuple(sorted(exceptions.items())))


def build_calendar(days_text: str | None, exceptions_text: str | None) -> WorkDays:
    """The work time of the two stored settings. Never raises: bad work days
    read as all days, bad exceptions as no exception."""
    try:
        days = parse_days(days_text)
    except ValueError:
        days = None
    try:
        exceptions = parse_exceptions(exceptions_text)
    except ValueError:
        exceptions = {}
    return with_exceptions(days, exceptions)


def base_days(days: WorkDays) -> frozenset[int] | None:
    """The weekly days, without the exceptions."""
    return days.days if isinstance(days, WorkCalendar) else days


def upcoming(days: WorkDays, now: float, tz: tzinfo | None) -> list[tuple[date, Ranges]]:
    """The exceptions of today and later, in date order."""
    if not isinstance(days, WorkCalendar):
        return []
    today = datetime.fromtimestamp(now, tz).date()
    return [(day, ranges) for day, ranges in days.exceptions if day >= today]


def describe(exceptions: Sequence[tuple[date, Ranges]]) -> str:
    """Exceptions in few words; consecutive equal dates read as one span."""
    runs: list[list] = []
    for day, ranges in exceptions:
        if runs and runs[-1][2] == ranges and day == runs[-1][1] + timedelta(days=1):
            runs[-1][1] = day
        else:
            runs.append([day, day, ranges])
    return ", ".join(
        f"{first}{'' if first == last else f' to {last}'} {format_work(ranges)}"
        for first, last, ranges in runs
    )


def format_days(days: WorkDays) -> str:
    """The normal form of the weekly ``days`` (exceptions are not in it);
    ``"all"`` for None, seven days or none."""
    days = base_days(days)
    if not days or len(days) == len(DAY_WORDS):
        return ALL_DAYS
    if not days <= set(range(len(DAY_WORDS))):
        raise ValueError(f"days must be 0..6, got {sorted(days)}")
    ordered = sorted(days)
    runs: list[list[int]] = []
    for day in ordered:
        if runs and day == runs[-1][-1] + 1:
            runs[-1].append(day)
        else:
            runs.append([day])
    words = []
    for run in runs:
        if len(run) >= MIN_RANGE_RUN:
            words.append(f"{DAY_WORDS[run[0]]}-{DAY_WORDS[run[-1]]}")
        else:
            words.extend(DAY_WORDS[d] for d in run)
    return ",".join(words)


def week_work_hours(days: WorkDays) -> float:
    """Work hours of one normal full week: 168 for all days (``None`` or no
    day), 120 for mon-fri. Exceptions do not count."""
    days = base_days(days)
    return len(days) * DAY_H if days else len(DAY_WORDS) * DAY_H


def actual_week_hours(reset: float, days: WorkDays, tz: tzinfo | None) -> float:
    """Work hours of the week before ``reset``, exceptions included; those of
    a normal week when that week has no work time."""
    return work_seconds(reset - WEEK_S, reset, days, tz) / 3600.0 or week_work_hours(days)


def _next_midnight(t: float, tz: tzinfo | None) -> tuple[float, int]:
    """``(the first local midnight after t, the weekday of t)``."""
    here = datetime.fromtimestamp(t, tz)
    day = here.date() + timedelta(days=1)
    # A naive datetime (tz None) is local time to .timestamp().
    midnight = datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
    return midnight, here.weekday()


def _minute_ts(day: date, minute: int, tz: tzinfo | None) -> float:
    if minute >= DAY_MIN:
        day, minute = day + timedelta(days=1), 0
    return datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=tz).timestamp()


def work_spans(start: float, end: float, days: WorkDays,
               tz: tzinfo | None) -> Iterator[tuple[float, float]]:
    """The pieces of ``[start, end)`` that are work time, in order, each
    inside one local day."""
    calendar = days if isinstance(days, WorkCalendar) else None
    weekly = base_days(days)
    cur = start
    while cur < end:
        midnight, weekday = _next_midnight(cur, tz)
        stop = min(midnight, end)
        ranges = None
        if calendar is not None:
            day = datetime.fromtimestamp(cur, tz).date()
            ranges = calendar.by_date.get(day)
        if ranges is None:
            if not weekly or weekday in weekly:
                yield cur, stop
        else:
            for first, last in ranges:
                a = max(cur, _minute_ts(day, first, tz))
                b = min(stop, _minute_ts(day, last, tz))
                if a < b:
                    yield a, b
        cur = stop


def work_seconds(start: float, end: float, days: WorkDays,
                 tz: tzinfo | None) -> float:
    """The seconds of ``[start, end)`` that are work time of ``days``.

    ``end - start`` for ``days`` None or no day (no day reads as all days);
    0.0 when ``end <= start``.
    """
    if end <= start:
        return 0.0
    if not days:
        return end - start
    total = 0.0
    for a, b in work_spans(start, end, days, tz):
        total += b - a
    return total


def work_share(reset: float, now: float, days: WorkDays,
               tz: tzinfo | None) -> float:
    """The share of the week before ``reset`` that has passed at ``now``,
    in work time, clipped to 0..1.

    ``reset`` is the next weekly reset. For ``days`` None or no day this is
    ``1 - (reset - now) / 168 h``, the wall-clock share. When no work time
    is left before the reset, the share is 1: the passed part and the whole
    week sum the same day pieces. It is also 1 when the week has no work time
    at all.
    """
    if not days:
        return max(0.0, min(1.0, 1.0 - (reset - now) / WEEK_S))
    week = work_seconds(reset - WEEK_S, reset, days, tz)
    if week <= 0.0:
        return 1.0
    passed = work_seconds(reset - WEEK_S, now, days, tz)
    return max(0.0, min(1.0, passed / week))
