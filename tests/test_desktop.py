"""Tests for the desktop window: display helpers and the page bridge (DesktopApi)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from claude_swap.desktop import DesktopApi, card_dict, card_lines, colorref, event_line, strip_ansi
from claude_swap.json_output import USAGE_API_KEY
from claude_swap.models import AccountSnapshot
from claude_swap.switcher import SENTINEL_NOTES
from claude_swap.usage_store import UsageEntry


def _acc(email="a@example.com", usage=None, **kw) -> AccountSnapshot:
    return AccountSnapshot(
        number="1",
        email=email,
        org_name="",
        org_uuid="",
        is_active=kw.pop("is_active", True),
        kind="oauth",
        switchable=True,
        usage=usage or UsageEntry(),
        **kw,
    )


def test_card_active_with_usage():
    usage = UsageEntry(
        last_good={"five_hour": {"pct": 62.0}, "seven_day": {"pct": 21.0}}, age_s=0
    )
    view = card_lines(_acc(usage=usage), now=0.0)
    assert view.rows[0].label == "5h"
    assert view.rows[0].pct == 62.0
    assert view.rows[1].pct == 21.0
    assert view.active is True
    assert view.message is None


def test_card_sentinel_replaces_bars():
    view = card_lines(_acc(usage=UsageEntry(sentinel=USAGE_API_KEY)), now=0.0)
    assert view.rows == ()
    assert view.message == SENTINEL_NOTES[USAGE_API_KEY]


def test_card_no_usage():
    assert card_lines(_acc(), now=0.0).message == "no usage yet"


def test_card_disabled_flag():
    assert card_lines(_acc(disabled=True), now=0.0).disabled is True


def test_card_title_truncated():
    view = card_lines(_acc(email="x" * 60 + "@example.com"), now=0.0)
    assert len(view.title) == 32
    assert view.title.endswith("…")


def test_strip_ansi():
    assert strip_ansi("\x1b[32mok\x1b[0m") == "ok"


class _Ev:
    def __init__(self, kind):
        self.kind = kind

    def human(self):
        return "something happened"


def test_event_line_switch_no_alert():
    text, alert = event_line(_Ev("switch"))
    assert alert is False
    assert text.endswith("something happened")


def test_event_line_exhausted_alerts():
    text, alert = event_line(_Ev("all-exhausted"))
    assert alert is True
    assert text.endswith("something happened")


def test_main_replaces_none_streams(monkeypatch):
    import sys

    from claude_swap import desktop

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(desktop, "ClaudeAccountSwitcher", lambda *a, **k: object())
    monkeypatch.setattr(desktop, "run", lambda sw: 0)
    assert desktop.main() == 0
    assert sys.stdout is not None and sys.stderr is not None


def test_main_startup_error_shows_dialog(monkeypatch):
    from claude_swap import desktop
    from claude_swap.exceptions import ClaudeSwitchError

    def _boom(*a, **k):
        raise ClaudeSwitchError("boom")

    shown = []
    monkeypatch.setattr(desktop, "ClaudeAccountSwitcher", _boom)
    monkeypatch.setattr(desktop, "_show_error", shown.append)
    assert desktop.main() == 1
    assert len(shown) == 1 and "boom" in shown[0]


def test_colorref_is_bgr():
    assert colorref("#16161a") == 0x1A1616
    assert colorref("#ff0000") == 0x0000FF


def test_main_unexpected_constructor_error_shows_dialog(monkeypatch):
    from claude_swap import desktop

    def _boom(*a, **k):
        raise OSError("disk")

    shown = []
    monkeypatch.setattr(desktop, "ClaudeAccountSwitcher", _boom)
    monkeypatch.setattr(desktop, "_show_error", shown.append)
    assert desktop.main() == 1
    assert len(shown) == 1 and "OSError" in shown[0] and "disk" in shown[0]


def test_main_run_error_shows_dialog(monkeypatch):
    from claude_swap import desktop

    def _boom(sw):
        raise RuntimeError("tcl")

    shown = []
    monkeypatch.setattr(desktop, "ClaudeAccountSwitcher", lambda *a, **k: object())
    monkeypatch.setattr(desktop, "run", _boom)
    monkeypatch.setattr(desktop, "_show_error", shown.append)
    assert desktop.main() == 1
    assert len(shown) == 1 and "RuntimeError" in shown[0] and "tcl" in shown[0]


class _FakeSource:
    def __init__(self, accounts):
        self.accounts = accounts

    def take(self, **_kw):
        return SimpleNamespace(accounts=self.accounts, taken_at=0.0)


class _FakeSwitcher:
    def __init__(self):
        self.calls = []

    def switch_to(self, num):
        self.calls.append(("switch_to", num))
        print("[32mSwitched to #2[0m")


def _api(accounts=(), switcher=None, **kw):
    return DesktopApi(switcher or _FakeSwitcher(), source=_FakeSource(list(accounts)), **kw)


def test_card_dict_is_json_ready():
    import json

    usage = UsageEntry(last_good={"five_hour": {"pct": 62.0}, "seven_day": {"pct": 21.0}}, age_s=0)
    d = card_dict(_acc(usage=usage), now=0.0)
    assert d["num"] == "1"
    assert d["rows"][0] == {"label": "5h", "pct": 62.0, "reset": None, "age": None}
    json.dumps(d)  # must serialize for the page


def test_snapshot_returns_cards():
    out = _api([_acc()]).snapshot()
    assert [c["num"] for c in out["accounts"]] == ["1"]


def test_snapshot_failure_is_reported_not_raised():
    class Broken:
        def take(self, **_kw):
            raise OSError("offline")

    out = DesktopApi(_FakeSwitcher(), source=Broken()).snapshot()
    assert out == {"error": "OSError: offline"}


def test_action_output_is_captured_and_plain():
    sw = _FakeSwitcher()
    out = _api(switcher=sw).switch(2)
    assert sw.calls == [("switch_to", "2")]
    assert out == {"ok": True, "output": "Switched to #2"}


def test_second_action_is_refused_while_one_runs():
    api = _api()
    api._action.acquire()  # an action is in flight
    try:
        out = api.switch(2)
    finally:
        api._action.release()
    assert out["ok"] is False and "still running" in out["output"]


def test_add_token_requires_both_fields():
    out = _api().add_token("  ", "tok")
    assert out["ok"] is False


def test_deferred_close_runs_after_the_action():
    api = _api()
    closed = []
    api.closing, api.on_idle = True, lambda: closed.append(True)
    api.switch(1)
    assert closed == [True]


def test_poll_reports_events_and_requests_refresh_on_switch():
    api = _api()
    api._events.put(_Ev("switch"))
    api._events.put(_Ev("all-exhausted"))
    p = api.poll()
    assert [line["alert"] for line in p["lines"]] == [False, True]
    assert p["refresh"] is True
    assert api.poll()["refresh"] is False


def test_auto_start_failure_leaves_it_off():
    def broken(*_a):
        raise ValueError("bad settings")

    out = _api(engine_factory=broken).auto(True)
    assert out["on"] is False and "bad settings" in out["output"]


def test_auto_runs_engine_until_stopped():
    stopped = threading.Event()

    class Engine:
        def run_loop(self):
            stopped.wait(5)

        def stop(self):
            stopped.set()

    api = _api(engine_factory=lambda *_a: Engine())
    assert api.auto(True) == {"on": True}
    assert api.poll()["auto"] is True
    api.shutdown()
    assert stopped.is_set() and api.poll()["auto"] is False


def test_export_cancelled_does_nothing(monkeypatch):
    called = []
    monkeypatch.setattr("claude_swap.transfer.export_accounts", lambda *a, **k: called.append(a))
    api = _api()
    api.pick_file = lambda kind: None
    assert api.export() == {"ok": True, "output": ""}
    assert called == []


def test_export_writes_to_picked_path(monkeypatch):
    called = []
    monkeypatch.setattr(
        "claude_swap.transfer.export_accounts",
        lambda sw, path, **k: (called.append(path), print(f"Exported 2 account(s) to {path}")),
    )
    api = _api()
    api.pick_file = lambda kind: "C:/tmp/a.cswap" if kind == "save" else None
    out = api.export()
    assert called == ["C:/tmp/a.cswap"]
    assert out == {"ok": True, "output": "Exported 2 account(s) to C:/tmp/a.cswap"}


def test_import_passes_replace_as_force(monkeypatch):
    called = []
    monkeypatch.setattr(
        "claude_swap.transfer.import_accounts",
        lambda sw, path, force=False: called.append((path, force)),
    )
    api = _api()
    api.pick_file = lambda kind: "C:/tmp/a.cswap" if kind == "open" else None
    api.import_(True)
    api.import_(False)
    assert called == [("C:/tmp/a.cswap", True), ("C:/tmp/a.cswap", False)]


def test_import_error_is_reported(monkeypatch):
    from claude_swap.exceptions import TransferError

    def boom(*a, **k):
        raise TransferError("export file is not valid JSON")

    monkeypatch.setattr("claude_swap.transfer.import_accounts", boom)
    api = _api()
    api.pick_file = lambda kind: "C:/tmp/bad.cswap"
    out = api.import_()
    assert out["ok"] is False and "not valid JSON" in out["output"]


def test_engine_events_reach_page_and_notifier():
    seen = []
    api = _api()
    api.notifier = SimpleNamespace(handle=seen.append)
    ev = _Ev("all-exhausted")
    api._on_event(ev)
    assert seen == [ev]
    assert api.poll()["lines"][0]["alert"] is True


# ---- settings bridge --------------------------------------------------------

def _settings_api(tmp_path):
    return DesktopApi(SimpleNamespace(backup_dir=tmp_path), source=object())


def test_get_settings_lists_autoswitch_only_with_defaults(tmp_path):
    got = _settings_api(tmp_path).get_settings()
    keys = {r["key"]: r for r in got["core"]}
    assert "ui.theme" not in keys
    assert keys["autoswitch.threshold"]["value"] == 90.0
    assert keys["autoswitch.threshold"]["set"] is False
    assert got["app"] == []


def test_save_settings_writes_and_resets(tmp_path):
    api = _settings_api(tmp_path)
    assert api.save_settings({"autoswitch.threshold": 80, "autoswitch.includeApiKeyAccounts": True}, {})["ok"]
    rows = {r["key"]: r for r in api.get_settings()["core"]}
    assert rows["autoswitch.threshold"]["value"] == 80.0 and rows["autoswitch.threshold"]["set"]
    assert rows["autoswitch.includeApiKeyAccounts"]["value"] is True
    assert api.save_settings({"autoswitch.threshold": None}, {})["ok"]
    assert api.get_settings()["core"][0]["set"] is False


def test_save_settings_rejects_bad_value_without_writing(tmp_path):
    api = _settings_api(tmp_path)
    res = api.save_settings({"autoswitch.cooldownSeconds": 60, "autoswitch.threshold": 5}, {})
    assert res["ok"] is False and "between" in res["output"]
    assert not (tmp_path / "settings.json").exists()


def test_save_settings_passes_app_options_through(tmp_path):
    seen = {}
    api = _settings_api(tmp_path)
    api.app_options = SimpleNamespace(get=lambda: [], set=lambda k, v: seen.update({k: v}))
    assert api.save_settings({}, {"notifications": True})["ok"]
    assert seen == {"notifications": True}


# ---- balanced ranking on the cards -----------------------------------------

def test_with_ranks_marks_the_first_three():
    from claude_swap.desktop import with_ranks

    cards = [{"num": str(n)} for n in (1, 2, 3, 4, 5)]
    out = with_ranks(cards, (4, 2, 5, 1))
    assert {c["num"]: c["rank"] for c in out} == {"1": 0, "2": 2, "3": 0, "4": 1, "5": 3}


def test_account_alert_only_for_a_current_problem():
    from types import SimpleNamespace as NS

    from claude_swap.desktop import account_alert

    assert account_alert(NS(last_error=None, age_s=999_999)) is None
    lapsed = account_alert(NS(last_error="oauth_not_allowed_for_organization", age_s=4 * 86400))
    assert lapsed.startswith("Plan lapsed or blocked") and "4d" in lapsed
    assert account_alert(NS(last_error="http-429", age_s=600)) is None  # a short hiccup
    assert account_alert(NS(last_error="http-429", age_s=3 * 3600)).startswith("Usage not read for 3h (last error: http-429).")


def test_with_ranks_without_a_ranking():
    from claude_swap.desktop import with_ranks

    assert [c["rank"] for c in with_ranks([{"num": "1"}], ())] == [0]


# ---- Accounts section of the settings window (remove) -----------------------

import json as _json
import re as _re
import shutil as _shutil
import subprocess as _subprocess

import pytest as _pytest

from claude_swap import desktop_page

_needs_node = _pytest.mark.skipif(_shutil.which("node") is None, reason="node is not installed")


def _acct_js() -> str:
    m = _re.search(r"// <accounts>(.*?)// </accounts>", desktop_page.PAGE, _re.S)
    assert m, "the Accounts block markers are missing"
    return m.group(1)


def _run_js(tmp_path, expr: str):
    (tmp_path / "a.js").write_text(
        "const esc = (s) => String(s ?? '').replace(/[&<>\"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '\"': '&quot;', \"'\": '&#39;'}[c]));\n"
        + _acct_js() + "\nprocess.stdout.write(JSON.stringify(" + expr + "));", encoding="utf-8")
    run = _subprocess.run(["node", str(tmp_path / "a.js")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return _json.loads(run.stdout)


ACCS = [{"num": "1", "alias": "work", "active": True, "live": False},
        {"num": "2", "alias": "", "active": False, "live": True},
        {"num": "3", "alias": "", "active": True, "live": True},
        {"num": "4", "alias": "<b>", "active": False, "live": False}]


@_needs_node
def test_accounts_section_has_a_remove_button_per_account(tmp_path):
    html = _run_js(tmp_path, f"acctHtml({_json.dumps(ACCS)}, null)")
    assert html.count('data-rm="') == 4 and html.count(">Remove<") == 4
    for n in "1234":
        assert f'data-rm="{n}"' in html
    assert "#1 work" in html and "#4 &lt;b&gt;" in html  # the alias, escaped
    assert "@" not in html


@_needs_node
def test_confirm_names_the_consequence_and_cancel_comes_first(tmp_path):
    texts = _run_js(tmp_path, f"{_json.dumps(ACCS)}.map(a => acctAsk(a))")
    assert texts[0] == "Remove account #1 work (active)? It leaves cswap; the Claude Code login on this machine stays."
    assert texts[1] == "Remove account #2 (in use by an open session)? The open session loses its login."
    assert texts[2] == "Remove account #3 (active, in use now)? The open session loses its login."
    assert texts[3] == "Remove account #4 &lt;b&gt;? It leaves cswap."
    html = _run_js(tmp_path, f"acctHtml({_json.dumps(ACCS)}, '3')")
    assert html.index(">Cancel<") < html.index('data-do="3"') and 'class="btn danger" data-do="3"' in html
    assert html.count('data-rm="') == 3  # the other rows keep their button


@_needs_node
def test_first_click_asks_cancel_and_confirm_steps(tmp_path):
    out = _run_js(tmp_path, "[acctStep(null, 'rm', '3'), acctStep('3', 'cancel', ''), acctStep('3', 'do', '3'),"
                            " acctStep('3', 'rm', '2'), acctStep(null, 'do', '3')]")
    assert out == [{"pending": "3", "remove": None}, {"pending": None, "remove": None},
                   {"pending": None, "remove": "3"}, {"pending": "2", "remove": None},
                   {"pending": None, "remove": None}]  # a confirm without a pending ask removes nothing


def test_snapshot_cards_carry_alias_and_live_flag():
    class Sw(_FakeSwitcher):
        def _live_session_pids(self, num, email):
            return [7] if num == "1" else []

    out = _api([_acc()], switcher=Sw()).snapshot()["accounts"][0]
    assert out["live"] is True and "alias" in out


def test_remove_output_has_no_email_or_token():
    class Sw(_FakeSwitcher):
        def remove_account(self, ident, assume_yes=False, force=False):
            print("Removed Account-2 (me@example.com) sk-ant-oat01-SECRET")

    out = DesktopApi(Sw(), source=_FakeSource([])).remove("2")
    assert out["ok"] is True and "@" not in out["output"] and "SECRET" not in out["output"]


def test_remove_error_has_no_email():
    class Sw(_FakeSwitcher):
        def remove_account(self, ident, assume_yes=False, force=False):
            raise RuntimeError("cannot remove me@example.com")

    out = DesktopApi(Sw(), source=_FakeSource([])).remove("2")
    assert out["ok"] is False and "@" not in out["output"]


def test_desktop_remove_forces_the_shared_remove_account():
    calls = []

    class Sw(_FakeSwitcher):
        def remove_account(self, ident, assume_yes=False, force=False):
            calls.append((ident, assume_yes, force))

    assert DesktopApi(Sw(), source=_FakeSource([])).remove(4)["ok"] is True
    assert calls == [("4", True, True)]
