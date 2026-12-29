"""Banked limit resets (claude_swap.limit_resets)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from claude_swap import balance, worktime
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


DAYS = worktime.build_calendar("mon-fri", "2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off")


def fuel(book, pct=50.0, days=None, now=NOW, **kw):
    kw.setdefault("week_pct_per_window", float("inf"))
    return lr.account_fuel(book, 5, now, RESET, pct, days, TZ, **kw)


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


def test_a_plain_date_is_valid_through_that_day():
    assert lr.parse_expiry("2027-01-03", TZ) == EXPIRY
    assert lr.parse_expiry("2027-01-03T23:59:00-03:00") == EXPIRY


def test_time_needs_a_zone():
    assert lr.parse_time("2027-01-03T23:59:00-03:00") == EXPIRY
    for bad in ("2027-01-03T23:59:00", "tomorrow", None):
        with pytest.raises(ValueError):
            lr.parse_time(bad)


def test_fuel_by_kind_and_expiry():
    assert fuel(book("weekly", 2)).banked == 2
    assert fuel(book("full")).banked == 1
    assert fuel(book("5-hour")) == fuel(book("fable")) == fuel(book(expires=NOW)) == lr.Fuel()
    # Expires on a day off: no work time is left to redeem it in.
    assert fuel(book(), now=STOP + 1, days=DAYS).banked == 0


def test_fuel_is_limited_by_the_five_hour_windows():
    # 34 work hours = 6.8 windows of 12.8% = 87.04% of a week; 50% is left already.
    got = fuel(book(), days=DAYS, week_pct_per_window=12.8)
    assert got.banked == 1
    assert got.reachable == pytest.approx(0.3704)
    assert fuel(book(), 0.0, DAYS, week_pct_per_window=12.8).reachable == 0
    # A full reset also refills one 5-hour window.
    assert fuel(book("full"), days=DAYS, week_pct_per_window=12.8).reachable == pytest.approx(0.4984)


def test_the_first_hours_of_the_return_day_do_not_count():
    def hours(end, text="2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off"):
        return lr.spendable_seconds(NOW, end, worktime.build_calendar("mon-fri", text), TZ) / H

    assert hours(at(2027, 1, 4, 5, 0)) == 34
    assert hours(at(2027, 1, 5, 0, 0)) == 34 + 24  # the whole return day is before the reset
    assert hours(at(2027, 1, 5, 5, 0)) == 34 + 29
    given = "2026-12-30=00:00-12:00,2026-12-31=off,2027-01-01=off,2027-01-04=02:00-12:00"
    assert hours(at(2027, 1, 4, 5, 0), given) == 34 + 3
    assert lr.spendable_seconds(NOW, NOW + 7 * H, None, TZ) == 7 * H


def test_unknown_rate_gives_no_guess():
    got = fuel(book(), week_pct_per_window=None)
    assert (got.banked, got.reachable) == (1, None)
    hint = lr.redeem_hint(book(), 5, NOW, RESET, 50.0, got, None, TZ)
    assert (hint["action"], hint["gainKnown"]) == ("spend_first", False)


def test_a_subscription_end_stops_the_fuel():
    assert fuel(book(), ends_at=NOW).banked == 0
    day = fuel(book(), ends_at=NOW + 24 * H, week_pct_per_window=12.8)
    assert day.reachable == pytest.approx(4.8 * 0.128 - 0.5)


def test_redeeming_does_not_drop_the_pace():
    def pace(u, f):
        used, line = balance.reset_terms(1.0, 0.5, f.reachable, f.redeemed)
        return (u + used) / (0.5 + line)

    after_book = lr.Book((), (lr.Redeemed(5, "weekly", NOW),))
    # The reading is older than the redemption: still 90% used, still banked.
    waiting = fuel(after_book, 90.0, now=NOW + 60, reading_at=NOW - 60)
    after = fuel(after_book, 0.0, now=NOW + 600, reading_at=NOW + 300)
    assert pace(0.9, fuel(book(), 90.0)) == pytest.approx(0.9)
    assert pace(0.9, waiting) == pytest.approx(0.9)
    assert pace(0.0, after) == pytest.approx(1.0)
    assert balance.reset_terms(5.0, 0.3, 0.0, 0) == (0.0, 0.0)


def test_redemption_of_an_earlier_week_does_not_count():
    old = lr.Book((), (lr.Redeemed(5, "weekly", RESET - lr.WEEK_S - 1),))
    assert fuel(old) == lr.Fuel()


def test_hint_deadline_and_action():
    def hint(b, pct, days, **kw):
        return lr.redeem_hint(b, 5, NOW, RESET, pct, fuel(b, pct, days, **kw), days, TZ)

    got = hint(book(), 50.0, DAYS)
    assert (got["action"], lr.parse_time(got["latestAt"])) == ("spend_first", STOP)
    assert hint(book(), 96.0, None)["action"] == "redeem_now"
    assert lr.parse_time(hint(book(), 96.0, None)["latestAt"]) == EXPIRY
    late = hint(book(expires=None), 96.0, None)
    assert late["keepsForNextWeek"] and lr.parse_time(late["latestAt"]) == RESET
    none = hint(book(), 0.0, DAYS, week_pct_per_window=12.8)
    assert none["action"] == "no_gain"
    assert hint(book("fable"), 96.0, None) is None
    assert lr.sort_hints([None, none, late, got]) == [got, late]


def test_adding_counts_inside_the_store(tmp_path):
    for count in (1, 2):
        assert lr.add_reset(tmp_path, 5, "full", EXPIRY + 0.5, now=NOW).banked == (
            lr.Banked(5, "full", count, EXPIRY),)
    lr.set_reset(tmp_path, 5, "full", EXPIRY, lr.MAX_COUNT, now=NOW)
    with pytest.raises(ValueError):
        lr.add_reset(tmp_path, 5, "full", EXPIRY, now=NOW)


@pytest.mark.parametrize("pct,count,later,gain", [
    # 72 h to the weekly reset, a window is 10% of the week: 2 h before the expiry
    # let 0.04 through and 70 h after it 1.4. The quota left at the expiry is lost.
    (20.0, 1, 0, 0.24), (60.0, 1, 0, 0.64), (100.0, 1, 0, 1.0),
    (20.0, 2, 0, 0.24),  # two that expire together: the second replaces an untouched quota
    (20.0, 1, 1, 0.64),  # and one with no expiry: 0.04 + 1 + the last 0.4 of the windows
])
def test_the_quota_left_at_the_expiry_is_forfeited(pct, count, later, gain):
    now = RESET - 72 * H
    banked = [lr.Banked(5, "weekly", count, now + 2 * H)]
    banked += [lr.Banked(5, "weekly", later, None)] if later else []
    got = fuel(lr.Book(tuple(banked)), pct, now=now, week_pct_per_window=10.0)
    assert got.reachable == pytest.approx(gain)
