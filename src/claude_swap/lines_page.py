"""The lines window (SL3, SL6): its page, how the tray drives its window, and what the page calls.

The general lines (``autoswitch.threshold`` and ``autoswitch.weeklyThreshold``) are edited here; an
account's own lines are only shown. ``LinesWindow`` opens the window beside the pill gear and hides it;
``LinesWindowApi`` is what the page calls through ``pywebview.api``. The pure parts (the card ``lines``
field, the general lines) are import-safe without pywebview.

Privacy (SL6, AE0): the account email is the one identity field of the page, the ``email`` of each
account of ``get()``, checked by ``pill.account_email``. No organization name, card title, card tag or
token reaches the page or a return value, and no email reaches a log line. A failure returns a fixed
text and logs its exception type name only.

With ``Details`` the window also edits the dates that differ from the work days, and per account the
subscription date and the banked limit resets. The stores own the rules; this module turns what a
person types (``30/12``, ``12``, ``até 12h``) into their values, and shows theirs as text.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from claude_swap import billing_dates, fleet_page, limit_resets, lines, work_schedule, worktime
from claude_swap.models import AccountPolicy
from claude_swap.pill import account_email
from claude_swap.settings import AutoSwitchSettings
from claude_swap.tray import THRESHOLD_MAX, THRESHOLD_MIN

_logger = logging.getLogger("claude-swap")

LINES_TITLE = "cswap lines"
LINES_W, LINES_H = 320, 520
RELOAD_S = 30  # the page reads its data again this often while the window is open
RESET_THRESHOLD = AutoSwitchSettings().threshold  # "Restaurar padrão" (SL3)
FIVE_KEY, WEEK_KEY = "autoswitch.threshold", "autoswitch.weeklyThreshold"
DAYS_KEY = "autoswitch.workDays"
DAY_BOXES = (("Seg", "Segunda-feira"), ("Ter", "Terça-feira"), ("Qua", "Quarta-feira"), ("Qui", "Quinta-feira"),
             ("Sex", "Sexta-feira"), ("Sáb", "Sábado"), ("Dom", "Domingo"))

WRITE_FAILED = "Não foi possível salvar o limite."
READ_FAILED = "Não foi possível ler os limites."
CLOSE_FAILED = "Não foi possível fechar a janela."
DATES_FAILED = "Confira a data e o horário. Nada foi salvo."
BILLING_FAILED = "Confira o dia ou a data. Nada foi salvo."
RESET_FAILED = "Confira a validade. Nada foi salvo."
USED_FAILED = "Não foi possível dar baixa no reset."
DETAILS_READ_FAILED = "Não foi possível ler datas, assinaturas e resets."
RESET_KINDS = (("full", "Completo"), ("weekly", "Semanal"), ("5-hour", "5 horas"), ("fable", "Fable"))
YEAR_SHOWN_AFTER_DAYS = 180  # a date farther than this shows its year


def _days_text(value) -> str:
    """The normal form of a stored work-days text; a missing or bad one reads as ``all`` (WD2)."""
    try:
        return worktime.format_days(worktime.parse_days(value))
    except ValueError:
        return "all"


def _number(value) -> bool:
    """An int or a finite float; a bool is not a number here."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ---- the effective lines (SL2, SL6) --------------------------------------------------------

def line_fields(policy: AccountPolicy, threshold: float, weekly_threshold: float | None) -> dict:
    """One account's effective lines, and which of them are its own: ``{five, week, own5, ownWeek}``."""
    five, weekly = lines.account_lines(policy, threshold, weekly_threshold)
    return {"five": float(five), "week": float(lines.effective_weekly(five, weekly)),
            "own5": policy.threshold is not None, "ownWeek": policy.weekly_threshold is not None}


def general_lines(threshold: float, weekly_threshold: float | None) -> dict:
    """The effective general lines: ``{five, week}``; an unset weekly line is the 5-hour line."""
    return {"five": float(threshold), "week": float(lines.effective_weekly(threshold, weekly_threshold))}


def with_lines(cards: list[dict], policies: dict, threshold: float, weekly_threshold: float | None) -> list[dict]:
    """Copies of the cards, each with its ``lines`` field; an account the store does not know gets the general lines."""
    out = []
    for card in cards:
        shown = dict(card)
        shown["lines"] = line_fields(policies.get(card.get("num")) or AccountPolicy(), threshold, weekly_threshold)
        out.append(shown)
    return out


def _use(card: dict, label: str) -> float | None:
    """The current use of one window of a card, or None with no reading."""
    row = next((r for r in card.get("rows") or () if r.get("label") == label), None)
    pct = row.get("pct") if row else None
    return float(pct) if _number(pct) else None


# ---- dates, subscription and resets ----------------------------------------------------------

@dataclass(frozen=True)
class Details:
    """The stores behind the dates, the subscription and the resets. A write raises on a bad value or
    returns a dict with ``status`` ``error``; in both cases it stored nothing. ``num`` is the account number.

    - ``schedule()``: ``{"workExceptions": [{"date": "2026-12-30", "work": "off"}, ...]}``.
    - ``set_dates(start, end, work)`` and ``clear_dates(start, end)``: ISO dates, ``end`` inclusive.
    - ``billing(num)``: ``{"day": int | None, "date": ISO | None, "renews": bool | None}`` or None.
    - ``set_billing(num, day, date, renews)``; ``clear_billing(num)``.
    - ``resets()``: ``[{"account", "kind", "count", "expiresAt"}]``, expired ones left out.
    - ``add_reset(num, kind, expires_at, count)`` sets the count of that kind and expiry (POSIX seconds
      or None); ``use_reset(num, kind)``; ``remove_reset(num, kind)``.
    """

    schedule: Callable[[], dict]
    set_dates: Callable[[str, str, str], object]
    clear_dates: Callable[[str, str], object]
    billing: Callable[[int], dict | None]
    set_billing: Callable[[int, int | None, str | None, bool | None], object]
    clear_billing: Callable[[int], object]
    resets: Callable[[], list[dict]]
    add_reset: Callable[[int, str, float | None, int], object]
    use_reset: Callable[[int, str], object]
    remove_reset: Callable[[int, str], object]
    now: Callable[[], float] = time.time


def local_details(root: Path) -> Details:
    """The stores in the backup root ``root``: ``work_schedule``, ``billing_dates`` and ``limit_resets``."""

    def billing(num: int) -> dict | None:
        record = billing_dates.load(root).get(num)
        return None if record is None else {
            "day": record.day, "date": record.date.isoformat() if record.date else None, "renews": record.renews}

    return Details(
        schedule=lambda: work_schedule.get(root),
        set_dates=lambda start, end, work: work_schedule.set_dates(root, start, end, work),
        clear_dates=lambda start, end: work_schedule.clear(root, start, end),
        billing=billing,
        set_billing=lambda num, day, on, renews: billing_dates.set_billing(root, num, day, on, renews),
        clear_billing=lambda num: billing_dates.clear_billing(root, num),
        resets=lambda: [limit_resets.entry(b) for b in limit_resets.load(root).banked],
        add_reset=lambda num, kind, until, count: limit_resets.set_reset(root, num, kind, until, count),
        use_reset=lambda num, kind: limit_resets.mark_used(root, num, kind),
        remove_reset=lambda num, kind: limit_resets.remove(root, num, kind),
    )


def typed_date(text, near: date) -> date:
    """A typed ``dd/mm`` or ``dd/mm/yyyy``; with no year, the one that puts it nearest to ``near``."""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", text.strip()) if isinstance(text, str) else None
    if m is None:
        raise ValueError("not a dd/mm date")
    day, month = int(m[1]), int(m[2])
    if m[3]:
        return date(int(m[3]), month, day)
    found = []
    for year in (near.year - 1, near.year, near.year + 1):
        try:
            found.append(date(year, month, day))
        except ValueError:  # 29/02 outside a leap year
            continue
    if not found:
        raise ValueError("no such date")
    return min(found, key=lambda d: abs((d - near).days))


def _typed_time(text: str) -> str:
    m = re.fullmatch(r"(\d{1,2})(?:[:h](\d{2})|h)?", text.strip())
    if m is None:
        raise ValueError("not a time")
    return f"{int(m[1]):02d}:{m[2] or '00'}"


def typed_hours(text) -> str:
    """Typed hours as the store's ranges: ``8h-12h, 14:00-18:00`` or ``até 12h`` (from midnight)."""
    if not isinstance(text, str):
        raise ValueError("not hours")
    ranges = []
    for part in re.split(r"[,;+]", text.lower().replace("–", "-")):
        until = re.fullmatch(r"\s*at[ée]\s+(.+)", part)
        ends = ["0", until[1]] if until else part.split("-")
        if len(ends) != 2:
            raise ValueError("not a range")
        ranges.append(f"{_typed_time(ends[0])}-{_typed_time(ends[1])}")
    return "+".join(ranges)


def typed_expiry(text, now: float) -> float | None:
    """A typed ``dd/mm`` (the end of that local day) or ``dd/mm hh:mm``; empty is no expiry."""
    if not isinstance(text, str):
        raise ValueError("not a date")
    if not text.strip():
        return None
    day_text, _, hour = text.strip().partition(" ")
    day = typed_date(day_text, datetime.fromtimestamp(now).date())
    hh, mm = _typed_time(hour).split(":") if hour.strip() else ("23", "59")
    return datetime(day.year, day.month, day.day, int(hh), int(mm)).timestamp()


def _short(day: date, today: date) -> str:
    return day.strftime("%d/%m" if abs((day - today).days) <= YEAR_SHOWN_AFTER_DAYS else "%d/%m/%Y")


def _work_text(work: str) -> str:
    if work in ("off", "on"):
        return "folga" if work == "off" else "dia todo"
    return ", ".join(
        f"até {part[6:]}" if part.startswith("00:00-") else part.replace("-", "–") for part in work.split("+"))


def exception_rows(entries: list[dict], today: date) -> list[dict]:
    """The dates of today and later for the page, equal consecutive ones as one row."""
    runs: list[list] = []
    for entry in sorted(entries, key=lambda e: e["date"]):
        day = date.fromisoformat(entry["date"])
        if day < today:
            continue
        if runs and runs[-1][2] == entry["work"] and day == runs[-1][1] + timedelta(days=1):
            runs[-1][1] = day
        else:
            runs.append([day, day, entry["work"]])

    def name(day):
        return f"{DAY_BOXES[day.weekday()][0]} {_short(day, today)}"

    return [{"start": a.isoformat(), "end": b.isoformat(), "work": _work_text(work),
             "when": name(a) if a == b else f"{name(a)} a {name(b)}"} for a, b, work in runs]


def reset_rows(entries: list[dict], today: date) -> dict[int, list[dict]]:
    """Per account, one row for each kind: how many, and when the first of them expires."""
    names = dict(RESET_KINDS)
    grouped: dict[tuple[int, str], list] = {}
    for entry in entries:
        until = entry.get("expiresAt")
        when = None if until is None else datetime.fromisoformat(until.replace("Z", "+00:00")).astimezone()
        row = grouped.setdefault((entry["account"], entry["kind"]), [0, None])
        row[0] += entry["count"]
        if when is not None and (row[1] is None or when < row[1]):
            row[1] = when
    out: dict[int, list[dict]] = {}
    for kind, name in names.items():
        for (num, found), (count, when) in grouped.items():
            if found != kind:
                continue
            until = None
            if when is not None:
                until = _short(when.date(), today) + ("" if (when.hour, when.minute) == (23, 59) else when.strftime(" %H:%M"))
            out.setdefault(num, []).append({"kind": kind, "name": name, "count": count, "until": until})
    return out


def _billing_row(raw: dict | None) -> dict:
    raw = raw or {}
    text = ""
    if raw.get("date"):
        text = date.fromisoformat(raw["date"]).strftime("%d/%m/%Y")
    elif raw.get("day"):
        text = str(raw["day"])
    renews = raw.get("renews")
    return {"text": text, "renews": renews if isinstance(renews, bool) else None}


# ---- the window --------------------------------------------------------------------------

class LinesWindow:
    """Open or hidden state of the lines window. ``gtk(fn)`` runs ``fn(view)`` on the GTK loop;
    ``anchor()`` is ``PillController.gear_anchor()``."""

    def __init__(self, gtk, anchor):
        self._gtk = gtk
        self._anchor = anchor
        self._open = threading.Event()

    @property
    def is_open(self) -> bool:
        return self._open.is_set()

    def open(self) -> None:
        x, y = fleet_page.panel_position(self._anchor(), size=(LINES_W, LINES_H))
        self._open.set()

        def show(view):
            view.window.show_all()
            view.window.deiconify()
            view.window.present()  # the keyboard focus, so Esc closes it
            view.window.move(x, y)  # after mapping, which can recentre the window
            view.webview.run_javascript("window.linesOpen&&window.linesOpen()", None, None, None)

        self._gtk(show)

    def close(self) -> None:
        self._open.clear()

        def hide(view):
            view.webview.run_javascript("window.linesClosed&&window.linesClosed()", None, None, None)
            view.window.hide()

        self._gtk(hide)

    def toggle(self) -> None:
        """The pill gear: the first click opens the window, the second hides it."""
        self.close() if self.is_open else self.open()


# ---- what the page calls -------------------------------------------------------------------

class LinesWindowApi:
    """``pywebview.api`` of the lines page: ``get()``, ``set(key, value)`` and ``close()`` (SL6).

    ``core()`` gives the core settings, ``policies()`` the account policies, ``cards()`` the tray's latest
    cards in pill order, ``auto()`` the auto-switch state. ``save_settings`` is ``DesktopApi.save_settings``;
    ``on_close`` hides the window; ``on_saved`` asks the tray for a refresh. ``details`` (a ``Details``)
    adds the dates, the subscriptions and the resets; without it the page does not show them.
    """

    def __init__(self, core, policies, cards, auto, save_settings, on_close, on_saved, details=None):
        self._core = core
        self._policies = policies
        self._cards = cards
        self._auto = auto
        self._save_settings = save_settings
        self._on_close = on_close
        self._on_saved = on_saved
        self._details = details

    def get(self) -> dict:
        try:
            core = self._core()
            policies = self._policies()
            accounts = []
            for card in self._cards():
                num = card.get("num")
                fields = line_fields(policies.get(num) or AccountPolicy(), core.threshold, core.weekly_threshold)
                accounts.append({"num": num, **fields, "use5": _use(card, "5h"), "useWeek": _use(card, "7d"),
                                 "email": account_email(card.get("email"))})
            shown = {"five": float(core.threshold),
                    "week": None if core.weekly_threshold is None else float(core.weekly_threshold),
                    "autoSwitch": self._auto() is True,
                    "workDays": _days_text(getattr(core, "work_days", "all")), "accounts": accounts}
            return shown if self._details is None else self._with_details(shown)
        except Exception as e:  # noqa: BLE001 - the page keeps its last data
            _logger.warning("lines window read failed: %s", type(e).__name__)
            return {"ok": False, "error": READ_FAILED}

    def _with_details(self, shown: dict) -> dict:
        """``shown`` with the stores' data; the lines still show when a store cannot be read."""
        store = self._details
        try:
            today = datetime.fromtimestamp(store.now()).date()
            exceptions = exception_rows(store.schedule().get("workExceptions") or [], today)
            resets = reset_rows(store.resets(), today)
            extra = {a["num"]: {"billing": _billing_row(store.billing(int(a["num"]))),
                                "resets": resets.get(int(a["num"]), [])} for a in shown["accounts"]}
        except Exception as e:  # noqa: BLE001 - one bad store must not hide the lines
            _logger.warning("lines window details read failed: %s", type(e).__name__)
            return {**shown, "detailsError": DETAILS_READ_FAILED}
        return {**shown, "exceptions": exceptions, "accounts": [{**a, **extra[a["num"]]} for a in shown["accounts"]]}

    def _change(self, key: str, value) -> dict:
        """One write to a store of ``Details``."""
        write, failed = _DETAIL_WRITES[key]
        try:
            if self._details is None or not isinstance(value, dict):
                raise ValueError("no store or no value")
            if "num" in value and str(value["num"]) not in {str(c.get("num")) for c in self._cards()}:
                raise ValueError("unknown account")
            res = write(self._details, value)
        except ValueError:  # what the person typed
            return {"ok": False, "error": failed}
        except Exception as e:  # noqa: BLE001 - the page shows the fixed text
            _logger.warning("lines window write failed: %s", type(e).__name__)
            return {"ok": False, "error": failed}
        if isinstance(res, dict) and res.get("status") == "error":
            return {"ok": False, "error": failed}
        self._on_saved()
        return {"ok": True, "error": None}

    def set(self, key, value=None) -> dict:
        try:
            if isinstance(key, str) and key in _DETAIL_WRITES:
                return self._change(key, value)
            core = self._write(key, value)
            if core is None:
                return {"ok": False, "error": WRITE_FAILED}
            res = self._save(core)
            if not (isinstance(res, dict) and res.get("ok") is True):
                return {"ok": False, "error": WRITE_FAILED}
            self._on_saved()
            return {"ok": True, "error": None}
        except Exception as e:  # noqa: BLE001 - the page shows the fixed text
            _logger.warning("lines window write failed: %s", type(e).__name__)
            return {"ok": False, "error": WRITE_FAILED}

    def close(self) -> dict:
        try:
            self._on_close()
            return {"ok": True, "error": None}
        except Exception as e:  # noqa: BLE001
            _logger.warning("lines window close failed: %s", type(e).__name__)
            return {"ok": False, "error": CLOSE_FAILED}

    @staticmethod
    def _write(key, value) -> dict | None:
        """The core settings one ``set`` writes, or None for a bad input."""
        if key == "reset":
            return {FIVE_KEY: RESET_THRESHOLD, WEEK_KEY: None}
        if key == "workDays":
            if value is None:  # a missing value reads as all days when stored, but a write needs a text
                return None
            try:
                return {DAYS_KEY: worktime.format_days(worktime.parse_days(value))}
            except ValueError:
                return None
        if key == "week" and value is None:
            return {WEEK_KEY: None}
        if key not in ("five", "week") or not _number(value) or not THRESHOLD_MIN <= value <= THRESHOLD_MAX:
            return None
        return {FIVE_KEY if key == "five" else WEEK_KEY: value}

    def _save(self, core: dict):
        """``save_settings`` in a worker thread (a running engine restarts there); its result."""
        box: dict = {}

        def work():
            try:
                box["res"] = self._save_settings(core, {})
            except Exception as e:  # noqa: BLE001
                box["error"] = type(e).__name__

        worker = threading.Thread(target=work, name="cswap-lines-save", daemon=True)
        worker.start()
        worker.join()
        if "error" in box:
            _logger.warning("lines window write failed: %s", box["error"])
        return box.get("res")


def _set_dates(store: Details, value: dict):
    start = typed_date(value.get("start"), datetime.fromtimestamp(store.now()).date())
    end = typed_date(value["end"], start) if value.get("end") else start
    work = value.get("work")
    if end < start or work not in ("off", "on", "hours"):
        raise ValueError("bad dates")
    return store.set_dates(start.isoformat(), end.isoformat(),
                           typed_hours(value.get("hours")) if work == "hours" else work)


def _set_billing(store: Details, value: dict):
    text, renews, num = value.get("text"), value.get("renews"), int(value["num"])
    if not isinstance(text, str) or not (renews is None or isinstance(renews, bool)):
        raise ValueError("bad subscription")
    text, today = text.strip(), datetime.fromtimestamp(store.now()).date()
    if not text:
        if renews is not None:  # an answer with no date has nothing to act on
            raise ValueError("a date is missing")
        return store.clear_billing(num)
    if text.isdecimal():
        if not 1 <= int(text) <= 31:
            raise ValueError("no such day")
        if renews is False:  # an end needs a date: the next such day
            when = billing_dates.next_date(billing_dates.make(day=int(text)), today)
            return store.set_billing(num, None, when.isoformat(), False)
        return store.set_billing(num, int(text), None, renews)
    when = typed_date(text, today)
    if when < today and renews is not False:
        raise ValueError("a next date is not in the past")
    had = store.billing(num) or {}
    day = had.get("day") if had.get("date") == when.isoformat() else None  # the same date keeps its recurring day
    return store.set_billing(num, day, when.isoformat(), renews)


def _add_reset(store: Details, value: dict):
    num, kind = int(value["num"]), value.get("kind")
    if kind not in dict(RESET_KINDS):
        raise ValueError("unknown kind")
    until = typed_expiry(value.get("until"), store.now())
    if until is not None and until <= store.now():
        raise ValueError("already expired")
    have = sum(
        e["count"] for e in store.resets() if (e["account"], e["kind"]) == (num, kind) and until == (
            None if e.get("expiresAt") is None else datetime.fromisoformat(e["expiresAt"].replace("Z", "+00:00")).timestamp()))
    return store.add_reset(num, kind, until, have + 1)


# What ``set`` writes to ``Details``: the writer, and the text of a refusal.
_DETAIL_WRITES = {
    "addDates": (_set_dates, DATES_FAILED),
    "clearDates": (lambda store, v: store.clear_dates(str(v["start"]), str(v["end"])), DATES_FAILED),
    "billing": (_set_billing, BILLING_FAILED),
    "addReset": (_add_reset, RESET_FAILED),
    "useReset": (lambda store, v: store.use_reset(int(v["num"]), str(v["kind"])), USED_FAILED),
    "removeReset": (lambda store, v: store.remove_reset(int(v["num"]), str(v["kind"])), RESET_FAILED),
}


# ---- the page --------------------------------------------------------------------------------
# Frame A of the mock "Limites no pill", with the FP2 colours. Dark only, as the fleet panel.

LINES_PAGE = r"""<!doctype html><meta charset=utf-8><title>cswap lines</title><style>
:root{color-scheme:dark;--surface:#000000;--raised:#121A1C;--track:#1E2426;--ink:#F4EEDB;--ink2:#CFC6A8;--muted:#8F8873;
 --grid:rgba(233,216,166,.08);--spent:#0A9396;--avail:#94D2BD;--warning:#EE9B00;--critical:#CF4332}
*{box-sizing:border-box}
html,body{margin:0;width:320px;height:520px;overflow:hidden;background:#000000}
body{font:13px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);user-select:none;cursor:default;
 display:flex;flex-direction:column;padding:16px 18px 12px;background:var(--surface)}
.head{display:flex;justify-content:space-between;align-items:center;gap:10px}
h1{font:650 14px/1.2 system-ui,sans-serif;margin:0}
.x{width:24px;height:24px;border-radius:7px;display:grid;place-items:center;color:var(--ink2);background:var(--raised);
 cursor:pointer;font-size:12px;flex:none}
.x:hover{color:var(--ink)}
.sub{color:var(--muted);font-size:11.5px;margin:2px 0 10px}
.off{color:var(--muted);font-size:11.5px;margin:-6px 0 10px}
.off[hidden]{display:none}
.row{margin-bottom:12px}
.top{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px}
.top i{font-style:normal;color:var(--ink2)}
.top em{font-style:normal;font:650 15px/1 system-ui,sans-serif;font-variant-numeric:tabular-nums}
.hint{color:var(--muted);font-size:11px;margin-top:4px}
input[type=range]{-webkit-appearance:none;appearance:none;display:block;width:100%;height:18px;margin:0;background:transparent;
 outline:none;--c:var(--spent);--p:0%}
input[type=range].week{--c:var(--avail)}
input[type=range]:disabled{--c:#3A4446}
input[type=range]::-webkit-slider-runnable-track{height:4px;border-radius:2px;
 background:linear-gradient(to right,var(--c) var(--p),var(--track) var(--p))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:16px;height:16px;margin-top:-6px;border-radius:50%;
 background:var(--ink);box-shadow:0 0 0 3px rgba(244,238,219,.15);cursor:pointer}
input[type=range]:disabled::-webkit-slider-thumb{background:#5A6466;cursor:default}
.tg{display:flex;align-items:center;gap:8px;color:var(--ink2);font-size:12px;margin-top:8px;cursor:pointer;width:max-content}
.tg input{display:none}
.tg u{width:26px;height:15px;border-radius:8px;background:var(--track);position:relative;flex:none}
.tg u::after{content:"";position:absolute;left:2px;top:2px;width:11px;height:11px;border-radius:50%;background:var(--muted)}
.tg input:checked+u{background:var(--spent)}
.tg input:checked+u::after{left:13px;background:var(--ink)}
.days{display:flex;gap:4px}
.day{flex:1;cursor:pointer}
.day input{display:none}
.day u{display:block;text-decoration:none;text-align:center;font-size:11.5px;line-height:1;padding:6px 0;border-radius:6px;
 background:var(--raised);color:var(--muted)}
.day input:checked+u{background:var(--spent);color:var(--ink)}
.sec{border-top:1px solid var(--grid);padding-top:10px;flex:1;min-height:0;display:flex;flex-direction:column}
.sec>b{display:block;font:600 11px/1 system-ui,sans-serif;color:var(--muted);letter-spacing:.05em;text-transform:uppercase;
 margin-bottom:6px}
.accs{flex:1;min-height:0;overflow-y:auto;margin:0 -6px}
.acc{display:grid;grid-template-columns:28px 1fr auto;align-items:center;gap:8px;padding:5px 6px;border-radius:8px}
.acc:hover{background:var(--raised)}
.acc .n{font:650 12px/1 system-ui,sans-serif;color:var(--ink2)}
.acc .v{color:var(--muted);font-size:11.5px;font-variant-numeric:tabular-nums}
.acc.em{align-items:start}
.acc.em .n{line-height:17px}
.acc.em .chip{align-self:center}
.acc .id{display:flex;flex-direction:column;min-width:0}
.acc .e{color:var(--ink);font-size:12px;line-height:17px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chip{font:600 11px/1 system-ui,sans-serif;padding:3px 7px;border-radius:6px;white-space:nowrap;background:var(--raised);
 color:var(--muted)}
.chip.own{background:rgba(238,155,0,.14);color:var(--warning)}
.body{flex:1;min-height:0;display:flex;flex-direction:column}
.body>.row{flex:none}
.body.more{overflow-y:auto;margin:0 -12px 0 -6px;padding:0 6px}
.body::-webkit-scrollbar{width:6px}
.body::-webkit-scrollbar-thumb{background:#3A4446;border-radius:3px}
.body.more .sec,.body.more .accs{flex:none;overflow:visible}
[hidden]{display:none!important}
button,.in,select{font:inherit;color:var(--ink)}
button{border:0;cursor:pointer;background:none;padding:0}
button:focus-visible,.in:focus-visible,select:focus-visible,.seg input:focus-visible+u,.acc:focus-visible{outline:2px solid var(--avail);outline-offset:1px}
.link{color:var(--avail);font-size:12px;padding:3px 0}
.btn{background:var(--spent);border-radius:6px;font-size:12px;line-height:1;padding:7px 12px}
.mini{background:var(--track);border-radius:6px;font-size:11.5px;line-height:1;padding:5px 8px}
.del{color:var(--muted);width:22px;height:22px;border-radius:6px;font-size:11px;flex:none}
.del:hover{color:var(--ink);background:var(--track)}
.item{display:flex;align-items:center;gap:6px;font-size:12px;min-height:26px}
.item span{flex:1;min-width:0;font-variant-numeric:tabular-nums}
.item span i{font-style:normal;color:var(--muted)}
.exl{margin-top:6px}
.form{display:flex;flex-direction:column;gap:8px;background:var(--raised);border-radius:8px;padding:10px;margin-top:6px}
.line{display:flex;gap:6px;align-items:center}
.line>label{flex:1;min-width:0;color:var(--muted);font-size:11px}
.in,select{display:block;width:100%;height:28px;margin-top:2px;padding:0 8px;border:1px solid #3A4446;border-radius:6px;
 background:var(--surface);font-size:12px;user-select:text}
select{padding:0 2px}
.line>label.k{flex:1.35}
.in::placeholder{color:var(--muted)}
.seg{display:flex;gap:4px;border:0;margin:0;padding:0;min-width:0}
.seg legend{color:var(--muted);font-size:11px;padding:0;margin-bottom:2px}
.seg label{flex:1;cursor:pointer}
.seg input{position:absolute;opacity:0;width:0;height:0}
.seg u{display:block;text-decoration:none;text-align:center;font-size:11.5px;line-height:1;padding:7px 0;border-radius:6px;
 background:var(--track);color:var(--ink2);white-space:nowrap}
.seg input:checked+u{background:var(--spent);color:var(--ink)}
.acc.tap{cursor:pointer}
.acc .m{color:var(--avail);font-size:11.5px}
.acc.tap[aria-expanded=true]{background:var(--raised);border-radius:8px 8px 0 0}
.det{background:var(--raised);border-radius:0 0 8px 8px;padding:4px 10px 10px;margin-bottom:6px;display:flex;flex-direction:column;gap:8px}
.det h2{font:600 11.5px/1.2 system-ui,sans-serif;color:var(--ink2);margin:4px 0 0}
.det hr{width:100%;border:0;border-top:1px solid var(--grid);margin:2px 0 0}
.err{color:var(--critical);font-size:11.5px;margin-top:6px}
.err:empty{display:none}
.foot{display:flex;justify-content:space-between;align-items:center;margin-top:8px;color:var(--muted);font-size:11.5px}
.foot a{color:var(--avail);text-decoration:none;cursor:pointer}
</style>
<div class=head><h1>Limites de troca</h1><b class=x id=close title="Fechar">&#x2715;</b></div>
<div class=sub>Quando a conta ativa chega na linha, o cswap troca de conta.</div>
<div class=off id=off hidden>Auto-switch desligado: os limites valem quando ligar.</div>
<div class=body id=body>
<div class=row>
 <div class=top><i>Sessão de 5 h</i><em id=v5>&ndash;</em></div>
 <input id=s5 class=five type=range min=__MIN__ max=__MAX__ step=1>
 <div class=hint id=h5>&nbsp;</div>
</div>
<div class=row>
 <div class=top><i>Semana</i><em id=vw>&ndash;</em></div>
 <input id=sw class=week type=range min=__MIN__ max=__MAX__ step=1>
 <label class=tg><input type=checkbox id=same><u></u>Igual à de 5 h</label>
</div>
<div class=row>
 <div class=top><i>Dias de trabalho</i></div>
 <div class=days>__DAYS__</div>
 <div class=hint>O ritmo conta só esses dias. Uso fora deles é exceção.</div>
 <div id=exs hidden>
  <div class=exl id=exl></div>
  <button class=link id=exadd type=button>+ Dia diferente</button>
  <form class=form id=exf hidden>
   <div class=line><label>De<input class=in id=exa placeholder="dd/mm" autocomplete=off></label>
    <label>Até (opcional)<input class=in id=exb placeholder="dd/mm" autocomplete=off></label></div>
   <fieldset class=seg id=exw><label><input type=radio name=exk id=exoff value=off checked><u>Folga</u></label>
    <label><input type=radio name=exk id=exon value=on><u>Dia todo</u></label>
    <label><input type=radio name=exk id=exhrs value=hours><u>Horário</u></label></fieldset>
   <div class=line id=exh hidden><label>Horário<input class=in id=exr placeholder="até 12h ou 8h-12h, 14h-18h" autocomplete=off></label></div>
   <div class=line><button class=btn type=submit>Salvar</button><button class=mini id=exc type=button>Cancelar</button></div>
  </form>
 </div>
</div>
<div class=sec><b>Por conta</b><div class=accs id=accs></div></div>
</div>
<div class=err id=err></div>
<div class=foot><span>Salvo ao soltar</span><a id=reset href="#">Restaurar padrão</a></div>
<script>
const $=id=>document.getElementById(id);
const LMIN=__MIN__,LMAX=__MAX__,RELOAD_MS=__RELOAD_MS__;
const FAIL='__FAIL__';
const s5=$('s5'),sw=$('sw'),same=$('same');
let timer=null,held=false,waiting=null,last=null;
// The open account, what is typed and not saved in its forms, and the reset that waits for a yes.
// The periodic read does not redraw over typed text; a redraw after an action puts it back.
let open=null,drafts={},force=false,asking=null,adding=false;
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// A whole number has no decimal; any other value has one, with a comma ("99,9")
const lnum=v=>{const r=Math.round(Number(v)*10)/10;return Number.isInteger(r)?String(r):r.toFixed(1).replace('.',',');};
const slider=v=>String(Math.min(LMAX,Math.round(Number(v))));
const use=v=>typeof v==='number'?Math.round(v)+'%':'–';
function chip(a){
 if(!(a.own5||a.ownWeek)) return '<span class=chip>geral</span>';
 const t=[a.own5?'5 h '+lnum(a.five):'',a.ownWeek?'sem '+lnum(a.week):''].filter(Boolean).join(' · ');
 return `<span class="chip own">${t}</span>`;
}
// An account with an email (AE1): "#n" and the email on the first line, the use text on the second line
const usev=a=>`<span class=v>5 h ${use(a.use5)} · sem ${use(a.useWeek)}</span>`;
const row=a=>a.email
 ?`<div class="acc em"><span class=n>#${esc(a.num)}</span><span class=id><span class=e title="${esc(a.email)}">${esc(a.email)}</span>${usev(a)}</span>${chip(a)}</div>`
 :`<div class=acc><span class=n>#${esc(a.num)}</span>${usev(a)}${chip(a)}</div>`;
const KINDS=__KINDS__;
// The closed account says in one line what was recorded for it
function memo(a){
 const b=a.billing,n=a.resets.reduce((s,r)=>s+r.count,0),t=[];
 if(b.text) t.push((b.renews===false?'acaba ':b.renews?'renova ':'assinatura ')+(/^\d+$/.test(b.text)?'dia '+b.text:b.text));
 if(n) t.push(n===1?'1 reset guardado':n+' resets guardados');
 return t.length?`<span class=m>${esc(t.join(' · '))}</span>`:'';
}
const opt=(a,v,label)=>`<label><input type=radio name=renews value="${v}"${String(a.billing.renews)===v?' checked':''}><u>${label}</u></label>`;
function reset(a,r){
 const what=`${esc(r.name)}${r.count>1?' ×'+r.count:''} <i>${r.until?'até '+esc(r.until):'sem validade'}</i>`,k=`data-kind="${esc(r.kind)}"`;
 return asking===r.kind
  ?`<div class=item><span>Já usou no site do Claude?</span><button type=button class=mini data-do=yes ${k}>Sim</button><button type=button class=mini data-do=no ${k}>Não</button></div>`
  :`<div class=item><span>${what}</span><button type=button class=mini data-do=used ${k}>Usei</button><button type=button class=del data-do=drop ${k} aria-label="Remover ${esc(r.name)}" title="Remover">&#x2715;</button></div>`;
}
function full(a){
 const on=open===a.num,id=esc(a.num);
 const head=`<div class="acc em tap" role=button tabindex=0 data-acc="${id}" aria-expanded=${on}><span class=n>#${id}</span><span class=id>`
  +(a.email?`<span class=e title="${esc(a.email)}">${esc(a.email)}</span>`:'')+usev(a)+memo(a)+`</span>${chip(a)}</div>`;
 if(!on) return head;
 return head+`<div class=det><form data-form=billing class=det style="padding:0;margin:0">
 <div class=line><label>Assinatura vence<input class=in name=text value="${esc(a.billing.text)}" placeholder="dia 12 ou 12/01" autocomplete=off></label></div>
 <fieldset class=seg><legend>Renova?</legend>${opt(a,'true','Sim')}${opt(a,'false','Não')}${opt(a,'null','Não sei')}</fieldset>
 <div class=line><button class=btn type=submit>Salvar</button></div></form><hr>
 <h2>Resets guardados</h2>${a.resets.map(r=>reset(a,r)).join('')}
 <form data-form=reset class=line style="align-items:flex-end"><label class=k>Tipo<select name=kind>${KINDS.map(k=>`<option value="${k[0]}">${k[1]}</option>`).join('')}</select></label>
 <label>Válido até<input class=in name=until placeholder="dd/mm" autocomplete=off></label><button class=btn type=submit>Guardar</button></form></div>`;
}
function accounts(d){
 const more=d.accounts.some(a=>a.billing);
 $('body').className=more?'body more':'body';
 $('accs').innerHTML=d.accounts.map(a=>a.billing?full(a):row(a)).join('');
 for(const k in drafts){
  const f=accs.querySelector(`[data-form=${k}]`);
  if(f) for(const n in drafts[k]) f.elements[n].value=drafts[k][n];
 }
}
const dates=d=>d.exceptions.map(x=>`<div class=item><span>${esc(x.when)} <i>· ${esc(x.work)}</i></span><button type=button class=del data-start="${esc(x.start)}" data-end="${esc(x.end)}" aria-label="Remover ${esc(x.when)}" title="Remover">&#x2715;</button></div>`).join('');
function fill(s){s.style.setProperty('--p',((Number(s.value)-LMIN)/(LMAX-LMIN)*100).toFixed(2)+'%');}
function showFive(v){$('v5').textContent=lnum(v)+'%';$('h5').textContent='Troca quando a janela de 5 h passa de '+lnum(v)+'%.';fill(s5);}
function showWeek(v){$('vw').textContent=lnum(v)+'%';fill(sw);}
function paint(d){
 const wk=d.week==null?d.five:d.week;
 s5.value=slider(d.five);showFive(d.five);
 same.checked=d.week==null;sw.disabled=d.week==null;sw.value=slider(wk);showWeek(wk);
 dayset(d.workDays).forEach((v,i)=>{wd[i].checked=v;});
 $('off').hidden=d.autoSwitch===true;
 last=d;
 $('exs').hidden=!d.exceptions;
 if(d.exceptions) $('exl').innerHTML=dates(d);
 if(d.detailsError) $('err').textContent=d.detailsError;
 if(force||!Object.keys(drafts).length){force=false;accounts(d);}
}
// The work days (WD6): seven toggles; the text is the normal form of WD2 (runs of 3 or more as a-b)
const WD=['mon','tue','wed','thu','fri','sat','sun'],wd=WD.map((_,i)=>$('wd'+i));
function dayset(t){
 if(typeof t!=='string'||t==='all') return WD.map(()=>true);
 const on=WD.map(()=>false);
 t.split(',').forEach(p=>{const r=p.split('-'),a=WD.indexOf(r[0]),b=r.length>1?WD.indexOf(r[1]):a;
  for(let i=a;a>=0&&i<=b;i++) on[i]=true;});
 return on;
}
function dayform(on){
 const n=on.filter(Boolean).length;
 if(n===7) return 'all';
 const out=[];
 for(let i=0;i<7;i++){
  if(!on[i]) continue;
  let j=i;while(j+1<7&&on[j+1]) j++;
  if(j-i>=2) out.push(WD[i]+'-'+WD[j]); else for(let k=i;k<=j;k++) out.push(WD[k]);
  i=j;
 }
 return out.join(',');
}
const bridge=()=>window.pywebview&&pywebview.api;
function load(){
 if(!bridge()) return;
 pywebview.api.get().then(d=>{if(!(d&&Array.isArray(d.accounts)))return;if(held)waiting=d;else paint(d);},()=>{});
}
function write(key,value,done){
 if(!bridge()) return;
 pywebview.api.set(key,value).then(r=>{$('err').textContent=r&&r.ok===true?'':(r&&typeof r.error==='string'&&r.error)||FAIL;
   if(done&&r&&r.ok===true) done();load();},
  ()=>{$('err').textContent=FAIL;load();});
}
function close(){if(bridge())pywebview.api.close();}
// A read that lands while a slider is held waits for the release (SL3): a redraw would move the thumb mid-drag.
function release(){held=false;if(waiting){const d=waiting;waiting=null;paint(d);}}
const letGo=()=>setTimeout(release,0); // one turn later: the slider's own change event reads its value first
s5.addEventListener('pointerdown',()=>{held=true;});
sw.addEventListener('pointerdown',()=>{held=true;});
document.addEventListener('pointerup',letGo);
document.addEventListener('pointercancel',letGo);
s5.addEventListener('input',()=>{showFive(Number(s5.value));if(same.checked){sw.value=s5.value;showWeek(Number(sw.value));}});
s5.addEventListener('change',()=>write('five',Number(s5.value)));
sw.addEventListener('input',()=>showWeek(Number(sw.value)));
sw.addEventListener('change',()=>write('week',Number(sw.value)));
same.addEventListener('change',()=>{
 sw.disabled=same.checked;
 if(same.checked){sw.value=s5.value;showWeek(Number(sw.value));write('week',null);}
 else write('week',Number(sw.value));
});
wd.forEach(box=>box.addEventListener('change',()=>{
 const on=wd.map(b=>b.checked);
 if(!on.some(Boolean)){box.checked=true;return;} // the last day on cannot be turned off
 write('workDays',dayform(on));
}));
// Dates that differ from the work days
function dateForm(on){adding=on;$('exf').hidden=!on;$('exadd').hidden=on;(on?$('exa'):$('exadd')).focus();}
$('exadd').addEventListener('click',()=>dateForm(true));
$('exc').addEventListener('click',()=>{$('err').textContent='';dateForm(false);});
$('exw').addEventListener('change',()=>{$('exh').hidden=!$('exhrs').checked;if($('exhrs').checked)$('exr').focus();});
$('exf').addEventListener('submit',e=>{
 e.preventDefault();
 const work=$('exhrs').checked?'hours':$('exon').checked?'on':'off';
 write('addDates',{start:$('exa').value,end:$('exb').value.trim(),work,hours:$('exr').value},()=>{
  $('exa').value=$('exb').value=$('exr').value='';dateForm(false);});
});
$('exl').addEventListener('click',e=>{
 const b=e.target.closest('[data-start]');
 if(b) write('clearDates',{start:b.dataset.start,end:b.dataset.end});
});
// Accounts: a click, Enter or Space opens one; its forms and buttons act on the open one
const accs=$('accs');
function redraw(focus){if(last)accounts(last);const el=focus&&accs.querySelector(focus);if(el)el.focus();}
function toggle(num){asking=null;drafts={};open=open===num?null:num;$('err').textContent='';redraw(`[data-acc="${num}"]`);}
const saved=form=>()=>{delete drafts[form];asking=null;force=true;};
accs.addEventListener('click',e=>{
 const h=e.target.closest('[data-acc]'),b=e.target.closest('[data-do]');
 if(h) return toggle(h.dataset.acc);
 if(!b) return;
 const kind=b.dataset.kind,v={num:open,kind};
 if(b.dataset.do==='used'){asking=kind;redraw('[data-do=yes]');}
 else if(b.dataset.do==='no'){asking=null;redraw(`[data-do=used][data-kind="${kind}"]`);}
 else write(b.dataset.do==='yes'?'useReset':'removeReset',v,saved());
});
accs.addEventListener('keydown',e=>{
 const h=e.target.closest('[data-acc]');
 if(h&&(e.key==='Enter'||e.key===' ')){e.preventDefault();toggle(h.dataset.acc);}
});
accs.addEventListener('input',e=>{const f=e.target.form;drafts[f.dataset.form]=Object.fromEntries(new FormData(f));});
accs.addEventListener('submit',e=>{
 e.preventDefault();
 const f=e.target.elements;
 if(e.target.dataset.form==='billing')
  write('billing',{num:open,text:f.text.value,renews:{'true':true,'false':false}[f.renews.value]??null},saved('billing'));
 else write('addReset',{num:open,kind:f.kind.value,until:f.until.value},saved('reset'));
});
$('reset').addEventListener('click',e=>{e.preventDefault();write('reset',null);});
$('close').addEventListener('click',close);
document.addEventListener('keydown',e=>{
 if(e.key!=='Escape') return;
 if(adding) dateForm(false); // Esc leaves an open form first, then the window
 else if(open!==null) toggle(open);
 else close();
});
window.linesOpen=()=>{load();clearInterval(timer);timer=setInterval(load,RELOAD_MS);};
window.linesClosed=()=>{clearInterval(timer);drafts={};open=asking=null;};
window.addEventListener('pywebviewready',load);
</script>""".replace("__DAYS__", "".join(
    f'<label class=day title="{name}"><input type=checkbox id=wd{i}><u>{label}</u></label>'
    for i, (label, name) in enumerate(DAY_BOXES))).replace("__MIN__", str(THRESHOLD_MIN)).replace("__MAX__", str(THRESHOLD_MAX)).replace(
    "__RELOAD_MS__", str(RELOAD_S * 1000)).replace("__FAIL__", WRITE_FAILED).replace("__KINDS__", json.dumps(RESET_KINDS, ensure_ascii=False))
