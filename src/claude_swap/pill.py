"""The screen-edge usage pill (Linux), a design after vinzdg/codenotch (MIT).

A small pill pinned to one screen edge shows a ring per account; hovering a ring
opens a card with the account's 5-hour and weekly windows. Clicking a ring
switches to that account; the "+" logs in to a new one without switching.

Wayland has no way for an app to pin itself to an edge, so the tray runs on
XWayland (``GDK_BACKEND=x11``) where a frameless, transparent, always-on-top window
can be placed exactly. Geometry, the SVG outline and the payloads handed to the
pages are pure functions (unit-tested headless); the ``PillController`` at the
bottom is the only part that touches pywebview, imported lazily.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import threading
import unicodedata

from claude_swap.models import normalize_alias

EDGES = ("right", "left", "top", "bottom")
THEMES = ("black", "white")
DEFAULT_EDGE, DEFAULT_THEME = "right", "black"

THICKNESS = 68  # pill depth, perpendicular to its edge
FLARE = 14  # radius of the concave corners where the pill leaves the edge
CORNER = 18  # radius of the pill's own convex corners
PAD = 8  # space between the flares and the first/last item
ITEM = 66  # one account along the edge: ring + percentage
ADD = 36  # the "+" button
GEAR_SIZE = 30  # the pill gear (SL3): a 30x30 button after "+"
GEAR = 36  # what the gear adds to the pill's length, as ADD does
SQUARE_SIZE, SQUARE_GAP = 46, 10  # the pill square (FP3) and the gap below it
SQUARE = SQUARE_SIZE + SQUARE_GAP  # what the square adds to the pill's length
CARD_W, ARROW, GAP = 300, 12, 6  # hover card width, its pointer, gap to the pill


def normalize_edge(value) -> str:
    return value if value in EDGES else DEFAULT_EDGE


def normalize_theme(value) -> str:
    return value if value in THEMES else DEFAULT_THEME


def is_vertical(edge: str) -> bool:
    """Pill stands on the left/right edge (rings stacked top to bottom)."""
    return edge in ("left", "right")


def pill_length(n_accounts: int) -> int:
    return 2 * (FLARE + PAD) + SQUARE + n_accounts * ITEM + ADD + GEAR


def pill_size(edge: str, n_accounts: int) -> tuple[int, int]:
    length = pill_length(n_accounts)
    return (THICKNESS, length) if is_vertical(edge) else (length, THICKNESS)


def item_center(index: int) -> float:
    """Distance of account ``index``'s ring centre from the pill's start, along the edge."""
    return FLARE + PAD + SQUARE + index * ITEM + ITEM / 2


def pill_path(edge: str, length: int, thickness: int = THICKNESS) -> str:
    """SVG outline of the pill, in the pill window's own coordinates.

    Drawn once for a pill hugging the right edge (x grows away from the screen,
    y runs along it), then mapped onto the other edges. Starting at the screen
    edge it curves away tangentially (the concave "flare"), turns the convex
    corner, runs along the face, and mirrors that at the far end.
    """
    f, c, t, n = FLARE, CORNER, thickness, length
    # Points in "d, s" space: d = depth from the screen edge, s = position along it.
    segs = [
        ("M", (0, 0)),
        ("A", f, f, 0, (f, f)),
        ("L", (t - c, f)),
        ("A", c, c, 1, (t, f + c)),
        ("L", (t, n - f - c)),
        ("A", c, c, 1, (t - c, n - f)),
        ("L", (f, n - f)),
        ("A", f, f, 0, (0, n)),
        ("Z",),
    ]

    # Right: X = t - d, Y = s. Left: X = d, Y = s. Top: X = s, Y = d. Bottom: X = s, Y = t - d.
    # A reflection (negative determinant: right and top) reverses arc direction; a pure
    # rotation or identity (left, bottom) keeps it.
    def pt(d, s):
        if edge == "right":
            return t - d, s
        if edge == "left":
            return d, s
        if edge == "top":
            return s, d
        return s, t - d

    flips = edge in ("right", "top")
    out = []
    for seg in segs:
        if seg[0] == "M":
            out.append("M%g %g" % pt(*seg[1]))
        elif seg[0] == "L":
            out.append("L%g %g" % pt(*seg[1]))
        elif seg[0] == "A":
            _, rx, ry, sweep, end = seg
            out.append("A%g %g 0 0 %d %g %g" % (rx, ry, (1 - sweep) if flips else sweep, *pt(*end)))
        else:
            out.append("Z")
    return " ".join(out)


def pill_position(edge: str, size: tuple[int, int], area: tuple[int, int, int, int]) -> tuple[int, int]:
    """Top-left of the pill: against ``edge`` of the work area, centred along it."""
    w, h = size
    ax, ay, aw, ah = area
    if edge == "right":
        return ax + aw - w, ay + (ah - h) // 2
    if edge == "left":
        return ax, ay + (ah - h) // 2
    if edge == "top":
        return ax + (aw - w) // 2, ay
    return ax + (aw - w) // 2, ay + ah - h


# The tallest account card: FP10's rows plus the open "Limites desta conta" section (SL4 replaces FP10's 372)
CARD_MAX_H = 600  # tallest measured in Chrome: 587 (email line, 3-line alert, critical line, open section, error line)


def window_layout(edge: str, n_accounts: int, area: tuple[int, int, int, int], offset: int = 0) -> dict:
    """Geometry of the one window that holds both the pill and its hover card.

    Like Codenotch, the card lives inside the pill's own transparent window and the
    window's input region is cut down to the pill and card (see ``set_hot``), so the
    empty remainder never intercepts clicks. Returns the window's screen rectangle and
    the pill's rectangle inside it; the page places the card itself. ``offset`` moves a
    left/right pill that many px below centre (negative: above), stopping at the monitor's ends.
    """
    pw, ph = pill_size(edge, n_accounts)
    ax, ay, aw, ah = area
    room = GAP + ARROW  # pill -> card
    if is_vertical(edge):
        w, h = pw + room + CARD_W, max(ph, CARD_MAX_H)
        x = ax + aw - w if edge == "right" else ax
        centre = max(ay + ph / 2, min(ay + ah / 2 + offset, ay + ah - ph / 2))
        y = int(max(ay, min(centre - h / 2, ay + ah - h)))
        px = w - pw if edge == "right" else 0
        py = int(round(centre - y - ph / 2))
    else:
        w, h = max(pw, CARD_W), ph + room + CARD_MAX_H
        y = ay if edge == "top" else ay + ah - h
        centre = ax + aw / 2
        x = int(max(ax, min(centre - w / 2, ax + aw - w)))
        px = int(round(centre - x - pw / 2))
        py = 0 if edge == "top" else h - ph
    return {"win": [int(x), int(y), int(w), int(h)], "pill": [int(px), int(py), int(pw), int(ph)]}


# ---- payload for the page ------------------------------------------------------

def _row(card: dict, label: str) -> dict | None:
    return next((r for r in card.get("rows") or () if r.get("label") == label), None)


def _pct(row: dict | None) -> float | None:
    v = row.get("pct") if row else None
    return float(v) if isinstance(v, (int, float)) else None


def rank_of(card: dict) -> int:
    """1, 2 or 3 for the gold, silver and bronze sign; 0 for no sign."""
    v = card.get("rank")
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 3 else 0


_BUDGET_KEYS = ("plan", "fiveResetAt", "weekResetAt", "weekElapsedPct", "projectedEndPct", "tokensPerPercent",
                "nowPerMin", "alias", "readAgeS")


def _alias(value) -> str | None:
    """The alias only when it is a valid stored alias, which can never hold an email (FP10)."""
    try:
        return value if isinstance(value, str) and normalize_alias(value) == value else None
    except ValueError:
        return None


EMAIL_MAX = 254  # the longest email a page shows (AE2)


def account_email(value) -> str | None:
    """The account email a page may show (AE2): a ``str`` of 1 to ``EMAIL_MAX`` characters with no
    control character; any other value is None. One checker for the pill item and the lines window."""
    if not isinstance(value, str) or not 1 <= len(value) <= EMAIL_MAX:
        return None
    return None if any(unicodedata.category(ch) == "Cc" for ch in value) else value


def _budget(card: dict) -> dict | None:
    b = card.get("budget")
    if not isinstance(b, dict):
        return None
    out = {k: b.get(k) for k in _BUDGET_KEYS}
    out["alias"] = _alias(out["alias"])
    return out


_FLEET_KEYS = ("sparkline24h", "pace", "level")


def _fleet(fleet) -> dict | None:
    return {k: fleet.get(k) for k in _FLEET_KEYS} if isinstance(fleet, dict) else None


def _real(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _general_lines(value) -> dict | None:
    """The effective general lines (SL6), or None when either value is not a number."""
    if not isinstance(value, dict) or not all(_real(value.get(k)) for k in ("five", "week")):
        return None
    return {"five": float(value["five"]), "week": float(value["week"])}


def _lines(card: dict) -> dict | None:
    """An account's effective lines and which are its own (SL6), or None when a value has a bad type."""
    v = card.get("lines")
    if not isinstance(v, dict) or not all(_real(v.get(k)) for k in ("five", "week")):
        return None
    if not all(isinstance(v.get(k), bool) for k in ("own5", "ownWeek")):
        return None
    return {"five": float(v["five"]), "week": float(v["week"]), "own5": v["own5"], "ownWeek": v["ownWeek"]}


def _item(c: dict) -> dict:
    out = {
        "num": c["num"],
        "active": bool(c.get("active")),
        "disabled": bool(c.get("disabled")),
        "five": _pct(_row(c, "5h")),
        "week": _pct(_row(c, "7d")),
        "rank": rank_of(c),
        "alert": c.get("alert") if isinstance(c.get("alert"), str) else None,
        "message": c.get("message"),
        "budget": _budget(c),
        "email": account_email(c.get("email")),
        "rows": [
            {"label": r["label"], "pct": r.get("pct"), "reset": r.get("reset"), "age": r.get("age")}
            for r in c.get("rows") or ()
        ],
    }
    lines = _lines(c)
    if lines is not None:  # a bad value leaves the account without ticks and without the card section
        out["lines"] = lines
    return out


def pill_payload(cards: list[dict], edge: str, theme: str, layout: dict, fold: bool = False,
                 reveal: bool = False, fleet: dict | None = None, general_lines: dict | None = None,
                 card_limits_open: bool = False) -> dict:
    """Everything the page needs to draw the pill and, on hover, each account's card.

    Only named fields reach the page. An item's ``email`` is the card's ``email`` field (AE2), checked by
    ``account_email``. A card's ``title`` (alias or email) and ``tag`` (the organization name, which holds
    the email on a personal account) never reach the page (AE0).
    """
    pw, ph = pill_size(edge, len(cards))
    return {
        "edge": edge,
        "theme": theme,
        "vertical": is_vertical(edge),
        "path": pill_path(edge, pill_length(len(cards))),
        "size": [pw, ph],
        "layout": layout,
        "fold": bool(fold),
        # One-shot: unfold now and stay open for a moment (the user just moved or restyled the pill).
        "reveal": bool(reveal),
        "pad": FLARE + PAD,
        "item": ITEM,
        "square": SQUARE,
        # The pill square's data (fleet_view.square), or None until the first reading
        "fleet": _fleet(fleet),
        "card": {"w": CARD_W, "arrow": ARROW, "gap": GAP},
        # The switch lines (SL6): the effective general lines and the card section's one open state
        "generalLines": _general_lines(general_lines),
        "cardLimitsOpen": card_limits_open is True,
        "items": [_item(c) for c in cards],
    }


# ---- page ----------------------------------------------------------------------

_THEME_CSS = """
/* Ocean Sunset (FP2). spent: outer ring, 5-hour bars; avail: inner ring, weekly bars; warn and crit: status only.
   The account card is black in both themes (FP10), so it takes the dark values itself. */
:root,#card{--bg:#000;--fg:#F4EEDB;--ink2:#CFC6A8;--dim:#8F8873;--track:#1E2426;--line:transparent;--grid:rgba(233,216,166,.08);
 --raised:#121A1C;--spent:#0A9396;--spent-track:#05282A;--avail:#94D2BD;--avail-track:#1D3A31;--warn:#EE9B00;--crit:#CF4332;
 --hover:#ffffff14}
:root[data-theme=white]{--bg:#f6f5f1;--fg:#16161a;--ink2:#46464c;--dim:#6d6d74;--track:#dedcd5;--line:#cfcdc5;--grid:#cfcdc5;
 --raised:#ebe9e2;--spent:#087A7D;--spent-track:#dedcd5;--avail:#2F8A6F;--avail-track:#dedcd5;--warn:#B87700;--crit:#C0341F;
 --hover:#00000010}
html,body{margin:0;height:100%;background:transparent;overflow:hidden;user-select:none;cursor:default;
 font:500 12px/1.2 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--fg)}
.l0{--c:var(--spent)}.l1{--c:var(--warn)}.l2{--c:var(--crit)}
"""

PILL_PAGE = """<!doctype html><meta charset=utf-8><style>""" + _THEME_CSS + """
/* Motion follows Codenotch: its ease (.32,.72,.24,1) and spring (.34,1.4,.64,1), a 28 ms stagger per ring. */
:root{--ease:cubic-bezier(.32,.72,.24,1);--spring:cubic-bezier(.34,1.4,.64,1);--rest-edge:#5c5c5c;--slide:10px 0}
:root[data-theme=white]{--rest-edge:#86868b}
body.edge-left{--slide:-10px 0}body.edge-top{--slide:0 -10px}body.edge-bottom{--slide:0 10px}
#root{position:relative;width:100vw;height:100vh}
#pill{position:absolute;clip-path:var(--clip-open);transition:clip-path .2s var(--ease),opacity .1s ease}
body{--clip-open:inset(0 0 0 0 round 0)}
body.edge-right{--clip-rest:inset(calc(50% - 39.5px) 0 calc(50% - 39.5px) calc(100% - 10px) round 6px 0 0 6px)}
body.edge-left{--clip-rest:inset(calc(50% - 39.5px) calc(100% - 10px) calc(50% - 39.5px) 0 round 0 6px 6px 0)}
body.edge-top{--clip-rest:inset(0 calc(50% - 39.5px) calc(100% - 10px) calc(50% - 39.5px) round 0 0 6px 6px)}
body.edge-bottom{--clip-rest:inset(calc(100% - 10px) calc(50% - 39.5px) 0 calc(50% - 39.5px) round 6px 6px 0 0)}
body.folded #pill{clip-path:var(--clip-rest);transition:clip-path .36s var(--ease),opacity .6s ease}
body.hidden #pill{opacity:0}
svg.shape{position:absolute;inset:0;width:100%;height:100%}
/* What is left of a folded pill: an outline, the only thing that shows black on a black wallpaper */
#rest{position:absolute;box-sizing:border-box;background:var(--bg);border:1px solid var(--rest-edge);pointer-events:none;
 opacity:0;transition:opacity .16s ease}
body.folded #rest{opacity:1;transition:opacity .2s ease .18s}
body.edge-right #rest{right:0;top:50%;translate:0 -50%;width:10px;height:79px;border-right:none;border-radius:6px 0 0 6px}
body.edge-left #rest{left:0;top:50%;translate:0 -50%;width:10px;height:79px;border-left:none;border-radius:0 6px 6px 0}
body.edge-top #rest{top:0;left:50%;translate:-50% 0;width:79px;height:10px;border-top:none;border-radius:0 0 6px 6px}
body.edge-bottom #rest{bottom:0;left:50%;translate:-50% 0;width:79px;height:10px;border-bottom:none;border-radius:6px 6px 0 0}
#items{position:absolute;display:flex;align-items:center}
.vertical #items{left:0;right:0;flex-direction:column}
.horizontal #items{top:0;bottom:0;flex-direction:row}
.item,.add,.gear,.pill-square{transition:opacity .12s ease calc(var(--i,0) * 14ms),translate .2s var(--ease) calc(var(--i,0) * 14ms),background .15s ease,color .15s ease}
body.folded .item,body.folded .add,body.folded .gear,body.folded .pill-square{transition:opacity .18s ease calc(var(--i,0) * 28ms),translate .3s var(--ease) calc(var(--i,0) * 28ms)}
#pill.entering .item,#pill.entering .add,#pill.entering .gear,#pill.entering .pill-square,body.folded .item,body.folded .add,body.folded .gear,body.folded .pill-square{opacity:0;translate:var(--slide)}
/* The pill square (FP3): 46 px, raised surface, the last 24 hours and the fleet pace. It is not an account. */
.pill-square{flex:none;width:46px;height:46px;margin:0 0 10px;border-radius:10px;background:var(--raised);position:relative;
 box-shadow:inset 0 0 0 1px var(--grid);cursor:pointer}
.horizontal .pill-square{margin:0 10px 0 0}
.pill-square:hover{box-shadow:inset 0 0 0 1px var(--ink2)}
.pill-square svg{position:absolute;inset:0;width:46px;height:46px}
.pill-square polyline{fill:none;stroke:var(--spent);stroke-width:1.5;stroke-linejoin:round;stroke-linecap:round}
.pill-square span{position:absolute;right:6px;bottom:4px;font:600 10.5px/1 system-ui,sans-serif;color:var(--ink2);font-variant-numeric:tabular-nums}
.pill-square.warning span{color:var(--warn)}.pill-square.critical span{color:var(--crit)}
.item{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;border-radius:12px;
 cursor:pointer;position:relative}
.item:hover{background:var(--hover)}
.item .pct{font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;display:flex;align-items:center;gap:2px;height:14px}
.item .pct svg{display:block}
.item.off{opacity:.45}
.item .ring{transition:transform .3s var(--spring)}
.item:hover .ring{transform:scale(1.07)}
.item.pressed .ring{transform:scale(.93)}
.ring .track{stroke:var(--track)}
.ring .arc{stroke-linecap:round;transition:stroke-dasharray .6s var(--ease),stroke .3s ease}
.ring .arc.five{stroke:var(--c)}
.ring .arc.week{stroke:var(--avail)}
.ring .num{fill:var(--fg);font:700 11px system-ui,sans-serif}
.ring .disc{transition:fill .3s ease}
.item.active .ring .disc{fill:var(--fg)}
.item.active .ring .num{fill:var(--bg)}
.add{width:30px;height:30px;border-radius:50%;display:flex;align-items:center;justify-content:center;
 color:var(--dim);font-size:20px;font-weight:400;cursor:pointer}
.add:hover{background:var(--hover);color:var(--fg)}
/* The pill gear (SL3): after "+", opens the lines window */
.gear{flex:none;width:30px;height:30px;border-radius:8px;display:flex;align-items:center;justify-content:center;
 color:var(--dim);font-size:17px;cursor:pointer;margin-top:6px}
.horizontal .gear{margin:0 0 0 6px}
.gear:hover{background:var(--hover);color:var(--fg)}
/* Account line (SL5): a warning dot at the top right of the ring, ringed in the pill background */
.item .dot{display:none;position:absolute;top:2px;left:calc(50% + 15px);width:7px;height:7px;border-radius:50%;
 background:var(--warn);box-shadow:0 0 0 2px var(--bg)}
.item.own .dot{display:block}
@keyframes spin{to{transform:rotate(360deg)}}
.add.busy{animation:spin 1.2s steps(12) infinite}
#card{color:var(--fg);position:absolute;visibility:hidden;opacity:0;background:var(--bg);border:1px solid var(--grid);border-radius:16px;
 padding:16px 18px 18px;box-sizing:border-box;transform:translate(var(--cx,0),var(--cy,0)) scale(.97);transform-origin:var(--origin,center);
 transition:opacity .16s ease,transform .3s var(--ease),visibility 0s linear .3s}
body.edge-right{--cx:8px;--origin:right center}body.edge-left{--cx:-8px;--origin:left center}
body.edge-top{--cy:-8px;--origin:center top}body.edge-bottom{--cy:8px;--origin:center bottom}
#card.show{visibility:visible;opacity:1;transform:none;transition:opacity .18s ease,transform .3s var(--ease),visibility 0s}
/* Moving from one ring to another glides the card rather than jumping it */
#card.show.glide{transition:opacity .18s ease,transform .3s var(--ease),top .28s var(--ease),left .28s var(--ease),visibility 0s}
.arrow{position:absolute;width:0;height:0;border:6px solid transparent;transition:top .28s var(--ease),left .28s var(--ease)}
.head{margin-bottom:10px;min-width:0}
.age{color:var(--dim);font-size:11px;white-space:nowrap}
/* The account card (FP10) */
.t1{font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.t2{color:var(--dim);font-size:11.5px;margin-top:2px}
.em{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.m{margin-top:16px}.mr{display:flex;justify-content:space-between;align-items:baseline}
.m .k{color:var(--ink2);font-size:12px}.m .r{color:var(--dim);font-size:11px}
.m .v{font-size:18px;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
.m .v small{font-size:11.5px;font-weight:400;color:var(--dim)}
.mb{position:relative;height:8px;border-radius:4px;background:var(--avail-track);margin-top:7px}
.mb b{position:absolute;left:0;top:0;bottom:0;border-radius:4px;background:var(--avail);transition:width .5s var(--ease)}
.mb.g{background:var(--spent-track)}.mb.g b{background:var(--c)}
.mb u{position:absolute;top:-4px;width:2px;height:16px;border-radius:1px;background:var(--ink2)}
.status{display:flex;align-items:center;gap:6px;margin-top:9px;font-size:11.5px;font-weight:600;color:var(--crit)}
.status i{width:14px;height:14px;border-radius:50%;background:var(--crit);color:var(--bg);display:grid;place-items:center;font:800 9px system-ui;font-style:normal}
.foot{margin-top:16px;padding-top:12px;border-top:1px solid var(--grid);display:grid;grid-template-columns:1fr 1fr;gap:8px}
.foot .l{color:var(--dim);font-size:11px}.foot .v{font-size:13px;font-weight:600;margin-top:1px;font-variant-numeric:tabular-nums}
.row{margin-bottom:12px}.row:last-child{margin-bottom:0}
.top{display:flex;justify-content:space-between;color:var(--dim);font-size:11.5px;margin-bottom:5px}
.bar{height:6px;border-radius:3px;background:var(--spent-track);overflow:hidden}
.row.wk .bar{background:var(--avail-track)}.row.wk .bar i{background:var(--avail)}
.bar i{display:block;height:100%;border-radius:3px;background:var(--c);transition:width .5s var(--ease)}
.used{margin-top:4px;font-size:12px}
.msg{color:var(--dim);font-size:12px;padding:6px 0}
.alert{color:#e0a800;font-weight:700;margin-left:1px}
.alert-msg{color:#e0a800;font-size:11.5px;line-height:1.35;margin:0 0 8px}
/* "Limites desta conta" (SL4): the last row of the card, collapsed by default */
.chip{margin-left:auto;font:600 11px/1 system-ui,sans-serif;padding:3px 7px;border-radius:6px;white-space:nowrap;
 background:var(--raised);color:var(--dim)}
.chip.own{background:rgba(238,155,0,.14);color:var(--warn)}
.lim{margin:14px -18px -18px;border-top:1px solid var(--grid)}
.lim-row{display:flex;align-items:center;gap:8px;padding:10px 18px;color:var(--ink2);font-size:12px;cursor:pointer;
 border-radius:0 0 15px 15px}
.lim.open .lim-row{border-radius:0}
.lim-row:hover{background:var(--raised)}
.lim .chev{color:var(--dim);display:inline-block;transition:transform .2s var(--ease)}
.lim.open .chev{transform:rotate(90deg)}
.lim-body{padding:2px 18px 14px}
.seg{display:inline-flex;background:var(--raised);border-radius:8px;padding:2px;gap:2px;margin:4px 0 12px}
.seg span{padding:3px 8px;border-radius:6px;color:var(--dim);font-size:11.5px;cursor:pointer}
.seg span.on{background:var(--track);color:var(--fg);cursor:default}
.sl-top{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px}
.sl-top .k{color:var(--ink2);font-size:12px}
.lv{font-size:15px;font-weight:650;font-variant-numeric:tabular-nums;color:var(--fg)}
.lv.own{color:var(--warn)}
.sl{position:relative;height:18px;margin-bottom:10px}
.sl.five{--c:var(--spent)}.sl.week{--c:var(--avail)}
.sl input{-webkit-appearance:none;appearance:none;position:absolute;left:0;top:0;width:100%;height:18px;margin:0;
 background:transparent;cursor:pointer}
.sl input::-webkit-slider-runnable-track{height:4px;border-radius:2px;
 background:linear-gradient(to right,var(--c) 0 calc(8px + (100% - 16px) * var(--x)),var(--track) 0)}
.sl input::-webkit-slider-thumb{-webkit-appearance:none;width:16px;height:16px;margin-top:-6px;border-radius:50%;
 background:var(--fg);box-shadow:0 0 0 3px rgba(244,238,219,.15)}
.sl input:disabled{cursor:default;opacity:.4}
.sl s{position:absolute;top:3px;width:2px;height:12px;margin-left:-1px;background:var(--fg);opacity:.9;pointer-events:none;
 left:calc(8px + (100% - 16px) * var(--x))}
.lim-err{color:var(--crit);font-size:11.5px;margin:0 0 8px}
.lim-foot{display:flex;justify-content:space-between;align-items:center;color:var(--dim);font-size:11.5px}
.lim-foot .lnk{color:var(--avail);cursor:pointer}
@media (prefers-reduced-motion: reduce){
 #pill,body.folded #pill,#rest,.item,.add,.gear,body.folded .item,body.folded .add,body.folded .gear,.item .ring,.ring .arc,.ring .disc,#card,#card.show,#card.show.glide,.arrow,.bar i,.mb b,.pill-square,body.folded .pill-square,.lim .chev{transition:none}
 .add.busy{animation:none}
}
</style>
<div id=root><div id=pill><svg class=shape><path id=body /></svg><div id=rest></div><div id=items></div></div><div id=card></div></div>
<script>
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const R5=17,R7=11.5,C5=2*Math.PI*R5,C7=2*Math.PI*R7;
const lvl=p=>p==null?0:p<70?0:p<90?1:2; // FP2 level rule: spent below 70, warning 70-89, critical from 90
const NAMES={'5h':'Sess\\u00e3o de 5 h','7d':'Semana'}, VERB={'5h':'volta','7d':'renova'};
// The rows' texts are English, from tui/data.py: window_reset_text gives "resets now" or "resets {dur}",
// format_age gives "\\u00b7 {dur} ago"; {dur} is format_duration ("45s", "12m", "2h 13m", "2h", "3d 4h", "3d").
// They become pt-BR; any other text is left out rather than shown in English.
const DUR='\\\\d+[smhd](?: \\\\d+[smhd])?';
const resetText=(t,l)=>{
 const v=VERB[l]||'volta', s=String(t??'');
 if(s==='resets now') return v+' agora';
 const m=s.match(new RegExp('^resets ('+DUR+')$'));
 return m?v+' em '+m[1]:'';
};
const ageText=t=>{const m=String(t??'').match(new RegExp('^\\u00b7 ('+DUR+') ago$')); return m?'\\u00b7 h\\u00e1 '+m[1]:'';};
// Both arcs always exist (an empty one has no length), so a reading arriving or changing animates rather than appearing.
const dash=(c,p)=>`${p==null?0:c*Math.min(p,100)/100} ${c}`;
const arc=(r,c,p,w,k)=>`<circle class=track cx=21 cy=21 r=${r} fill=none stroke-width=${w}></circle>`+
 `<circle class="arc ${k}" cx=21 cy=21 r=${r} fill=none stroke-width=${w} stroke-dasharray="${dash(c,p)}" transform="rotate(-90 21 21)"></circle>`;
// Ranking sign of the balanced strategy: a four-pointed sparkle, gold, silver or bronze, left of the percent
const SPARK={1:[14,'#e0a800'],2:[12,'#9aa3b0'],3:[10,'#b8692a']};
function spark(rank){
 const k=SPARK[rank]; if(!k) return '';
 return `<svg width=${k[0]} height=${k[0]} viewBox="0 0 24 24"><path d="M12 2.6C12.5 8 16 11.5 21.4 12C16 12.5 12.5 16 12 21.4C11.5 16 8 12.5 2.6 12C8 11.5 11.5 8 12 2.6Z" fill="${k[1]}" stroke="${k[1]}" stroke-width="2.2" stroke-linejoin="round"/></svg>`;
}
// ---- switch lines (SL4, SL5) ----
const LMIN=50, LMAX=99, INK={black:'#F4EEDB',white:'#16161a'}; // INK: --fg of each pill theme
// A whole number has no decimal; any other value has one, with a comma ("99,9")
const lnum=v=>{const r=Math.round(Number(v)*10)/10; return Number.isInteger(r)?String(r):r.toFixed(1).replace('.',',');};
const hasOwn=l=>!!(l&&(l.own5||l.ownWeek));
function chipText(l){
 if(!hasOwn(l)) return 'geral';
 return [l.own5?'5 h '+lnum(l.five):'',l.ownWeek?'sem '+lnum(l.week):''].filter(Boolean).join(' \\u00b7 ');
}
const chipHtml=l=>`<span class="chip${hasOwn(l)?' own':''}">${esc(chipText(l))}</span>`;
// A line tick crosses the ring stroke and 1 px beyond each side, at line*3.6 degrees clockwise from the top
function tick(r,w,line,ink){
 return `<line class=tick x1=21 y1=${21-r-w/2-1} x2=21 y2=${21-r+w/2+1} stroke="${ink}" stroke-width=1.6 stroke-linecap=round transform="rotate(${(Number(line)*3.6).toFixed(1)} 21 21)"></line>`;
}
// The outer ring's tick at the effective 5-hour line, the inner ring's at the weekly one; none on a ring with no percent
function ticks(it,theme){
 const l=it.lines, ink=INK[theme]||INK.black; if(!l) return '';
 return (it.five!=null?tick(R5,4,l.five,ink):'')+(it.week!=null?tick(R7,2.5,l.week,ink):'');
}
function ring(it,theme){
 return `<svg class=ring width=42 height=42 viewBox="0 0 42 42">`+arc(R5,C5,it.five,4,'five')+arc(R7,C7,it.week,2.5,'week')+
  `<g class=ticks>${ticks(it,theme)}</g><circle class=disc cx=21 cy=21 r=8.5 fill=none></circle><text class=num x=21 y=25 text-anchor=middle>${esc(it.num)}</text></svg>`;
}
const pill=document.getElementById('pill'), card=document.getElementById('card');
let P=null, hoverId=null, hideTimer=null, foldTimer=null, busyAdd=false, folded=false, pointerIn=false, builtKey=null;
// The card section (SL4): its open state, the "Pr\\u00f3prios" picks and write errors until the card hides, the slider drag
let cardOpen=false, openSeen=null, dragging=false, cardStale=false;
const ownPick=new Set(), lineErr=new Set();

/* Hover and collapse follow Codenotch (MIT, vinzdg/codenotch, windows/codenotch/ui/notch.html): the card
   stays open while the pointer is over the pill or the card, and collapses after a 250 ms grace.
   Three independent triggers, because no single one is reliable on every compositor:
   - pure geometry on each mousemove (pill rect, card rect, and the box around both),
   - mouseout with no relatedTarget (the pointer left the page),
   - on Linux, GTK enter/leave events on the window, relayed by the native side as codenotchPointer(). */
function rectOf(el){const r=el.getBoundingClientRect();return {left:r.left,top:r.top,right:r.right,bottom:r.bottom};}
function inRect(x,y,r,pad){return x>=r.left-pad&&y>=r.top-pad&&x<r.right+pad&&y<r.bottom+pad;}
function cellAt(x,y){
 const cells=[...pill.querySelectorAll('.item')];
 for(let i=0;i<cells.length;i++){ if(inRect(x,y,rectOf(cells[i]),2)) return i; }
 return null;
}
// The card and pill as laid out, not as mid-animation (a scaled card measures smaller while it opens)
function cardRect(){return {left:+card.style.left.slice(0,-2)||0,top:+card.style.top.slice(0,-2)||0,right:(+card.style.left.slice(0,-2)||0)+card.offsetWidth,bottom:(+card.style.top.slice(0,-2)||0)+card.offsetHeight};}
function pointerInHot(x,y){
 const p=rectOf(pill);
 if(inRect(x,y,p,4))return true;
 if(!card.classList.contains('show'))return false;
 const c=cardRect();
 if(inRect(x,y,c,4))return true;
 return inRect(x,y,{left:Math.min(p.left,c.left),top:Math.min(p.top,c.top),right:Math.max(p.right,c.right),bottom:Math.max(p.bottom,c.bottom)},0);
}
function hideCard(){
 card.classList.remove('show','glide');hoverId=null;
 ownPick.clear();lineErr.clear();dragging=false;cardStale=false;
 reportHot();
}
function scheduleHide(){clearTimeout(hideTimer);hideTimer=setTimeout(hideCard,250);}
function showCard(i){
 clearTimeout(hideTimer);
 const wasOpen=card.classList.contains('show');
 card.classList.toggle('glide',wasOpen); // glide between rings; the first appearance just fades in place
 hoverId=i;
 renderCard();
 card.classList.add('show');
 reportHot();
}

const WD=['dom','seg','ter','qua','qui','sex','s\\u00e1b'], DASH='\\u2014';
const clock=d=>{const h=d.getHours()%12||12;return h+':'+String(d.getMinutes()).padStart(2,'0')+' '+(d.getHours()<12?'AM':'PM');};
const clockHour=d=>(d.getHours()%12||12)+' '+(d.getHours()<12?'AM':'PM');
const when=iso=>{const d=iso?new Date(iso):null; return !d||isNaN(d)?DASH:WD[d.getDay()]+' '+clock(d);};
// {dur} of FP8: under 60 min "45 min", under 48 h "10 h", else "2 d"
const dur=s=>s<3600?Math.max(1,Math.floor(s/60))+' min':s<172800?Math.floor(s/3600)+' h':Math.floor(s/86400)+' d';
const readAge=s=>s==null?'':s<180?'lido agora':'lido h\\u00e1 '+dur(s);
const cap=s=>s?s[0].toUpperCase()+s.slice(1):'';
const tok=n=>typeof n!=='number'?DASH:n>=1e6?(n/1e6).toFixed(1).replace('.',',').replace(/,0$/,'')+'M':n>=1e3?Math.round(n/1e3)+'K':String(Math.round(n));
const pctText=p=>p==null?'\\u2013':Math.round(p)+'%';
function meters(it,b){
 const r5=it.rows.find(r=>r.label==='5h'), r7=it.rows.find(r=>r.label==='7d'), out=[];
 if(r5) out.push(`<div class="m l${lvl(r5.pct)}"><div class=mr><span class=k>Sess\\u00e3o de 5 h</span><span class=r>volta ${when(b.fiveResetAt)}</span></div>
  <div class=v>${pctText(r5.pct)} <small>usado</small></div><div class="mb g"><b style="width:${Math.min(r5.pct||0,100)}%"></b></div></div>`);
 if(r7){
  const proj=b.projectedEndPct, el=b.weekElapsedPct, early=proj!=null&&proj>=100&&!(r7.pct>=100);
  out.push(`<div class=m><div class=mr><span class=k>Semana</span><span class=r>renova ${when(b.weekResetAt)}</span></div>
  <div class=v>${pctText(r7.pct)} <small>usado${proj!=null?' \\u00b7 fecha em '+Math.round(proj)+'%':''}</small></div>
  <div class=mb><b style="width:${Math.min(r7.pct||0,100)}%"></b>${el!=null?`<u style="left:calc(${Math.min(el,100)}% - 1px)"></u>`:''}</div>
  ${early?'<div class=status><i>!</i>Acaba antes de renovar</div>':''}</div>`);
 }
 return out.join('');
}
// The account card's HTML (FP10). Without budget data it is today's rows in the new style.
// The account email is the one identity field (AE1): its own line under the head line, escaped in the text and
// the title. The payload has no title, no tag and no organization, and the alias is a checked alias (AE0).
function cardHtml(it){
 const b=it.budget;
 const state=(it.active?' \\u00b7 conta ativa':'')+(it.disabled?' \\u00b7 pausada':'');
 const email=it.email?`<div class="t2 em" title="${esc(it.email)}">${esc(it.email)}</div>`:'';
 const head=b
  ?`<div class=head><div class=t1>#${esc(it.num)}${b.alias?' '+esc(b.alias):''}${state}</div>${email}<div class=t2>${esc([cap(b.plan),readAge(b.readAgeS)].filter(Boolean).join(' \\u00b7 '))}</div></div>`
  :`<div class=head><div class=t1>#${esc(it.num)}${state}</div>${email}</div>`;
 const alert=it.alert?`<div class=alert-msg>* ${esc(it.alert)}</div>`:'';
 if(!it.rows.length) return head+alert+(it.message?`<div class=msg>${esc(it.message)}</div>`:'');
 if(!b) return head+alert+it.rows.map(r=>`<div class="row ${r.label==='7d'?'wk':'l'+lvl(r.pct)}"><div class=top><span>${esc(NAMES[r.label]||r.label)}</span><span>${esc(resetText(r.reset,r.label))}</span></div>
  <div class=bar><i style="width:${Math.min(r.pct||0,100)}%"></i></div>
  <div class=used>${r.pct==null?'\\u2013':Math.round(r.pct)+'% usado'}${ageText(r.age)?' <span class=age>'+esc(ageText(r.age))+'</span>':''}</div></div>`).join('')+limitsHtml(it);
 return head+alert+meters(it,b)+`<div class=foot><div><div class=l>Consumo agora</div><div class=v>${it.active&&typeof b.nowPerMin==='number'?tok(b.nowPerMin)+'/min':DASH}</div></div>
  <div><div class=l>1% desta conta \\u2248</div><div class=v>${typeof b.tokensPerPercent==='number'?tok(b.tokensPerPercent)+' tokens':DASH}</div></div></div>`+limitsHtml(it);
}
// Slider position 0..1 of a percent on the 50-99 scale; outside it, the end of the scale
const lfrac=v=>Math.max(0,Math.min(1,(Number(v)-LMIN)/(LMAX-LMIN))).toFixed(4);
function lineSlider(it,kind,on){
 const l=it.lines, v=l[kind], own=kind==='five'?l.own5:l.ownWeek, g=P&&P.generalLines;
 return `<div class=sl-top><span class=k>${NAMES[kind==='five'?'5h':'7d']}</span><span class="lv${own?' own':''}" data-v=${kind}>${lnum(v)}%</span></div>
  <div class="sl ${kind}"><input type=range min=${LMIN} max=${LMAX} step=1 value="${Math.round(v)}" data-kind=${kind} data-num="${esc(it.num)}" style="--x:${lfrac(v)}"${on?'':' disabled'}>`+
  (g?`<s class=gen style="--x:${lfrac(g[kind])}"></s>`:'')+'</div>';
}
// "Limites desta conta" (SL4): the last row of a card with usage rows; open, the selector, two sliders and the foot
function limitsHtml(it){
 const l=it.lines; if(!l||!it.rows.length) return '';
 const num=String(it.num), on=hasOwn(l)||ownPick.has(num), g=P&&P.generalLines;
 const row=`<div class=lim-row data-act=toggle><span class=chev>\\u203a</span>Limites desta conta${chipHtml(l)}</div>`;
 if(!cardOpen) return `<div class=lim>${row}</div>`;
 return `<div class="lim open">${row}<div class=lim-body>
  <div class=seg><span${on?'':' class=on'} data-act=general>Usar os gerais</span><span${on?' class=on':''} data-act=own>Pr\\u00f3prios</span></div>
  ${lineSlider(it,'five',on)}${lineSlider(it,'week',on)}
  ${lineErr.has(num)?'<div class=lim-err>N\\u00e3o foi poss\\u00edvel salvar o limite.</div>':''}
  <div class=lim-foot><span>Geral: 5 h ${g?lnum(g.five)+'%':'\\u2013'} \\u00b7 sem ${g?lnum(g.week)+'%':'\\u2013'}</span><span class=lnk data-act=back>Voltar ao geral</span></div></div></div>`;
}
function renderCard(){
 const it=P.items[hoverId]; if(!it){hideCard();return;}
 card.innerHTML=cardHtml(it)+'<div class=arrow></div>';
 placeCard();
}
// A refresh push or a write result redraws the card, but never under a held slider (SL4): that waits for the release
function refreshCard(){ if(dragging){cardStale=true;return;} renderCard(); }
function dragStart(){dragging=true;}
function dragEnd(){
 if(!dragging) return;
 dragging=false;
 if(cardStale){cardStale=false; if(hoverId!==null) renderCard();}
 reportHot();
}
// One write at a time: pywebview runs each bridge call on its own thread, and two writes of the store must not race
const pendingWrites=[]; let writing=false;
function nextWrite(){
 const w=pendingWrites.shift(); if(!w){writing=false;return;}
 writing=true;
 const done=res=>{
  if(!(res&&res.ok)) lineErr.add(w[0]);
  const it=P&&hoverId!==null?P.items[hoverId]:null;
  if(it&&String(it.num)===w[0]){refreshCard();reportHot();}
  nextWrite();
 };
 let r=null;
 try{ r=pywebview.api.set_account_line(w[0],w[1],w[2]); }catch(e){ r=null; }
 if(r&&typeof r.then==='function') r.then(done,()=>done(null)); else done(null);
}
function writeLine(num,kind,value){ pendingWrites.push([num,kind,value]); if(!writing) nextWrite(); }
// The section's clicks: open or close it, pick "Usar os gerais" or "Pr\\u00f3prios", "Voltar ao geral"
function cardAct(act){
 const it=P&&hoverId!==null?P.items[hoverId]:null; if(!it||!it.lines) return;
 const num=String(it.num);
 lineErr.delete(num);
 if(act==='toggle'){
  cardOpen=!cardOpen;
  try{ pywebview.api.set_card_open(cardOpen); }catch(e){}
 }else if(act==='own') ownPick.add(num); // enables the sliders, writes nothing
 else if(act==='general'||act==='back'){ // both clear the two account lines
  ownPick.delete(num);
  if(hasOwn(it.lines)){
   const g=P.generalLines;
   it.lines.own5=it.lines.ownWeek=false;
   if(g){it.lines.five=g.five;it.lines.week=g.week;}
   writeLine(num,'five',null); writeLine(num,'week',null);
  }
 }else return;
 refreshCard(); reportHot(); // the card's height changed: the input region must cover all of it
}
function onCardClick(e){
 const el=e&&e.target&&e.target.closest?e.target.closest('[data-act]'):null;
 if(el&&el.dataset.act) cardAct(el.dataset.act);
}
// A drag moves the shown value only; the release (change) writes that slider's own key
function onCardInput(e){
 const t=e&&e.target, d=t&&t.dataset; if(!d||(d.kind!=='five'&&d.kind!=='week')) return;
 t.style.setProperty('--x',lfrac(t.value));
 const lv=card.querySelector('.lv[data-v='+d.kind+']'); if(lv) lv.textContent=lnum(t.value)+'%';
}
function onCardChange(e){
 const t=e&&e.target, d=t&&t.dataset; if(!d||(d.kind!=='five'&&d.kind!=='week')||!d.num) return;
 const v=Number(t.value), num=String(d.num); if(!Number.isFinite(v)) return;
 const it=P&&P.items.find(x=>String(x.num)===num);
 if(it&&it.lines){ it.lines[d.kind]=v; it.lines[d.kind==='five'?'own5':'ownWeek']=true; } // shown now; the next push confirms it
 lineErr.delete(num);
 writeLine(num,d.kind,v);
 dragEnd();
}
card.addEventListener('click',onCardClick);
card.addEventListener('input',onCardInput);
card.addEventListener('change',onCardChange);
card.addEventListener('pointerdown',e=>{const d=e.target&&e.target.dataset; if(d&&d.kind) dragStart();});
// The change event comes after pointerup in the same release, so the redraw waits one turn and cannot drop it
document.addEventListener('pointerup',()=>{ if(dragging) setTimeout(dragEnd,0); });
// Show first, then place: the card's height is only known once it has content (Codenotch's placeCard).
function placeCard(){
 const [lx,ly,lw,lh]=P.layout.pill, [,,W,H]=P.layout.win, {w:cw,arrow:A,gap:G}=P.card;
 const ch=card.offsetHeight, v=P.vertical, i=hoverId, along=(P.pad+P.square+i*P.item+P.item/2);
 const clamp=(n,lo,hi)=>Math.max(lo,Math.min(n,hi));
 let x,y,ax;
 if(v){
  x=P.edge==='right'?lx-G-A-cw:lx+lw+G+A;
  y=clamp(ly+along-ch/2,0,H-ch); ax=ly+along-y;
 }else{
  y=P.edge==='top'?ly+lh+G+A:ly-G-A-ch;
  x=clamp(lx+along-cw/2,0,W-cw); ax=lx+along-x;
 }
 ax=clamp(ax,14,(v?ch:cw)-14);
 Object.assign(card.style,{left:x+'px',top:y+'px',width:cw+'px'});
 const ar=card.querySelector('.arrow'), col='var(--bg)';
 const sides={right:`right:-12px;top:${ax-6}px;border-left-color:${col}`,left:`left:-12px;top:${ax-6}px;border-right-color:${col}`,
  top:`top:-12px;left:${ax-6}px;border-bottom-color:${col}`,bottom:`bottom:-12px;left:${ax-6}px;border-top-color:${col}`};
 ar.style.cssText=sides[P.edge];
}
/* The window's input region is cut down to these rectangles (native side), so the rest of this
   transparent window never swallows a click. The tail bridges the gap between pill and card.
   Folded, only the resting sliver and a wake band in front of it take input (Codenotch's wakeRect). */
const WAKE_BAND=34;
function wakeRect(){
 const [lx,ly,lw,lh]=P.layout.pill, b=WAKE_BAND, L=79;
 if(P.edge==='right') return {left:lx+lw-10-b,top:ly+lh/2-L/2,right:lx+lw,bottom:ly+lh/2+L/2};
 if(P.edge==='left') return {left:lx,top:ly+lh/2-L/2,right:lx+10+b,bottom:ly+lh/2+L/2};
 if(P.edge==='top') return {left:lx+lw/2-L/2,top:ly,right:lx+lw/2+L/2,bottom:ly+10+b};
 return {left:lx+lw/2-L/2,top:ly+lh-10-b,right:lx+lw/2+L/2,bottom:ly+lh};
}
function reportHot(){
 if(!P||!window.pywebview||!pywebview.api)return;
 let rs;
 if(folded) rs=[wakeRect()];
 else{
  const p=rectOf(pill); rs=[p];
  if(card.classList.contains('show')){
   const c=cardRect();
   rs.push(c);
   // the gap between pill and card (and the card's pointer) must stay inside the input region too
   if(P.vertical) rs.push({left:Math.min(c.right,p.right),top:Math.max(p.top,c.top),right:Math.max(c.left,p.left),bottom:Math.min(p.bottom,c.bottom)});
   else rs.push({left:Math.max(p.left,c.left),top:Math.min(c.bottom,p.bottom),right:Math.min(p.right,c.right),bottom:Math.max(c.top,p.top)});
  }
 }
 pywebview.api.set_hot(rs.filter(r=>r.right>r.left&&r.bottom>r.top).map(r=>[r.left,r.top,r.right-r.left,r.bottom-r.top]));
}
card.addEventListener('transitionend',e=>{ if(e.target===card&&(e.propertyName==='transform'||e.propertyName==='top'||e.propertyName==='left')) reportHot(); });

/* Show on hover, as Codenotch: opens on contact, folds FOLD_GRACE after the pointer has gone. */
const FOLD_GRACE=450, REVEAL_MS=4000, SLIVER_HOLD=2000; // after folding, the sliver itself fades away SLIVER_HOLD later
let restTimer=null;
function foldAllowed(){return !!(P&&P.fold)&&!pointerIn;}
function setFolded(f){
 if(f===folded)return;
 folded=f;
 clearTimeout(restTimer);
 if(f){clearTimeout(hideTimer);hideCard();restTimer=setTimeout(()=>{if(folded)document.body.classList.add('hidden');},SLIVER_HOLD);}
 else document.body.classList.remove('hidden');
 document.body.classList.toggle('folded',f);
 reportHot();
}
function unfold(){clearTimeout(foldTimer);setFolded(false);}
function scheduleFold(){
 clearTimeout(foldTimer);
 if(!P||!P.fold){setFolded(false);return;}
 if(!foldAllowed())return;
 foldTimer=setTimeout(()=>{if(foldAllowed())setFolded(true);},FOLD_GRACE);
}

document.addEventListener('mousemove',e=>{
 if(!P)return;
 pointerIn=true; clearTimeout(foldTimer);
 if(folded) unfold();
 if(pointerInHot(e.clientX,e.clientY)){
  clearTimeout(hideTimer);
  const i=cellAt(e.clientX,e.clientY);
  if(i!==null&&i!==hoverId) showCard(i);
 }else if(card.classList.contains('show')&&!dragging) scheduleHide(); // a held slider may go past the card's edge
});
document.addEventListener('mouseout',e=>{
 if(!e.relatedTarget){ pointerIn=false; scheduleFold(); if(card.classList.contains('show')&&!dragging) scheduleHide(); }
});
// Called by the native GTK crossing events (which own their own 250 ms leave grace).
window.addEventListener('pywebviewready',reportHot); // the first reports can precede the bridge
window.codenotchPointer=inside=>{
 pointerIn=inside;
 if(inside){ clearTimeout(hideTimer); unfold(); }
 else{ clearTimeout(hideTimer); hideCard(); scheduleFold(); }
};

const items=document.getElementById('items');
function applyItem(d,it){
 d.className=d.className.replace(/\\b(l[0-2]|active|off|own)\\b/g,'').trim()+' l'+lvl(it.five)+(it.active?' active':'')+(it.disabled?' off':'')+(hasOwn(it.lines)?' own':'');
 const tk=d.querySelector('.ticks'); if(tk) tk.innerHTML=ticks(it,P?P.theme:'black');
 for(const [k,p,c] of [['five',it.five,C5],['week',it.week,C7]]){
  const el=d.querySelector('.arc.'+k); if(el) el.setAttribute('stroke-dasharray',dash(c,p));
 }
 d.querySelector('.pct').innerHTML=spark(it.rank)+(it.five==null?'\\u2013':Math.round(it.five)+'%')+(it.alert?'<span class=alert title="'+esc(it.alert)+'">*</span>':'');
}
// The pill square (FP3): the last 24 hours as a line, the fleet pace bottom right. A click opens the fleet panel.
function buildSquare(){
 const d=document.createElement('div');
 d.className='pill-square'; d.style.setProperty('--i',0); d.title='Painel da frota';
 d.innerHTML='<svg viewBox="0 0 46 46"><polyline points=""></polyline></svg><span></span>';
 d.addEventListener('mouseenter',hideCard); // the card shows only over an account (FP10)
 d.onclick=()=>{hideCard();pywebview.api.fleet();};
 return d;
}
function applySquare(d,f){
 const v=f&&Array.isArray(f.sparkline24h)&&f.sparkline24h.length?f.sparkline24h:new Array(24).fill(0), n=v.length, mx=Math.max(...v)||0;
 // x 6..40, y 7..27 (the pace sits below the line); no history gives a flat line
 d.querySelector('polyline').setAttribute('points',v.map((y,i)=>(6+34*i/Math.max(1,n-1)).toFixed(1)+','+(mx>0?27-20*Math.max(0,y)/mx:27).toFixed(1)).join(' '));
 d.className='pill-square'+(f&&(f.level==='warning'||f.level==='critical')?' '+f.level:'');
 d.querySelector('span').textContent=f&&typeof f.pace==='number'?f.pace+'%':'\\u2013';
}
// The structure is rebuilt only when it changes, so a refresh animates the arcs rather than replaying the entrance
function build(p){
 items.innerHTML='';
 items.appendChild(buildSquare());
 p.items.forEach((it,i)=>{
  const d=document.createElement('div');
  d.className='item'; d.style.setProperty('--i',i+1);
  d.style.width=d.style.height=p.item+'px';
  d.innerHTML=ring(it,p.theme)+'<i class=dot></i><span class=pct></span>';
  d.onclick=()=>{d.classList.add('pressed');pywebview.api.switch(it.num).then(()=>d.classList.remove('pressed'));};
  applyItem(d,it);
  items.appendChild(d);
 });
 const a=document.createElement('div');a.className='add'+(busyAdd?' busy':'');a.textContent='+';a.title='Add account (browser login)';
 a.style.setProperty('--i',p.items.length+1);
 a.addEventListener('mouseenter',hideCard); // the card shows only over an account (FP10)
 a.onclick=()=>{hideCard();if(busyAdd)return;busyAdd=true;a.classList.add('busy');
  pywebview.api.add().then(()=>{busyAdd=false;a.classList.remove('busy');});};
 items.appendChild(a);
 // The pill gear (SL3): after "+", opens or closes the lines window
 const gr=document.createElement('div');gr.className='gear';gr.textContent='\\u2699\\ufe0e';gr.title='Limites de troca';
 gr.style.setProperty('--i',p.items.length+2);
 gr.addEventListener('mouseenter',hideCard); // same as the square and "+" (FP10)
 gr.onclick=()=>{hideCard();pywebview.api.lines_window();};
 items.appendChild(gr);
 pill.classList.add('entering');
 requestAnimationFrame(()=>requestAnimationFrame(()=>pill.classList.remove('entering')));
}
function render(p){
 P=p;
 document.documentElement.dataset.theme=p.theme;
 document.body.classList.remove('vertical','horizontal','edge-right','edge-left','edge-top','edge-bottom');
 document.body.classList.add(p.vertical?'vertical':'horizontal','edge-'+p.edge);
 const [lx,ly,lw,lh]=p.layout.pill;
 Object.assign(pill.style,{left:lx+'px',top:ly+'px',width:lw+'px',height:lh+'px'});
 const svg=pill.querySelector('svg.shape');
 svg.setAttribute('viewBox','0 0 '+p.size[0]+' '+p.size[1]);
 const b=document.getElementById('body'); b.setAttribute('d',p.path);
 b.setAttribute('fill','var(--bg)'); b.setAttribute('stroke','var(--line)');
 const pad=p.pad+'px';
 if(p.vertical){items.style.top=pad;items.style.bottom=pad;items.style.left=items.style.right='0';items.style.flexDirection='column';}
 else{items.style.left=pad;items.style.right=pad;items.style.top=items.style.bottom='0';items.style.flexDirection='row';}
 const key=p.edge+'|'+p.items.map(i=>i.num).join(',');
 if(key!==builtKey){ build(p); builtKey=key; }
 else [...items.querySelectorAll('.item')].forEach((d,i)=>applyItem(d,p.items[i]));
 applySquare(items.querySelector('.pill-square'),p.fleet);
 if(p.cardLimitsOpen!==openSeen){openSeen=p.cardLimitsOpen;cardOpen=p.cardLimitsOpen===true;} // a local toggle waits for the saved value
 if(hoverId!==null){ if(hoverId<p.items.length) refreshCard(); else hideCard(); }
 if(p.reveal){ unfold(); reportHot(); foldTimer=setTimeout(()=>{if(foldAllowed())setFolded(true);},REVEAL_MS); return; }
 reportHot();
 scheduleFold();
}
</script>"""


# ---- the window --------------------------------------------------------------

def is_i3(env=None) -> bool:
    """Running under i3, which needs the pill handled differently (see ``_tune_x11``)."""
    env = os.environ if env is None else env
    return bool(env.get("I3SOCK")) or "i3" in env.get("XDG_CURRENT_DESKTOP", "").lower().split(":")


def i3_content_rect(tree: dict, x: int, y: int) -> tuple[int, int, int, int] | None:
    """The monitor at (x, y) minus its bars, from an i3 layout tree.

    i3 publishes no ``_NET_WORKAREA``, so GDK reports the whole monitor. A workspace's own
    rect is no substitute: it is inset by i3's gaps, which would lift the pill off the edge.
    """
    for output in tree.get("nodes") or ():
        r = output.get("rect") or {}
        # __i3 is i3's internal scratchpad output: it has a real rect but no real content
        if output.get("type") != "output" or output.get("name") == "__i3" or not r.get("width") or not r.get("height"):
            continue
        if not (r["x"] <= x < r["x"] + r["width"] and r["y"] <= y < r["y"] + r["height"]):
            continue
        for con in output.get("nodes") or ():
            if con.get("name") == "content":
                c = con["rect"]
                return c["x"], c["y"], c["width"], c["height"]
    return None


def _i3_work_area(x: int, y: int) -> tuple[int, int, int, int] | None:
    try:
        out = subprocess.run(["i3-msg", "-t", "get_tree"], capture_output=True, timeout=2, check=True).stdout
        return i3_content_rect(json.loads(out), x, y)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def work_area() -> tuple[int, int, int, int] | None:
    """(x, y, w, h) of the primary monitor minus panels/docks, or None if unknown."""
    try:
        import gi

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        r = monitor.get_workarea()
        return (is_i3() and _i3_work_area(r.x, r.y)) or (r.x, r.y, r.width, r.height)
    except Exception:
        return None


class PillBridge:
    """What the page calls through ``pywebview.api``; thin, delegates to the controller."""

    def __init__(self, controller):
        self._c = controller

    def switch(self, num):
        return self._c.switch(num)

    def add(self):
        return self._c.add_account()

    def set_hot(self, rects):
        self._c.set_hot(rects)

    def fleet(self):
        return self._c.fleet()

    # The switch lines (SL6): the gear and the card section ask the tray through on_lines
    def lines_window(self):
        return self._c.lines("toggle_window", {})

    def set_account_line(self, num, kind, value):
        return self._c.lines("set_account_line", {"num": num, "kind": kind, "value": value})

    def set_card_open(self, open):
        return self._c.lines("set_card_open", {"open": open})


class PillController:
    """Owns the pill window and keeps it in step with the account cards.

    ``api`` is the shared ``DesktopApi``; ``on_change`` asks the tray to refresh;
    ``notify(title, body)`` reports outcomes. ``settings`` is read live, so a
    changed edge/theme only needs ``relayout()``.
    """

    def __init__(self, webview, api, settings, on_change, notify, on_fleet=None, on_lines=None):
        self._wv = webview
        self._api = api
        self.settings = settings
        self._on_change = on_change
        self._notify = notify
        self._on_fleet = on_fleet
        self._on_lines = on_lines  # on_lines(action, args) -> dict, owned by the tray (SL6)
        self.fleet_data: dict | None = None  # the pill square's data (fleet_view.square)
        self.general_lines: dict | None = None  # the effective general lines (SL6)
        self.cards: list[dict] = []
        self.window = None
        self._hot: list[list[float]] = []
        self._loaded = threading.Event()
        self._visible = False
        self._placed: dict | None = None

    # ---- setup -----------------------------------------------------------
    def create(self) -> None:
        edge = normalize_edge(self.settings.pill_edge)
        lay = window_layout(edge, 0, (0, 0, 1600, 900))["win"]
        self.window = self._wv.create_window(
            "cswap pill", html=PILL_PAGE, js_api=PillBridge(self), width=lay[2], height=lay[3],
            frameless=True, transparent=True, on_top=True, focus=False, hidden=True,
            resizable=False, easy_drag=False, min_size=(8, 8))
        self.window.events.loaded += self._loaded.set

    def start(self) -> None:
        """Call from webview's ready callback (a worker thread): tune the window, show the pill."""
        _tune_x11(self.window)
        self._loaded.wait(10)
        self.set_visible(self.settings.pill_enabled)

    # ---- state -----------------------------------------------------------
    def set_visible(self, on: bool) -> None:
        self._visible = on
        if on:
            self.relayout(reveal=True)
        else:
            _gtk_call(self.window, lambda w: w.hide())

    def update(self, cards: list[dict], fleet: dict | None = None, general_lines: dict | None = None) -> None:
        """New account data from the tray's refresh loop."""
        resized = len(cards) != len(self.cards)
        self.cards = list(cards)
        self.fleet_data = fleet
        self.general_lines = general_lines
        if not self._visible:
            return
        # Also when the layout moved under us: a bar came up, or a monitor changed.
        self.relayout() if resized or self._layout() != self._placed else self._push()

    def relayout(self, reveal: bool = False) -> None:
        lay = self._layout()
        self._placed = lay
        self._hot = []  # until the page reports again, only the pill takes input
        self._push(reveal=reveal)
        _place(self.window, lay["win"], lambda: self._hot or [lay["pill"]])

    def _area(self) -> tuple[int, int, int, int]:
        return work_area() or self._screen_area()

    def _layout(self) -> dict:
        edge = normalize_edge(self.settings.pill_edge)
        return window_layout(edge, len(self.cards), self._area(), getattr(self.settings, "pill_offset", 0))

    def panel_anchor(self) -> dict:
        """Where the fleet panel goes: the pill's edge, its square and the work area, in screen pixels."""
        lay = self._placed or self._layout()
        edge = normalize_edge(self.settings.pill_edge)
        wx, wy = lay["win"][:2]
        px, py, pw, ph = lay["pill"]
        along = FLARE + PAD  # the square is the first thing along the pill
        if is_vertical(edge):
            x, y = wx + px + (pw - SQUARE_SIZE) // 2, wy + py + along
        else:
            x, y = wx + px + along, wy + py + (ph - SQUARE_SIZE) // 2
        return {"edge": edge, "square": [x, y, SQUARE_SIZE, SQUARE_SIZE], "area": list(self._area())}

    def gear_anchor(self) -> dict:
        """Where the lines window goes: as ``panel_anchor``, with the gear's rectangle as ``square`` (SL3)."""
        lay = self._placed or self._layout()
        edge = normalize_edge(self.settings.pill_edge)
        wx, wy = lay["win"][:2]
        px, py, pw, ph = lay["pill"]
        along = FLARE + PAD + SQUARE + len(self.cards) * ITEM + ADD  # the gear comes after "+"
        if is_vertical(edge):
            x, y = wx + px + (pw - GEAR_SIZE) // 2, wy + py + along
        else:
            x, y = wx + px + along, wy + py + (ph - GEAR_SIZE) // 2
        return {"edge": edge, "square": [x, y, GEAR_SIZE, GEAR_SIZE], "area": list(self._area())}

    def _screen_area(self):
        s = self._wv.screens[0]
        return s.x, s.y, s.width, s.height

    def _push(self, reveal: bool = False) -> None:
        if not self._loaded.is_set():
            return
        edge = normalize_edge(self.settings.pill_edge)
        payload = pill_payload(self.cards, edge, normalize_theme(self.settings.pill_theme), self._layout(),
                               fold=bool(getattr(self.settings, "pill_fold", False)), reveal=reveal,
                               fleet=self.fleet_data, general_lines=self.general_lines,
                               card_limits_open=getattr(self.settings, "pill_card_limits_open", False))
        self._run_js("render(%s)" % json.dumps(payload))

    def _run_js(self, script: str) -> None:
        """Run JS in the page without waiting for it.

        ``Window.evaluate_js`` blocks until the page answers, and tray-menu callbacks can run on the
        GTK main thread (pystray shares its loop), which the answer needs: calling it from there
        deadlocked the whole app. This queues the call on the loop instead, so any thread may use it.
        """
        from gi.repository import GLib
        from webview.platforms import gtk as wgtk

        def run():
            view = wgtk.BrowserView.instances.get(self.window.uid)
            if view is not None:
                view.webview.run_javascript(script, None, None, None)
            return False

        GLib.idle_add(run)

    def set_hot(self, rects) -> None:
        """The page's clickable rectangles; the window's input region is cut down to them."""
        try:
            self._hot = [[float(n) for n in r] for r in rects]
        except (TypeError, ValueError):
            return
        _gtk_call(self.window, lambda w: _apply_input_region(w, self._hot))

    # ---- actions ---------------------------------------------------------
    def switch(self, num) -> dict:
        res = self._api.switch(num)
        if not res["ok"] and res["output"]:
            self._notify("cswap", res["output"])
        self._on_change()
        return {"ok": res["ok"]}

    def fleet(self) -> dict:
        """The square was clicked: the tray opens or closes the fleet panel."""
        if self._on_fleet is not None:
            self._on_fleet()
        return {"ok": True}

    def lines(self, action: str, args: dict) -> dict:
        """The gear or the card section asked for a lines action; the tray checks and runs it."""
        if self._on_lines is None:
            return {"ok": False}
        res = self._on_lines(action, args)
        return res if isinstance(res, dict) else {"ok": False}

    def add_account(self) -> dict:
        self._notify("cswap", "Opening your browser to sign in. Your current account stays active.")
        res = self._api.add_login()
        self._notify("cswap", res["output"] or ("Account added." if res["ok"] else "Could not add the account."))
        self._on_change()
        return {"ok": res["ok"]}

    def destroy(self) -> None:
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass


def _gtk_call(window, fn) -> None:
    """Run ``fn(gtk_window)`` on the GTK main loop.

    pywebview's own show/resize wrappers wait on events a window created hidden never
    fires, so the pill drives its GTK window directly.
    """
    from gi.repository import GLib
    from webview.platforms import gtk as wgtk

    def run():
        view = wgtk.BrowserView.instances.get(window.uid)
        if view is not None:
            fn(view.window)
        return False

    GLib.idle_add(run)


def _apply_input_region(gtk_window, rects) -> None:
    """Make only ``rects`` (CSS px == logical px) receive input; clicks elsewhere fall through.

    Done through ctypes on the libraries GTK has already loaded: PyGObject can only hand a
    ``cairo.Region`` to GDK when the optional python3-gi-cairo bridge is installed.
    """
    import ctypes
    import math

    gdk_window = gtk_window.get_window()
    if gdk_window is None:
        return

    class Rect(ctypes.Structure):
        _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int), ("width", ctypes.c_int), ("height", ctypes.c_int)]

    cairo = ctypes.CDLL("libcairo.so.2")
    gdk = ctypes.CDLL("libgdk-3.so.0")
    cairo.cairo_region_create.restype = ctypes.c_void_p
    cairo.cairo_region_union_rectangle.argtypes = [ctypes.c_void_p, ctypes.POINTER(Rect)]
    cairo.cairo_region_destroy.argtypes = [ctypes.c_void_p]
    gdk.gdk_window_input_shape_combine_region.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]

    region = cairo.cairo_region_create()
    try:
        for x, y, w, h in rects:
            left, top = math.floor(x), math.floor(y)
            rect = Rect(left, top, math.ceil(x + w) - left, math.ceil(y + h) - top)
            cairo.cairo_region_union_rectangle(region, ctypes.byref(rect))
        # hash() of a PyGObject is the address of the underlying GObject
        gdk.gdk_window_input_shape_combine_region(hash(gdk_window), region, 0, 0)
    finally:
        cairo.cairo_region_destroy(region)


def _place(window, win_rect, hot) -> None:
    """Size, show and position the window (position last: mapping can recentre it)."""
    x, y, w, h = win_rect

    def apply(gw):
        gw.set_size_request(1, 1)  # a larger earlier size must not pin the minimum
        gw.resize(w, h)
        gw.show_all()
        gw.move(x, y)
        if is_i3():  # override-redirect (see _tune_x11): no window manager acts on GTK's request
            gw.get_window().move(x, y)
        _apply_input_region(gw, hot() or [[0, 0, w, h]])

    _gtk_call(window, apply)


LEAVE_GRACE_MS = 250  # Codenotch's LEAVE_GRACE (linux_pointer.rs)
RAISE_INTERVAL_S = 2  # i3 restacks its own windows without regard for an unmanaged one


def _tune_x11(window) -> None:
    """Dock type hint, hidden from taskbar/pager, resizable; plus Codenotch's native pointer events.

    GTK enter/leave on the window are relayed to the page as ``codenotchPointer(bool)``, with a
    250 ms grace before a leave (``linux_pointer.rs``). They are what a compositor reliably sends;
    DOM mouseleave is not.

    i3 takes any dock window as a bar: it ignores the requested position and reserves the window's
    full height on the monitor. So under i3 the window is override-redirect, which keeps it out of
    the window manager altogether: placed exactly, on every workspace, never focused. It keeps the
    dock hint, which i3 then never reads, for the sake of compositor rules that match on it.
    """
    import time

    try:
        import gi

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, GLib
        from webview.platforms import gtk as wgtk
    except Exception:
        return

    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if wgtk.BrowserView.instances.get(window.uid) is not None:
            break
        time.sleep(0.1)
    else:
        return
    view = wgtk.BrowserView.instances[window.uid]

    def js(inside: bool) -> None:
        view.webview.run_javascript(
            "window.codenotchPointer&&window.codenotchPointer(%s)" % ("true" if inside else "false"), None, None, None)

    pending: list[int | None] = [None]

    def cancel() -> None:
        if pending[0] is not None:
            GLib.source_remove(pending[0])
            pending[0] = None

    def leave_now() -> bool:
        pending[0] = None
        js(False)
        return False

    def on_leave(_w, event):
        if event.detail != Gdk.NotifyType.INFERIOR:
            cancel()
            pending[0] = GLib.timeout_add(LEAVE_GRACE_MS, leave_now)
        return False

    def on_enter(_w, event):
        if event.detail != Gdk.NotifyType.INFERIOR:
            cancel()
            js(True)
        return False

    def apply(w):
        w.set_resizable(True)
        w.set_skip_taskbar_hint(True)
        w.set_skip_pager_hint(True)
        w.set_type_hint(Gdk.WindowTypeHint.DOCK)
        w.stick()
        w.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        w.connect("enter-notify-event", on_enter)
        w.connect("leave-notify-event", on_leave)
        w.connect("destroy", lambda _w: cancel())
        if is_i3():
            w.realize()
            w.get_window().set_override_redirect(True)
            GLib.timeout_add_seconds(RAISE_INTERVAL_S, keep_on_top, w)

    def keep_on_top(w) -> bool:
        gdk_window = w.get_window()
        if gdk_window is None:
            return False
        if w.get_visible():
            gdk_window.raise_()
        return True

    _gtk_call(window, apply)
