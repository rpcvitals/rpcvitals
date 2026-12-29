#!/usr/bin/env python3
"""Inline SVG charts for RPCVitals: 6-dim bar, compare butterfly / dumbbell / OG card, 7-day trend, Pareto scatter,
pricing $/1M-request grouped bars.

Pure stdlib XML (no CDN/JS/fonts/``style=``, CSP stays hash-pinned). Labels come from the snapshot (NR-03) and are
escaped; numbers pass ``_num`` before reaching a coordinate; the Pareto frontier is ``scoring``'s SSOT."""

from __future__ import annotations

import html
import math
import pathlib
import sys
from typing import Any

_COLLECTOR_DIR = pathlib.Path(__file__).resolve().parent.parent / "collector"
if str(_COLLECTOR_DIR) not in sys.path:
    sys.path.append(str(_COLLECTOR_DIR))

import scoring  # noqa: E402

try:
    import icons
except ImportError:  # package-style import
    from . import icons  # type: ignore[no-redef]

SURFACE, GRID, TEXT, MUTED, CONNECTOR = "#121826", "#243047", "#e6e8ee", "#8fa1bd", "#5b6478"
MISSING_TRACK = "#d5dae3"  # very light grey, drawn translucent: "not measured" never looks like a score of 0
# Fixed 6-dim categorical order (dark steps validated on SURFACE: adjacent CVD dE >= 8.4, contrast >= 3:1).
DIM_ORDER: tuple[str, ...] = tuple(scoring.DIMENSION_WEIGHTS)
DIM_COLORS = dict(zip(DIM_ORDER, ("#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300")))
DIM_LABELS = {
    "global_latency": "Latency", "block_freshness": "Block Freshness", "total_data_freshness": "Data Freshness",
    "method_consistency": "Consistency", "reliability_ws": "Reliability", "efficiency_value": "Efficiency",
}
DIM_ALIASES = {"latency": "global_latency", "freshness": "block_freshness", "total_freshness": "total_data_freshness",
               "consistency": "method_consistency", "reliability": "reliability_ws", "efficiency": "efficiency_value"}
SERIES_A, SERIES_B = "#3987e5", "#d95926"  # compare pages: Provider A / Provider B (categorical slots 1, 2)
PANEL, AXIS_SOFT = "#0f1522", "#2b3854"  # soft rounded chart container + whisper-light reference lines
TREND_COLORS = ("#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300", "#8f6fd8", "#2aa4b8")
PARETO_DOT, PARETO_FRONT, PARETO_UNPRICED = "#3987e5", "#d95926", "#8a94a6"
FONT = icons.FONT
PLOT_MAX = 1e9  # anything larger is a corrupt sample, never plotted
OG_W, OG_H = 1200, 630

def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)

def _num(v: Any, upper: float = PLOT_MAX) -> float | None:
    """Finite number in [0, upper]; NaN / +-Infinity / negatives / bools / strings are rejected."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    n = float(v)
    return n if math.isfinite(n) and 0.0 <= n <= upper else None

def _score(v: Any) -> float | None:
    n = _num(v)
    return None if n is None else min(n, 100.0)

def _size(v: Any, default: int, lo: int, hi: int) -> int:
    return default if isinstance(v, bool) or not isinstance(v, int) else max(lo, min(hi, v))

def _dim_scores(raw: Any) -> dict[str, float | None]:
    """Normalise scoring keys or the short API aliases onto the fixed 6-dim order."""
    out: dict[str, float | None] = dict.fromkeys(DIM_ORDER)
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        dim = DIM_ALIASES.get(k, k)
        if dim in out and out[dim] is None:
            out[dim] = _score(v)
    return out

def _prov(p: Any) -> dict[str, Any]:
    return p if isinstance(p, dict) else {}

def _name(p: dict[str, Any], default: str) -> str:
    return str(p.get("provider") or p.get("name") or default)

def _short(s: str, n: int = 22) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"

def _f1(v: float | None) -> str:
    return "-" if v is None else f"{v:.1f}"

def _ms(v: float | None) -> str:
    return "-" if v is None else (f"{v:.1f}" if v < 100 else f"{v:,.0f}")

def _open(w: int, h: int, cls: str, label: str, surface: bool = True, panel: bool = False) -> str:
    """Responsive root (``viewBox`` + ``meet``, no pixel size); ``panel`` paints the soft rounded chart container."""
    bg = (f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="14" fill="{PANEL}" stroke="{GRID}" '
          'stroke-width="1"/>' if panel else f'<rect width="{w}" height="{h}" rx="12" fill="{SURFACE}"/>' if surface
          else "")
    return (f'<svg class="{cls}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
            f'preserveAspectRatio="xMidYMid meet" role="img" aria-label="{esc(label)}"><title>{esc(label)}</title>{bg}')

def _text(x: float, y: float, s: str, size: float, fill: str = TEXT, anchor: str = "start", extra: str = "") -> str:
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size:g}" fill="{fill}" text-anchor="{anchor}" '
            f'{FONT}{" " + extra if extra else ""}>{esc(s)}</text>')

def _dot(cx: float, cy: float, r: float, fill: str, ring: str = SURFACE) -> str:
    """Marker with a 2px surface ring so overlapping marks stay separable."""
    return f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:g}" fill="{fill}" stroke="{ring}" stroke-width="2"/>'

def _hbar(x0: float, x1: float, y: float, h: float, fill: str) -> str:
    """Horizontal bar anchored at ``x0`` with a 4px rounded data-end at ``x1`` (either direction)."""
    length = abs(x1 - x0)
    if length < 0.5:
        return ""
    r = min(4.0, length, h / 2)
    e = x1 - r if x1 > x0 else x1 + r
    d = (f"M{x0:.1f},{y:.1f}H{e:.1f}Q{x1:.1f},{y:.1f} {x1:.1f},{y + r:.1f}V{y + h - r:.1f}"
         f"Q{x1:.1f},{y + h:.1f} {e:.1f},{y + h:.1f}H{x0:.1f}Z")
    return f'<path d="{d}" fill="{fill}"/>'

def _nice_axis(max_v: float, n: int = 4) -> tuple[float, list[float]]:
    """Round the axis max up to a 1/2/2.5/5 x 10^k step; never truncates (the max always fits)."""
    max_v = max_v if math.isfinite(max_v) and max_v > 0 else 1.0
    raw = max_v / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    hi = step * math.ceil(max_v / step - 1e-9)
    return hi, [step * i for i in range(int(round(hi / step)) + 1)]

def _tick(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") if v < 10 else f"{v:,.0f}"

# --------------------------------------------------------------------------------------------- 6-dim stacked bar
def render_stacked_bar_svg(dimension_scores: dict[str, float | None], width: int = 108, height: int = 10) -> str:
    """Micro 6-segment bar: slot width = dimension weight, filled to score/100; unmeasured slots get a translucent
    light track (never an empty "0"); each slot carries its own ``<title>``."""
    width, height = _size(width, 108, 24, 2000), _size(height, 10, 4, 200)
    scores = _dim_scores(dimension_scores)
    summary = "6-Dim Score: " + " · ".join(
        f"{DIM_LABELS[d]} {_f1(scores[d]) if scores[d] is not None else 'not measured'}" for d in DIM_ORDER)
    gap, total_w = 2.0, sum(scoring.DIMENSION_WEIGHTS.values())
    usable = width - gap * (len(DIM_ORDER) - 1)
    rx = min(2.0, height / 2)
    out = [_open(width, height, "dim-stack-svg", summary, surface=False)]
    x = 0.0
    for dim in DIM_ORDER:
        slot = usable * scoring.DIMENSION_WEIGHTS[dim] / total_w
        v = scores[dim]
        tip = f"{DIM_LABELS[dim]}: {_f1(v)}" if v is not None else f"{DIM_LABELS[dim]}: not measured"
        out.append(f'<g class="dim-seg" data-dim="{dim}" data-state="{"missing" if v is None else "measured"}">'
                   f"<title>{esc(tip)}</title>")
        if v is None:
            out.append(f'<rect x="{x:.2f}" y="0" width="{slot:.2f}" height="{height}" rx="{rx:g}" '
                       f'fill="{MISSING_TRACK}" fill-opacity="0.28"/>')
        else:
            out.append(f'<rect x="{x:.2f}" y="0" width="{slot:.2f}" height="{height}" rx="{rx:g}" fill="{GRID}"/>')
            if v > 0:
                out.append(f'<rect x="{x:.2f}" y="0" width="{slot * v / 100.0:.2f}" height="{height}" rx="{rx:g}" '
                           f'fill="{DIM_COLORS[dim]}"/>')
        out.append("</g>")
        x += slot + gap
    return "".join(out) + "</svg>"

# --------------------------------------------------------------------------------------------- compare: butterfly
def render_butterfly_svg(prov_a: dict[str, Any], prov_b: dict[str, Any], width: int = 720, *,
                         public_tier: bool = False) -> str:
    """Diverging 6-dim bars: names in an airy centre lane, A grows left, B right (0-100). ``public_tier``: the
    Efficiency row (0% weight for Public endpoints) shows only a dashed N/A track."""
    width = _size(width, 720, 360, 2400)
    pa, pb = _prov(prov_a), _prov(prov_b)
    a_name, b_name = _name(pa, "Provider A"), _name(pb, "Provider B")
    sa = _dim_scores(pa.get("dimension_scores") or pa.get("scores"))
    sb = _dim_scores(pb.get("dimension_scores") or pb.get("scores"))
    label_w, val_w, row_h, bar_h, top = 176, 54, 38, 16, 70
    cx = width / 2
    left0, right0 = cx - label_w / 2, cx + label_w / 2
    half = left0 - val_w - 8
    height = top + row_h * len(DIM_ORDER) + 14
    out = [_open(width, height, "chart-svg butterfly-svg", f"6-dimension score comparison: {a_name} vs {b_name}",
                 panel=True),
           f'<g class="bf-legend">{_dot(18, 24, 6, SERIES_A, PANEL)}{_text(32, 30, _short(a_name), 16)}'
           f'{_dot(width - 18, 24, 6, SERIES_B, PANEL)}{_text(width - 32, 30, _short(b_name), 16, anchor="end")}</g>',
           _text(cx, 54, "Score 0–100 · higher is better", 13, MUTED, "middle"),
           '<g class="bf-axis">' + "".join(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top - 4}" y2="{height - 10}" '
                                           f'stroke="{AXIS_SOFT}" stroke-opacity="0.55" stroke-width="1" '
                                           'stroke-dasharray="2 4"/>' for x in (left0, right0)) + "</g>"]
    for i, dim in enumerate(DIM_ORDER):
        by = top + i * row_h + (row_h - bar_h) / 2
        na = public_tier and dim == "efficiency_value"
        va, vb = (None, None) if na else (sa[dim], sb[dim])
        lead = None if va is None or vb is None or va == vb else ("a" if va > vb else "b")
        tip = ("Efficiency: N/A (0% weight in Public tier)" if na
               else f"{DIM_LABELS[dim]}: {a_name} {_f1(va)} · {b_name} {_f1(vb)}")
        track = (f'fill="{MISSING_TRACK}" fill-opacity="0.06" stroke="{MISSING_TRACK}" stroke-opacity="0.3" '
                 'stroke-dasharray="4 4"' if na else f'fill="{GRID}" fill-opacity="0.5"')
        out.append(f'<g class="bf-row" data-dim="{dim}" data-lead="{lead or "none"}"><title>{esc(tip)}</title>'
                   + "".join(f'<rect x="{x:.1f}" y="{by:.1f}" width="{half:.1f}" height="{bar_h}" rx="3" {track}/>'
                             for x in (left0 - half, right0)))
        out += [_hbar(x0, x0 + sign * half * v / 100.0, by, bar_h, c)
                for x0, sign, v, c in ((left0, -1, va, SERIES_A), (right0, 1, vb, SERIES_B)) if v is not None]
        ty = by + bar_h - 3
        for side, v, x, anchor in (("a", va, left0 - half - 6, "end"), ("b", vb, right0 + half + 6, "start")):
            win = lead == side
            out.append(_text(x, ty, "N/A" if na else _f1(v), 15, TEXT if win else MUTED, anchor,
                             'font-weight="700"' if win else ""))
        out.append(_text(cx, ty, "Efficiency (0% · Paid)" if na else DIM_LABELS[dim], 15, TEXT, "middle") + "</g>")
    return "".join(out) + "</svg>"

# --------------------------------------------------------------------------------------------- compare: dumbbell
def render_dumbbell_svg(hubs: list[str], prov_a: dict[str, Any], prov_b: dict[str, Any], width: int = 720) -> str:
    """Per-city P50 dumbbell: A and B dots joined per row on one shared ms axis, with each city's delta."""
    width = _size(width, 720, 360, 2400)
    pa, pb = _prov(prov_a), _prov(prov_b)
    a_name, b_name = _name(pa, "Provider A"), _name(pb, "Provider B")
    ha, hb = (p["hubs_ms"] if isinstance(p.get("hubs_ms"), dict) else {} for p in (pa, pb))
    cities = list(dict.fromkeys(str(h) for h in (hubs or []) if h not in (None, "")))
    rows = [(c, _num(ha.get(c)), _num(hb.get(c))) for c in cities]
    ml, mr, top, row_h = 128, 124, 62, 36
    height = top + row_h * max(len(rows), 1) + 50
    out = [_open(width, height, "chart-svg dumbbell-svg",
                 f"Per-city P50 latency: {a_name} vs {b_name} (ms, lower is better)", panel=True)]
    vals = [v for _c, a, b in rows for v in (a, b) if v is not None]
    if not vals:
        return "".join(out) + _text(width / 2, height / 2, "No per-city latency pairs in this snapshot yet.", 15,
                                    MUTED, "middle") + "</svg>"
    hi, ticks = _nice_axis(max(vals) * 1.08)
    pw = width - ml - mr
    bottom = top + row_h * len(rows)

    def sx(v: float) -> float:
        return ml + pw * v / hi

    a_label, b_label = _short(a_name), _short(b_name)
    bx = ml + 20 + len(a_label) * 9.0 + 22
    out.append(f'<g class="db-legend">{_dot(ml + 6, 26, 6, SERIES_A, PANEL)}{_text(ml + 20, 32, a_label, 16)}'
               f'{_dot(bx, 26, 6, SERIES_B, PANEL)}{_text(bx + 14, 32, b_label, 16)}</g>'
               + _text(width - 14, 32, "Δ = |A − B| ms", 14, MUTED, "end"))
    for t in ticks:
        out.append(f'<line x1="{sx(t):.1f}" x2="{sx(t):.1f}" y1="{top - 6}" y2="{bottom}" stroke="{GRID}" '
                   f'stroke-width="1"/>' + _text(sx(t), bottom + 20, _tick(t), 15, MUTED, "middle"))
    out.append(_text(ml + pw / 2, bottom + 42, "P50 latency per city (ms, lower is better)", 14, MUTED, "middle"))
    for i, (city, a, b) in enumerate(rows):
        cy = top + i * row_h + row_h / 2
        faster = None if a is None or b is None or a == b else ("a" if a < b else "b")
        delta = abs(a - b) if a is not None and b is not None else None
        verdict = ("no comparable pair" if delta is None else "tie" if faster is None
                   else f"{a_name if faster == 'a' else b_name} faster by {_ms(delta)} ms")
        tip = f"{city}: {a_name} {_ms(a)} ms · {b_name} {_ms(b)} ms · {verdict}"
        g = [f'<g class="db-row" data-city="{esc(city)}" data-faster="{faster or "none"}"><title>{esc(tip)}</title>',
             _text(ml - 12, cy + 5, _short(city, 14), 15, TEXT, "end")]
        if a is not None and b is not None:
            g.append(f'<line x1="{sx(a):.1f}" x2="{sx(b):.1f}" y1="{cy:.1f}" y2="{cy:.1f}" stroke="{CONNECTOR}" '
                     'stroke-width="2"/>')
        g += [_dot(sx(v), cy, 6, color, PANEL) for v, color in ((a, SERIES_A), (b, SERIES_B)) if v is not None]
        mark = SERIES_A if faster == "a" else SERIES_B if faster == "b" else CONNECTOR
        g.append(f'<circle cx="{width - mr + 18:.1f}" cy="{cy:.1f}" r="4" fill="{mark}"/>'
                 + _text(width - mr + 28, cy + 5, f"Δ {_ms(delta)} ms" if delta is not None else "Δ -", 15,
                         TEXT if delta is not None else MUTED) + "</g>")
        out.append("".join(g))
    return "".join(out) + "</svg>"

# --------------------------------------------------------------------------------------------- 7-day trend
def render_trend_7d_svg(trend_7d: dict[str, Any], width: int = 720) -> str:
    """Rolling 7-day P50 per provider (ms, lower is better): a day-1 scatter, then one line + dots per series."""
    width = _size(width, 720, 360, 2400)
    doc = trend_7d if isinstance(trend_7d, dict) else {}
    chain = _short(str(doc.get("chain") or "eth").upper(), 12)
    days = [str(d) for d in doc["days"]] if isinstance(doc.get("days"), list) else []
    mmdd = [d[5:10] if len(d) >= 10 and d[4] == "-" else _short(d, 6) for d in days]
    raw = doc.get("p50_ms") if isinstance(doc.get("p50_ms"), dict) else {}
    series = [(str(k), [_num(v) for v in vs[: len(days)]]) for k, vs in raw.items() if str(k) and isinstance(vs, list)]
    series = [(name, vs) for name, vs in series if any(v is not None for v in vs)]
    idx = sorted({i for _n, vs in series for i, v in enumerate(vs) if v is not None})
    head = f"7-day {chain} P50 latency trend per provider (ms, lower is better)"
    if not idx:
        return (_open(width, 140, "chart-svg trend-svg", head, panel=True)
                + _text(width / 2, 76, "No 7-day trend samples yet.", 16, MUTED, "middle") + "</svg>")
    ml, mr, ph, lx, ly, legend = 70, 28, 220, 70.0, 0, ['<g class="trend-legend">']
    for k, (name, _vs) in enumerate(series):
        w = 40 + len(_short(name)) * 9.0
        if lx + w > width - mr and lx > ml:
            lx, ly = float(ml), ly + 1
        legend.append(f'<circle cx="{lx + 6:.1f}" cy="{22 + ly * 26}" r="6" fill="{TREND_COLORS[k % 8]}"/>'
                      + _text(lx + 18, 28 + ly * 26, _short(name), 16))
        lx += w
    n, lo, hi, sub_y, pw = len(idx), idx[0], idx[-1], 56 + ly * 26, width - ml - mr
    top, bottom = sub_y + 26, sub_y + 26 + ph
    y_hi, y_ticks = _nice_axis(max(v for _n, vs in series for v in vs if v is not None) * 1.12)
    def sx(i: int) -> float:
        return ml + pw / 2 if hi == lo else ml + 18 + (pw - 36) * (i - lo) / (hi - lo)
    def sy(v: float) -> float:
        return top + ph - ph * v / y_hi
    sub = f"Collecting 7-day rolling {chain} P50 history (day {n}/7)" if n < 7 else f"7-day rolling {chain} P50"
    out = [_open(width, bottom + 40, "chart-svg trend-svg", head, panel=True), *legend, "</g>",
           _text(ml, sub_y, sub, 14, MUTED), _text(18, top + ph / 2, "ms (lower is better)", 14, MUTED, "middle",
                                                  f'transform="rotate(-90 18 {top + ph / 2:.0f})"')]
    for t in y_ticks:
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{sy(t):.1f}" y2="{sy(t):.1f}" stroke="{GRID}" '
                   'stroke-width="1"/>' + _text(ml - 8, sy(t) + 5, _tick(t), 15, MUTED, "end"))
    step = max(1, math.ceil((hi - lo + 1) / 8))
    out += [_text(sx(i), bottom + 24, mmdd[i], 15, MUTED, "middle") for i in range(lo, hi + 1, step)]
    marks: list[tuple[float, float, str]] = []
    for k, (name, vs) in enumerate(series):
        c, pts = TREND_COLORS[k % 8], [(i, v) for i, v in enumerate(vs) if v is not None]
        tip = f"{name}: " + " · ".join(f"{mmdd[i]} {_ms(v)} ms" for i, v in pts)
        g, run = [f'<g class="trend-series" data-provider="{esc(name)}"><title>{esc(tip)}</title>'], []
        for i, v in [*enumerate(vs), (len(vs), None)]:
            if v is not None:
                run.append(f"{sx(i):.1f},{sy(v):.1f}")
            elif run:  # a missing day breaks the line: gaps are shown honestly, never interpolated
                g += [f'<polyline points="{" ".join(run)}" fill="none" stroke="{c}" stroke-width="2.5" '
                      'stroke-linejoin="round" stroke-linecap="round"/>'] if len(run) > 1 else []
                run = []
        g += [_dot(sx(i), sy(v), 6 if n == 1 else 4.5, c, PANEL) for i, v in pts]
        marks += [(sx(i), sy(v), f"{_ms(v)} ms") for i, v in pts] if n == 1 else []
        out.append("".join(g) + "</g>")
    placed = _place_labels(marks, (ml + 4.0, top - 12.0, width - 4.0, bottom + 4.0), 15)
    out += [_text(x, y, m[2], 15, TEXT, anchor) for (x, y, anchor), m in zip(placed, marks)]
    return "".join(out) + "</svg>"

# --------------------------------------------------------------------------------------------- compare: page hooks
def butterfly_svg(dimensions: list[dict[str, Any]], name_a: str, name_b: str, width: int = 600) -> str:
    """``render_html`` hook: compare-JSON ``dimensions`` rows (``{key, a, b}``) -> the diverging butterfly."""
    rows = [r for r in dimensions or [] if isinstance(r, dict)]
    return render_butterfly_svg(*({"provider": n, "dimension_scores": {r.get("key"): r.get(k) for r in rows}}
                                  for n, k in ((name_a, "a"), (name_b, "b"))), width=width)

def dumbbell_svg(hubs: list[dict[str, Any]], name_a: str, name_b: str, width: int = 600) -> str:
    """``render_html`` hook: compare-JSON ``hubs`` rows (``{city, a_ms, b_ms}``) -> the per-city dumbbell."""
    rows = [r for r in hubs or [] if isinstance(r, dict) and r.get("city") not in (None, "")]
    return render_dumbbell_svg([str(r["city"]) for r in rows],
                               *({"provider": n, "hubs_ms": {str(r["city"]): r.get(k) for r in rows}}
                                 for n, k in ((name_a, "a_ms"), (name_b, "b_ms"))), width=width)

# --------------------------------------------------------------------------------------------- compare: OG card
def render_compare_og_svg(site_cfg: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any]) -> str:
    """Standalone 1200x630 Open Graph card for ``/og/compare/<a-vs-b>.svg`` (dark engineering-dashboard style)."""
    cfg = site_cfg if isinstance(site_cfg, dict) else {}
    brand = str(cfg.get("brand_name") or icons.BRAND_NAME)
    tagline = str(cfg.get("brand_tagline") or icons.BRAND_TAGLINE)
    pa, pb = _prov(prov_a), _prov(prov_b)
    a_name, b_name = _name(pa, "Provider A"), _name(pb, "Provider B")
    sa = _dim_scores(pa.get("dimension_scores") or pa.get("scores"))
    sb = _dim_scores(pb.get("dimension_scores") or pb.get("scores"))
    both = [d for d in DIM_ORDER if sa[d] is not None and sb[d] is not None]
    wins_a = sum(1 for d in both if sa[d] > sb[d])  # type: ignore[operator]
    wins_b = sum(1 for d in both if sb[d] > sa[d])  # type: ignore[operator]
    ties = len(both) - wins_a - wins_b
    summary = (f"{_short(a_name, 20)} leads {wins_a} of {len(both)} dimensions · {_short(b_name, 20)} leads {wins_b}"
               + (f" · {ties} tied" if ties else "") if both else "No overlapping dimension scores in this snapshot")
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{OG_W}" height="{OG_H}" viewBox="0 0 {OG_W} {OG_H}" '
           f'role="img" aria-label="{esc(f"{brand}: {a_name} vs {b_name}")}">'
           f"<title>{esc(f'{brand} · {tagline}: {a_name} vs {b_name}')}</title>"
           '<defs><linearGradient id="og-bg" x1="0" y1="0" x2="1" y2="1">'
           '<stop offset="0" stop-color="#0b1020"/><stop offset="1" stop-color="#111a2e"/></linearGradient></defs>'
           f'<rect width="{OG_W}" height="{OG_H}" fill="url(#og-bg)"/>']
    out += [f'<line x1="0" x2="{OG_W}" y1="{y}" y2="{y}" stroke="{GRID}" stroke-opacity="0.35"/>' for y in (160, 440)]
    out.append(f'<g transform="translate(64 50)">{icons.brand_logo_svg(60)}</g>'
               + _text(142, 88, brand, 42, TEXT, extra='font-weight="800"')
               + _text(142, 122, tagline, 22, MUTED)
               + _text(OG_W - 64, 96, "6-Dim Head-to-Head", 24, MUTED, "end"))
    for x0, p, name, color in ((64, pa, a_name, SERIES_A), (624, pb, b_name, SERIES_B)):
        total, p50 = _score(p.get("overall_score")), _num(p.get("global_hub_p50_ms"))
        scope = "Region" if str(p.get("rank_status")).startswith("paused") else "Global"
        out.append(f'<rect x="{x0}" y="184" width="512" height="232" rx="16" fill="{SURFACE}" stroke="{GRID}"/>'
                   f'<rect x="{x0}" y="184" width="512" height="6" rx="3" fill="{color}"/>'
                   + _text(x0 + 32, 238, _short(name, 24), 34, TEXT, extra='font-weight="700"')
                   + _text(x0 + 32, 344, _f1(total), 104, TEXT, extra='font-weight="800"')
                   + _text(x0 + 480, 344, "/ 100 · 6-Dim Score", 22, MUTED, "end")
                   + _text(x0 + 32, 394, f"{scope} P50 {_ms(p50)} ms", 26, MUTED))
    out.append(_text(600, 312, "VS", 30, MUTED, "middle", 'font-weight="700"'))
    col = (OG_W - 128) / len(DIM_ORDER)
    for i, dim in enumerate(DIM_ORDER):
        x = 64 + i * col + col / 2
        va, vb = sa[dim], sb[dim]
        lead = None if va is None or vb is None or va == vb else (SERIES_A if va > vb else SERIES_B)
        out.append(_text(x, 478, DIM_LABELS[dim], 18, MUTED, "middle")
                   + f'<circle cx="{x - 76:.1f}" cy="501" r="6" fill="{lead or CONNECTOR}"/>'
                   + _text(x + 6, 507, f"{_f1(va)} vs {_f1(vb)}", 18, TEXT, "middle"))
    out.append(_text(64, 560, summary, 24, TEXT)
               + f'<line x1="64" x2="{OG_W - 64}" y1="584" y2="584" stroke="{GRID}"/>'
               + _text(64, 612, str(cfg.get("site_origin") or ""), 20, MUTED)
               + _text(OG_W - 64, 612, "Independent third-party RPC benchmark", 20, MUTED, "end"))
    return "".join(out) + "</svg>"

# --------------------------------------------------------------------------------------------- Pareto scatter
def _first_num(row: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    """The first *present* key decides: an invalid value is rejected, never silently replaced by a fallback key."""
    for k in keys:
        if row.get(k) is not None:
            return _num(row[k])
    return None

def pareto_points(providers: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split rows into priced ``{name, x, y}`` points and latency-only unpriced points (first ID wins)."""
    priced: list[dict[str, Any]] = []
    unpriced: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in providers or []:
        if not isinstance(r, dict):
            continue
        name = _name(r, "")
        x = _first_num(r, ("x", "latency_ms", "global_hub_p50_ms"))
        if not name or name in seen or x is None:
            continue
        seen.add(name)
        y = _first_num(r, ("y", "cost_usd", "cost_usd_per_1m_cu"))
        (priced if y is not None else unpriced).append({"name": name, "x": x, "y": y})
    return priced, unpriced

def _place_labels(dots: list[tuple[float, float, str]], bounds: tuple[float, float, float, float],
                  fs: float) -> list[tuple[float, float, str]]:
    """Greedy collision avoidance: first of 6 candidate positions clear of placed labels, dots and the canvas edge."""
    placed: list[tuple[float, float, float, float]] = []
    dot_boxes = [(cx - 8, cy - 8, cx + 8, cy + 8) for cx, cy, _ in dots]

    def box(lx: float, ly: float, w: float, anchor: str) -> tuple[float, float, float, float]:
        x0 = lx - w if anchor == "end" else lx - w / 2 if anchor == "middle" else lx
        return x0, ly - fs * 0.8, x0 + w, ly + fs * 0.25
    def hits(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
        return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]

    out = []
    for cx, cy, text in dots:
        w = len(text) * fs * 0.56
        best = None
        cands = [(cx + 11, cy - 8, "start"), (cx + 11, cy + 20, "start"), (cx - 11, cy - 8, "end"),
                 (cx - 11, cy + 20, "end"), (cx, cy - 14, "middle"), (cx, cy + 30, "middle")]
        for k in range(1, 6):  # crowded cluster: stack labels further above / below, left / right
            step = k * (fs + 2)
            cands += [(cx + 11, cy - 8 - step, "start"), (cx - 11, cy - 8 - step, "end"),
                      (cx + 11, cy + 20 + step, "start"), (cx - 11, cy + 20 + step, "end")]
        for lx, ly, anchor in cands:
            b = box(lx, ly, w, anchor)
            inside = bounds[0] <= b[0] and b[2] <= bounds[2] and bounds[1] <= b[1] and b[3] <= bounds[3]
            if inside and not any(hits(b, o) for o in placed + dot_boxes):
                best = (lx, ly, anchor, b)
                break
        if best is None:  # crowded: stay inside the canvas on the side with room
            anchor = "end" if cx + 11 + w > bounds[2] else "start"
            lx = cx - 11 if anchor == "end" else cx + 11
            best = (lx, cy - 8, anchor, box(lx, cy - 8, w, anchor))
        placed.append(best[3])
        out.append(best[:3])
    return out

def render_pareto_svg(providers: list[dict[str, Any]], width: int = 760, height: int = 300) -> str:
    """Latency x cost scatter with the SSOT Pareto frontier; both axes grow with the data, nothing is clipped."""
    width, height = _size(width, 760, 320, 2400), _size(height, 300, 200, 1600)
    fs = 17  # viewBox units: still >= 11px when a 760-unit chart is squeezed to a 500px phone column
    priced, unpriced = pareto_points(providers)
    y_label = "Est. cost ($/1M CU)"
    head = _open(width, height, "pareto-svg", f"Pareto frontier: Global P50 latency (ms) vs {y_label}")
    if not priced and not unpriced:
        return head + _text(width / 2, height / 2, "No latency/cost pairs in this snapshot yet.", fs, MUTED,
                            "middle") + "</svg>"
    ml, mr, mt = 84, 22, 46
    mb = 62 + (42 if unpriced else 0)
    pw, ph = width - ml - mr, max(40, height - mt - mb)
    x_hi, x_ticks = _nice_axis(max(p["x"] for p in priced + unpriced) * 1.12)
    y_hi, y_ticks = _nice_axis(max((p["y"] for p in priced), default=0.0) * 1.15)

    def sx(x: float) -> float:
        return ml + pw * x / x_hi
    def sy(y: float) -> float:
        return mt + ph - ph * y / y_hi

    out = [head]
    for t in y_ticks:
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{sy(t):.1f}" y2="{sy(t):.1f}" stroke="{GRID}" stroke-width="1"/>'
                   + _text(ml - 8, sy(t) + 5, "$" + _tick(t), fs - 2, MUTED, "end"))
    for t in x_ticks:
        out.append(_text(sx(t), mt + ph + 22, _tick(t), fs - 2, MUTED, "middle"))
    out.append(_text(ml + pw / 2, mt + ph + 46, "Global P50 latency (ms, lower is better)", fs - 2, MUTED, "middle")
               + _text(18, mt + ph / 2, y_label, fs - 2, MUTED, "middle",
                       f'transform="rotate(-90 18 {mt + ph / 2:.0f})"'))
    by_name = {p["name"]: p for p in priced}
    front = [by_name[n] for n in scoring.compute_pareto_frontier(priced, x_key="x", y_key="y", id_key="name")]
    front_names = {p["name"] for p in front}
    if len(front) > 1:
        coords = " ".join(f"{sx(p['x']):.1f},{sy(p['y']):.1f}" for p in front)
        out.append(f'<polyline class="pareto-front-line" points="{coords}" fill="none" stroke="{PARETO_FRONT}" '
                   'stroke-width="2"/>')
    band_y = mt + ph + 84
    if unpriced:
        out.append(_text(ml - 8, band_y + 5, "Unpriced", fs - 2, MUTED, "end")
                   + f'<line x1="{ml}" x2="{ml + pw}" y1="{band_y}" y2="{band_y}" stroke="{GRID}" stroke-dasharray="4 4"/>')
    dots = [(sx(p["x"]), sy(p["y"]), "front" if p["name"] in front_names else "dominated", p)
            for p in sorted(priced, key=lambda p: (p["x"], p["y"], p["name"]))] + [
            (sx(p["x"]), float(band_y), "unpriced", p) for p in sorted(unpriced, key=lambda p: (p["x"], p["name"]))]
    labels = _place_labels([(cx, cy, _short(p["name"])) for cx, cy, _k, p in dots], (4.0, 4.0, width - 4.0, height - 4.0), fs)
    color = {"front": PARETO_FRONT, "dominated": PARETO_DOT, "unpriced": PARETO_UNPRICED}
    for (cx, cy, kind, p), (lx, ly, anchor) in zip(dots, labels):
        tip = (f"{p['name']}: P50 {_ms(p['x'])} ms · "
               + ("Unpriced (no verified list price)" if kind == "unpriced" else f"${_tick(p['y'])} /1M CU")
               + (" · Pareto-optimal" if kind == "front" else " · Dominated" if kind == "dominated" else ""))
        out.append(f'<g class="pareto-point" data-pareto="{kind}"><title>{esc(tip)}</title>'
                   + _dot(cx, cy, 7 if kind == "front" else 6, color[kind])
                   + _text(lx, ly, _short(p["name"]), fs, TEXT, anchor) + "</g>")
    names = {"front": "Pareto-optimal", "dominated": "Dominated", "unpriced": "Unpriced"}
    legend, lx = ['<g class="pareto-legend">'], float(ml)
    for k in ("front", "dominated", "unpriced"):
        if any(d[2] == k for d in dots):
            legend.append(f'<circle data-legend="{k}" cx="{lx + 6:.0f}" cy="20" r="6" fill="{color[k]}"/>'
                          + _text(lx + 18, 26, names[k], fs - 1))
            lx += 34 + len(names[k]) * (fs - 1) * 0.56
    return "".join(out) + "".join(legend) + "</g></svg>"
