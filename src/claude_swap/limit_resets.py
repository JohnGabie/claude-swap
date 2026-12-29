"""Banked limit resets: resets an account holds and has not redeemed yet.

Anthropic now and then gives an account a limit reset. Its help page "What is
a limit reset" (support.claude.com, article 17007452, read 2026-12-29) says: a
weekly reset refills the weekly limit, a five-hour reset only the session, a
Fable reset the weekly usage spent on Fable models and the session; the weekly
reset day and time do not move; an unused reset expires; a redeemed one cannot
be undone. Claude Code names the kinds ``fable``, ``full``, ``5-hour`` and
``weekly``. That ``full`` refills both windows is stated by third-party pages
only.

This module records what the user says an account holds. It never redeems a
reset and makes no network call. The file ``limit_resets.json`` in the backup
root holds account numbers, kinds, counts and times: no email, no name.

The functions below the storage part are pure. ``now`` and resets are POSIX
seconds; ``work_days`` and ``tz`` select the work time (see ``worktime``).
The budget and the balanced strategy both get their figures from ``fuel_for``.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone, tzinfo
from pathlib import Path

from claude_swap import balance, billing_dates, worktime
from claude_swap.exceptions import ConfigError, LockError
from claude_swap.locking import FileLock
from claude_swap.printer import warning
from claude_swap.settings import atomic_write_json

FILENAME = "limit_resets.json"
SCHEMA_VERSION = 1
KINDS = ("weekly", "full", "5-hour", "fable")
WEEKLY_KINDS = frozenset({"weekly", "full"})
MAX_COUNT = 20
WEEK_S = 168 * 3600.0
FIVE_HOURS_S = 5 * 3600.0
# Redeemed records matter for one account week; a day more covers late reads.
KEEP_USED_S = WEEK_S + 86400.0
# From this weekly percent on, redeeming forfeits almost nothing.
REDEEM_AT_PCT = 95.0

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class Banked:
    """``count`` unredeemed resets of one kind; ``expires_at`` None = no expiry shown."""

    account: int
    kind: str
    count: int
    expires_at: float | None


@dataclass(frozen=True)
class Redeemed:
    account: int
    kind: str
    at: float


@dataclass(frozen=True)
class Book:
    banked: tuple[Banked, ...] = ()
    redeemed: tuple[Redeemed, ...] = ()


# --- storage -----------------------------------------------------------------


def parse_time(text) -> float:
    """POSIX seconds of an ISO 8601 text with a zone; ``ValueError`` otherwise."""
    if not isinstance(text, str):
        raise ValueError("a time must be an ISO 8601 text")
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"not an ISO 8601 time: {text!r}") from None
    if when.tzinfo is None:
        raise ValueError(f"the time needs a zone: {text!r}")
    return when.timestamp()


def parse_expiry(text: str, tz: tzinfo | None = None) -> float:
    """``parse_time``, or a plain ``YYYY-MM-DD``: valid through 23:59 of that local day."""
    try:
        day = worktime.parse_date(text)
    except ValueError:
        return parse_time(text)
    return datetime(day.year, day.month, day.day, 23, 59, tzinfo=tz).timestamp()


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _int(value, name: str, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a whole number of 1 or more")
    if high is not None and value > high:
        raise ValueError(f"{name} must be at most {high}")
    return value


def _kind(value) -> str:
    if value not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}; got {value!r}")
    return value


def _parse(raw) -> Book:
    if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError("unknown format")
    banked, redeemed = raw.get("resets", []), raw.get("redeemed", [])
    if not isinstance(banked, list) or not isinstance(redeemed, list):
        raise ValueError("resets and redeemed must be lists")
    if not all(isinstance(r, dict) for r in [*banked, *redeemed]):
        raise ValueError("every entry must be an object")
    return Book(
        tuple(
            Banked(
                _int(r.get("account"), "account"), _kind(r.get("kind")),
                _int(r.get("count"), "count", MAX_COUNT),
                None if r.get("expiresAt") is None else parse_time(r["expiresAt"]),
            )
            for r in banked
        ),
        tuple(
            Redeemed(_int(r.get("account"), "account"), _kind(r.get("kind")),
                     parse_time(r.get("redeemedAt")))
            for r in redeemed
        ),
    )


def _read(root: Path) -> Book:
    path = Path(root) / FILENAME
    try:
        return _parse(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return Book()
    except (OSError, ValueError) as e:
        raise ConfigError(f"could not read {path}: {e}; fix or delete it") from e


def _live(b: Banked, now: float) -> bool:
    return b.expires_at is None or b.expires_at > now


def load(root: Path, now: float | None = None) -> Book:
    """The unexpired resets and the recent redemptions. An unreadable file reads as none."""
    now = time.time() if now is None else now
    try:
        return _current(_read(root), now)
    except ConfigError:
        return Book()


def _current(book: Book, now: float) -> Book:
    return Book(
        tuple(b for b in book.banked if _live(b, now)),
        tuple(r for r in book.redeemed if now - r.at < KEEP_USED_S),
    )


@contextmanager
def _locked(root: Path):
    lock = FileLock(Path(root) / f".{FILENAME}.lock")
    if not lock.acquire():
        raise LockError(f"{FILENAME} is in use by another process")
    try:
        yield
    finally:
        lock.release()


def _write(root: Path, book: Book) -> Book:
    ordered = sorted(book.banked, key=_order)
    book = Book(tuple(ordered), book.redeemed)
    atomic_write_json(Path(root) / FILENAME, {
        "schemaVersion": SCHEMA_VERSION,
        "resets": [entry(b) for b in book.banked],
        "redeemed": [
            {"account": r.account, "kind": r.kind, "redeemedAt": iso(r.at)} for r in book.redeemed
        ],
    })
    return book


def _order(b: Banked):
    return b.account, KINDS.index(b.kind), math.inf if b.expires_at is None else b.expires_at


def entry(b: Banked) -> dict:
    return {"account": b.account, "kind": b.kind, "count": b.count, "expiresAt": iso(b.expires_at)}


def _whole_second(ts: float | None) -> float | None:
    return None if ts is None else float(math.floor(ts))


def set_reset(root: Path, account: int, kind: str, expires_at: float | None,
              count: int = 1, now: float | None = None, *, add: bool = False) -> Book:
    """Record ``count`` resets; replaces the entry of the same account, kind and expiry,
    or with ``add`` raises its count.

    Raises ``ValueError`` for a bad value and ``ConfigError`` when the file
    is unreadable; nothing is written in either case.
    """
    now = time.time() if now is None else now
    new = Banked(_int(account, "account"), _kind(kind), _int(count, "count", MAX_COUNT),
                 _whole_second(expires_at))
    if not _live(new, now):
        raise ValueError("the reset has already expired")
    with _locked(root):
        book = _current(_read(root), now)
        key = (new.account, new.kind, new.expires_at)
        same = [b for b in book.banked if (b.account, b.kind, b.expires_at) == key]
        if add:
            total = count + sum(b.count for b in same)
            new = replace(new, count=_int(total, "count", MAX_COUNT))
        kept = tuple(b for b in book.banked if b not in same)
        return _write(root, replace(book, banked=(*kept, new)))


def add_reset(root: Path, account: int, kind: str, expires_at: float | None,
              now: float | None = None) -> Book:
    """Record one more reset of this account, kind and expiry."""
    return set_reset(root, account, kind, expires_at, now=now, add=True)


def mark_used(root: Path, account: int, kind: str, redeemed_at: float | None = None,
              now: float | None = None) -> Book:
    """Record that the user redeemed one reset: the entry that expires first loses one."""
    now = time.time() if now is None else now
    at = now if redeemed_at is None else redeemed_at
    _int(account, "account"), _kind(kind)
    if at > now or now - at >= KEEP_USED_S:
        raise ValueError("the redeem time must be in the last 8 days and not in the future")
    with _locked(root):
        full = _read(root)
        found = min((b for b in full.banked
                     if (b.account, b.kind) == (account, kind) and _live(b, at)),
                    key=_order, default=None)
        if found is None:
            raise ValueError(f"account {account} has no {kind} reset recorded")
        banked = tuple(
            replace(b, count=b.count - 1) if b is found else b
            for b in full.banked if b is not found or b.count > 1
        )
        used = Redeemed(account, kind, float(math.floor(at)))
        return _write(root, _current(Book(banked, (*full.redeemed, used)), now))


def remove(root: Path, account: int | None = None, kind: str | None = None,
           now: float | None = None) -> Book:
    """Forget unredeemed resets: of one account, one kind, both, or all (no argument)."""
    now = time.time() if now is None else now
    if account is not None:
        _int(account, "account")
    if kind is not None:
        _kind(kind)
    with _locked(root):
        book = _current(_read(root), now)
        kept = tuple(b for b in book.banked
                     if (account is not None and b.account != account)
                     or (kind is not None and b.kind != kind))
        return _write(root, replace(book, banked=kept))


@contextmanager
def renumbered(root: Path, moves: Mapping[int, int | None]):
    """``billing_dates.renumbered`` for this store."""
    with _locked(root):
        yield
        try:
            book = _read(root)
            if any(r.account in moves for r in (*book.banked, *book.redeemed)):
                def moved(rows):
                    new = ((r, moves.get(r.account, r.account)) for r in rows)
                    return tuple(replace(r, account=n) for r, n in new if n is not None)

                _write(root, Book(moved(book.banked), moved(book.redeemed)))
        except (OSError, ConfigError) as e:
            _logger.error("%s was not renumbered: %s", FILENAME, e)
            warning(f"{FILENAME} still has the old account numbers; check its records")


# --- fuel --------------------------------------------------------------------


@dataclass(frozen=True)
class Fuel:
    """The weekly fuel the resets add to one account's current week, in weekly quotas.

    ``banked``: resets that can still be redeemed in work time this week.
    ``reachable``: the part of them that can also be spent before the weekly
    reset, given the 5-hour limit; None = not known. ``redeemed``: resets
    already redeemed this week and visible in the reading.
    """

    banked: float = 0.0
    reachable: float | None = 0.0
    redeemed: int = 0


def spendable_seconds(start: float, end: float, work_days: worktime.WorkDays,
                      tz: tzinfo | None) -> float:
    """The work time of ``[start, end)`` that banked fuel may rely on.

    A normal work day counts from midnight, so after days off the calendar
    puts the return at 00:00. When the quota ends inside that first day, the
    hours from midnight are a convention, not a plan: they do not count. A
    return date with given hours (a work exception) counts.
    """
    def at_midnight(t: float) -> bool:
        here = datetime.fromtimestamp(t, tz)
        return (here.hour, here.minute) == (0, 0)

    total, previous = 0.0, start
    for a, b in worktime.work_spans(start, end, work_days, tz):
        cut_return_day = a > previous and b >= end and at_midnight(a) and not at_midnight(b)
        if not cut_return_day:
            total += b - a
        previous = b
    return total


def account_fuel(
    book: Book,
    account: int,
    now: float,
    weekly_reset: float | None,
    weekly_pct: float,
    work_days: worktime.WorkDays = None,
    tz: tzinfo | None = None,
    *,
    reading_at: float | None = None,
    week_pct_per_window: float | None = None,
    five_reset: float | None = None,
    five_headroom_pct: float = 0.0,
    window_pct: float = 100.0,
    ends_at: float | None = None,
) -> Fuel:
    """The fuel of ``account`` until ``weekly_reset``.

    A reset must be redeemed before it expires; the redeemed quota stays usable
    until the normal weekly reset. The resets are taken in the order they expire,
    each one when the quota is spent or at its deadline, whichever comes first.
    What the 5-hour windows of the work time do not let through before that
    deadline is forfeited, and what they do not let through before the weekly
    reset is not reachable. ``reachable`` is the gain over the quota left now.

    ``week_pct_per_window`` is the weekly percent that a full 5-hour window
    spends (100 * fivePerPct / weekPerPct): None when it is not known, then
    ``reachable`` is None; ``math.inf`` for a plan with no 5-hour limit. The
    window open now ends at ``five_reset`` and lets ``five_headroom_pct`` more
    through. After it, each 5 hours of ``spendable_seconds`` let ``window_pct``
    (the 5-hour line) through, and a part of 5 hours its part.

    ``ends_at`` is the end of a subscription that will not renew: it stops the
    account, and its resets, before ``weekly_reset``.

    A reset redeemed after ``reading_at`` is not in the usage percent yet:
    until a newer reading arrives it still counts as banked, so the pace does
    not jump in between.
    """
    if weekly_reset is None or weekly_reset <= now:
        return Fuel()
    end = weekly_reset if ends_at is None else min(weekly_reset, ends_at)
    open_now = [
        b for b in book.banked
        if b.account == account and b.kind in WEEKLY_KINDS and _live(b, now)
        and worktime.work_seconds(now, _deadline(b, end), work_days, tz) > 0
    ]
    this_week = [r for r in book.redeemed if r.account == account and r.kind in WEEKLY_KINDS
                 and weekly_reset - WEEK_S <= r.at <= now]
    pending = [r for r in this_week if reading_at is not None and r.at > reading_at]
    n = sum(b.count for b in open_now) + len(pending)
    reachable: float | None = float(n)
    if n and week_pct_per_window is None:
        reachable = None
    elif n:
        in_window = 0.0
        if five_reset is not None and five_reset > now:
            in_window = worktime.work_seconds(now, min(five_reset, end), work_days, tz)

        def quota_through(until: float) -> float:
            """The weekly quotas that the 5-hour windows let through before ``until``."""
            pct, start = 0.0, now
            if five_reset is not None and five_reset > now:
                start = five_reset
                if in_window > 0:
                    spent = worktime.work_seconds(now, min(until, five_reset, end), work_days, tz)
                    pct = five_headroom_pct * spent / in_window
            if until > start:
                pct += spendable_seconds(start, until, work_days, tz) / FIVE_HOURS_S * window_pct
            # No windows and no limit (0 * inf) is no fuel, not NaN.
            return pct / 100.0 * week_pct_per_window / 100.0 if pct else 0.0

        # A redemption newer than the reading keeps its place at the end.
        queue = sorted([(_deadline(b, end), b.kind) for b in open_now for _ in range(b.count)]
                       + [(end, r.kind) for r in pending])
        total = quota_through(end)
        quota = left = max(0.0, 100.0 - weekly_pct) / 100.0
        used = refunded = 0.0
        for deadline, kind in queue:
            used += min(quota, max(0.0, min(total, quota_through(deadline)) - used))
            quota = 1.0
            # A full reset also gives back the 5-hour window it is redeemed in.
            if kind == "full" and window_pct > 0:
                refunded += window_pct / 100.0 * week_pct_per_window / 100.0
        used += min(quota, max(0.0, total + refunded - used))
        # The pace already counts the whole quota left as supply, reachable or not.
        reachable = max(0.0, used - left)
    return Fuel(float(n), reachable, len(this_week) - len(pending))


def fuel_for(
    book: Book,
    account: balance.Account,
    now: float,
    five_line: float,
    rate: Mapping | None,
    work_days: worktime.WorkDays = None,
    tz: tzinfo | None = None,
    *,
    reading_at: float | None = None,
    ends_at: float | None = None,
) -> Fuel:
    """``account_fuel`` of a measured ``balance.Account``; no fuel for an unmeasured one.

    ``rate`` is the account's row of ``budget_calibrate.rates``."""
    pct7, _ = balance._window(account.seven_day, now)
    if pct7 is None:
        return Fuel()
    pct5, reset5 = balance._window(account.five_hour, now)
    per_window = None
    if balance._plan_key(account.plan) in balance.NO_FIVE_HOUR_LIMIT_PLANS:
        per_window, reset5 = math.inf, None
    elif rate and rate.get("weekPerPct") and rate.get("fivePerPct"):
        per_window = 100.0 * rate["fivePerPct"] / rate["weekPerPct"]
    return account_fuel(
        book, account.id, now, balance._next_weekly_reset(account.seven_day, now), pct7,
        work_days, tz, reading_at=reading_at, week_pct_per_window=per_window,
        five_reset=reset5, five_headroom_pct=max(0.0, five_line - (pct5 or 0.0)),
        window_pct=five_line, ends_at=ends_at,
    )


def with_fuel(
    accounts: Sequence[balance.Account],
    now: float,
    book: Book,
    billing: Mapping[int, billing_dates.Billing],
    rates: Mapping[str, Mapping],
    five_lines: Mapping[int, float],
    work_days: worktime.WorkDays = None,
    tz: tzinfo | None = None,
    read_at: Mapping[int, float | None] | None = None,
) -> list[balance.Account]:
    """``accounts`` with their banked and redeemed resets and the end of a
    subscription that will not renew. An unknown gain adds nothing."""
    out = []
    for a in accounts:
        ends = billing_dates.ends_at(billing.get(a.id), tz)
        fuel = fuel_for(book, a, now, five_lines[a.id], rates.get(str(a.id)), work_days, tz,
                        reading_at=(read_at or {}).get(a.id), ends_at=ends)
        out.append(replace(a, extra=fuel.reachable or 0.0, redeemed=fuel.redeemed, ends_at=ends))
    return out


def _earliest(*times: float | None) -> float | None:
    return min((t for t in times if t is not None), default=None)


def _deadline(b: Banked, stop: float | None) -> float:
    end = _earliest(b.expires_at, stop)
    return math.inf if end is None else end


# --- hint --------------------------------------------------------------------


def last_work_moment(now: float, end: float, work_days: worktime.WorkDays,
                     tz: tzinfo | None) -> float | None:
    """The end of the last work time in ``[now, end)``; None with none."""
    last = None
    for _, last in worktime.work_spans(now, end, work_days, tz):
        pass
    return last


def redeem_hint(
    book: Book,
    account: int,
    now: float,
    weekly_reset: float | None,
    weekly_pct: float,
    fuel: Fuel,
    work_days: worktime.WorkDays = None,
    tz: tzinfo | None = None,
    ends_at: float | None = None,
) -> dict | None:
    """When the user should redeem the next weekly or full reset; None with none to redeem.

    ``action``: ``redeem_now`` (the weekly quota is nearly spent),
    ``spend_first`` (redeeming now would forfeit what is left) or
    ``no_gain`` (the quota left already fills the work time before the weekly
    reset). ``latestAt`` is the last moment it can be redeemed in work time:
    the expiry, the weekly reset or the end of the last work time, whichever
    comes first. With an expiry after the weekly reset, ``keepsForNextWeek``
    is true: an unused reset is not lost at that reset. ``ends_at``: see
    ``account_fuel``. ``gainKnown`` is false when the reachable part is not known.
    """
    stop = _earliest(weekly_reset, ends_at)
    best: tuple[float, Banked] | None = None
    for b in book.banked:
        if b.account != account or b.kind not in WEEKLY_KINDS or not _live(b, now):
            continue
        end = _deadline(b, stop)
        latest = last_work_moment(now, end, work_days, tz) if math.isfinite(end) else None
        if latest is not None and (best is None or latest < best[0]):
            best = latest, b
    if best is None:
        return None
    latest, b = best
    if fuel.reachable is not None and fuel.reachable <= 0:
        action = "no_gain"
    elif weekly_pct >= REDEEM_AT_PCT:
        action = "redeem_now"
    else:
        action = "spend_first"
    return {
        "accountId": account,
        "kind": b.kind,
        "action": action,
        "latestAt": iso(latest),
        "expiresAt": iso(b.expires_at),
        "keepsForNextWeek": weekly_reset is not None
        and all(t is None or t > weekly_reset for t in (b.expires_at, ends_at)),
        "gainKnown": fuel.reachable is not None,
    }


def sort_hints(hints: Sequence[dict | None]) -> list[dict]:
    """The hints with something to gain, the earliest ``latestAt`` first."""
    return sorted((h for h in hints if h and h["action"] != "no_gain"), key=lambda h: h["latestAt"])
