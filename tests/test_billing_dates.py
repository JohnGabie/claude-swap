"""Billing dates entered by the user (claude_swap.billing_dates)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from claude_swap import billing_dates as bd
from claude_swap import limit_resets as lr
from claude_swap.exceptions import ConfigError

TZ = timezone(timedelta(hours=-3))
NOW = datetime(2026, 12, 29, 2, 0, tzinfo=TZ).timestamp()
RESET = datetime(2027, 1, 4, 5, 0, tzinfo=TZ).timestamp()


def test_day_31_uses_the_last_day_of_a_short_month():
    record = bd.make(day=31)
    assert bd.next_date(record, date(2027, 2, 1)) == date(2027, 2, 28)
    assert bd.next_date(record, date(2028, 2, 1)) == date(2028, 2, 29)
    assert bd.next_date(record, date(2027, 2, 28)) == date(2027, 2, 28)
    assert bd.next_date(record, date(2027, 3, 1)) == date(2027, 3, 31)


def test_a_day_advances_and_an_end_date_does_not():
    assert bd.next_date(bd.make(day=10), date(2026, 12, 11)) == date(2027, 1, 10)
    both = bd.make(day=10, on="2027-01-05")
    assert bd.next_date(both, date(2027, 1, 5)) == date(2027, 1, 5)
    assert bd.next_date(both, date(2027, 1, 6)) == date(2027, 1, 10)
    assert bd.next_date(bd.make(on="2027-01-05"), date(2027, 1, 6)) is None
    end = bd.make(day=10, on="2027-01-05", renews=False)
    assert bd.next_date(end, date(2027, 3, 1)) == date(2027, 1, 5)


@pytest.mark.parametrize("on,stops_before_reset", [("2027-01-02", True), ("2027-01-10", False)])
def test_an_end_date_limits_the_fuel(on, stops_before_reset):
    end = bd.ends_at(bd.make(on=on, renews=False), TZ)
    assert end == datetime.fromisoformat(on).replace(tzinfo=TZ).timestamp()
    assert bd.fuel_end(RESET, end) == (end if stops_before_reset else RESET)
    assert bd.refills(RESET, end) is not stops_before_reset


def test_an_ended_subscription_loses_its_banked_resets():
    book = lr.Book((lr.Banked(5, "full", 1, None),))
    ended = bd.ends_at(bd.make(on="2026-12-29", renews=False), TZ)
    fuel = lr.account_fuel(book, 5, NOW, RESET, 50.0, None, TZ,
                           week_pct_per_window=12.8, ends_at=ended)
    assert (fuel.banked, fuel.reachable) == (0, 0)


@pytest.mark.parametrize("renews", [True, None])
def test_renewing_or_unknown_changes_nothing(renews):
    end = bd.ends_at(bd.make(on="2027-01-02", renews=renews), TZ)
    assert end is None and bd.ends_at(None, TZ) is None
    assert bd.fuel_end(RESET, end) == RESET and bd.refills(RESET, end)


def test_store_and_fields(tmp_path):
    bd.set_billing(tmp_path, 3, day=10)
    bd.set_billing(tmp_path, 5, on="2027-01-05", renews=False)
    records = bd.load(tmp_path)
    assert records == {3: bd.Billing(day=10), 5: bd.Billing(date=date(2027, 1, 5), renews=False)}
    today = date(2026, 12, 29)
    assert bd.fields(records[3], today) == {"nextBillingAt": "2027-01-10", "renews": "unknown"}
    assert bd.fields(records[5], today) == {"nextBillingAt": "2027-01-05", "renews": "no"}
    assert bd.fields(None, today) == {"nextBillingAt": None, "renews": "unknown"}
    assert list(bd.clear_billing(tmp_path, 3)) == [5]
    assert bd.clear_billing(tmp_path) == {} == bd.load(tmp_path)


@pytest.mark.parametrize("kw", [
    {}, {"day": 0}, {"day": 32}, {"day": True}, {"on": "05/01/2027"}, {"on": "2027-02-30"},
    {"day": 5, "renews": False}, {"day": 5, "renews": "no"},
])
def test_bad_input_keeps_the_saved_record(tmp_path, kw):
    bd.set_billing(tmp_path, 3, day=10)
    with pytest.raises(ValueError):
        bd.set_billing(tmp_path, 3, **kw)
    assert bd.load(tmp_path) == {3: bd.Billing(day=10)}


def test_a_bad_file_reads_as_none_and_is_kept(tmp_path):
    path = tmp_path / bd.FILENAME
    path.write_text('{"schemaVersion": 1, "accounts": {"3": {"day": 40}}}')
    before = path.read_text()
    assert bd.load(tmp_path) == {}
    with pytest.raises(ConfigError):
        bd.set_billing(tmp_path, 3, day=10)
    assert path.read_text() == before


def test_a_year_out_of_range_is_refused_and_a_stored_one_is_safe(tmp_path):
    for year in ("0001", "1999", "2101", "9999"):
        with pytest.raises(ValueError):
            bd.set_billing(tmp_path, 5, on=f"{year}-12-31", renews=False)
    assert not (tmp_path / bd.FILENAME).exists()
    (tmp_path / bd.FILENAME).write_text(
        '{"schemaVersion": 1, "accounts": {"3": {"date": "0001-01-01", "renews": false},'
        ' "4": {"date": "9999-12-31", "renews": false}, "5": {"day": 5}}}')
    stored = bd.load(tmp_path)
    assert bd.ends_at(stored[3]) == 0.0  # ended long ago
    assert bd.ends_at(stored[4]) is None
    assert bd.set_billing(tmp_path, 5, day=6)[5].day == 6
