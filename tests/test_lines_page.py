"""lines_page: the lines window (SL3, SL6): its page, its window driving and its API.

Synthetic data only. The page runs in node with a DOM stub whose elements keep their real
listeners by type; every event goes through the page's own listeners, never its functions.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading

import pytest

from claude_swap import desktop, fleet_page, lines_page, pill
from claude_swap.models import AccountPolicy, AccountSnapshot
from claude_swap.settings import AutoSwitchSettings
from claude_swap.usage_store import UsageEntry

import tests.test_pill as pill_tests
from tests.test_fleet_page import _oklch, _page_colors

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

OK = {"ok": True, "error": None}


def RM(n: str) -> str:
    return f'<div class=rm><button class=rmb data-rm="{n}">Remover conta</button></div>'


def page_script() -> str:
    m = re.search(r"<script>(.*)</script>", lines_page.LINES_PAGE, re.S)
    assert m
    return m.group(1)


# ---- the page: static checks ---------------------------------------------------


@needs_node
def test_lines_page_script_passes_node_check(tmp_path):
    path = tmp_path / "lines.js"
    path.write_text(page_script(), encoding="utf-8")
    run = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr


def test_lines_page_has_no_purple_hue():
    # FP2: one palette for pill and panels; no colour with a purple hue
    colors = _page_colors(lines_page.LINES_PAGE)
    assert colors
    bad = [name for name, rgb in colors if (lambda L, C, h: C >= 0.05 and 290 <= h <= 345)(*_oklch(*rgb))]
    assert not bad, bad
    page = lines_page.LINES_PAGE.upper()
    for token in ("#000000", "#0A9396", "#94D2BD", "#EE9B00", "#CF4332", "#F4EEDB", "#8F8873", "#121A1C"):
        assert token in page, token


def test_lines_page_copy_and_layout():
    # SL3: pt-BR copy, the order of the parts, the sliders' range and the window size
    page = lines_page.LINES_PAGE
    order = ["<title>cswap lines</title>", ">Limites de troca<", "id=close",
             ">Quando a conta ativa chega na linha, o cswap troca de conta.<",
             ">Auto-switch desligado: os limites valem quando ligar.<",
             ">Sessão de 5 h<", "id=s5", ">Semana<", "id=sw", ">Igual à de 5 h<", ">Por conta<", "id=accs",
             ">Salvo ao soltar<", ">Restaurar padrão<"]
    at = [page.index(s) for s in order]
    assert at == sorted(at)
    assert page.count("type=range min=50 max=99 step=1") == 2
    assert "html,body{margin:0;width:320px;height:520px;overflow:hidden;background:#000000}" in page
    assert ".accs{flex:1;min-height:0;overflow-y:auto" in page  # the account list scrolls inside the window
    assert "@" not in page


# ---- the page: driven through its real listeners in a node DOM stub ----------------

_DRIVER = r"""
const vm = require('vm'), fs = require('fs');
const els = {}, docL = {}, winL = {}, timers = [], calls = [];
function el(id) {
  if (!els[id]) {
    const L = {};
    els[id] = { id, L, value: '', disabled: false, checked: false, hidden: false, textContent: '', innerHTML: '',
      style: { props: {}, setProperty(k, v) { this.props[k] = String(v); } },
      addEventListener(t, f) { (L[t] = L[t] || []).push(f); } };
  }
  return els[id];
}
const sync = v => ({ then(f) { return sync(f(v)); } });
const unhandled = [];
const reject = () => ({ then(f, g) { if (g) g(new Error('x')); else unhandled.push(1); return sync(undefined); } });
const answers = { get: () => sync(DATA), set: () => sync({ ok: true, error: null }), close: () => sync({ ok: true, error: null }), remove: () => sync({ ok: true, error: null }) };
let DATA = null;
const api = {
  get: (...a) => { calls.push(['get', ...a]); return answers.get(...a); },
  set: (...a) => { calls.push(['set', ...a]); return answers.set(...a); },
  close: (...a) => { calls.push(['close', ...a]); return answers.close(...a); },
  remove: (...a) => { calls.push(['remove', ...a]); return answers.remove(...a); } };
const ctx = vm.createContext({
  document: { getElementById: el, addEventListener(t, f) { (docL[t] = docL[t] || []).push(f); } },
  addEventListener(t, f) { (winL[t] = winL[t] || []).push(f); },
  setInterval(f, ms) { timers.push({ f, ms, on: true }); return timers.length; },
  clearInterval(id) { if (timers[id - 1]) timers[id - 1].on = false; },
  setTimeout(f, ms) { timeouts.push({ f, ms }); return timeouts.length; },
  pywebview: { api }, Math, JSON, Number, String, Array, isFinite });
vm.runInContext('var window = globalThis;', ctx);
const pre = process.argv[4] || '';
const fire = (L, t, e) => { for (const f of (L[t] || [])) f(e || {}); };
const ev = () => { const e = { prevented: false, preventDefault() { e.prevented = true; } }; return e; };
const state = () => Object.fromEntries(Object.entries(els).map(([k, v]) => [k, { value: v.value, disabled: v.disabled,
  checked: v.checked, hidden: v.hidden, textContent: v.textContent, innerHTML: v.innerHTML, p: v.style.props['--p'] }]));
const ready = d => { DATA = d; fire(winL, 'pywebviewready'); };
const timeouts = [];
const tick = () => timers.filter(t => t.on).forEach(t => t.f());  // the 30 s read
const flush = () => { const due = timeouts.splice(0); due.forEach(t => t.f()); return due.map(t => t.ms); };
const window = ctx;
if (pre) eval(pre);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
process.stdout.write(JSON.stringify(eval(process.argv[3])));
"""


def run_page(tmp_path, expr: str, pre: str = ""):
    (tmp_path / "lines.js").write_text(page_script(), encoding="utf-8")
    (tmp_path / "driver.js").write_text(_DRIVER, encoding="utf-8")
    run = subprocess.run(["node", str(tmp_path / "driver.js"), str(tmp_path / "lines.js"), expr, pre],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def account(num, use5=12.0, use_week=40.0, five=90.0, week=95.0, own5=False, own_week=False):
    return {"num": str(num), "five": five, "week": week, "own5": own5, "ownWeek": own_week,
            "use5": use5, "useWeek": use_week}


def data(five=90.0, week=95.0, auto=True, accounts=None, days="mon-fri"):
    if accounts is None:
        accounts = [account(1), account(2, use5=None, use_week=None),
                    account(5, 48.0, 81.0, five=80.0, week=90.0, own5=True, own_week=True),
                    account(6, 44.0, 51.0, week=85.0, own_week=True)]
    return {"five": five, "week": week, "autoSwitch": auto, "workDays": days, "accounts": accounts}


def drive(tmp_path, steps: str, d=None, pre: str = ""):
    return run_page(tmp_path, "(() => { ready(%s); %s })()" % (json.dumps(d if d is not None else data()), steps), pre)


@needs_node
def test_page_paints_get_on_ready(tmp_path):
    out = drive(tmp_path, "return {calls, s: state()};")
    s = out["s"]
    assert out["calls"] == [["get"]]
    assert s["s5"]["value"] == "90" and s["v5"]["textContent"] == "90%"
    assert s["h5"]["textContent"] == "Troca quando a janela de 5 h passa de 90%."
    assert s["s5"]["p"] == "81.63%"  # (90 - 50) / 49
    assert s["sw"]["value"] == "95" and s["vw"]["textContent"] == "95%" and s["sw"]["p"] == "91.84%"
    assert s["same"]["checked"] is False and s["sw"]["disabled"] is False
    assert s["off"]["hidden"] is True
    assert s["accs"]["innerHTML"] == (
        '<div class=acc><span class=n>#1</span><span class=v>5 h 12% · sem 40%</span><span class=chip>geral</span>' + RM('1') + '</div>'
        '<div class=acc><span class=n>#2</span><span class=v>5 h – · sem –</span><span class=chip>geral</span>' + RM('2') + '</div>'
        '<div class=acc><span class=n>#5</span><span class=v>5 h 48% · sem 81%</span>'
        '<span class="chip own">5 h 80 · sem 90</span>' + RM('5') + '</div>'
        '<div class=acc><span class=n>#6</span><span class=v>5 h 44% · sem 51%</span>'
        '<span class="chip own">sem 85</span>' + RM('6') + '</div>')


@needs_node
def test_page_paints_unset_week_auto_off_and_decimals(tmp_path):
    d = data(five=99.9, week=None, auto=False,
             accounts=[account(3, 7.4, 0.5, five=99.9, week=99.9, own5=True), account("<i>")])
    s = drive(tmp_path, "return state();", d)
    assert s["same"]["checked"] is True and s["sw"]["disabled"] is True
    assert s["s5"]["value"] == "99" and s["sw"]["value"] == "99"  # the slider ends at 99
    assert s["v5"]["textContent"] == "99,9%" and s["vw"]["textContent"] == "99,9%"
    assert s["h5"]["textContent"] == "Troca quando a janela de 5 h passa de 99,9%."
    assert s["off"]["hidden"] is False
    assert s["accs"]["innerHTML"] == ('<div class=acc><span class=n>#3</span><span class=v>5 h 7% · sem 1%</span>'
                                      '<span class="chip own">5 h 99,9</span>' + RM('3') + '</div>'
                                      '<div class=acc><span class=n>#&lt;i&gt;</span><span class=v>5 h 12% · sem 40%</span>'
                                      '<span class=chip>geral</span>' + RM('&lt;i&gt;') + '</div>')


@needs_node
def test_page_drops_a_failed_read(tmp_path):
    # a get() that is not the payload, or a rejected one, keeps the last painted values
    out = drive(tmp_path, "answers.get = () => sync({ok: false, error: 'x'}); fire(winL, 'pywebviewready');"
                          " answers.get = () => sync(null); fire(winL, 'pywebviewready');"
                          " answers.get = () => reject(); fire(winL, 'pywebviewready');"
                          " return {calls, unhandled, s: state()};")
    assert out["calls"] == [["get"]] * 4 and out["unhandled"] == []
    assert out["s"]["s5"]["value"] == "90" and out["s"]["accs"]["innerHTML"].count("class=acc>") == 4


@needs_node
def test_page_without_the_bridge_does_nothing(tmp_path):
    out = run_page(tmp_path, "(() => { delete ctx.pywebview; DATA = null; fire(winL, 'pywebviewready');"
                             " el('s5').value = '70'; fire(el('s5').L, 'change', {});"
                             " fire(el('close').L, 'click', ev()); return calls; })()")
    assert out == []


@needs_node
def test_five_slider_shows_on_input_and_writes_on_release(tmp_path):
    out = drive(tmp_path, "calls.length = 0; el('s5').value = '72'; fire(el('s5').L, 'input', {});"
                          " const during = {calls: calls.slice(), s: state()};"
                          " fire(el('s5').L, 'change', {}); return {during, calls};")
    s = out["during"]["s"]
    assert out["during"]["calls"] == []  # never during a drag
    assert s["v5"]["textContent"] == "72%" and s["h5"]["textContent"] == "Troca quando a janela de 5 h passa de 72%."
    assert s["s5"]["p"] == "44.90%"
    assert s["sw"]["value"] == "95" and s["vw"]["textContent"] == "95%"  # the week has its own line
    assert out["calls"] == [["set", "five", 72], ["get"]]  # the write, then a read


@needs_node
def test_five_slider_moves_the_week_when_same(tmp_path):
    out = drive(tmp_path, "el('s5').value = '72'; fire(el('s5').L, 'input', {}); return state();", data(week=None))
    assert out["sw"]["value"] == "72" and out["vw"]["textContent"] == "72%" and out["sw"]["p"] == "44.90%"


@needs_node
def test_week_slider_shows_on_input_and_writes_on_release(tmp_path):
    out = drive(tmp_path, "calls.length = 0; el('sw').value = '93'; fire(el('sw').L, 'input', {});"
                          " const during = {calls: calls.slice(), s: state()};"
                          " fire(el('sw').L, 'change', {}); return {during, calls};")
    assert out["during"]["calls"] == []
    assert out["during"]["s"]["vw"]["textContent"] == "93%" and out["during"]["s"]["sw"]["p"] == "87.76%"
    assert out["during"]["s"]["v5"]["textContent"] == "90%"
    assert out["calls"] == [["set", "week", 93], ["get"]]


@needs_node
def test_same_toggle_on_unsets_the_week(tmp_path):
    out = drive(tmp_path, "calls.length = 0; answers.get = () => sync({}); el('same').checked = true;"
                          " fire(el('same').L, 'change', {}); return {calls, s: state()};")
    assert out["calls"] == [["set", "week", None], ["get"]]
    assert out["s"]["sw"]["disabled"] is True and out["s"]["sw"]["value"] == "90"
    assert out["s"]["vw"]["textContent"] == "90%" and out["s"]["sw"]["p"] == "81.63%"


@needs_node
def test_same_toggle_off_writes_the_shown_value(tmp_path):
    out = drive(tmp_path, "calls.length = 0; answers.get = () => sync({}); el('same').checked = false;"
                          " fire(el('same').L, 'change', {}); return {calls, s: state()};", data(five=88.0, week=None))
    assert out["calls"] == [["set", "week", 88], ["get"]]
    assert out["s"]["sw"]["disabled"] is False


@needs_node
def test_reset_link_writes_reset(tmp_path):
    out = drive(tmp_path, "calls.length = 0; const e = ev(); fire(el('reset').L, 'click', e);"
                          " return {calls, prevented: e.prevented};")
    assert out == {"calls": [["set", "reset", None], ["get"]], "prevented": True}


@needs_node
def test_close_button_and_escape_close(tmp_path):
    out = drive(tmp_path, "calls.length = 0; fire(el('close').L, 'click', ev()); const a = calls.slice();"
                          " calls.length = 0; fire(docL, 'keydown', {key: 'Enter'}); const b = calls.slice();"
                          " fire(docL, 'keydown', {key: 'Escape'}); return {a, b, c: calls};")
    assert out == {"a": [["close"]], "b": [], "c": [["close"]]}


@needs_node
def test_write_result_shows_one_error_line(tmp_path):
    out = drive(tmp_path, "const seen = []; const step = () => { fire(el('s5').L, 'change', {}); seen.push(el('err').textContent); };"
                          " answers.set = () => sync({ok: false, error: 'Falhou aqui.'}); step();"
                          " answers.set = () => reject(); step();"
                          " answers.set = () => sync({ok: false}); step();"
                          " answers.set = () => sync(null); step();"
                          " answers.set = () => sync({ok: false, error: 5}); step();"
                          " answers.set = () => sync({ok: 1, error: null}); step();"
                          " answers.set = () => sync({ok: true, error: null}); step();"
                          " return {seen, calls: calls.filter(c => c[0] === 'get').length};")
    assert out["seen"] == ["Falhou aqui."] + [lines_page.WRITE_FAILED] * 5 + [""]
    assert out["calls"] == 8  # ready, then one read after each write


@needs_node
def test_open_reads_and_reloads_every_30_s_until_closed(tmp_path):
    out = drive(tmp_path, "calls.length = 0; window.linesOpen(); const opened = calls.slice();"
                          " const live = timers.filter(t => t.on).map(t => t.ms); calls.length = 0;"
                          " timers.filter(t => t.on).forEach(t => t.f()); const tick = calls.slice();"
                          " window.linesOpen(); const again = timers.filter(t => t.on).length;"
                          " window.linesClosed(); return {opened, live, tick, again, after: timers.filter(t => t.on).length};")
    assert out == {"opened": [["get"]], "live": [30000], "tick": [["get"]], "again": 1, "after": 0}


# ---- the window: GTK show, present, move, hide ------------------------------------------


class FakeView:
    def __init__(self):
        self.log = []
        view = self

        class W:
            def __getattr__(self, name):
                return lambda *a: view.log.append((name, *a))

        class V:
            def run_javascript(self, script, *_a):
                view.log.append(("js", script))

        self.window, self.webview = W(), V()


ANCHOR = {"edge": "left", "square": [8, 600, 30, 30], "area": [0, 0, 1920, 1080]}


def test_lines_window_opens_beside_the_gear_and_closes():
    view = FakeView()
    win = lines_page.LinesWindow(lambda fn: fn(view), lambda: ANCHOR)
    assert win.is_open is False
    win.toggle()
    x, y = fleet_page.panel_position(ANCHOR, size=(320, 520))
    assert view.log == [("show_all",), ("deiconify",), ("present",), ("move", x, y),
                        ("js", "window.linesOpen&&window.linesOpen()")]
    assert win.is_open is True
    view.log.clear()
    win.toggle()
    assert view.log == [("js", "window.linesClosed&&window.linesClosed()"), ("hide",)]
    assert win.is_open is False


# ---- LinesWindowApi ----------------------------------------------------------------------

CORE = AutoSwitchSettings(threshold=90.0, weekly_threshold=97.0)
POLICIES = {"1": AccountPolicy(), "2": AccountPolicy(threshold=85.0), "3": AccountPolicy(weekly_threshold=92.5),
            "4": AccountPolicy(threshold=80.0, weekly_threshold=93.0)}


def card(num, five=10.0, week=20.0, title=None):
    rows = [{"label": "5h", "pct": five, "reset": None, "age": None},
            {"label": "7d", "pct": week, "reset": None, "age": None}]
    return {"num": str(num), "title": title or f"#{num}", "active": False, "disabled": False,
            "rows": [r for r in rows if r["pct"] is not None], "message": None}


def make_api(core=CORE, policies=None, cards=None, auto=True, save=None, closed=None, saved=None):
    return lines_page.LinesWindowApi(
        lambda: core, lambda: POLICIES if policies is None else policies,
        lambda: [card(1, 12.0, 40.0), card(2, None, None), card(3, 48.4, 81.0), card(4)] if cards is None else cards,
        lambda: auto, save or (lambda core_, app: {"ok": True, "output": "settings saved"}),
        (lambda: closed.append(1)) if closed is not None else (lambda: None),
        (lambda: saved.append(1)) if saved is not None else (lambda: None))


def test_lines_window_get_shape():
    got = make_api().get()
    assert got == {
        "five": 90.0, "week": 97.0, "autoSwitch": True, "workDays": "all",
        "accounts": [
            {"num": "1", "five": 90.0, "week": 97.0, "own5": False, "ownWeek": False, "use5": 12.0, "useWeek": 40.0,
             "email": None, "alias": None, "active": False},
            {"num": "2", "five": 85.0, "week": 97.0, "own5": True, "ownWeek": False, "use5": None, "useWeek": None,
             "email": None, "alias": None, "active": False},
            {"num": "3", "five": 90.0, "week": 92.5, "own5": False, "ownWeek": True, "use5": 48.4, "useWeek": 81.0,
             "email": None, "alias": None, "active": False},
            {"num": "4", "five": 80.0, "week": 93.0, "own5": True, "ownWeek": True, "use5": 10.0, "useWeek": 20.0,
             "email": None, "alias": None, "active": False},
        ]}
    # no general weekly line: "week" is null, each account's effective weekly line is its 5-hour line
    unset = make_api(core=AutoSwitchSettings(threshold=88.0), auto=False).get()
    assert unset["week"] is None and unset["autoSwitch"] is False and unset["five"] == 88.0
    assert [(a["five"], a["week"]) for a in unset["accounts"]] == [(88.0, 88.0), (85.0, 85.0), (88.0, 92.5), (80.0, 93.0)]
    assert all(isinstance(a["five"], float) and isinstance(a["week"], float) for a in unset["accounts"])
    # an account the store does not know gets the general lines
    assert make_api(policies={}).get()["accounts"][3] == {
        "num": "4", "five": 90.0, "week": 97.0, "own5": False, "ownWeek": False, "use5": 10.0, "useWeek": 20.0,
        "email": None, "alias": None, "active": False}


def test_lines_window_get_drops_bad_use_values():
    cards = [card(1, True, float("nan")), card(2, "12", float("inf"))]
    got = make_api(cards=cards).get()["accounts"]
    assert [(a["use5"], a["useWeek"]) for a in got] == [(None, None), (None, None)]


def test_lines_window_set_and_reset():
    seen = []

    def save(core, app):
        seen.append((core, app, threading.current_thread() is threading.main_thread()))
        return {"ok": True, "output": "settings saved"}

    saved = []
    api = make_api(save=save, saved=saved)
    assert api.set("five", 80) == OK
    assert api.set("week", 93.5) == OK
    assert api.set("week", None) == OK
    assert api.set("reset", "ignored") == OK
    assert api.set("reset") == OK
    reset = {"autoswitch.threshold": 90.0, "autoswitch.weeklyThreshold": None}
    assert seen == [({"autoswitch.threshold": 80}, {}, False), ({"autoswitch.weeklyThreshold": 93.5}, {}, False),
                    ({"autoswitch.weeklyThreshold": None}, {}, False), (reset, {}, False), (reset, {}, False)]
    assert saved == [1] * 5  # each write asks the tray for a refresh


@pytest.mark.parametrize("key,value", [
    ("five", None), ("five", 49), ("five", 99.5), ("five", True), ("five", "80"), ("five", float("nan")),
    ("week", 100), ("week", 49.9), ("week", False), ("week", [90]), ("day", 80), (None, 80),
])
def test_lines_window_set_refuses_bad_input(key, value, caplog):
    seen, saved = [], []
    api = make_api(save=lambda core, app: seen.append(core) or {"ok": True}, saved=saved)
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        assert api.set(key, value) == {"ok": False, "error": lines_page.WRITE_FAILED}
    assert seen == [] and saved == []
    assert caplog.records == []  # a refusal, not a failure


def test_lines_window_set_reports_a_failed_save(caplog):
    saved = []
    failed = make_api(save=lambda core, app: {"ok": False, "output": "could not read /x/a@example.com"}, saved=saved)
    assert failed.set("five", 80) == {"ok": False, "error": lines_page.WRITE_FAILED}

    def boom(core, app):
        raise OSError("a@example.com token sk-1")

    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        assert make_api(save=boom, saved=saved).set("five", 80) == {"ok": False, "error": lines_page.WRITE_FAILED}
    assert make_api(save=lambda core, app: None, saved=saved).set("five", 80)["ok"] is False
    assert saved == []
    assert "OSError" in caplog.text and "@" not in caplog.text and "sk-1" not in caplog.text


def test_lines_window_close_calls_back():
    closed = []
    assert make_api(closed=closed).close() == OK
    assert closed == [1]


def test_lines_window_api_catches_every_exception(caplog):
    def boom():
        raise RuntimeError("a@example.com")

    api = lines_page.LinesWindowApi(boom, boom, boom, boom, lambda c, a: {"ok": True}, boom, boom)
    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        results = [api.get(), api.set("five", 80), api.close()]
    assert results == [{"ok": False, "error": lines_page.READ_FAILED}, {"ok": False, "error": lines_page.WRITE_FAILED},
                       {"ok": False, "error": lines_page.CLOSE_FAILED}]
    assert caplog.text.count("RuntimeError") == 3 and "@" not in caplog.text


def test_with_lines_and_general_lines():
    cards = [card(1), card(2), card(9)]
    shown = lines_page.with_lines(cards, POLICIES, 90.0, None)
    assert [c["lines"] for c in shown] == [
        {"five": 90.0, "week": 90.0, "own5": False, "ownWeek": False},
        {"five": 85.0, "week": 85.0, "own5": True, "ownWeek": False},
        {"five": 90.0, "week": 90.0, "own5": False, "ownWeek": False},
    ]
    assert all("lines" not in c for c in cards)  # copies; the tray's cards stay as they are
    assert lines_page.general_lines(90.0, None) == {"five": 90.0, "week": 90.0}
    assert lines_page.general_lines(88, 97) == {"five": 88.0, "week": 97.0}
    assert isinstance(lines_page.general_lines(88, 97)["five"], float)


# ---- the account email (AE1, AE2, AE3) ----------------------------------------------------

HOSTILE = '"><img src=x onerror=alert(1)>@example.com'


@needs_node
def test_email_is_escaped_in_card_and_window(tmp_path):
    # S2: a hostile email is text in the card (budget, no budget, message only) and in the lines window rows
    cards = [pill_tests.lines_card(num=1), pill_tests.lines_card(num=2, b=False), pill_tests.card(3)]
    cards[2].update(rows=[], message="Not signed in")
    for c in cards:
        c["email"] = HOSTILE
    payload = pill_tests.lines_payload(*cards, open_=True)
    assert [it["email"] for it in payload["items"]] == [HOSTILE] * 3
    drawn = pill_tests.run_live(tmp_path, "render(p); p.items.forEach((it, i) => showCard(i));"
                                          " return __wrote.filter(t => t.includes('example.com'));", payload)
    assert len({t for t in drawn if t.startswith("<div class=head>")}) == 3  # each card was drawn with its email
    assert all("<img" not in t for t in drawn)
    assert all('title="&quot;&gt;&lt;img src=x onerror=alert(1)&gt;@example.com"' in t for t in drawn)
    got = make_api(cards=[{**card(1, 12.0, 40.0), "email": HOSTILE}, card(2)]).get()
    assert [a["email"] for a in got["accounts"]] == [HOSTILE, None]
    rows = drive(tmp_path, "return state();", got)["accs"]["innerHTML"]
    assert "example.com" in rows and "<img" not in rows
    assert '"&quot;&gt;&lt;img src=x onerror=alert(1)&gt;@example.com"' in rows  # the title attribute
    assert ">&quot;&gt;&lt;img src=x onerror=alert(1)&gt;@example.com<" in rows  # the text
    # AE1: the row email is one line with an ellipsis
    assert ".acc .e{color:var(--ink);font-size:12px;line-height:17px;white-space:nowrap;overflow:hidden;" \
           "text-overflow:ellipsis}" in lines_page.LINES_PAGE


@needs_node
def test_window_row_has_the_email_then_the_use_then_the_chip(tmp_path):
    # AE1: "#n", then the email over the use text in one column, then the line chip at the right
    accounts = [{**account(1), "email": "work@example.com"},
                {**account(5, 48.0, 81.0, five=80.0, week=90.0, own5=True, own_week=True), "email": "home@example.net"}]
    rows = drive(tmp_path, "return state();", data(accounts=accounts))["accs"]["innerHTML"]
    assert rows == (
        '<div class="acc em"><span class=n>#1</span><span class=id>'
        '<span class=e title="work@example.com">work@example.com</span><span class=v>5 h 12% · sem 40%</span></span>'
        '<span class=chip>geral</span>' + RM('1') + '</div>'
        '<div class="acc em"><span class=n>#5</span><span class=id>'
        '<span class=e title="home@example.net">home@example.net</span><span class=v>5 h 48% · sem 81%</span></span>'
        '<span class="chip own">5 h 80 · sem 90</span>' + RM('5') + '</div>')
    # the email column may shrink below the email width, so the ellipsis works and the chip keeps its place
    assert ".acc .id{display:flex;flex-direction:column;min-width:0}" in lines_page.LINES_PAGE


def test_payload_has_the_email_and_no_organization():
    # S3: the email comes from AccountSnapshot.email only; no title, tag or organization reaches either payload
    usage = UsageEntry(last_good={"five_hour": {"pct": 10.0}, "seven_day": {"pct": 20.0}}, age_s=0.0)
    accounts = [AccountSnapshot(number=str(n), email=email, org_name="org@example.net", org_uuid="org-fake",
                                is_active=n == 1, kind="oauth", switchable=True, usage=usage, alias=alias)
                for n, email, alias in ((1, "work@example.com", ""), (2, "home@example.com", "casa"))]
    cards = [desktop.card_dict(a, 0.0) for a in accounts]
    assert cards[0]["title"] == "#1  work@example.com" and cards[0]["tag"] == "org@example.net"
    assert cards[1]["title"] == "#2  casa"  # the alias hides the email in the title, never in the email field
    shown = lines_page.with_lines(cards, {}, 90.0, None)
    payload = pill.pill_payload(shown, "right", "black", pill.window_layout("right", 2, (0, 32, 1600, 868)),
                                general_lines=lines_page.general_lines(90.0, None), card_limits_open=True)
    got = make_api(cards=cards).get()
    assert [it["email"] for it in payload["items"]] == ["work@example.com", "home@example.com"]
    assert [a["email"] for a in got["accounts"]] == ["work@example.com", "home@example.com"]
    for out in (payload, got):
        sent = json.dumps(out)
        assert sent.count("work@example.com") == 1 and sent.count("home@example.com") == 1
        assert sent.count("@") == 2  # one email per account, nothing else
        assert "example.net" not in sent and "org-fake" not in sent and "casa" not in sent


@needs_node
def test_a_read_waits_while_a_slider_is_held(tmp_path):
    # SL3: the 30 s read lands during a drag: no redraw; the release applies it after the slider's own change
    newer = data(five=85.0, accounts=[account(7, 3.0, 4.0)])
    out = drive(tmp_path, "window.linesOpen(); calls.length = 0;"
                          " fire(el('s5').L, 'pointerdown', {}); el('s5').value = '72'; fire(el('s5').L, 'input', {});"
                          " DATA = %s; tick(); const during = state();"
                          " fire(docL, 'pointerup', {}); const sameTurn = state();"
                          " fire(el('s5').L, 'change', {}); const written = calls.slice(); const delays = flush();"
                          " return {during, sameTurn, written, delays, after: state()};" % json.dumps(newer))
    for s in (out["during"], out["sameTurn"]):
        assert s["s5"]["value"] == "72" and s["v5"]["textContent"] == "72%"
        assert s["accs"]["innerHTML"].count("class=acc>") == 4  # still the first data
    assert out["written"] == [["get"], ["set", "five", 72], ["get"]]  # the dragged value is the one written
    assert out["delays"] == [0]
    after = out["after"]
    assert after["s5"]["value"] == "85" and after["v5"]["textContent"] == "85%"
    assert after["accs"]["innerHTML"].startswith("<div class=acc><span class=n>#7</span>")


@needs_node
def test_week_slider_holds_and_pointercancel_releases(tmp_path):
    # the week slider holds too; a release with nothing waiting draws nothing, so the newest data stays
    first, second = data(five=85.0, accounts=[account(7)]), data(five=70.0, accounts=[account(8)])
    out = drive(tmp_path, "window.linesOpen(); fire(el('sw').L, 'pointerdown', {});"
                          " DATA = %s; tick(); const during = state().v5.textContent;"
                          " fire(docL, 'pointercancel', {}); flush(); const applied = state().v5.textContent;"
                          " DATA = %s; tick(); const free = state().v5.textContent;"
                          " fire(docL, 'pointerup', {}); flush();"
                          " return {during, applied, free, after: state().v5.textContent};"
                   % (json.dumps(first), json.dumps(second)))
    assert out == {"during": "90%", "applied": "85%", "free": "70%", "after": "70%"}



# ---- the work-days row (WD6, WD8) ----------------------------------------------------------

DAY_LABELS = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
DAY_NAMES = ["Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"]
# the API behind the stub keeps what the page wrote, as the real one does
_STORE = ("answers.set = (k, v) => { if (k === 'workDays') DATA = Object.assign({}, DATA, {workDays: v});"
          " return sync({ok: true, error: null}); };")
_BOXES = "[0,1,2,3,4,5,6].map(i => state()['wd' + i].checked)"


def with_days(days):
    """The core settings with a stored workDays text (the field comes from the settings module at the merge)."""
    core = AutoSwitchSettings(threshold=90.0, weekly_threshold=97.0)
    object.__setattr__(core, "work_days", days)
    return core


def test_lines_window_work_days():
    # get() shows the normal form; a bad or missing stored value reads as "all"
    for stored, shown in [("mon-fri", "mon-fri"), ("Fri,Mon,Tue,Wed,Thu", "mon-fri"),
                          ("mon,tue,wed,thu,fri,sat,sun", "all"), ("mon,wed,fri", "mon,wed,fri"),
                          ("mon-tue", "mon,tue"), ("all", "all"), ("fri-mon", "all"), ("", "all"),
                          (None, "all"), (5, "all")]:
        assert make_api(core=with_days(stored)).get()["workDays"] == shown, stored
    assert make_api().get()["workDays"] == "all"  # a core without the field
    # set() validates with parse_days and writes the normal form
    seen, saved = [], []
    api = make_api(save=lambda core, app: seen.append((core, app)) or {"ok": True}, saved=saved)
    assert api.set("workDays", "mon-sat") == OK
    assert api.set("workDays", "Mon,Tue,Wed,Thu,Fri,Sat") == OK  # the raw list is stored as mon-sat
    assert api.set("workDays", "sun-sat") == OK
    assert api.set("workDays", "MON,wed,Fri") == OK
    assert seen == [({"autoswitch.workDays": "mon-sat"}, {}), ({"autoswitch.workDays": "mon-sat"}, {}),
                    ({"autoswitch.workDays": "all"}, {}), ({"autoswitch.workDays": "mon,wed,fri"}, {})]
    assert saved == [1] * 4


@pytest.mark.parametrize("value", ["fri-mon", "", "  ", "xyz", "mon-", "mon,,fri", "workdays", "mon-fri-sun",
                                   5, None, True, ["mon"]])
def test_lines_window_set_work_days_refuses_a_bad_text(value, caplog):
    seen, saved = [], []
    api = make_api(save=lambda core, app: seen.append(core) or {"ok": True}, saved=saved)
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        assert api.set("workDays", value) == {"ok": False, "error": lines_page.WRITE_FAILED}
    assert seen == [] and saved == []  # a bad text writes nothing
    assert caplog.records == []


def test_lines_window_work_days_save_failure():
    assert make_api(save=lambda c, a: {"ok": False}).set("workDays", "mon-fri") == {
        "ok": False, "error": lines_page.WRITE_FAILED}


def test_lines_window_reset_does_not_write_work_days():
    seen = []
    make_api(save=lambda core, app: seen.append(core) or {"ok": True}).set("reset")
    assert seen == [{"autoswitch.threshold": 90.0, "autoswitch.weeklyThreshold": None}]


def test_work_days_row_copy_and_layout():
    page = lines_page.LINES_PAGE
    order = [">Semana<", ">Igual à de 5 h<", ">Dias de trabalho<",
             ">O ritmo conta só esses dias. Uso fora deles é exceção.<", ">Por conta<"]
    at = [page.index(s) for s in order]
    assert at == sorted(at)
    for i, (label, name) in enumerate(zip(DAY_LABELS, DAY_NAMES)):
        assert f'<label class=day title="{name}"><input type=checkbox id=wd{i}><u>{label}</u></label>' in page
    assert page.count("type=checkbox id=wd") == 7
    assert "html,body{margin:0;width:320px;height:520px;overflow:hidden;background:#000000}" in page
    assert ".accs{flex:1;min-height:0;overflow-y:auto" in page  # the list gives its height to the row and scrolls


@needs_node
def test_work_days_row_paints_get(tmp_path):
    def boxes(days):
        s = drive(tmp_path, "return state();", data(days=days))
        return [s[f"wd{i}"]["checked"] for i in range(7)]

    assert boxes("mon-fri") == [True] * 5 + [False] * 2
    assert boxes("mon,wed,fri") == [True, False, True, False, True, False, False]
    assert boxes("all") == [True] * 7
    assert boxes("sat-sun") == [False] * 5 + [True] * 2
    assert boxes("mon-wed,fri") == [True, True, True, False, True, False, False]
    s = drive(tmp_path, "const first = state(); DATA = Object.assign({}, DATA, {workDays: 'sun'});"
                        " fire(winL, 'pywebviewready'); return [first.wd0.checked, state().wd0.checked, state().wd6.checked];")
    assert s == [True, False, True]  # a later read repaints the row
    d = data()
    del d["workDays"]  # no workDays in the read: every day on
    assert drive(tmp_path, "return state().wd3.checked;", d) is True


@needs_node
def test_work_days_row_toggles(tmp_path):
    out = drive(tmp_path, _STORE + " calls.length = 0;"
                " el('wd5').checked = true; fire(el('wd5').L, 'change', {}); const first = calls.slice();"
                " const sat = state().wd5.checked; calls.length = 0;"
                " el('wd5').checked = false; fire(el('wd5').L, 'change', {}); const second = calls.slice();"
                " calls.length = 0; el('wd2').checked = false; fire(el('wd2').L, 'change', {}); const third = calls.slice();"
                " return {first, sat, second, third, boxes: " + _BOXES + "};")
    assert out["first"] == [["set", "workDays", "mon-sat"], ["get"]]
    assert out["sat"] is True
    assert out["second"] == [["set", "workDays", "mon-fri"], ["get"]]
    assert out["third"] == [["set", "workDays", "mon,tue,thu,fri"], ["get"]]  # runs of 2 are single words
    assert out["boxes"] == [True, True, False, True, True, False, False]


@needs_node
def test_work_days_row_writes_the_normal_form(tmp_path):
    def written(on):
        sets = "".join(f"el('wd{i}').checked = {str(i in on).lower()};" for i in range(7))
        steps = (_STORE + " calls.length = 0; " + sets + " fire(el('wd%d').L, 'change', {});"
                 " return calls.filter(c => c[0] === 'set');" % max(on))
        return drive(tmp_path, steps, data(days="sun"))

    assert written({0, 1, 2, 3, 4, 5, 6}) == [["set", "workDays", "all"]]
    assert written({0, 2, 3, 4}) == [["set", "workDays", "mon,wed-fri"]]
    assert written({0, 1, 2, 4}) == [["set", "workDays", "mon-wed,fri"]]
    assert written({5, 6}) == [["set", "workDays", "sat,sun"]]
    assert written({4, 5, 6}) == [["set", "workDays", "fri-sun"]]


@needs_node
def test_last_day_cannot_turn_off(tmp_path):
    out = drive(tmp_path, _STORE + " calls.length = 0; el('wd4').checked = false; fire(el('wd4').L, 'change', {});"
                " return {calls, on: state().wd4.checked, err: el('err').textContent};", data(days="fri"))
    assert out["calls"] == []  # no write
    assert out["on"] is True  # the toggle springs back
    assert out["err"] == ""
    # with two days on, the first can go; the second then stays
    out = drive(tmp_path, _STORE + " calls.length = 0;"
                " el('wd5').checked = false; fire(el('wd5').L, 'change', {}); const a = calls.filter(c => c[0] === 'set');"
                " el('wd6').checked = false; fire(el('wd6').L, 'change', {});"
                " return {a, b: calls.filter(c => c[0] === 'set').length, on: state().wd6.checked};",
                data(days="sat-sun"))
    assert out == {"a": [["set", "workDays", "sun"]], "b": 1, "on": True}


@needs_node
def test_reset_keeps_work_days(tmp_path):
    out = drive(tmp_path, _STORE + " calls.length = 0; fire(el('reset').L, 'click', ev());"
                " return {calls, boxes: " + _BOXES + "};")
    assert out["calls"] == [["set", "reset", None], ["get"]]  # no workDays write
    assert out["boxes"] == [True] * 5 + [False] * 2


@needs_node
def test_work_days_write_error_shows_the_error_line(tmp_path):
    out = drive(tmp_path, "answers.set = () => sync({ok: false, error: 'Falhou aqui.'}); el('wd5').checked = true;"
                " fire(el('wd5').L, 'change', {}); return state().err.textContent;")
    assert out == "Falhou aqui."
    out = drive(tmp_path, "answers.set = () => reject(); el('wd5').checked = true; fire(el('wd5').L, 'change', {});"
                          " return state().err.textContent;")
    assert out == lines_page.WRITE_FAILED


# ---- Remover conta: the button per account, the confirm step, the shared remove ---------------

ACCS = lambda out: out["s"]["accs"]["innerHTML"]  # noqa: E731
CLICK = "fire(el('accs').L, 'click', {target: {closest: sel => (%s) }})"


def click_on(kind: str, num: str) -> str:
    """A click on the account list whose target sits inside the element with the data attribute ``kind``."""
    return CLICK % f"sel === '[data-{kind}]' ? {{dataset: {{{kind}: {json.dumps(num)}}}}} : null"


@needs_node
def test_every_account_row_has_a_remove_button(tmp_path):
    rows = drive(tmp_path, "return state();")["accs"]["innerHTML"]
    assert rows.count(">Remover conta<") == 4
    for n in ("1", "2", "5", "6"):
        assert RM(n) in rows


@needs_node
def test_first_click_asks_and_removes_nothing(tmp_path):
    d = data(accounts=[{**account(1), "alias": "casa", "active": False}, account(2)])
    out = drive(tmp_path, "calls.length = 0; " + click_on("rm", "1") + "; return {calls, s: state()};", d)
    assert out["calls"] == []  # no remove, not even a read
    html = out["s"]["accs"]["innerHTML"]
    assert "Remover a conta #1 casa?" in html and ">Cancelar<" in html
    assert 'class=danger data-do="1">Remover</button>' in html
    assert html.index(">Cancelar<") < html.index(">Remover<")  # Cancelar comes first
    assert RM("2") in html and RM("1") not in html  # the other row keeps its button


@needs_node
def test_active_account_confirm_says_so(tmp_path):
    d = data(accounts=[{**account(3), "alias": None, "active": True}])
    html = drive(tmp_path, click_on("rm", "3") + "; return state();", d)["accs"]["innerHTML"]
    assert "Remover a conta #3 (ativa)?" in html


@needs_node
def test_cancel_and_escape_remove_nothing(tmp_path):
    out = drive(tmp_path, "calls.length = 0; " + click_on("rm", "1") + "; " + click_on("cancel", "") + ";"
                          " const a = {calls: calls.slice(), html: state().accs.innerHTML};"
                          + click_on("rm", "2") + "; fire(docL, 'keydown', {key: 'Escape'});"
                          " return {a, calls, html: state().accs.innerHTML};")
    assert out["a"]["calls"] == [] and RM("1") in out["a"]["html"]
    assert out["calls"] == [] and out["html"].count(">Remover conta<") == 4  # Escape cancels, it does not close


@needs_node
def test_confirm_calls_remove_with_the_number(tmp_path):
    out = drive(tmp_path, "calls.length = 0; answers.remove = () => sync({ok: true, error: null});"
                          + click_on("rm", "5") + "; " + click_on("do", "5") + ";"
                          " return {calls, err: el('err').textContent};",
                pre="")
    assert out["calls"] == [["remove", "5"], ["get"]] and out["err"] == ""


@needs_node
def test_remove_error_is_shown(tmp_path):
    out = drive(tmp_path, "answers.remove = () => sync({ok: false, error: 'Recusado.'});"
                          + click_on("rm", "5") + "; " + click_on("do", "5") + "; return {e: el('err').textContent, h: state().accs.innerHTML};")
    assert out["e"] == "Recusado." and RM("5") in out["h"]


def make_remove_api(result, cards=None, aliases=None, saved=None, removed=None):
    def remove(num):
        if removed is not None:
            removed.append(num)
        if isinstance(result, Exception):
            raise result
        return result

    return lines_page.LinesWindowApi(
        lambda: CORE, lambda: POLICIES, lambda: [card(1), card(2)] if cards is None else cards, lambda: True,
        lambda c, a: {"ok": True, "output": ""}, lambda: None,
        (lambda: saved.append(1)) if saved is not None else (lambda: None), remove=remove, aliases=aliases)


def test_remove_calls_the_shared_remove_function_and_refreshes():
    removed, saved = [], []
    api = make_remove_api({"ok": True, "output": "Removed Account-2 (a@b.c)"}, saved=saved, removed=removed)
    assert api.remove("2") == {"ok": True, "error": None}
    assert removed == ["2"] and saved == [1]


def test_remove_unknown_account_is_refused_without_calling():
    removed = []
    api = make_remove_api({"ok": True, "output": ""}, removed=removed)
    for bad in ("9", None, ["1"], {"a": 1}):
        assert api.remove(bad) == {"ok": False, "error": lines_page.REMOVE_FAILED}
    assert removed == []


def test_remove_refusal_is_shown_with_no_email_or_token():
    out = "Account-2 (me@example.com) has a live session-mode Claude instance (PID 7). sk-ant-oat01-SECRET exit it"
    saved = []
    got = make_remove_api({"ok": False, "output": out}, saved=saved).remove("2")
    assert got["ok"] is False and saved == []
    assert "@" not in got["error"] and "sk-ant" not in got["error"] and "SECRET" not in got["error"]
    assert "live session-mode Claude instance" in got["error"]  # the reason is kept


def test_remove_exception_gives_fixed_text_and_logs_no_email(caplog):
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        got = make_remove_api(RuntimeError("me@example.com")).remove("1")
    assert got == {"ok": False, "error": lines_page.REMOVE_FAILED}
    assert "@" not in caplog.text


def test_get_has_alias_and_active_for_the_confirm_text():
    cards = [{**card(1), "active": True, "email": None}, card(2)]
    got = make_remove_api({"ok": True}, cards=cards, aliases=lambda: {"1": "casa", "2": "not valid@x"}).get()
    assert [(a["alias"], a["active"]) for a in got["accounts"]] == [("casa", True), (None, False)]


def test_desktop_remove_is_the_switcher_remove_account():
    # the button reaches Switcher.remove_account through DesktopApi.remove, the same call the CLI makes
    calls = []

    class Sw:
        def remove_account(self, ident, assume_yes=False):
            calls.append((ident, assume_yes))

    api = desktop.DesktopApi(Sw())
    assert api.remove("4")["ok"] is True and calls == [("4", True)]
