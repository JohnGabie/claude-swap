"""Acceptance of the dated work schedule: hand-computed figures, end to end.

The fleet and the clock are fixed. Each expected number is derived in the
comment beside it from the calendar alone.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from claude_swap import (
    autoswitch, balance, budget, budget_source, cli, mcp_server, paths, settings,
    work_schedule, worktime,
)

TZ = timezone(timedelta(hours=-3))
H = 3600.0
MON_FRI = "mon-fri"

# Wed until noon, Thu and Fri off, back on Mon 4 Jan / back on Fri 1 Jan.
UNTIL_MONDAY = "2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off"
UNTIL_FRIDAY = "2026-12-30=00:00-12:00,2026-12-31=off"


def at(*args) -> float:
    return datetime(*args, tzinfo=TZ).timestamp()


NOW = at(2026, 12, 29, 1, 31)  # a Tuesday
# (id, plan, weekly percent, next weekly reset)
FLEET = (
    (1, "pro", 86.0, at(2026, 12, 29, 4, 0)),
    (3, "pro", 47.0, at(2027, 1, 2, 10, 0)),
    (4, "pro", 46.0, at(2027, 1, 3, 6, 0)),
    (5, "max", 46.0, at(2027, 1, 4, 5, 0)),
)


def iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def raw(number, plan, pct, reset, now=NOW, five=0.0, five_reset=None) -> dict:
    return {
        "id": number, "plan": plan, "status": "ok", "fetchedAt": iso(now),
        "fiveHour": {"pct": five, "resetsAt": iso(five_reset)},
        "sevenDay": {"pct": pct, "resetsAt": iso(reset)},
    }


def payload(now=NOW) -> dict:
    return {"accounts": [raw(*row, now=now) for row in FLEET]}


def fleet_budget(exceptions: str | None, now=NOW, **kw) -> dict:
    return budget.build_budget(
        payload(now), now, threshold=99.0,
        work_days=worktime.build_calendar(MON_FRI, exceptions), tz=TZ, **kw,
    )


def elapsed(result: dict) -> dict:
    return {a["id"]: a["sevenDay"]["elapsedPct"] for a in result["accounts"]}


# --- pace -----------------------------------------------------------------


def test_no_exception_keeps_the_figures_of_the_weekly_pattern():
    # Read from the version without exceptions at 2026-12-29T04:31:20Z.
    now = at(2026, 12, 29, 1, 31, 20)
    result = fleet_budget(None, now)
    assert elapsed(result) == {1: 97.94, 3: 21.27, 4: 21.27, 5: 17.1}
    assert result["fleet"]["weekUsedPct"] == 51.12
    assert result["fleet"]["weekElapsedPct"] == 28.25
    assert result["fleet"]["paceRatio"] == 1.81
    assert result["reason"] == (
        "the fleet is at 181% of the pace that uses the whole week; "
        "it ends before its resets; 4 of 4 accounts usable"
    )


def test_back_on_monday():
    # Passed work hours: 25h31 since Mon 00:00 (accounts 3, 4), 20h31 since
    # Mon 05:00 (account 5). Weeks: 24+24+12 = 60 h; 19+24+12+5 = 60 h.
    # Account 1 ends before the exceptions: (120 - 2h29) / 120 = 97.93%.
    result = fleet_budget(UNTIL_MONDAY)
    assert elapsed(result) == {1: 97.93, 3: 42.53, 4: 42.53, 5: 34.19}
    # Used 4.09 units; line .979306 + 2 * .425278 + 5 * .341944 = 3.539583.
    assert result["fleet"]["paceRatio"] == pytest.approx(4.09 / 3.539583, abs=0.001)
    assert result["advice"] == "slow_down"


def test_back_on_friday():
    # Friday adds 24 h to the weeks of accounts 3, 4 and 5: 84 h each.
    result = fleet_budget(UNTIL_FRIDAY)
    assert elapsed(result) == {1: 97.93, 3: 30.38, 4: 30.38, 5: 24.42}
    # Line .979306 + 2 * .303770 + 5 * .244246 = 2.808075.
    assert result["fleet"]["paceRatio"] == pytest.approx(4.09 / 2.808075, abs=0.001)


def test_whole_week_off_has_no_work_time_left():
    off = ",".join(f"{date(2026, 12, 28) + timedelta(days=i)}=off" for i in range(8))
    result = fleet_budget(off)
    shares = elapsed(result)
    assert (shares[3], shares[4], shares[5]) == (100.0, 100.0, 100.0)
    # Account 1 worked Tue 04:00 to Fri 24:00; its Mon and Tue are off too.
    assert shares[1] == 100.0
    assert result["fleet"]["paceRatio"] == pytest.approx(4.09 / 8, abs=0.001)
    assert result["advice"] == "can_speed_up"


def test_worked_saturday_counts_until_the_reset():
    # Sat 2 Jan 00:00 to the 10:00 reset adds 10 h: 25h31 of 130 h.
    assert elapsed(fleet_budget("2027-01-02=on"))[3] == 19.63


# --- work time of one day -------------------------------------------------


@pytest.mark.parametrize("work, hours", [
    ("off", 0.0), ("on", 24.0), ("00:00-12:00", 12.0),
    ("09:00-12:00+14:00-18:00", 7.0), ("18:00-24:00", 6.0), ("00:00-24:00", 24.0),
])
def test_hours_of_one_date(work, hours):
    days = worktime.build_calendar(MON_FRI, f"2026-12-30={work}")
    start, end = at(2026, 12, 30), at(2026, 12, 31)
    assert worktime.work_seconds(start, end, days, TZ) == hours * H
    # The next date keeps the weekly pattern.
    assert worktime.work_seconds(end, end + 24 * H, days, TZ) == 24 * H


def test_a_range_to_midnight_meets_the_next_date():
    days = worktime.build_calendar(MON_FRI, "2026-12-30=18:00-24:00,2026-12-31=00:00-02:00")
    assert worktime.work_seconds(at(2026, 12, 30), at(2027, 1, 1), days, TZ) == 8 * H
    assert worktime.work_seconds(at(2026, 12, 30, 23), at(2026, 12, 31, 1), days, TZ) == 2 * H


@pytest.mark.parametrize("day, work, hours", [
    # Clocks jump from 02:00 to 03:00: one hour of the date does not exist.
    (date(2026, 3, 8), "on", 23.0), (date(2026, 3, 8), "01:00-04:00", 2.0),
    # Clocks go from 02:00 back to 01:00: one hour happens twice.
    (date(2026, 11, 1), "on", 25.0), (date(2026, 11, 1), "00:00-03:00", 4.0),
])
def test_summer_time_changes_count_real_hours(day, work, hours):
    try:
        zone = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        pytest.skip("no time zone database")
    days = worktime.build_calendar(MON_FRI, f"{day}={work}")  # both are Sundays
    start = datetime(day.year, day.month, day.day, tzinfo=zone).timestamp()
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone).timestamp()
    assert worktime.work_seconds(start, end, days, zone) == hours * H


# --- reachable tokens -----------------------------------------------------


@pytest.mark.parametrize("exceptions, tokens", [
    (None, 4950),                       # 24 h: 5 windows
    ("2026-12-30=00:00-12:00", 4950),   # the horizon ends at noon: nothing is lost
    ("2026-12-30=off", 2970),           # Tue 12:00 to 24:00: 3 windows
    ("2026-12-29=off,2026-12-30=off", 0),
    ("2026-12-29=off", 2970),           # Wed 00:00 to 12:00: 3 windows
])
def test_reachable_tokens_leave_out_time_off(exceptions, tokens):
    # One full 5-hour window gives 99 points * 10 = 990 tokens; the week holds
    # 100 * 100 = 10000, so the windows are the limit.
    now = at(2026, 12, 29, 12, 0)
    result = budget.build_budget(
        {"accounts": [raw(1, "pro", 0.0, now + 100 * H, now=now)]}, now, threshold=99.0,
        token_rates={"1": {"weekPerPct": 100.0, "fivePerPct": 10.0, "confidence": "high"}},
        horizon_hours=(24,), work_days=worktime.build_calendar(MON_FRI, exceptions), tz=TZ,
    )
    assert result["horizons"][0]["reachableTokens"] == tokens


# --- one schedule for the engine and the budget ---------------------------


def test_time_off_changes_the_engine_order():
    # Wed 08:00. Normal week: 56 h of 120 passed (51 h for account 5), f = 1,
    # deficits 4: +0.67, 3: -0.33, 5: -3.5. With Wed noon as the end, 4 h (9 h
    # for account 5) are left, less than each need (8.4, 8.6 and 43 h): all
    # are guard accounts, the earliest reset first.
    now = at(2026, 12, 30, 8, 0)
    accounts = [
        balance.Account(n, plan, balance.Window(0.0, None), balance.Window(pct, reset))
        for n, plan, pct, reset in FLEET[1:]
    ]

    def order(exceptions):
        days = worktime.build_calendar(MON_FRI, exceptions)
        return balance.rank(accounts, now, threshold=99.0, work_days=days, tz=TZ)

    assert order(None) == [4, 3, 5]
    assert order(UNTIL_MONDAY) == [3, 4, 5]


@pytest.mark.parametrize("exceptions", [None, UNTIL_MONDAY, "not a schedule"])
def test_engine_and_budget_read_the_same_schedule(tmp_path, exceptions):
    section = {"workDays": MON_FRI}
    if exceptions is not None:
        section["workExceptions"] = exceptions
    (tmp_path / "settings.json").write_text(json.dumps({"autoswitch": section}), encoding="utf-8")
    engine = autoswitch._work_days_of(settings.load_settings(tmp_path), tmp_path)
    assert engine == budget_source.work_days(tmp_path)
    good = exceptions if exceptions == UNTIL_MONDAY else None
    assert engine == worktime.build_calendar(MON_FRI, good)


# --- MCP tools ------------------------------------------------------------


@pytest.fixture
def tools(monkeypatch, tmp_path):
    """The registered MCP tools on a temporary home, at ``NOW``, zone -03:00."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX only")
    found = {}

    class Server:
        def __init__(self, *_args, **_kwargs):
            pass

        def tool(self):
            def register(function):
                found[function.__name__] = function
                return function
            return register

        def run(self):
            pass

    (tmp_path / "settings.json").write_text(json.dumps(
        {"schemaVersion": 1, "autoswitch": {"workDays": MON_FRI, "threshold": 99.0}, "other": {"a": 1}}
    ), encoding="utf-8")
    monkeypatch.setenv("TZ", "<-03>3")
    time.tzset()
    monkeypatch.setattr(mcp_server, "_server_class", lambda: Server)
    monkeypatch.setattr(paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_pace_payload", lambda: (payload(), 0))
    monkeypatch.setattr(work_schedule, "time", SimpleNamespace(time=lambda: NOW))
    assert mcp_server.run() == 0
    yield SimpleNamespace(**found, file=tmp_path / "settings.json")
    monkeypatch.undo()
    time.tzset()


def dates(result: dict) -> dict:
    return {row["date"]: row["work"] for row in result["workExceptions"]}


def test_mcp_set_get_and_clear(tools):
    first = tools.set_work_schedule("2026-12-30", "00:00-12:00")
    assert first["before"]["paceRatio"] == pytest.approx(4.09 / 2.259444, abs=0.001)
    result = tools.set_work_schedule("2026-12-31", "off", end_date="2027-01-01")
    assert result["status"] == "ok"
    assert result["after"]["paceRatio"] == pytest.approx(4.09 / 3.539583, abs=0.001)
    expected = {"2026-12-30": "00:00-12:00", "2026-12-31": "off", "2027-01-01": "off"}
    schedule = tools.get_work_schedule()
    assert dates(schedule) == expected
    assert (schedule["today"], schedule["weekday"], schedule["workDays"]) == ("2026-12-29", "tue", MON_FRI)

    # A new plan for one date replaces it and leaves the others.
    assert dates(tools.set_work_schedule("2026-12-30", "off")) == {**expected, "2026-12-30": "off"}
    assert dates(tools.clear_work_schedule("2026-12-31", "2027-01-01")) == {"2026-12-30": "off"}
    cleared = tools.clear_work_schedule(everything=True)
    assert dates(cleared) == {}
    assert cleared["after"]["paceRatio"] == first["before"]["paceRatio"]

    stored = json.loads(tools.file.read_text(encoding="utf-8"))
    assert stored["other"] == {"a": 1}
    assert stored["autoswitch"] == {"workDays": MON_FRI, "threshold": 99.0}


@pytest.mark.parametrize("args", [
    ("30/12/2026", "off"), ("2026-02-30", "off"), ("tomorrow", "off"),
    ("2026-12-30", "until noon"), ("2026-12-30", ""), ("2026-12-30", "12:00-09:00"),
    ("2026-12-30", "09:00-24:30"), ("2026-12-30", "off", "2026-12-29"),
    ("2026-12-30", "off", "2037-12-30"),
])
def test_mcp_bad_input_writes_nothing(tools, args):
    before = tools.file.read_bytes()
    result = tools.set_work_schedule(*args)
    assert result["status"] == "error" and result["error"]
    assert tools.file.read_bytes() == before


def test_mcp_clear_without_a_target_writes_nothing(tools):
    tools.set_work_schedule("2026-12-30", "off")
    before = tools.file.read_bytes()
    assert tools.clear_work_schedule()["status"] == "error"
    assert tools.file.read_bytes() == before
