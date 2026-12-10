"""Fleet view data: pure functions from budget, usage history and decision log."""

from datetime import datetime, timedelta, timezone

import pytest

from claude_swap import fleet_view
from claude_swap.fleet_view import build_fleet, model_label, square

SP = timezone(timedelta(hours=-3))  # Sao Paulo offset; a fixed zone needs no tzdata on Windows
H = 3600
NOW = datetime(2026, 11, 21, 22, 0, tzinfo=timezone.utc).timestamp()  # 19:00 in SP


def ts(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def history(*rows) -> dict:
    """rows: (epoch, model, project, weighted tokens). Bucket start must be a 300 s multiple."""
    buckets: dict = {}
    for epoch, model, project, tokens in rows:
        b = buckets.setdefault(str(int(epoch)), {"m": {}, "p": {}})
        b["m"][model] = b["m"].get(model, 0.0) + tokens
        b["p"][project] = b["p"].get(project, 0.0) + tokens
    return {"schemaVersion": 1, "updatedAt": iso(NOW), "files": {}, "buckets": buckets}


EMPTY = history()


def account(num, plan="pro", week_reset=None, remaining=None, tpp=None, remaining_pct=50.0,
            five_reset=None, five_pct=0.0):
    out = {"id": num, "plan": plan}
    if week_reset is not None:
        seven = {"pct": 100 - remaining_pct, "remainingPct": remaining_pct, "resetsAt": iso(week_reset)}
        if remaining is not None:
            seven["remainingTokens"] = remaining
        if tpp is not None:
            seven["tokensPerPercent"] = tpp
        out["sevenDay"] = seven
    if five_reset is not None:
        out["fiveHour"] = {"pct": five_pct, "resetsAt": iso(five_reset)}
    return out


def budget(accounts=(), pace=0.97, used=58.2, elapsed=66.9, usable=1, usable_tokens=None, horizons=None,
           work_days=None):
    fleet_part = {"paceRatio": pace, "weekUsedPct": used, "weekElapsedPct": elapsed,
                  "usableNow": usable, "accounts": len(accounts)}
    if work_days is not None:
        fleet_part["workDays"] = work_days
    return {
        "fleet": fleet_part,
        "accounts": list(accounts),
        "horizons": horizons or [],
        "tokens": None if usable_tokens is None else {"usableNowTokens": usable_tokens},
    }


def fleet(b=None, h=EMPTY, decisions=(), period="7d", now=NOW):
    return build_fleet(b or budget(), h, list(decisions), now, period=period, tz=SP)


def test_pace_and_status_in_rhythm():
    out = fleet(budget(pace=0.97, used=58.2, elapsed=66.9))
    assert out["pace"] == 97
    assert out["status"] == {"word": "No ritmo", "level": "neutral"}
    assert out["caption"] == "Onde a semana da frota fecha nesse ritmo · 58% usado com 67% do tempo"


@pytest.mark.parametrize("pace,word,level", [
    (1.06, "Acaba antes do reset", "critical"),
    (0.79, "Vai sobrar ~21%", "warning"),
    (0.96, "No ritmo", "neutral"),
    (0.74, "Vai sobrar ~26%", "warning"),
    (None, "Semana nova", "neutral"),
    (1.05, "No ritmo", "neutral"),
    (0.95, "No ritmo", "neutral"),
    (1.054, "Acaba antes do reset", "critical"),  # rounded 105 would read neutral
    (0.946, "Vai sobrar ~5%", "warning"),  # rounded 95 would read neutral
    (0.904, "Vai sobrar ~10%", "warning"),  # 9.6 rounds up; truncating would say 9
])
def test_status_borders(pace, word, level):
    out = fleet(budget(pace=pace))
    assert (out["status"]["word"], out["status"]["level"]) == (word, level)
    assert out["pace"] == (None if pace is None else round(pace * 100))


def sustainable_account(per_min=30000, minutes=600, num=1):
    return account(num, week_reset=NOW + minutes * 60, remaining=per_min * minutes, tpp=250000)


def test_now_tiles():
    h = history(
        (NOW - 3600, "claude-opus-5-5", "a", 9_000_000),   # starts at now-3600: outside
        (NOW - 3000, "claude-opus-5-5", "a", 1_000_000),
        (NOW - 300, "claude-opus-5-5", "a", 1_000_000),
        (NOW, "claude-opus-5-5", "a", 520_000),            # starts at now: inside
    )
    out = fleet(budget([sustainable_account()], usable_tokens=101_000_000), h)
    tiles = out["tiles"]
    assert tiles["nowPerMin"] == 42000.0
    assert tiles["ratio"] == 1.4
    assert round(tiles["lastsHours"], 2) == 40.08
    assert tiles["usableNowTokens"] == 101_000_000
    assert len(tiles["nowSpark24h"]) == 24


def test_now_tiles_unknowns():
    # no consumption: lastsHours None; no sustainable rate: ratio None; no tokens: lastsHours None
    out = fleet(budget([sustainable_account()], usable_tokens=1_000_000))
    assert out["tiles"]["nowPerMin"] == 0.0 and out["tiles"]["lastsHours"] is None
    h = history((NOW - 300, "m", "a", 600_000))
    out = fleet(budget([], usable_tokens=None), h)
    assert out["tiles"]["ratio"] is None and out["tiles"]["lastsHours"] is None
    assert out["tiles"]["usableNowTokens"] is None


def test_usable_tile_numbers():
    b = budget([account(1), account(2), account(3)], usable=2)
    t = fleet(b)["tiles"]
    assert (t["usable"], t["accounts"]) == (2, 3)


def test_spark24h_hourly_per_minute():
    h = history((NOW - 300, "m", "a", 600_000), (NOW - 23 * H - 600, "m", "a", 1_200_000))
    spark = fleet(h=h)["tiles"]["nowSpark24h"]
    assert spark[-1] == 10000.0          # 600000 over a 60 min bucket of 60 min
    assert spark[0] == 20000.0
    assert sum(1 for v in spark if v) == 2
    assert square(budget(), h, NOW)["sparkline24h"] == spark


def test_square():
    h = history((NOW - 300, "m", "a", 600_000))
    s = square(budget(pace=0.96), h, NOW)
    assert (s["pace"], s["level"]) == (96, "neutral")
    assert len(s["sparkline24h"]) == 24 and s["sparkline24h"][-1] == 10000.0
    assert square(budget(pace=1.2), h, NOW)["level"] == "critical"
    assert square(budget(pace=0.5), h, NOW)["level"] == "warning"
    unknown = square(budget(pace=None), EMPTY, NOW)
    assert unknown == {"sparkline24h": [0.0] * 24, "pace": None, "level": "neutral"}


def test_sustainable_rate_and_series_shape():
    accounts = [
        sustainable_account(30000, 600, 1),
        account(2, week_reset=NOW - 3600, remaining=1, tpp=10080),   # already past its reset
        account(3, week_reset=NOW + 3600, remaining=1000),            # no tokensPerPercent: adds nothing
    ]
    s = fleet(budget(accounts), period="1h")["series"]
    assert s["sustainable"] == 30000.0 + 100.0 * 10080 / 10080
    assert s["step"] == 300 and s["start"] == iso(NOW - 3600) and s["now"] == iso(NOW)
    assert len(s["past"]) == 12 and len(s["future"]) == 12


def test_sustainable_rate_floor_of_one_minute():
    b = budget([account(1, week_reset=NOW + 10, remaining=5000, tpp=100)])
    assert fleet(b, period="1h")["series"]["sustainable"] == 5000.0


def test_future_series_switches_after_reset():
    # 1d period, step 1800 s: reset at +3600 s: steps 0 and 1 before it, the rest after.
    b = budget([account(1, week_reset=NOW + 3600, remaining=600_000, tpp=10080)])
    f = fleet(b, period="1d")["series"]["future"]
    assert f[:2] == [10000.0, 10000.0]
    assert set(f[2:]) == {100.0}


@pytest.mark.parametrize("period,step,past,future", [
    ("1h", 300, 12, 12), ("6h", 300, 72, 72), ("12h", 900, 48, 48), ("1d", 1800, 48, 48),
    ("7d", 7200, 84, 36), ("15d", 21600, 60, 28), ("30d", 43200, 60, 14),
])
def test_forward_horizon_per_period(period, step, past, future):
    s = fleet(budget([sustainable_account()]), period=period)["series"]
    assert (s["step"], len(s["past"]), len(s["future"])) == (step, past, future)


def test_past_series_is_tokens_per_minute():
    h = history((NOW - 300, "m", "a", 1_500_000), (NOW - 3600, "m", "a", 300_000))
    past = fleet(h=h, period="1h")["series"]["past"]
    assert past[-1] == 300000.0 and past[0] == 60000.0
    assert sum(1 for v in past if v) == 2


HORIZONS = [
    {"hours": 24, "reachableTokens": 50_000_000},
    {"hours": 72, "reachableTokens": 90_000_000},
    {"hours": 168, "reachableTokens": 120_000_000},
]


def test_fuel_labels():
    b = budget([sustainable_account()], usable_tokens=1, horizons=HORIZONS)
    fuel = lambda p: fleet(b, period=p)["series"]["fuel"]  # noqa: E731
    assert fuel("1h") == []
    assert fuel("1d") == [{"label": "24 h", "tokens": 50_000_000, "hours": 24}]
    assert [f["label"] for f in fuel("7d")] == ["24 h", "3 dias"]
    assert fuel("30d") == [
        {"label": "24 h", "tokens": 50_000_000, "hours": 24},
        {"label": "3 dias", "tokens": 90_000_000, "hours": 72},
        {"label": "7 dias", "tokens": 120_000_000, "hours": 168},
    ]
    no_tokens = budget([sustainable_account()], usable_tokens=None, horizons=HORIZONS)
    assert fleet(no_tokens, period="30d")["series"]["fuel"] == []


def test_model_labels():
    assert model_label("claude-opus-5-5") == "Opus 5.5"
    assert model_label("claude-fable-5-2") == "Fable 5.2"
    assert model_label("claude-haiku-4-5-20251001") == "Haiku 4.5"
    assert model_label("claude-sonnet-5") == "Sonnet 5"
    assert model_label("gpt-x") == "gpt-x"
    assert model_label(None) == "unknown"


def test_period_drives_models():
    h = history(
        (NOW - 300, "claude-opus-5-5", "a", 1_000_000),
        (NOW - 3 * 86400, "claude-fable-5-2", "a", 3_000_000),
    )
    one = fleet(h=h, period="1h")["models"]
    assert [(m["label"], m["share"]) for m in one] == [("Opus 5.5", 100)]
    assert one[0]["id"] == "claude-opus-5-5" and one[0]["tokens"] == 1_000_000
    seven = fleet(h=h, period="7d")["models"]
    assert [m["label"] for m in seven] == ["Fable 5.2", "Opus 5.5"]   # sorted by tokens
    assert [m["share"] for m in seven] == [75, 25]


def test_models_drop_zero():
    h = history((NOW - 300, "claude-opus-5-5", "a", 1_000_000), (NOW - 600, "claude-haiku-4-5", "a", 0))
    assert [m["label"] for m in fleet(h=h, period="1h")["models"]] == ["Opus 5.5"]


def test_project_rows_top5_and_others():
    rows = [(NOW - 300 - 300 * i, "m", f"p{i}", 1000 * (10 - i)) for i in range(7)]
    out = fleet(h=history(*rows), period="1h")["projects"]
    keys = [r["key"] for r in out["rows"]]
    assert keys == ["p0", "p1", "p2", "p3", "p4", "outros (2)"]
    other = out["rows"][5]
    assert other["tokens"] == 1000 * 5 + 1000 * 4
    total = sum(1000 * (10 - i) for i in range(7))
    assert round(sum(r["share"] for r in out["rows"]), 6) == 100.0
    assert out["rows"][0]["share"] == pytest.approx(10000 / total * 100)
    assert len(out["columns"]) == 12 and all(len(r["cells"]) == 12 for r in out["rows"])
    assert out["rows"][0]["cells"][-1] == 10000.0


def test_project_rows_padded_with_empty():
    out = fleet(h=history((NOW - 300, "m", "p0", 5), (NOW - 300, "m", "p1", 3)), period="1h")["projects"]
    assert [r["key"] for r in out["rows"]] == ["p0", "p1", "", "", "", ""]
    assert out["rows"][5] == {"key": "", "cells": [], "tokens": 0, "share": 0}
    empty = fleet(period="1h")["projects"]
    assert len(empty["rows"]) == 6 and all(r["key"] == "" for r in empty["rows"])


def test_project_columns_by_local_day():
    # 2026-11-21T02:00Z is 23:00 on the 20th in Sao Paulo; the 21st starts at 03:00Z.
    h = history((ts("2026-11-21T02:00:00Z"), "m", "p0", 7), (ts("2026-11-21T04:00:00Z"), "m", "p0", 11))
    cols = fleet(h=h, period="7d")["projects"]["columns"]
    assert cols[0] == "2026-11-14T03:00:00Z" and cols[-1] == "2026-11-21T03:00:00Z" and len(cols) == 8
    cells = fleet(h=h, period="7d")["projects"]["rows"][0]["cells"]
    assert cells[-2] == 7.0 and cells[-1] == 11.0


def test_project_columns_by_period_step():
    assert len(fleet(period="6h")["projects"]["columns"]) == 24   # 15 min
    assert len(fleet(period="12h")["projects"]["columns"]) == 12  # 1 h
    assert len(fleet(period="1d")["projects"]["columns"]) == 24   # 1 h


def test_events_72h():
    accounts = [
        account(1, five_reset=NOW + 2 * H, five_pct=40, week_reset=NOW + 10 * H, remaining_pct=12.4),
        account(2, five_reset=NOW + 3 * H, five_pct=0),                    # nothing used: no event
        account(3, five_reset=NOW + 80 * H, five_pct=10, week_reset=NOW + 50 * H, remaining_pct=30),
        account(4, week_reset=NOW + 100 * H),                              # beyond 72 h
        account(5, five_reset=NOW + 45 * 60, five_pct=5),
        account(6, five_reset=NOW - 60, five_pct=5),                       # already past
    ]
    ev = fleet(budget(accounts))["events72h"]
    assert ev == [
        {"kind": "five", "account": 5, "at": iso(NOW + 45 * 60), "text": "conta 5 · janela de 5 h volta em 45 min"},
        {"kind": "five", "account": 1, "at": iso(NOW + 2 * H), "text": "conta 1 · janela de 5 h volta em 2 h"},
        {"kind": "week", "account": 1, "at": iso(NOW + 10 * H),
         "text": "conta 1 · semana renova · sobra 12% em 10 h"},
        {"kind": "week", "account": 3, "at": iso(NOW + 50 * H),
         "text": "conta 3 · semana renova · sobra 30% em 2 d"},
    ]


def test_week_event_leftover_is_what_remains_at_the_reset_not_now():
    # 34% is free now, but at this pace the account ends the week at 100%: nothing is left over
    spent = account(1, week_reset=NOW + 10 * H, remaining_pct=34.0)
    spent["sevenDay"]["projectedEndPct"] = 100.0
    slow = account(2, week_reset=NOW + 20 * H, remaining_pct=60.0)
    slow["sevenDay"]["projectedEndPct"] = 70.0
    ev = fleet(budget([spent, slow]))["events72h"]
    assert [e["text"] for e in ev] == ["conta 1 · semana renova · sobra 0% em 10 h",
                                       "conta 2 · semana renova · sobra 30% em 20 h"]


def poll(t, windows):
    return {"event": "poll", "ts": t, "active": {"number": 1}, "windowsPct": windows}


def switch(t, dry=False, trigger="proactive"):
    return {"event": "switch", "ts": t, "trigger": trigger, "dryRun": dry}


def test_switch_count_ignores_dry_run_and_other_events():
    dec = [
        poll("2026-11-16T16:51:44Z", {}),
        switch("2026-11-21T21:00:00Z"),             # today (SP), in period
        switch("2026-11-21T17:00:00Z", dry=True),   # dry run: not counted
        switch("2026-11-21T17:00:00Z"),
        switch("2026-11-21T01:00:00Z"),             # 22:00 on the 20th in SP: not today
        switch("2026-11-17T01:00:00Z"),             # before the period
    ]
    s = fleet(decisions=dec, period="1d")["switches"]
    assert s["count"] == 3 and s["today"] == 2
    assert s["logSince"] == "2026-11-16T16:51:44Z"
    assert len(s["bars"]) == 6
    assert [b["count"] for b in s["bars"]] == [1, 0, 0, 0, 1, 1]
    assert s["bars"][0]["start"] == iso(NOW - 86400) and s["bars"][1]["start"] == iso(NOW - 86400 + 4 * H)


def test_switch_bars_per_local_day_and_no_log():
    dec = [switch("2026-11-21T04:00:00Z"), switch("2026-11-21T05:00:00Z"), switch("2026-11-15T10:00:00Z")]
    s = fleet(decisions=dec, period="7d")["switches"]
    assert len(s["bars"]) == 8
    assert s["bars"][-1] == {"start": "2026-11-21T03:00:00Z", "count": 2}
    assert s["bars"][1] == {"start": "2026-11-15T03:00:00Z", "count": 1}
    assert s["count"] == 3
    none = fleet(period="7d")["switches"]
    assert none["logSince"] is None and none["count"] == 0 and none["today"] == 0


def unused_decisions():
    return [
        poll("2026-11-16T16:51:44Z", {}),
        poll("2026-11-17T21:58:00Z", {"2": {"5h": 3.0, "7d": 22.0}}),
        poll("2026-11-21T12:55:00Z", {"3": {"5h": 3.0, "7d": 95.0}}),
        poll("2026-11-21T23:00:00Z", {"2": {"7d": 1.0}}),
    ]


def unused_budget(plan3="pro"):
    return budget([
        account(3, plan=plan3, week_reset=ts("2026-11-28T13:00:00Z"), tpp=250000),
        account(2, plan="pro", week_reset=ts("2026-11-25T05:00:00Z"), tpp=250000),
    ])


def test_unused_quota():
    u = fleet(unused_budget(), decisions=unused_decisions(), period="7d")["unused"]
    assert u["items"] == [
        {"account": 2, "pct": 78, "usd": 3.6, "tokens": 19_500_000, "noReading": True, "at": "2026-11-18T05:00:00Z"},
        {"account": 3, "pct": 5, "usd": 0.23, "tokens": 1_250_000, "noReading": False, "at": "2026-11-21T13:00:00Z"},
    ]
    assert u["usd"] == 3.83
    assert u["tokens"] == 20_750_000


def test_unused_quota_window_and_log_limits():
    dec = unused_decisions()
    # 1d period: only the reset of 11-21T13:00Z is inside.
    one = fleet(unused_budget(), decisions=dec, period="1d")["unused"]["items"]
    assert [i["account"] for i in one] == [3]
    # a log that starts after the account-2 reset leaves that reset out
    late = [d for d in dec if d["ts"] >= "2026-11-21"]
    late.insert(0, poll("2026-11-19T00:00:00Z", {}))
    items = fleet(unused_budget(), decisions=late, period="7d")["unused"]["items"]
    assert [i["account"] for i in items] == [3]
    # nothing at all: no items
    assert fleet(unused_budget(), period="7d")["unused"] == {"usd": 0.0, "tokens": 0, "items": []}


def test_unused_quota_picks_last_poll_before_reset_and_skips_full():
    dec = [
        poll("2026-11-16T16:51:44Z", {}),
        poll("2026-11-21T10:00:00Z", {"3": {"7d": 90.0}}),
        poll("2026-11-21T12:59:00Z", {"3": {"7d": 100.0}}),   # last before reset: used it all
        poll("2026-11-21T13:01:00Z", {"3": {"7d": 0.0}}),     # after the reset: ignored
    ]
    assert fleet(unused_budget(), decisions=dec, period="1d")["unused"]["items"] == []


def test_unused_quota_unknown_plan_and_tokens():
    b = budget([
        account(3, plan="team", week_reset=ts("2026-11-28T13:00:00Z"), tpp=250000),
        account(2, plan="max", week_reset=ts("2026-11-25T05:00:00Z")),   # tokensPerPercent unknown
    ])
    u = fleet(b, decisions=unused_decisions(), period="7d")["unused"]
    by = {i["account"]: i for i in u["items"]}
    assert by[3]["usd"] is None and by[3]["tokens"] == 1_250_000
    assert by[2]["tokens"] is None and by[2]["usd"] == pytest.approx(78 / 100 * 100 * 12 / 52, abs=0.005)
    assert u["usd"] == round(78 / 100 * 100 * 12 / 52, 2)      # the unknown plan is not in the money total
    assert u["tokens"] == 1_250_000


def test_prices_table():
    assert fleet_view.PRICES_USD_MONTH == {"pro": 20.0, "max": 100.0, "ultra": 200.0}
    assert fleet_view.PERIODS["7d"] == (604800, 7200, 259200, 86400)


def test_payload_keys_and_unknown_period():
    out = fleet()
    assert set(out) == {"period", "pace", "status", "caption", "workDays", "tiles", "series", "models",
                        "projects", "events72h", "switches", "unused"}
    assert out["period"] == "7d"
    with pytest.raises(ValueError):
        fleet(period="2d")


def test_switches_today_counts_since_local_midnight_in_every_period():
    # local midnight (-03) of the 21st is 03:00Z; now is 22:00Z, so 10:00Z and 21:30Z are today,
    # and 10:00Z is before the start of the 1h and 6h periods.
    dec = [poll("2026-11-16T16:51:44Z", {}), switch("2026-11-21T10:00:00Z"), switch("2026-11-21T21:30:00Z"),
           switch("2026-11-21T10:30:00Z", dry=True), switch("2026-11-21T02:00:00Z")]
    for period in ("1h", "6h"):
        s = fleet(decisions=dec, period=period)["switches"]
        assert s["today"] == 2, period
    assert fleet(decisions=dec, period="1h")["switches"]["count"] == 1
    assert fleet(decisions=dec, period="6h")["switches"]["count"] == 1


def test_unused_ignores_malformed_windows():
    dec = unused_decisions() + [
        poll("2026-11-21T12:56:00Z", ["not", "a", "dict"]),
        poll("2026-11-21T12:57:00Z", {"3": "x", "2": None}),
        {"event": "poll", "ts": "2026-11-21T12:58:00Z", "windowsPct": 7},
    ]
    u = fleet(unused_budget(), decisions=dec, period="7d")["unused"]
    assert [i["account"] for i in u["items"]] == [2, 3] and u["items"][1]["pct"] == 5


# ---- work days (spec work-days WD5) ------------------------------------------

FRI = datetime(2026, 11, 27, 19, 6, tzinfo=SP).timestamp()
SAT_15 = datetime(2026, 11, 28, 15, 0, tzinfo=SP).timestamp()


def test_pace_words_95():
    assert fleet(budget(pace=0.79))["status"] == {"word": "Vai sobrar ~21%", "level": "warning"}
    assert fleet(budget(pace=0.96))["status"] == {"word": "No ritmo", "level": "neutral"}
    assert fleet(budget(pace=1.06))["status"] == {"word": "Acaba antes do reset", "level": "critical"}
    assert square(budget(pace=0.79), EMPTY, NOW)["level"] == "warning"
    assert square(budget(pace=0.96), EMPTY, NOW)["level"] == "neutral"


def test_fleet_work_days_field():
    assert fleet(budget(work_days="mon-fri"))["workDays"] == "mon-fri"
    assert fleet(budget(work_days="mon,wed,fri"))["workDays"] == "mon,wed,fri"
    assert fleet(budget())["workDays"] == "all"
    assert fleet(budget(work_days="fri-mon"))["workDays"] == "all"  # a bad value reads as all days


def test_caption_names_the_work_time_only_with_work_days():
    base = "Onde a semana da frota fecha nesse ritmo"
    assert fleet(budget(work_days="mon-fri"))["caption"] == f"{base} · 58% usado com 67% do tempo de trabalho"
    assert fleet(budget(work_days="all"))["caption"] == f"{base} · 58% usado com 67% do tempo"
    assert fleet(budget())["caption"] == f"{base} · 58% usado com 67% do tempo"


def _sustainable(accounts, now, days="mon-fri", period="1h"):
    return fleet(budget(accounts, work_days=days), period=period, now=now)["series"]


def test_sustainable_rate_work_minutes():
    # Fri 19:06 to Mon 10:00 (-03), work days Mon-Fri: 4 h 54 min + 10 h = 894 work minutes.
    reset = datetime(2026, 11, 30, 10, 0, tzinfo=SP).timestamp()
    acc = account(1, week_reset=reset, remaining=894_000, tpp=250000)
    assert _sustainable([acc], FRI)["sustainable"] == pytest.approx(1000.0)
    # Over the 3774 wall minutes the same tokens would give about 237.
    assert _sustainable([acc], FRI, days="all")["sustainable"] == pytest.approx(894_000 / 3774)


def test_sustainable_rate_zero_work_minutes_uses_wall_minutes():
    # Sat 15:00 to Sun 15:00: no work minute left, so 1440 wall minutes.
    acc = account(1, week_reset=SAT_15 + 24 * H, remaining=1_440_000, tpp=250000)
    assert _sustainable([acc], SAT_15)["sustainable"] == pytest.approx(1000.0)


def test_sustainable_rate_after_reset_uses_the_week_work_hours():
    acc = account(1, week_reset=FRI + 3600, remaining=600_000, tpp=7200)
    future = _sustainable([acc], FRI, period="1d")["future"]
    assert future[0] == pytest.approx(600_000 / 60.0)  # before the reset: 60 work minutes left
    assert set(future[2:]) == {100.0 * 7200 / (120 * 60)}  # 120 work hours in Mon-Fri
    all_days = _sustainable([acc], FRI, days="all", period="1d")["future"]
    assert set(all_days[2:]) == {100.0 * 7200 / 10080}


def test_sustainable_rate_keeps_the_one_minute_floor_in_work_minutes():
    # 10 s of work time left: the floor of one minute applies.
    acc = account(1, week_reset=FRI + 10, remaining=5000, tpp=100)
    assert _sustainable([acc], FRI)["sustainable"] == pytest.approx(5000.0)


# ---- "Meses": one bar per month, then the days of one month -------------------------------------

UTC = timezone.utc
NOW_M = datetime(2026, 12, 10, 15, 0, tzinfo=UTC).timestamp()  # 12:00 on 10 Dec in SP


def at(y, mo, d, h=12, tz=UTC):
    return datetime(y, mo, d, h, tzinfo=tz).timestamp()


def months_history():
    h = history(
        (at(2026, 12, 9), "claude-opus-5-5", "alpha", 1000.0),
        (at(2026, 12, 10, 14), "claude-sonnet-5-5", "beta", 500.0),
        (at(2026, 11, 20), "claude-opus-5-5", "alpha", 4000.0),
    )
    # compacted days: local midnight keys (SP), one in October, one at the Oct/Nov boundary
    sp_midnight = lambda y, m, d: str(int(datetime(y, m, d, tzinfo=SP).timestamp()))  # noqa: E731
    h["days"] = {
        sp_midnight(2026, 10, 15): {"m": {"claude-opus-5-5": 700.0}, "p": {"alpha": 700.0}},
        sp_midnight(2026, 10, 31): {"m": {"claude-sonnet-5-5": 200.0}, "p": {"beta": 200.0}},
        sp_midnight(2026, 11, 1): {"m": {"claude-sonnet-5-5": 50.0}, "p": {"beta": 50.0}},
    }
    return h


def months_out(month=None, tz=SP, h=None):
    return build_fleet({}, months_history() if h is None else h, [], NOW_M, "months", tz, month)


def test_months_list_skips_empty_months_and_marks_the_current_one():
    m = months_out()["months"]
    assert [x["key"] for x in m["list"]] == ["2026-10", "2026-11", "2026-12"]  # no bar for a month with no data
    assert [x["partial"] for x in m["list"]] == [False, False, True]
    assert m["list"][1]["tokens"] == 4050.0 and m["selected"] is None
    assert m["list"][2]["label"] == "dezembro de 2026"


def test_months_keep_only_the_last_twelve_with_data():
    h = history(*[(at(2025 + (i + 3) // 12, (i + 3) % 12 + 1, 5), "m", "p", 10.0) for i in range(15)])
    m = months_out(h=h)["months"]["list"]
    assert len(m) == 12 and m[-1]["key"] == "2026-06" and m[0]["key"] == "2025-07"


def test_month_boundary_follows_the_local_zone():
    # 31 Oct 21:00 in SP = 1 Nov 00:00 UTC. The SP day entry of 31 Oct stays in October either way.
    h = history((at(2026, 11, 1, 1), "m", "p", 30.0))  # 31 Oct 22:00 in SP, 1 Nov 01:00 UTC
    by_tz = {tz: {x["key"]: x["tokens"] for x in months_out(h=h, tz=tz)["months"]["list"]} for tz in (SP, UTC)}
    assert by_tz[SP] == {"2026-10": 30.0}
    assert by_tz[UTC] == {"2026-11": 30.0}


def test_selected_month_switches_models_projects_and_days():
    out = months_out("2026-11")
    assert out["months"]["selected"] == "2026-11" and out["months"]["label"] == "novembro de 2026"
    assert (out["months"]["prev"], out["months"]["next"]) == ("2026-10", "2026-12")
    assert [(m["label"], m["tokens"]) for m in out["models"]] == [("Opus 5.5", 4000.0), ("Sonnet 5.5", 50.0)]
    rows = {r["key"]: r["tokens"] for r in out["projects"]["rows"] if r["key"]}
    assert rows == {"alpha": 4000.0, "beta": 50.0} and out["projects"]["unit"] == "day"
    days = out["months"]["days"]
    assert len(days) == 30 and sum(d["tokens"] for d in days) == 4050.0
    assert days[0]["start"] == "2026-11-01T03:00:00Z" and days[0]["tokens"] == 50.0  # day entry of 1 Nov SP


def test_current_month_runs_to_now_only():
    out = months_out("2026-12")
    assert len(out["months"]["days"]) == 10 and out["months"]["next"] is None
    assert sum(m["tokens"] for m in out["models"]) == 1500.0


def test_overview_totals_all_shown_months_with_one_project_column_per_month():
    out = months_out()
    assert sum(m["tokens"] for m in out["models"]) == 6450.0
    assert out["projects"]["unit"] == "month" and len(out["projects"]["columns"]) == 3
    alpha = next(r for r in out["projects"]["rows"] if r["key"] == "alpha")
    assert alpha["cells"] == [700.0, 4000.0, 1000.0]


def test_months_view_without_days_and_with_a_bad_month_key():
    h = history((at(2026, 12, 9), "m", "p", 5.0))
    out = months_out("../x", h=h)
    assert out["months"]["selected"] is None and len(out["months"]["list"]) == 1
    assert months_out("2026-09", h=h)["months"]["selected"] is None  # a month without data is not selectable
    assert months_out(h=EMPTY)["months"]["list"] == []


def test_months_work_in_a_dst_free_zone_and_live_periods_are_untouched():
    out = months_out("2026-11", tz=UTC, h=history((at(2026, 11, 30, 23), "m", "p", 8.0), (at(2026, 12, 1, 0), "m", "p", 2.0)))
    assert out["months"]["days"][-1]["tokens"] == 8.0 and sum(d["tokens"] for d in out["months"]["days"]) == 8.0
    assert "months" not in fleet(period="30d")
    assert "months" not in fleet(period="7d")
