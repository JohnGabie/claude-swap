"""Billing dates of the accounts, entered by the user.

The profile endpoint cannot tell a cancelled subscription from one that will
renew (see ``subscription``), so nothing here is inferred: the user gives the
date and says whether the subscription renews. This module makes no network
call and reads no credential. The file ``billing_dates.json`` in the backup
root holds account numbers and dates: no email, no name.

A record has a billing day of the month, a concrete date, or both:

- ``day``: the next date is the first such day from today on; a month that is
  too short uses its last day. It advances by itself.
- ``date``: a concrete date. With ``renews`` False it is the end of the
  subscription and never advances, also after it has passed. Otherwise it
  counts only until it passes; after that the ``day``, if given, takes over.

``renews`` False needs a ``date``: a recurring day has no end. The
subscription then ends at the start of that local day, the earliest moment
the date allows, because the hour is not known.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import logging
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from claude_swap.exceptions import ConfigError, LockError
from claude_swap.locking import FileLock
from claude_swap.printer import warning
from claude_swap.settings import atomic_write_json

FILENAME = "billing_dates.json"
SCHEMA_VERSION = 1
# The years a new date may have. A stored date outside them is still read.
YEARS = range(2000, 2101)

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class Billing:
    """``renews`` None means not known."""

    day: int | None = None
    date: dt.date | None = None
    renews: bool | None = None


def make(day: int | None = None, on: str | dt.date | None = None,
         renews: bool | None = None) -> Billing:
    """A validated record; ``on`` is a date or its ISO text. ``ValueError`` for a bad value."""
    if day is not None and (isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 31):
        raise ValueError("the billing day must be a whole number from 1 to 31")
    if isinstance(on, str):
        try:
            on = dt.datetime.strptime(on, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError(f"the date must be YYYY-MM-DD; got {on!r}") from None
    elif on is not None and (isinstance(on, dt.datetime) or not isinstance(on, dt.date)):
        raise ValueError("the date must be YYYY-MM-DD")
    if renews is not None and not isinstance(renews, bool):
        raise ValueError("renews must be true, false or unknown")
    if day is None and on is None:
        raise ValueError("give a billing day, a date, or both")
    if renews is False and on is None:
        raise ValueError("a subscription that does not renew needs its end date")
    return Billing(day, on, renews)


# --- storage -----------------------------------------------------------------


def _account(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("account must be a whole number of 1 or more")
    return value


def _read(root: Path) -> dict[int, Billing]:
    path = Path(root) / FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            raise ValueError("unknown format")
        accounts = raw.get("accounts")
        if not isinstance(accounts, dict) or not all(isinstance(r, dict) for r in accounts.values()):
            raise ValueError("accounts must be an object of objects")
        return {
            _account(int(number)): make(r.get("day"), r.get("date"), r.get("renews"))
            for number, r in accounts.items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"could not read {path}: {e}; fix or delete it") from e


def load(root: Path) -> dict[int, Billing]:
    """The records by account number. An unreadable file reads as none."""
    try:
        return _read(root)
    except ConfigError:
        return {}


@contextmanager
def _locked(root: Path):
    lock = FileLock(Path(root) / f".{FILENAME}.lock")
    if not lock.acquire():
        raise LockError(f"{FILENAME} is in use by another process")
    try:
        yield
    finally:
        lock.release()


def _write(root: Path, records: dict[int, Billing]) -> dict[int, Billing]:
    records = dict(sorted(records.items()))
    atomic_write_json(Path(root) / FILENAME, {
        "schemaVersion": SCHEMA_VERSION,
        "accounts": {
            str(number): {"day": b.day, "date": b.date.isoformat() if b.date else None,
                          "renews": b.renews}
            for number, b in records.items()
        },
    })
    return records


def set_billing(root: Path, account: int, day: int | None = None,
                on: str | dt.date | None = None,
                renews: bool | None = None) -> dict[int, Billing]:
    """Replace the record of ``account``. Raises ``ValueError`` for a bad value and
    ``ConfigError`` when the file is unreadable; nothing is written in either case."""
    _account(account)
    record = make(day, on, renews)
    if record.date is not None and record.date.year not in YEARS:
        raise ValueError(f"the year must be from {YEARS[0]} to {YEARS[-1]}")
    with _locked(root):
        return _write(root, {**_read(root), account: record})


def clear_billing(root: Path, account: int | None = None) -> dict[int, Billing]:
    """Forget the record of ``account``, or every record with None."""
    if account is not None:
        _account(account)
    with _locked(root):
        records = _read(root)
        return _write(root, {n: b for n, b in records.items()
                             if account is not None and n != account})


@contextmanager
def renumbered(root: Path, moves: Mapping[int, int | None]):
    """Hold the store while the body commits new account numbers, then apply ``moves``
    (old number -> new number; None forgets the record).

    A busy store raises ``LockError`` before the body runs. When the body raises,
    nothing is written. A failure after the body is only reported: the new
    numbers are already committed. The lock is a leaf: nothing else but the other
    record store's lock may be taken inside it.
    """
    with _locked(root):
        yield
        try:
            records = _read(root)
            if moves.keys() & records.keys():
                kept = {moves.get(n, n): b for n, b in records.items()}
                kept.pop(None, None)
                _write(root, kept)
        except (OSError, ConfigError) as e:
            _logger.error("%s was not renumbered: %s", FILENAME, e)
            warning(f"{FILENAME} still has the old account numbers; check its records")


# --- dates -------------------------------------------------------------------


def _on_day(year: int, month: int, day: int) -> dt.date:
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def next_date(record: Billing, today: dt.date) -> dt.date | None:
    """The next billing date from ``today`` on; None when a passed date has no
    recurring day. An end date (``renews`` False) is returned as it is."""
    if record.renews is False:
        return record.date
    if record.date is not None and record.date >= today:
        return record.date
    if record.day is None:
        return None
    this_month = _on_day(today.year, today.month, record.day)
    if this_month >= today:
        return this_month
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return _on_day(year, month, record.day)


def ends_at(record: Billing | None, tz: dt.tzinfo | None = None) -> float | None:
    """POSIX seconds of the end of a subscription that does not renew: the local
    midnight that starts its date. None when it renews or that is not known, and
    then no calculation changes. ``tz`` None is the machine's zone."""
    if record is None or record.renews is not False or record.date is None:
        return None
    d = record.date
    if d.year <= 1970:  # long past; the platform may have no timestamp for it
        return 0.0
    if d.year > YEARS[-1]:
        return None
    return dt.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()


def fuel_end(weekly_reset: float | None, end: float | None) -> float | None:
    """The moment the current weekly quota stops: the weekly reset or the end of the
    subscription, whichever comes first."""
    if end is None:
        return weekly_reset
    return end if weekly_reset is None else min(weekly_reset, end)


def refills(weekly_reset: float | None, end: float | None) -> bool:
    """True when the account still exists at its weekly reset, so the quota comes back."""
    return weekly_reset is not None and (end is None or weekly_reset < end)


def fields(record: Billing | None, today: dt.date) -> dict:
    """The additive budget fields of one account."""
    if record is None:
        return {"nextBillingAt": None, "renews": "unknown"}
    when = next_date(record, today)
    word = {True: "yes", False: "no", None: "unknown"}[record.renews]
    return {"nextBillingAt": when.isoformat() if when else None, "renews": word}
