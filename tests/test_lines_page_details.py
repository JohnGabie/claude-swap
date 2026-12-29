"""lines_page: the dates, subscription and resets of the lines window, over fake stores."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from claude_swap import billing_dates, limit_resets

from claude_swap import lines_page
from claude_swap.settings import AutoSwitchSettings
from tests.test_lines_page import card, needs_node, run_page

OK = {"ok": True, "error": None}
NOW = datetime(2026, 12, 29, 10, 0).timestamp()
TODAY = date(2026, 12, 29)


class Stores:
    """Fake stores: they log each write; ``refuse`` answers as a store that refuses the value."""

    def __init__(self, refuse=False, boom=False):
        self.calls = []
        self.saved = []
        self.refuse, self.boom = refuse, boom
        self.held = [{"account": 1, "kind": "full", "count": 1, "expiresAt": self.iso(2027, 1, 3, 23, 59)}]

    @staticmethod
    def iso(*parts):
        return datetime(*parts).astimezone().isoformat()

    def _log(self, name):
        def call(*args):
            if self.boom:
                raise OSError("a@example.com")
            self.calls.append((name, *args))
            return {"status": "error", "error": "no"} if self.refuse else {"status": "ok"}
        return call

    def schedule(self):
        if self.boom:
            raise OSError("a@example.com")
        return {"workExceptions": [
            {"date": "2026-12-28", "work": "off"}, {"date": "2026-12-30", "work": "00:00-12:00"},
            {"date": "2026-12-31", "work": "off"}, {"date": "2027-01-01", "work": "off"},
            {"date": "2027-01-09", "work": "09:00-12:00+14:00-18:00"}]}

    def api(self):
        details = lines_page.Details(
            schedule=self.schedule, set_dates=self._log("set_dates"), clear_dates=self._log("clear_dates"),
            billing=lambda num: {"day": 12, "date": None, "renews": False} if num == 1 else None,
            set_billing=self._log("set_billing"), clear_billing=self._log("clear_billing"),
            resets=lambda: self.held, add_reset=self._log("add_reset"), use_reset=self._log("use_reset"),
            remove_reset=self._log("remove_reset"), now=lambda: NOW)
        return lines_page.LinesWindowApi(
            AutoSwitchSettings, dict, lambda: [card(1), card(2)], lambda: True, lambda core, app: {"ok": True},
            lambda: None, lambda: self.saved.append(1), details)


def test_get_shows_dates_subscription_and_resets():
    got = Stores().api().get()
    assert got["exceptions"] == [  # the past date is left out, equal days in a row are one line
        {"start": "2026-12-30", "end": "2026-12-30", "when": "Qua 30/12", "work": "até 12:00"},
        {"start": "2026-12-31", "end": "2027-01-01", "when": "Qui 31/12 a Sex 01/01", "work": "folga"},
        {"start": "2027-01-09", "end": "2027-01-09", "when": "Sáb 09/01", "work": "09:00–12:00, 14:00–18:00"}]
    one, two = got["accounts"]
    assert one["billing"] == {"text": "12", "renews": False}
    assert one["resets"] == [{"kind": "full", "name": "Completo", "count": 1, "until": "03/01"}]
    assert two["billing"] == {"text": "", "renews": None} and two["resets"] == []


def test_a_store_that_cannot_be_read_keeps_the_lines(caplog):
    got = Stores(boom=True).api().get()
    assert got["detailsError"] == lines_page.DETAILS_READ_FAILED and len(got["accounts"]) == 2
    assert "exceptions" not in got and "@" not in caplog.text


@pytest.mark.parametrize("key,value,call", [
    ("addDates", {"start": "30/12", "end": "", "work": "hours", "hours": "até 12h"},
     ("set_dates", "2026-12-30", "2026-12-30", "00:00-12:00")),
    ("addDates", {"start": "31/12", "end": "03/01", "work": "off", "hours": ""},
     ("set_dates", "2026-12-31", "2027-01-03", "off")),
    ("addDates", {"start": "2/1/2027", "work": "hours", "hours": "8h-12h, 14:30–18h"},
     ("set_dates", "2027-01-02", "2027-01-02", "08:00-12:00+14:30-18:00")),
    ("clearDates", {"start": "2026-12-31", "end": "2027-01-01"}, ("clear_dates", "2026-12-31", "2027-01-01")),
    ("billing", {"num": "1", "text": "12", "renews": True}, ("set_billing", 1, 12, None, True)),
    ("billing", {"num": "1", "text": "12", "renews": False},  # an end needs a date: the next day 12
     ("set_billing", 1, None, "2027-01-12", False)),
    ("billing", {"num": "2", "text": "12/01", "renews": False}, ("set_billing", 2, None, "2027-01-12", False)),
    ("billing", {"num": "2", "text": "20/12", "renews": False},  # no year: the next one, also just after it
     ("set_billing", 2, None, "2027-12-20", False)),
    ("billing", {"num": "2", "text": "29/02", "renews": True}, ("set_billing", 2, None, "2028-02-29", True)),
    ("billing", {"num": "2", "text": "20/12/2026", "renews": False}, ("set_billing", 2, None, "2026-12-20", False)),
    ("billing", {"num": "2", "text": " ", "renews": None}, ("clear_billing", 2)),
    ("addReset", {"num": "2", "kind": "full", "until": "03/01"},
     ("add_reset", 2, "full", datetime(2027, 1, 3, 23, 59).timestamp())),
    ("addReset", {"num": "1", "kind": "full", "until": "03/01"},
     ("add_reset", 1, "full", datetime(2027, 1, 3, 23, 59).timestamp())),
    ("addReset", {"num": "2", "kind": "weekly", "until": ""}, ("add_reset", 2, "weekly", None)),
    ("useReset", {"num": "1", "kind": "full"}, ("use_reset", 1, "full")),
    ("removeReset", {"num": "1", "kind": "full"}, ("remove_reset", 1, "full")),
])
def test_set_writes_what_was_typed(key, value, call):
    stores = Stores()
    assert stores.api().set(key, value) == OK
    assert stores.calls == [call] and stores.saved == [1]


@pytest.mark.parametrize("key,value", [
    ("addDates", {"start": "31/02", "work": "off"}), ("addDates", {"start": "", "work": "off"}),
    ("addDates", {"start": "03/01/2027", "end": "31/12/2026", "work": "off"}),
    ("addDates", {"start": "30/12", "work": "hours", "hours": "manhã"}), ("addDates", {"start": "30/12", "work": "x"}),
    ("addDates", None), ("billing", {"num": "1", "text": "32", "renews": None}),
    ("billing", {"num": "1", "text": "", "renews": False}), ("billing", {"num": "1", "text": "12", "renews": "no"}),
    ("billing", {"num": "9", "text": "12", "renews": None}), ("billing", {"num": "1", "text": "20/12/2026", "renews": True}),
    ("addReset", {"num": "1", "kind": "full", "until": "28/12"}), ("addReset", {"num": "1", "kind": "x", "until": ""}),
])
def test_bad_input_writes_nothing(key, value):
    stores = Stores()
    res = stores.api().set(key, value)
    assert res["ok"] is False and res["error"].endswith("Nada foi salvo.")
    assert stores.calls == [] and stores.saved == []


def test_a_refusal_or_failure_of_the_store_shows_a_fixed_text(caplog):
    for stores in (Stores(refuse=True), Stores(boom=True)):
        res = stores.api().set("clearDates", {"start": "2026-12-31", "end": "2026-12-31"})
        assert res == {"ok": False, "error": lines_page.DATES_FAILED} and stores.saved == []
    assert "OSError" in caplog.text and "@" not in caplog.text


def test_typed_date_takes_the_nearest_year():
    assert lines_page.typed_date("03/01", TODAY) == date(2027, 1, 3)
    assert lines_page.typed_date("20/12", TODAY) == date(2026, 12, 20)


@needs_node
def test_page_opens_one_account_and_keeps_an_unsaved_form(tmp_path):
    import json

    data = json.dumps(Stores().api().get())
    hit = "({closest:q=>q==='[data-acc]'?{dataset:{acc:'1'}}:null})"
    expr = f"""(()=>{{ els.accs.querySelector=()=>null; ready({data});
      const shut=els.accs.innerHTML; fire(els.accs.L,'click',{{target:{hit}}}); const opened=els.accs.innerHTML;
      fire(els.accs.L,'input',{{target:{{form:{{dataset:{{form:'billing'}}}}}}}}); els.accs.innerHTML='typing'; window.linesOpen(); return [shut,opened,els.accs.innerHTML]; }})()"""
    shut, opened, typing = run_page(tmp_path, expr, "ctx.FormData=function(){return new Map();}")
    assert "acaba dia 12 · 1 reset guardado" in shut and "<form" not in shut
    assert opened.count("aria-expanded=true") == 1 and opened.count('data-form="billing"') + opened.count("data-form=billing") == 1
    assert typing == "typing"  # the periodic read does not redraw over typed text


def test_the_window_writes_the_real_stores(tmp_path, monkeypatch):
    from claude_swap import work_schedule

    monkeypatch.setattr(work_schedule, "_advice", lambda now: {})
    day = date.fromordinal(date.today().toordinal() + 3)
    typed, until = day.strftime("%d/%m/%Y"), datetime(day.year, day.month, day.day, 23, 59).timestamp()
    api = lines_page.LinesWindowApi(
        AutoSwitchSettings, dict, lambda: [card(1)], lambda: True, lambda core, app: {"ok": True},
        lambda: None, lambda: None, lines_page.local_details(tmp_path))
    assert api.set("addDates", {"start": typed, "end": "", "work": "hours", "hours": "até 12h"}) == OK
    assert api.set("billing", {"num": "1", "text": typed, "renews": False}) == OK
    assert api.set("addReset", {"num": "1", "kind": "full", "until": typed}) == OK
    assert api.set("addReset", {"num": "1", "kind": "full", "until": typed}) == OK
    got = api.get()
    assert [(e["start"], e["work"]) for e in got["exceptions"]] == [(day.isoformat(), "até 12:00")]
    assert got["accounts"][0]["billing"] == {"text": typed, "renews": False}
    assert [r["count"] for r in got["accounts"][0]["resets"]] == [2]
    assert billing_dates.load(tmp_path)[1].date == day
    assert limit_resets.load(tmp_path).banked[0].expires_at == until
    assert api.set("useReset", {"num": "1", "kind": "full"}) == OK
    assert limit_resets.load(tmp_path).banked[0].count == 1
    assert api.set("removeReset", {"num": "1", "kind": "full"}) == OK
    assert api.set("useReset", {"num": "1", "kind": "full"}) == {"ok": False, "error": lines_page.USED_FAILED}
    assert api.set("clearDates", {"start": day.isoformat(), "end": day.isoformat()}) == OK
    assert api.set("billing", {"num": "1", "text": "", "renews": None}) == OK
    got = api.get()
    assert got["exceptions"] == [] and got["accounts"][0]["resets"] == []
    assert got["accounts"][0]["billing"] == {"text": "", "renews": None}
