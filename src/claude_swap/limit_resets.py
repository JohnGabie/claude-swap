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
seconds; ``work_seconds(start, end)`` gives the work time of a span.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.exceptions import ConfigError, LockError
from claude_swap.locking import FileLock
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

WorkSeconds = Callable[[float, float], float]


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
              count: int = 1, now: float | None = None) -> Book:
    """Record ``count`` resets; replaces the entry of the same account, kind and expiry.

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
        kept = tuple(b for b in book.banked if (b.account, b.kind, b.expires_at) != key)
        return _write(root, replace(book, banked=(*kept, new)))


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


# --- fuel --------------------------------------------------------------------


@dataclass(frozen=True)
class Fuel:
    """The weekly fuel the resets add to one account's current week, in weekly quotas.

    ``banked``: resets that can still be redeemed in work time this week.
    ``reachable``: the part of them that can also be spent before the weekly
    reset, given the 5-hour limit; None = not known. ``redeemed``: resets
    already redeemed this week and visible in the reading. ``unknown``: Fable
    resets, gain not known.
    """

    banked: float = 0.0
    reachable: float | None = 0.0
    redeemed: int = 0
    unknown: int = 0


def account_fuel(
    book: Book,
    account: int,
    now: float,
    weekly_reset: float | None,
    weekly_pct: float,
    work_seconds: WorkSeconds,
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
    until the normal weekly reset. What cannot pass through the 5-hour windows
    of the work time left until then is not reachable: the reachable part is
    ``min(n, max(0, through - weekly quota left))``.

    ``week_pct_per_window`` is the weekly percent that a full 5-hour window
    spends (100 * fivePerPct / weekPerPct): None when it is not known, then
    ``reachable`` is None; ``math.inf`` for a plan with no 5-hour limit. The
    window open now ends at ``five_reset`` and lets ``five_headroom_pct`` more
    through; a later one lets ``window_pct`` (the 5-hour line) through. Later
    windows are counted up, so the result is an upper bound.

    ``ends_at`` is the end of a subscription that will not renew: it stops the
    account, and its resets, before ``weekly_reset``.

    A reset redeemed after ``reading_at`` is not in the usage percent yet:
    until a newer reading arrives it still counts as banked, so the pace does
    not jump in between.
    """
    if weekly_reset is None or weekly_reset <= now:
        return Fuel()
    end = weekly_reset if ends_at is None else min(weekly_reset, ends_at)
    mine = [b for b in book.banked if b.account == account and _live(b, now)]
    open_now = [b for b in mine if b.kind in WEEKLY_KINDS
                and work_seconds(now, _deadline(b, end)) > 0]
    this_week = [r for r in book.redeemed if r.account == account and r.kind in WEEKLY_KINDS
                 and weekly_reset - WEEK_S <= r.at <= now]
    pending = [r for r in this_week if reading_at is not None and r.at > reading_at]
    n = sum(b.count for b in open_now) + len(pending)
    reachable: float | None = float(n)
    if n and week_pct_per_window is None:
        reachable = None
    elif n:
        start, through = now, 0.0
        if five_reset is not None and five_reset > now:
            start, through = five_reset, five_headroom_pct
        through += math.ceil(work_seconds(start, end) / FIVE_HOURS_S) * window_pct
        # A full reset also gives back the 5-hour window it is redeemed in.
        fulls = sum(b.count for b in open_now if b.kind == "full")
        fulls += sum(1 for r in pending if r.kind == "full")
        through += fulls * window_pct
        left = max(0.0, 100.0 - weekly_pct) / 100.0
        # No windows and no limit (0 * inf) is no fuel, not NaN.
        spend = through / 100.0 * week_pct_per_window / 100.0 if through else 0.0
        reachable = max(0.0, min(float(n), spend - left))
    return Fuel(float(n), reachable, len(this_week) - len(pending),
                sum(b.count for b in mine if b.kind == "fable"))


def _earliest(*times: float | None) -> float | None:
    return min((t for t in times if t is not None), default=None)


def _deadline(b: Banked, stop: float | None) -> float:
    end = _earliest(b.expires_at, stop)
    return math.inf if end is None else end


def pace_terms(capacity: float, used: float, elapsed: float, fuel: Fuel = Fuel()) -> tuple[float, float]:
    """``(used, line)`` of one account for the fleet pace ``sum(used) / sum(line)``.

    ``used`` and ``elapsed`` are shares, 0..1. The account's week holds
    ``1 + reachable + redeemed`` quotas: ``capacity * (used + redeemed)`` over
    ``capacity * (1 + reachable + redeemed) * elapsed``. With no resets these
    are ``capacity * used`` and ``capacity * elapsed``. An unknown ``reachable``
    adds nothing.

    Redeeming sets the used percent to 0 and takes one from the bank. Counting
    only the bank would then drop the pace to 0, as if the week were untouched.
    So a redeemed reset stays in both terms until the weekly reset. The pace
    moves only by the quota that was forfeited: redeeming at 90% used, half
    way through the week, takes it from 0.9 to 1.0 (with the bank reachable).
    """
    total = 1.0 + (fuel.reachable or 0.0) + fuel.redeemed
    return capacity * (used + fuel.redeemed), capacity * total * elapsed


# --- hint --------------------------------------------------------------------


def last_work_moment(now: float, end: float, work_seconds: WorkSeconds) -> float | None:
    """The end of the last work time in ``[now, end)``, to the second; None with none."""
    if end <= now or work_seconds(now, end) <= 0:
        return None
    low, high = now, end
    while high - low > 1.0:
        middle = (low + high) / 2.0
        if work_seconds(middle, end) > 0:
            low = middle
        else:
            high = middle
    return high


def redeem_hint(
    book: Book,
    account: int,
    now: float,
    weekly_reset: float | None,
    weekly_pct: float,
    work_seconds: WorkSeconds,
    fuel: Fuel,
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
        latest = last_work_moment(now, end, work_seconds) if math.isfinite(end) else None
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
