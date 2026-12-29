"""Dated work exceptions: the calendar, the setting, the strategy, the budget,
the fleet panel and the MCP schedule tools."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

from claude_swap import balance, budget, budget_source, fleet_view, work_schedule, worktime
from claude_swap.balance import Account, Window
from claude_swap.exceptions import ConfigError
from claude_swap.settings import (
    AutoSwitchSettings, load_settings, save_settings, set_setting, unset_setting,
)

TZ = timezone(timedelta(hours=-3))
H = 3600.0
MON_FRI = frozenset(range(5))
KEY = "autoswitch.workExceptions"


def at(*args) -> float:
    return datetime(*args, tzinfo=TZ).timestamp()


def cal(text: str, days="mon-fri"):
    return worktime.build_calendar(days, text)


NOW = at(2026, 12, 29, 1, 31)  # a Tuesday
RETURN_FRI = "2026-12-30=00:00-12:00,2026-12-31=off"
RETURN_MON = "2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off,2027-01-02=off,2027-01-03=off"


# --- calendar ----------------------------------------------------------------


@pytest.mark.parametrize("text, normal", [
    ("2026-12-31=OFF, 2026-12-30=00:00-12:00", "2026-12-30=00:00-12:00,2026-12-31=off"),
    ("2026-12-30=14:00-18:00+09:00-12:00", "2026-12-30=09:00-12:00+14:00-18:00"),
    ("2026-12-30=09:00-12:00+12:00-13:00+12:30-14:00", "2026-12-30=09:00-14:00"),
    ("2027-01-02=00:00-24:00", "2027-01-02=on"),
])
def test_exceptions_text_has_one_normal_form(text, normal):
    assert worktime.format_exceptions(worktime.parse_exceptions(text)) == normal


@pytest.mark.parametrize("bad", [
    "", "2026-12-30", "2026-12-30=", "2026-02-30=off", "30/12/2026=off", "20261230=off",
    "2026-12-30=12:00", "2026-12-30=12:00-09:00", "2026-12-30=22:00-02:00", "2026-12-30=9:00-12:00",
    "2026-12-30=00:00-24:01", "2026-12-30=00:60-12:00", "2026-12-30=off,2026-12-30=on", "2026-12-30=off,", 7,
])
def test_bad_exceptions_are_refused_and_read_as_none(bad):
    with pytest.raises(ValueError):
        worktime.parse_exceptions(bad)
    assert worktime.build_calendar("mon-fri", bad) == MON_FRI


def test_no_exception_keeps_the_plain_days():
    assert worktime.build_calendar("mon-fri", None) == MON_FRI
    assert worktime.build_calendar("all", None) is None


@pytest.mark.parametrize("text, days, hours", [
    ("2026-12-31=off", "mon-fri", 96),
    ("2026-12-30=00:00-12:00", "mon-fri", 108),
    ("2026-12-30=08:00-12:00+14:00-17:30", "mon-fri", 103.5),
    ("2027-01-02=on", "mon-fri", 144),  # a worked Saturday
    ("2026-12-31=off", "all", 144),
])
def test_an_exception_replaces_its_date(text, days, hours):
    monday = at(2026, 12, 28)
    assert worktime.work_seconds(monday, monday + 168 * H, cal(text, days), TZ) == hours * H


def test_a_range_is_clipped_to_the_span():
    c = cal("2026-12-30=08:00-12:00")
    assert worktime.work_seconds(at(2026, 12, 30, 10), at(2026, 12, 30, 20), c, TZ) == 2 * H


def test_a_week_with_no_work_time_has_passed():
    c = cal(",".join(f"2026-12-{d}=off" for d in range(21, 29)))
    reset = at(2026, 12, 28)
    assert worktime.work_share(reset, reset - 100 * H, c, TZ) == 1.0
    assert worktime.actual_week_hours(reset, c, TZ) == 120.0


def test_the_share_is_one_when_only_time_off_is_left():
    assert worktime.work_share(at(2027, 1, 2, 10), at(2026, 12, 30, 12), cal(RETURN_MON), TZ) == 1.0


# --- strategy ----------------------------------------------------------------


def _fleet():
    return [
        Account(3, "pro", Window(48.0, NOW + 2 * H), Window(47.0, at(2027, 1, 2, 10))),
        Account(4, "pro", Window(46.0, NOW + 2 * H), Window(46.0, at(2027, 1, 3, 6))),
        Account(5, "max", Window(43.0, NOW + 2 * H), Window(46.0, at(2027, 1, 4, 5))),
    ]


def test_an_exception_that_repeats_the_pattern_changes_nothing():
    same = cal("2026-12-30=on,2027-01-02=off")
    for fn in (balance.line_height, balance.fleet_pace, balance.work_rate):
        assert fn(_fleet(), NOW, same, TZ) == pytest.approx(fn(_fleet(), NOW, MON_FRI, TZ), abs=1e-12)


def test_work_rate_uses_the_hours_of_each_week():
    c = cal("2027-01-02=on")
    # A worked Saturday: 10 hours of it fall in the week of 3, all 24 in those of 4 and 5.
    rho = balance.fleet_pace(_fleet(), NOW, c, TZ)
    assert balance.work_rate(_fleet(), NOW, c, TZ) == pytest.approx(rho * (1 / 130 + 1 / 144 + 5 / 144))


def test_time_off_puts_first_the_quota_that_expires():
    accounts = [
        Account(1, "pro", Window(0.0, NOW + 2 * H), Window(10.0, at(2027, 1, 7, 12))),
        Account(2, "pro", Window(0.0, NOW + 2 * H), Window(60.0, at(2027, 1, 2, 10))),
    ]
    now = at(2026, 12, 30, 6)
    kw = {"threshold": 99.0, "candidate_margin": 0.0, "tz": TZ}
    assert balance.rank(accounts, now, work_days=MON_FRI, **kw) == [1, 2]
    assert balance.rank(accounts, now, work_days=cal(RETURN_MON), **kw) == [2, 1]


# --- budget ------------------------------------------------------------------


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pace():
    def acc(num, plan, five, week, reset):
        return {"id": num, "plan": plan, "status": "ok", "fetchedAt": iso(NOW - 60),
                "fiveHour": {"pct": five, "resetsAt": iso(NOW + 2 * H)},
                "sevenDay": {"pct": week, "resetsAt": iso(reset)}}
    return {"accounts": [
        acc(1, "pro", 99.0, 86.0, at(2026, 12, 29, 4)),
        acc(3, "pro", 48.0, 47.0, at(2027, 1, 2, 10)),
        acc(4, "pro", 46.0, 46.0, at(2027, 1, 3, 6)),
        acc(5, "max", 43.0, 46.0, at(2027, 1, 4, 5)),
    ]}


RATES = {str(n): {"weekPerPct": 100.0, "fivePerPct": 10.0, "confidence": "high"} for n in (1, 3, 4, 5)}


def build(days, now=NOW, **kw):
    return budget.build_budget(_pace(), now, threshold=99.0, work_days=days, tz=TZ, token_rates=RATES, **kw)


def test_time_off_lowers_the_pace_and_extra_work_raises_it():
    plain, friday, monday = (build(d)["fleet"]["paceRatio"] for d in (MON_FRI, cal(RETURN_FRI), cal(RETURN_MON)))
    assert plain == 1.81
    assert monday < friday < plain
    assert build(cal("2027-01-02=on,2027-01-03=on"))["fleet"]["paceRatio"] > plain


def test_the_budget_lists_the_schedule_from_today_on():
    b = build(cal("2026-12-28=off," + RETURN_FRI))
    assert b["schemaVersion"] == 1
    assert b["fleet"]["workDays"] == "mon-fri"
    assert b["fleet"]["workExceptions"] == [
        {"date": "2026-12-30", "work": "00:00-12:00"}, {"date": "2026-12-31", "work": "off"}]
    assert "work schedule counted: 2026-12-30 00:00-12:00, 2026-12-31 off" in b["reason"]
    assert "2026-12-31 to 2027-01-03 off" in build(cal(RETURN_MON))["reason"]
    assert build(MON_FRI)["fleet"]["workExceptions"] == []
    assert "schedule" not in build(MON_FRI)["reason"]


def _reach(days, hours=72):
    return build(days, horizon_hours=(hours,))["horizons"][0]["reachableTokens"]


def test_reachable_tokens_skip_time_off():
    everything_off = cal(",".join(f"{date(2026, 12, 29) + timedelta(days=i)}=off" for i in range(8)))
    assert _reach(everything_off) == 0
    assert 0 < _reach(cal(RETURN_MON)) < _reach(MON_FRI)
    # Weekly rest days stay reachable, and an exception that takes nothing away changes nothing.
    assert _reach(MON_FRI) == _reach(None) == _reach(cal("2026-12-30=on"))


def test_the_fleet_panel_counts_the_exceptions():
    days = fleet_view._work_days(build(cal(RETURN_MON)))
    assert days == cal(RETURN_MON)
    inputs = [(6000.0, 10.0, at(2027, 1, 2, 10))]
    now = at(2026, 12, 30, 2)
    # 10 work hours are left before the reset, against 70 with the weekly days alone.
    assert fleet_view._sustainable_at(inputs, now, now, days, TZ) == pytest.approx(10.0)
    assert fleet_view._sustainable_at(inputs, now, now, MON_FRI, TZ) == pytest.approx(6000 / (70 * 60))
    # After the reset: the hours of that week (Sat 2 to Sat 9 January, all five week days).
    after = at(2027, 1, 5)
    assert fleet_view._sustainable_at(inputs, now, after, days, TZ) == pytest.approx(1000 / (120 * 60))


# --- setting -----------------------------------------------------------------


def test_the_setting_round_trips_and_a_bad_stored_value_reads_as_none(tmp_path):
    assert set_setting(tmp_path, KEY, "2026-12-31=OFF") == "2026-12-31=off"
    assert load_settings(tmp_path).work_exceptions == "2026-12-31=off"
    with pytest.raises(ConfigError, match="workExceptions"):
        set_setting(tmp_path, KEY, "tomorrow=off")
    assert load_settings(tmp_path).work_exceptions == "2026-12-31=off"
    assert unset_setting(tmp_path, KEY) is True
    assert load_settings(tmp_path).work_exceptions is None
    (tmp_path / "settings.json").write_text(json.dumps({"autoswitch": {"workDays": "mon-fri", "workExceptions": "x"}}))
    assert load_settings(tmp_path).work_exceptions is None
    assert budget_source.work_days(tmp_path) == MON_FRI
    save_settings(tmp_path, AutoSwitchSettings())
    assert load_settings(tmp_path) == AutoSwitchSettings()


def test_a_running_engine_follows_a_change_of_the_file(tmp_path):
    from claude_swap.autoswitch import _work_days_of

    settings = AutoSwitchSettings(work_days="mon-sat")  # as --work-days gives it
    assert _work_days_of(settings, tmp_path) == frozenset(range(6))
    set_setting(tmp_path, KEY, "2026-12-31=off")
    assert _work_days_of(settings, tmp_path) == cal("2026-12-31=off", "mon-sat")
    unset_setting(tmp_path, KEY)
    assert _work_days_of(settings, tmp_path) == frozenset(range(6))


# --- MCP tools ---------------------------------------------------------------

STORED = {"schemaVersion": 1, "mine": {"a": 1},
          "autoswitch": {"workDays": "mon-fri", "threshold": 99.0, "unknown": True}}


@pytest.fixture
def root(tmp_path, monkeypatch):
    from claude_swap import cli, paths

    (tmp_path / "settings.json").write_text(json.dumps(STORED))
    monkeypatch.setattr(paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_pace_payload", lambda: (_pace(), 0))
    return tmp_path


def raw(root):
    return json.loads((root / "settings.json").read_text())


def set_(root, start, end, work):
    return work_schedule.set_dates(root, start, end, work, now=NOW, tz=TZ)


def test_set_merges_by_date_and_keeps_every_other_key(root):
    out = set_(root, "2026-12-30", None, "off")
    assert out["status"] == "ok"
    out = set_(root, "2026-12-31", "2027-01-03", "off")
    out = set_(root, "2026-12-30", None, "00:00-12:00")
    assert raw(root)["autoswitch"].pop("workExceptions") == RETURN_MON
    left = raw(root)
    del left["autoswitch"]["workExceptions"]
    assert left == STORED
    assert out["workDays"] == "mon-fri" and out["today"] == "2026-12-29" and out["weekday"] == "tue"
    assert out["utcOffset"] == "-0300"
    assert out["workExceptions"][0] == {"date": "2026-12-30", "weekday": "wed", "work": "00:00-12:00"}
    assert out["after"]["paceRatio"] != out["before"]["paceRatio"]
    assert work_schedule.get(root, NOW, TZ)["workExceptions"] == out["workExceptions"]


def test_clear_a_date_a_range_and_everything(root):
    set_(root, "2026-12-30", "2027-01-03", "off")

    def clear(*args, **kw):
        out = work_schedule.clear(root, *args, now=NOW, tz=TZ, **kw)
        assert out["status"] == "ok"
        return [e["date"] for e in out["workExceptions"]]

    assert clear("2026-12-30") == ["2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03"]
    assert clear("2027-01-01", "2027-01-02") == ["2026-12-31", "2027-01-03"]
    assert clear(everything=True) == []
    assert raw(root) == STORED


@pytest.mark.parametrize("start, end, work", [
    ("tomorrow", None, "off"), ("2026-12-30", "31", "off"), ("2026-12-31", "2026-12-30", "off"),
    ("2026-12-30", None, "until noon"), ("2026-12-30", None, "12:00-09:00"), ("2026-12-30", None, ""),
    ("2026-12-30", "2027-06-30", "off"), ("2026-12-01", None, "off"), ("2028-12-30", None, "off"),
])
def test_bad_input_is_an_error_and_writes_nothing(root, start, end, work):
    before = (root / "settings.json").read_bytes()
    out = set_(root, start, end, work)
    assert out["status"] == "error" and "Nothing was changed" in out["error"]
    assert (root / "settings.json").read_bytes() == before


def test_clear_needs_one_clear_request(root):
    for kw in ({}, {"end": "2026-12-30"}, {"start": "x"}, {"start": "2026-12-30", "everything": True}):
        assert work_schedule.clear(root, now=NOW, tz=TZ, **kw)["status"] == "error"


def test_a_corrupt_file_or_stored_value_is_not_overwritten(root):
    bad = json.dumps({"autoswitch": {"workExceptions": "garbage"}})
    for content in ("{not json", bad):
        (root / "settings.json").write_text(content)
        assert set_(root, "2026-12-30", None, "off")["status"] == "error"
        assert (root / "settings.json").read_text() == content
    assert "warning" in work_schedule.get(root, NOW, TZ)
    assert work_schedule.clear(root, everything=True, now=NOW, tz=TZ)["status"] == "ok"
    assert "autoswitch" not in raw(root)


def test_a_write_drops_old_exceptions(root):
    set_setting(root, KEY, "2026-12-14=off,2026-12-15=off")
    out = set_(root, "2026-12-30", None, "off")
    assert [e["date"] for e in out["workExceptions"]] == ["2026-12-15", "2026-12-30"]


def test_writers_at_the_same_time_lose_nothing(root):
    days = [f"2027-01-{d:02d}" for d in range(4, 12)]
    threads = [threading.Thread(target=set_, args=(root, d, None, "off")) for d in days]
    threads.append(threading.Thread(target=set_setting, args=(root, "ui.theme", "dark")))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [e["date"] for e in work_schedule.get(root, NOW, TZ)["workExceptions"]] == days
    assert raw(root)["ui"]["theme"] == "dark"


def test_the_mcp_server_offers_the_schedule_tools(root, monkeypatch):
    from claude_swap import mcp_server

    tools = {}

    class Fake:
        def __init__(self, name, instructions):
            assert "set_work_schedule" in instructions

        def tool(self):
            return lambda fn: tools.setdefault(fn.__name__, fn)

        def run(self):
            pass

    monkeypatch.setattr(mcp_server, "_server_class", lambda: Fake)
    assert mcp_server.run() == 0
    day = (datetime.now().date() + timedelta(days=1)).isoformat()
    assert tools["set_work_schedule"](day, "off")["workExceptions"][0]["date"] == day
    assert tools["get_work_schedule"]()["workExceptions"][0]["work"] == "off"
    assert tools["clear_work_schedule"](everything=True)["workExceptions"] == []
