"""Banked limit resets (claude_swap.limit_resets)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from claude_swap import limit_resets as lr
from claude_swap.exceptions import ConfigError

TZ = timezone(timedelta(hours=-3))
H = 3600.0


def at(*args) -> float:
    return datetime(*args, tzinfo=TZ).timestamp()


NOW = at(2026, 12, 29, 2, 0)
EXPIRY = at(2027, 1, 3, 23, 59)
RESET = at(2027, 1, 4, 5, 0)
STOP = at(2026, 12, 30, 12, 0)  # the last work moment


def wall(start, end):
    return max(0.0, end - start)


def until_stop(start, end):
    return max(0.0, min(end, STOP) - start)


def fuel(book, pct=50.0, work=wall, now=NOW, **kw):
    kw.setdefault("week_pct_per_window", float("inf"))
    return lr.account_fuel(book, 5, now, RESET, pct, work, **kw)


def book(kind="weekly", count=1, expires=EXPIRY):
    return lr.Book((lr.Banked(5, kind, count, expires),))


def test_store_set_replace_use_remove(tmp_path):
    lr.set_reset(tmp_path, 5, "weekly", EXPIRY, 2, now=NOW)
    lr.set_reset(tmp_path, 5, "weekly", EXPIRY, 1, now=NOW)
    lr.set_reset(tmp_path, 3, "full", None, now=NOW)
    assert lr.load(tmp_path, NOW).banked == (
        lr.Banked(3, "full", 1, None), lr.Banked(5, "weekly", 1, EXPIRY))
    lr.mark_used(tmp_path, 5, "weekly", now=NOW)
    loaded = lr.load(tmp_path, NOW)
    assert loaded.banked == (lr.Banked(3, "full", 1, None),)
    assert loaded.redeemed == (lr.Redeemed(5, "weekly", NOW),)
    with pytest.raises(ValueError):
        lr.mark_used(tmp_path, 5, "weekly", now=NOW)
    lr.remove(tmp_path, 3, now=NOW)
    assert lr.load(tmp_path, NOW).banked == ()


def test_use_takes_the_first_to_expire(tmp_path):
    lr.set_reset(tmp_path, 5, "full", None, now=NOW)
    lr.set_reset(tmp_path, 5, "full", EXPIRY, now=NOW)
    assert lr.mark_used(tmp_path, 5, "full", now=NOW).banked == (lr.Banked(5, "full", 1, None),)


def test_remove_needs_every_given_filter(tmp_path):
    for account, kind in ((5, "weekly"), (5, "full"), (3, "weekly")):
        lr.set_reset(tmp_path, account, kind, EXPIRY, now=NOW)
    left = lr.remove(tmp_path, 5, "weekly", now=NOW).banked
    assert [(b.account, b.kind) for b in left] == [(3, "weekly"), (5, "full")]
    assert lr.remove(tmp_path, now=NOW).banked == ()


@pytest.mark.parametrize("account,kind,count,expires", [
    (0, "weekly", 1, EXPIRY), (True, "weekly", 1, EXPIRY), (5, "daily", 1, EXPIRY),
    (5, "weekly", 0, EXPIRY), (5, "weekly", 99, EXPIRY), (5, "weekly", 1, NOW - 1),
])
def test_bad_values_write_nothing(tmp_path, account, kind, count, expires):
    with pytest.raises(ValueError):
        lr.set_reset(tmp_path, account, kind, expires, count, now=NOW)
    assert not (tmp_path / lr.FILENAME).exists()


@pytest.mark.parametrize("text", [
    "{", "[]", '{"schemaVersion": 1, "resets": [{"account": 5, "kind": "weekly", "count": -1}]}',
])
def test_bad_file_reads_as_none_and_is_kept(tmp_path, text):
    path = tmp_path / lr.FILENAME
    path.write_text(text)
    assert lr.load(tmp_path, NOW) == lr.Book()
    with pytest.raises(ConfigError):
        lr.set_reset(tmp_path, 5, "weekly", EXPIRY, now=NOW)
    assert path.read_text() == text


def test_time_needs_a_zone():
    assert lr.parse_time("2027-01-03T23:59:00-03:00") == EXPIRY
    for bad in ("2027-01-03T23:59:00", "tomorrow", None):
        with pytest.raises(ValueError):
            lr.parse_time(bad)


def test_fuel_by_kind_and_expiry():
    assert fuel(book("weekly", 2)).banked == 2
    assert fuel(book("full")).banked == 1
    assert fuel(book("5-hour")) == lr.Fuel()
    assert fuel(book("fable")) == lr.Fuel(unknown=1)
    assert fuel(book(expires=NOW)) == lr.Fuel()
    assert fuel(book(), now=STOP + 1, work=until_stop).banked == 0


def test_fuel_is_limited_by_the_five_hour_windows():
    # 34 work hours = 7 windows of 12.8% = 89.6% of a week; 50% is left already.
    got = fuel(book(), work=until_stop, week_pct_per_window=12.8)
    assert got.banked == 1
    assert got.reachable == pytest.approx(0.396)
    assert fuel(book(), 0.0, until_stop, week_pct_per_window=12.8).reachable == 0


def test_no_resets_keeps_the_pace_terms():
    for c, u, e in ((5.0, 0.46, 0.171), (1.0, 0.1, 0.3)):
        assert lr.pace_terms(c, u, e) == (c * u, c * e)


def test_redeeming_does_not_drop_the_pace():
    def pace(u, f):
        used, line = lr.pace_terms(1.0, u, 0.5, f)
        return used / line

    before = fuel(book(), 90.0)
    after_book = lr.Book((), (lr.Redeemed(5, "weekly", NOW),))
    # The reading is older than the redemption: still 90% used, still banked.
    waiting = fuel(after_book, 90.0, now=NOW + 60, reading_at=NOW - 60)
    after = fuel(after_book, 0.0, now=NOW + 600, reading_at=NOW + 300)
    assert pace(0.9, before) == pytest.approx(0.9)
    assert pace(0.9, waiting) == pytest.approx(0.9)
    assert pace(0.0, after) == pytest.approx(1.0)


def test_redemption_of_an_earlier_week_does_not_count():
    old = lr.Book((), (lr.Redeemed(5, "weekly", RESET - lr.WEEK_S - 1),))
    assert fuel(old) == lr.Fuel()


def test_hint_deadline_and_action():
    def hint(b, pct, work, **kw):
        return lr.redeem_hint(b, 5, NOW, RESET, pct, work, fuel(b, pct, work, **kw))

    got = hint(book(), 50.0, until_stop)
    assert got["action"] == "spend_first"
    assert lr.parse_time(got["latestAt"]) == pytest.approx(STOP, abs=2)
    assert hint(book(), 96.0, wall)["action"] == "redeem_now"
    assert lr.parse_time(hint(book(), 96.0, wall)["latestAt"]) == pytest.approx(EXPIRY, abs=2)
    late = hint(book(expires=None), 96.0, wall)
    assert late["keepsForNextWeek"] and lr.parse_time(late["latestAt"]) == pytest.approx(RESET, abs=2)
    none = hint(book(), 0.0, until_stop, week_pct_per_window=12.8)
    assert none["action"] == "no_gain"
    assert hint(book("fable"), 96.0, wall) is None
    assert lr.sort_hints([None, none, late, got]) == [got, late]


def test_unknown_rate_gives_no_guess():
    got = fuel(book(), week_pct_per_window=None)
    assert (got.banked, got.reachable) == (1, None)
    assert lr.pace_terms(5.0, 0.46, 0.171, got) == (5.0 * 0.46, 5.0 * 0.171)
    hint = lr.redeem_hint(book(), 5, NOW, RESET, 50.0, wall, got)
    assert (hint["action"], hint["gainKnown"]) == ("spend_first", False)


def test_a_subscription_end_stops_the_fuel():
    assert fuel(book(), ends_at=NOW).banked == 0
    day = fuel(book(), ends_at=NOW + 24 * H, week_pct_per_window=12.8)
    assert day.reachable == pytest.approx(5 * 0.128 - 0.5)


def test_one_full_reset_on_each_account_with_a_short_week():
    """Work until Wed noon, then off until Mon 4 Jan; a full reset on each account."""
    now = at(2026, 12, 29, 1, 31)

    def work(start, end):  # mon-fri, Dec 30 until noon, Dec 31 and Jan 1 off
        spans = [(at(2026, 12, 22, 0, 0), at(2026, 12, 26, 0, 0)),
                 (at(2026, 12, 28, 0, 0), STOP), (at(2027, 1, 4, 0, 0), at(2027, 1, 9, 0, 0))]
        return sum(max(0.0, min(end, b) - max(start, a)) for a, b in spans)

    # account: capacity, weekly %, weekly reset, 5-hour %, 5-hour reset, weekly % per window
    fleet = {
        1: (1.0, 86.0, at(2026, 12, 29, 4, 0), 99.0, at(2026, 12, 29, 3, 40), 12.782),
        3: (1.0, 47.0, at(2027, 1, 2, 10, 0), 48.0, at(2026, 12, 29, 3, 10), 12.947),
        4: (1.0, 46.0, at(2027, 1, 3, 6, 0), 46.0, at(2026, 12, 29, 3, 0), 13.016),
        5: (5.0, 46.0, at(2027, 1, 4, 5, 0), 43.0, at(2026, 12, 29, 4, 20), 12.811),
    }
    banked = lr.Book(tuple(lr.Banked(a, "full", 1, at(2027, 1, 3, 0, 0)) for a in fleet))
    extra, sums = {}, {"plain": [0.0, 0.0], "with": [0.0, 0.0]}
    for a, (cap, pct7, reset7, pct5, reset5, rate) in fleet.items():
        f = lr.account_fuel(banked, a, now, reset7, pct7, work, week_pct_per_window=rate,
                            five_reset=reset5, five_headroom_pct=99.0 - pct5, window_pct=99.0)
        extra[a] = round(cap * f.reachable, 2)
        e = work(reset7 - lr.WEEK_S, now) / work(reset7 - lr.WEEK_S, reset7)
        for key, fuel_ in (("plain", lr.Fuel()), ("with", f)):
            used, line = lr.pace_terms(cap, pct7 / 100.0, e, fuel_)
            sums[key][0] += used
            sums[key][1] += line
    ratio = {k: round(u / line, 3) for k, (u, line) in sums.items()}
    # Account 5 resets Monday 05:00, so Monday 00:00-05:00 adds one window to it.
    assert extra == {1: 0.11, 3: 0.56, 4: 0.56, 5: 3.37}
    assert ratio["plain"] == pytest.approx(1.156, abs=0.001)
    assert ratio["with"] == pytest.approx(0.775, abs=0.001)
