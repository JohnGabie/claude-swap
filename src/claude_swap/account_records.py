"""Limit resets and billing dates behind the ``cswap mcp`` tools.

A thin layer over ``limit_resets`` and ``billing_dates``: it reads the text of
a tool call, checks the account number, and returns the record with the advice
before and after. Each function returns a dict with ``status`` ``ok``, or
``error`` with the reason in ``error``; on an error nothing was written.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, tzinfo
from pathlib import Path

from claude_swap import billing_dates, budget_source, limit_resets
from claude_swap.exceptions import ConfigError, LockError

RENEWS = {"yes": True, "no": False, "unknown": None}


def _advice(full: dict) -> dict:
    return {"advice": full["advice"], "paceRatio": full["fleet"]["paceRatio"], "reason": full["reason"]}


def _write(change: Callable[[], object], show: Callable[[], dict], now: float,
           account: int | None = None) -> dict:
    before = budget_source.current_budget(now)
    known = [a["id"] for a in before["accounts"]]
    try:
        if account is not None and known and account not in known:
            raise ValueError(f"there is no account {account}; the accounts are {known}")
        change()
    except (ValueError, ConfigError, LockError, OSError) as e:
        return {"status": "error", "error": f"{e}. Nothing was changed."}
    return {**show(), "before": _advice(before), "after": _advice(budget_source.current_budget(now))}


def _now(now: float | None) -> float:
    return time.time() if now is None else now


def resets(root: Path, now: float | None = None) -> dict:
    now = _now(now)
    fleet = budget_source.current_budget(now)["fleet"]
    return {
        "status": "ok",
        "resets": [limit_resets.entry(b) for b in limit_resets.load(root, now).banked],
        "bankedResetUnits": fleet["bankedResetUnits"],
        "redeemHints": fleet["redeemHints"],
    }


def set_reset(root: Path, account: int, kind: str, expires_at: str | None, count: int = 1,
              now: float | None = None, tz: tzinfo | None = None) -> dict:
    now = _now(now)

    def change():
        until = None if expires_at is None else limit_resets.parse_expiry(expires_at, tz)
        limit_resets.set_reset(root, account, kind, until, count, now)

    return _write(change, lambda: resets(root, now), now, account)


def use_reset(root: Path, account: int, kind: str, redeemed_at: str | None = None,
              now: float | None = None) -> dict:
    now = _now(now)

    def change():
        at = None if redeemed_at is None else limit_resets.parse_time(redeemed_at)
        limit_resets.mark_used(root, account, kind, at, now)

    return _write(change, lambda: resets(root, now), now)


def clear_resets(root: Path, account: int | None = None, kind: str | None = None,
                 everything: bool = False, now: float | None = None) -> dict:
    now = _now(now)

    def change():
        if everything == (account is not None or kind is not None):
            raise ValueError("give an account or a kind, or everything=true")
        limit_resets.remove(root, account, kind, now)

    return _write(change, lambda: resets(root, now), now)


def billing(root: Path, now: float | None = None, tz: tzinfo | None = None) -> dict:
    today = datetime.fromtimestamp(_now(now), tz).date()
    return {
        "status": "ok",
        "today": today.isoformat(),
        "billing": [
            {"account": number, "day": b.day, "date": b.date.isoformat() if b.date else None,
             **billing_dates.fields(b, today)}
            for number, b in billing_dates.load(root).items()
        ],
    }


def set_billing(root: Path, account: int, day: int | None = None, date: str | None = None,
                renews: str = "unknown", now: float | None = None, tz: tzinfo | None = None) -> dict:
    now = _now(now)

    def change():
        if renews not in RENEWS:
            raise ValueError("renews must be yes, no or unknown")
        billing_dates.set_billing(root, account, day, date, RENEWS[renews])

    return _write(change, lambda: billing(root, now, tz), now, account)


def clear_billing(root: Path, account: int | None = None, everything: bool = False,
                  now: float | None = None, tz: tzinfo | None = None) -> dict:
    now = _now(now)

    def change():
        if everything == (account is not None):
            raise ValueError("give an account, or everything=true")
        billing_dates.clear_billing(root, account)

    return _write(change, lambda: billing(root, now, tz), now)
