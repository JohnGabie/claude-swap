"""Limit resets and billing dates follow their account when slot numbers change."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap import billing_dates, limit_resets
from claude_swap.exceptions import LockError
from claude_swap.switcher import ClaudeAccountSwitcher


@pytest.fixture
def switcher(temp_home: Path, sample_sequence_data: dict):
    s = ClaudeAccountSwitcher()
    s._setup_directories()
    s._write_json(s.sequence_file, sample_sequence_data)
    for num in (1, 2):
        record(s, num)
    return s


def record(s, num):
    billing_dates.set_billing(s.backup_dir, num, day=num)
    limit_resets.set_reset(s.backup_dir, num, "full", None, num)
    limit_resets.set_reset(s.backup_dir, num, "weekly", None)
    limit_resets.mark_used(s.backup_dir, num, "weekly")


def records(s):
    """Slot -> the number of the account that the billing day, the banked and the redeemed reset name."""
    book = limit_resets.load(s.backup_dir)
    banked = {b.account: b.count for b in book.banked}
    assert sorted(banked) == sorted(r.account for r in book.redeemed)
    assert banked == {n: b.day for n, b in billing_dates.load(s.backup_dir).items()}
    return banked


def test_swap_and_moves(switcher):
    switcher.swap_accounts("1", "2")
    assert records(switcher) == {1: 2, 2: 1}
    record(switcher, 5)  # left over from an account that is gone
    switcher.move_account("1", "5")
    assert records(switcher) == {2: 1, 5: 2}
    switcher.move_account("5", "2")
    assert records(switcher) == {2: 2, 5: 1}


def test_remove(switcher):
    switcher.remove_account("2", assume_yes=True)
    assert records(switcher) == {1: 1}


def test_a_failed_commit_changes_no_record(switcher, monkeypatch):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(switcher, "_write_json", fail)
    for act in (lambda: switcher.swap_accounts("1", "2"), lambda: switcher.move_account("1", "5")):
        with pytest.raises(OSError):
            act()
    assert records(switcher) == {1: 1, 2: 2}


def test_a_busy_store_stops_the_swap(switcher, monkeypatch):
    monkeypatch.setattr(limit_resets.FileLock, "acquire", lambda self, timeout=None: "limit_resets" not in str(self.lock_path))
    with pytest.raises(LockError):
        switcher._swap_accounts_locked("1", "2")
    data = json.loads(switcher.sequence_file.read_text())
    assert data["accounts"]["1"]["email"] == "account1@example.com"


def test_a_failed_record_write_keeps_the_swap(switcher, monkeypatch, capsys):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(billing_dates, "_write", fail)
    switcher.swap_accounts("1", "2")
    data = json.loads(switcher.sequence_file.read_text())
    assert data["accounts"]["1"]["email"] == "account2@example.com"
    out = capsys.readouterr()
    assert "billing_dates.json" in out.out + out.err


def test_token_accounts(switcher):
    add = switcher.add_account_from_token
    record(switcher, 3)  # a stale record under the next free number
    add("sk-ant-oat01-" + "a" * 40, email="t@example.com")
    assert records(switcher) == {1: 1, 2: 2}
    record(switcher, 3)
    add("sk-ant-oat01-" + "b" * 40, email="t@example.com")  # the same account again
    add("sk-ant-oat01-" + "b" * 40, email="t@example.com", slot=3, assume_yes=True)
    assert records(switcher) == {1: 1, 2: 2, 3: 3}
    add("sk-ant-oat01-" + "c" * 40, email="t@example.com", slot=2, assume_yes=True)  # displaces account 2
    assert records(switcher) == {1: 1, 2: 3}
