"""Limit resets and billing dates in the budget, the balanced strategy and the MCP tools."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from claude_swap import (
    account_records, autoswitch, balance, billing_dates, budget, budget_calibrate, cli,
    fleet_view, limit_resets, mcp_server, paths, worktime,
)

TZ = timezone(timedelta(hours=-3))
H = 3600.0
SHORT_WEEK = "2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off"


def at(*args) -> float:
    return datetime(*args, tzinfo=TZ).timestamp()


NOW = at(2026, 12, 29, 1, 31)  # a Tuesday
EXPIRY = at(2027, 1, 3, 23, 59)
DAYS = worktime.build_calendar("mon-fri", SHORT_WEEK)
# id: plan, weekly %, weekly reset, 5-hour %, 5-hour reset, tokens per weekly and 5-hour point
FLEET = {
    1: ("pro", 86.0, at(2026, 12, 29, 4, 0), 99.0, at(2026, 12, 29, 3, 40), 385663, 49296),
    3: ("pro", 47.0, at(2027, 1, 2, 10, 0), 48.0, at(2026, 12, 29, 3, 10), 360675, 46696),
    4: ("pro", 46.0, at(2027, 1, 3, 6, 0), 46.0, at(2026, 12, 29, 3, 0), 370897, 48276),
    5: ("max", 46.0, at(2027, 1, 4, 5, 0), 43.0, at(2026, 12, 29, 4, 20), 1920024, 245974),
}
RATES = {str(n): {"weekPerPct": r[5], "fivePerPct": r[6], "confidence": "high"} for n, r in FLEET.items()}
ONE_EACH = limit_resets.Book(tuple(limit_resets.Banked(n, "full", 1, EXPIRY) for n in FLEET))


def iso(ts):
    return limit_resets.iso(ts)


def payload(now=NOW, **pct):
    return {"accounts": [
        {"id": n, "plan": plan, "status": "ok", "fetchedAt": iso(now),
         "fiveHour": {"pct": five, "resetsAt": iso(five_reset)},
         "sevenDay": {"pct": pct.get(f"a{n}", week), "resetsAt": iso(reset)}}
        for n, (plan, week, reset, five, five_reset, _, _) in FLEET.items()
    ]}


def build(now=NOW, pace=None, days=DAYS, **kw):
    kw.setdefault("token_rates", RATES)
    return budget.build_budget(pace or payload(now), now, threshold=99.0, work_days=days, tz=TZ, **kw)


def engine_accounts(book=limit_resets.Book(), billing=None, days=DAYS, now=NOW):
    plain = [
        balance.Account(n, plan, balance.Window(five, five_reset), balance.Window(week, reset))
        for n, (plan, week, reset, five, five_reset, _, _) in FLEET.items()
    ]
    return limit_resets.with_fuel(plain, now, book, billing or {}, RATES,
                                  dict.fromkeys(FLEET, 99.0), days, TZ)


def test_one_full_reset_each_in_a_short_week():
    # Work until Wed noon, back on Mon 4 Jan. Elapsed work shares: 117.5167/120,
    # 25.5167/60 (3 and 4) and 20.5167/60. Used 4.09 units.
    before, after = build(), build(resets=ONE_EACH)
    assert before["fleet"]["paceRatio"] == pytest.approx(1.156, abs=0.001)
    assert before["advice"] == "slow_down"
    extra = {a["id"]: a["bankedResetUnits"] for a in after["accounts"]}
    # Account 5: 56% now + 31.67 h / 5 h * 99% + 99% of a window, 12.811% each,
    # less the 54% left, times 5. The Monday hours before its 05:00 reset do not count.
    assert extra == {1: 0.0, 3: 0.506, 4: 0.508, 5: pytest.approx(2.311, abs=0.003)}
    assert after["fleet"]["bankedResetUnits"] == pytest.approx(3.323, abs=0.001)
    assert after["fleet"]["paceRatio"] == pytest.approx(0.859, abs=0.002)
    assert after["advice"] == "can_speed_up"
    assert "banked limit resets" in after["reason"] and "2026-12-30T15:00:00Z" in after["reason"]
    assert after["fleet"]["remainingUnits"] == before["fleet"]["remainingUnits"]
    assert after["horizons"] == before["horizons"]


def test_engine_and_budget_have_one_pace():
    for book in (limit_resets.Book(), ONE_EACH):
        pace = balance.fleet_pace(engine_accounts(book), NOW, DAYS, TZ)
        assert round(pace, 3) == build(resets=book)["fleet"]["paceRatio"]


def test_no_record_changes_nothing():
    plain = [balance.Account(n, p, balance.Window(f, fr), balance.Window(w, r))
             for n, (p, w, r, f, fr, _, _) in FLEET.items()]
    assert engine_accounts() == plain
    for days in (None, frozenset(range(5)), DAYS):
        known = {n: billing_dates.make(day=5, renews=r) for n, r in ((3, True), (5, None))}
        a, b = build(days=days), build(days=days, billing=known)
        for x in (*a["accounts"], *b["accounts"]):
            x.pop("nextBillingAt", None), x.pop("renews", None)
        assert a == b


def test_no_file_keeps_the_engine_list(tmp_path):
    accounts = engine_accounts()
    same = autoswitch._with_records(accounts, NOW, tmp_path, dict.fromkeys(FLEET, 99.0), DAYS, {})
    assert same is accounts
    limit_resets.set_reset(tmp_path, 5, "full", EXPIRY, now=NOW)
    changed = autoswitch._with_records(accounts, NOW, tmp_path, dict.fromkeys(FLEET, 99.0), DAYS, {})
    assert [a.id for a in changed if a.extra] == [5]


def test_redeeming_keeps_the_advice():
    # Account 5 spent its week and redeemed: 0% used and one redeemed reset.
    used = limit_resets.Book((), (limit_resets.Redeemed(5, "full", NOW - 60),))
    before = build(pace=payload(a5=99.0), resets=limit_resets.Book(ONE_EACH.banked[-1:]))
    after = build(pace=payload(a5=0.0), resets=used)
    forgotten = build(pace=payload(a5=0.0))
    assert forgotten["fleet"]["paceRatio"] < 0.6  # what a plain reading would say
    assert after["fleet"]["paceRatio"] == pytest.approx(before["fleet"]["paceRatio"], abs=0.1)
    assert "redeem the banked reset of account 5 now" in before["reason"]


def test_an_unknown_rate_is_not_a_zero():
    b = build(resets=ONE_EACH, token_rates=None)
    assert b["fleet"]["bankedResetUnits"] is None
    assert b["fleet"]["paceRatio"] == build()["fleet"]["paceRatio"]


def test_an_end_before_the_reset_cuts_the_fuel():
    end = {5: billing_dates.make(on="2026-12-30", renews=False)}
    b = build(billing=end, resets=ONE_EACH)
    row = next(r for r in b["resets"] if r["accountId"] == 5)
    assert (row["at"], row["refillUnits"]) == ("2026-12-30T03:00:00Z", 0.0)
    week = {h["hours"]: h for h in b["horizons"]}[168]
    assert week["refillUnits"] == 3.0  # accounts 1, 3 and 4 only
    assert week["reachableTokens"] < build()["horizons"][2]["reachableTokens"]
    # Its week is now Mon 05:00 to Tue 24:00: 20.5167 of 43 work hours passed.
    five = next(a for a in b["accounts"] if a["id"] == 5)
    assert five["sevenDay"]["elapsedPct"] == pytest.approx(47.71)
    assert (five["nextBillingAt"], five["renews"]) == ("2026-12-30", "no")
    engine = balance.fleet_pace(engine_accounts(ONE_EACH, end), NOW, DAYS, TZ)
    assert round(engine, 3) == b["fleet"]["paceRatio"]


def test_an_ended_account_is_no_fuel_and_no_target():
    end = {5: billing_dates.make(on="2026-12-29", renews=False)}
    b = build(billing=end, resets=ONE_EACH)
    five = next(a for a in b["accounts"] if a["id"] == 5)
    assert five["subscriptionEnded"] and not five["measured"] and not five["usableNow"]
    assert b["fleet"]["capacityUnits"] == 3.0
    accounts = engine_accounts(billing=end)
    kw = {"threshold": 99.0, "work_days": DAYS, "tz": TZ}
    assert 5 in balance.rank(engine_accounts(), NOW, **kw)
    assert 5 not in balance.rank(accounts, NOW, **kw)
    assert isinstance(balance.decide(accounts, 5, NOW, None, None, False, **kw), balance.SwitchTo)


def test_the_panel_names_banked_resets_and_an_ending_subscription():
    def panel(**kw):
        return fleet_view.build_fleet(build(**kw), {}, [], NOW, tz=TZ)

    end = {5: billing_dates.make(on="2026-12-30", renews=False)}
    plain, banked, ending = panel(), panel(resets=ONE_EACH), panel(billing=end)
    assert "resets guardados" not in plain["caption"]
    assert banked["caption"].endswith("contando os resets guardados") and banked["pace"] == 86
    week = [e["text"] for e in ending["events72h"] if e["kind"] == "week" and e["account"] == 5]
    assert len(week) == 1 and week[0].startswith("conta 5 · assinatura termina · sobra")
    # After the end only accounts 1, 3 and 4 bring tokens.
    assert ending["series"]["future"][-1] < plain["series"]["future"][-1]


# --- MCP tools ------------------------------------------------------------


@pytest.fixture
def tools(monkeypatch, tmp_path):
    found = {}

    class Server:
        def __init__(self, *_args, **_kwargs):
            pass

        def tool(self):
            return lambda function: found.setdefault(function.__name__, function)

        def run(self):
            pass

    monkeypatch.setattr(mcp_server, "_server_class", lambda: Server)
    monkeypatch.setattr(paths, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_pace_payload", lambda: (payload(), 0))
    monkeypatch.setattr(budget_calibrate, "calibrate", lambda _root: budget_calibrate.empty_store())
    monkeypatch.setattr(account_records, "time", SimpleNamespace(time=lambda: NOW))
    assert mcp_server.run() == 0
    return SimpleNamespace(**found, root=tmp_path)


def test_mcp_resets(tools):
    got = tools.set_limit_reset(5, "full", "2027-01-03T23:59:00-03:00")
    assert got["status"] == "ok" and got["resets"] == [
        {"account": 5, "kind": "full", "count": 1, "expiresAt": iso(EXPIRY)}]
    assert got["after"]["paceRatio"] < got["before"]["paceRatio"]
    assert tools.use_limit_reset(5, "full")["resets"] == []
    assert tools.use_limit_reset(5, "full")["status"] == "error"
    tools.set_limit_reset(3, "weekly", None)
    assert tools.clear_limit_reset()["status"] == "error"
    assert tools.clear_limit_reset(account=3)["resets"] == []


def test_mcp_billing(tools):
    got = tools.set_account_billing(5, date="2026-12-29", renews="no")
    assert got["billing"][0]["renews"] == "no" and got["before"] != got["after"]
    assert tools.set_account_billing(3, day=12)["billing"][0]["renews"] == "unknown"
    assert tools.clear_account_billing()["status"] == "error"
    assert [b["account"] for b in tools.clear_account_billing(account=5)["billing"]] == [3]
    assert tools.clear_account_billing(everything=True)["billing"] == []


def test_mcp_bad_input_writes_nothing(tools):
    for bad in (tools.set_limit_reset(9, "full", None), tools.set_limit_reset(5, "daily", None),
                tools.set_limit_reset(5, "full", "tomorrow"), tools.set_limit_reset(5, "full", "2026-12-01"),
                tools.set_account_billing(5), tools.set_account_billing(5, day=5, renews="maybe"),
                tools.set_account_billing(5, day=5, renews="no")):
        assert bad["status"] == "error"
    assert not (tools.root / limit_resets.FILENAME).exists()
    assert not (tools.root / billing_dates.FILENAME).exists()
