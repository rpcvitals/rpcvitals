#!/usr/bin/env python3
"""Static HTML/SVG renderers: dashboard, Pareto SVG, compare / provider / chain / status / 404 pages, robots & sitemap (pure stdlib).

Brand comes from ``lb["site"]`` > ``config/site.json`` > defaults and docs links from ``config/providers*.json`` (NR-03); verify
commands ride in ``data-cmd`` (NR-06). Inline style/script are byte-exact ``assets`` pinned by the CSP hash, so no ``style=``.
Optional ``icons`` / ``charts`` modules win when they return ``<svg``; local fallbacks keep this module standalone.
"""

from __future__ import annotations

import datetime as _dt
import functools
import html
import importlib
import importlib.util
import inspect
import json
import math
import pathlib
import re
import types
from typing import Any, Callable
from urllib.parse import urlparse

try:
    import assets
    import render_ai as ai
except ImportError:  # package-style import
    from . import assets, render_ai as ai  # type: ignore[no-redef]
icons, charts = (importlib.import_module(m) if importlib.util.find_spec(m) else None for m in ("icons", "charts"))

import scoring  # noqa: E402  (collector/ is put on sys.path by render_ai)

ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DEFAULTS = {"brand_name": "RPCVitals", "tagline": "Core RPC Vitals", "site_origin": "https://rpcvitals.com",
                 "contact_email": "", "public_repo_url": "https://github.com/rpcvitals/rpcvitals"}
PRIMARY_NAV = [("/", "Leaderboard"), ("/compare/", "Compare"), ("/real-workload/", "Workloads"), ("/providers/", "Providers"),
               ("/pricing/", "Pricing"), ("/chains/", "Chains"), ("/methodology/", "Methodology")]
API_LINKS = [("/llms.txt", "llms.txt"), ("/llms-full.txt", "llms-full.txt"), ("/mcp", "Hosted MCP (/mcp)"),
             ("/api/citable.json", "Citable API"), ("/openapi.json", "OpenAPI"),
             ("/api/v1/leaderboard.json", "JSON API"), ("/api/v1/leaderboard.md", "Markdown API"), ("/api/v1/workloads.json", "Workloads API"),
             ("/api/v1/pricing.json", "Pricing API"), ("/api/v1/evidence/latest.jsonl", "Evidence JSONL"),
             (SITE_DEFAULTS["public_repo_url"], "GitHub")]
# Fixed-order dark-surface categorical steps (validated on #121826); slot 1/2 double as the A/B compare series.
DIM_COLORS = ("#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300")
SERIES_A, SERIES_B = DIM_COLORS[0], DIM_COLORS[1]
_DIM_KEYS = [k for k, _, _ in ai.DIMENSIONS]
PRESETS = [("balanced", "Balanced (Official)", {k: w for k, _, w in ai.DIMENSIONS}),
           ("value", "Cost-Optimized", dict(zip(_DIM_KEYS, (20, 10, 10, 10, 15, 35)))),
           ("low-latency", "Low-Latency Trading", dict(zip(_DIM_KEYS, (40, 25, 15, 10, 10, 0)))),
           ("archive", "Archive & Indexer", dict(zip(_DIM_KEYS, (10, 5, 15, 30, 25, 15))))]
LABELS = {"baseline_preview": "Baseline Preview", "live_multi_cloud": "Live Multi-Region",
          "demo_endpoint_not_production": "Docs demo endpoint (not production tier)",
          "no_keyless_public_endpoint": "Requires API key (no keyless public endpoint)"}
NOT_MEASURED, UNSUPPORTED = "Not measured yet", "Unsupported"

# Dark-surface categorical steps (blue = dominated, orange = Pareto-optimal, grey = unpriced); text never wears series color.
PARETO_DOT, PARETO_FRONT, PARETO_UNPRICED = "#3987e5", "#d95926", "#8a94a6"
SVG_SURFACE, SVG_GRID, SVG_TEXT, SVG_MUTED = "#121826", "#243047", "#c3c2b7", "#8fa1bd"
SVG_W, SVG_H, SVG_FONT = 960, 420, 16  # viewBox units; CSS scales to 100% width (min 700px => >= 11.6px text)
PLOT_MAX = 1e9  # anything larger is treated as a corrupt sample, never plotted
LABEL_MAX = 22
STATUS_CLASS = {**dict.fromkeys(("degraded", "warn", "warning", "lagging"), "cell-yellow"),
                **dict.fromkeys(("down", "offline", "stale", "error"), "cell-red"), **dict.fromkeys(ai.HEALTHY_STATUSES, "cell-green")}

def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)
def na(why: str = NOT_MEASURED) -> str:
    """Uniform empty cell: always ``-``; the tooltip tells "not measured yet" apart from "unsupported"."""
    return f"<span class='cell-na' title='{why}' aria-label='{why}'>-</span>"
NA = na()
NA_FOOTNOTE = (f"<p class='note na-key'><strong>-</strong> = {NOT_MEASURED} or {UNSUPPORTED} "
               "(hover or focus a dash for which one).</p>")
def _val(v: Any, unit: str = "", digits: int = 1) -> str:
    return NA if ai.num(v) is None else ai.fmt(v, unit, digits)
@functools.lru_cache(maxsize=1)
def _site_file() -> dict[str, Any]:
    try:
        data = json.loads((ROOT / "config" / "site.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}

def site_cfg(lb: dict[str, Any] | None = None) -> dict[str, str]:
    """Brand SSOT: non-empty ``lb["site"]`` strings win over ``config/site.json``, which wins over the defaults."""
    cfg = dict(SITE_DEFAULTS)
    for src in (_site_file(), (lb or {}).get("site") or {}):
        cfg.update({k: v.strip() for k, v in src.items() if isinstance(v, str) and v.strip()})
    cfg["site_origin"] = cfg["site_origin"].rstrip("/")
    cfg["contact_email"] = cfg["contact_email"] or "submit@" + (urlparse(cfg["site_origin"]).hostname or "localhost")
    return cfg

def _http(url: Any) -> bool:
    return isinstance(url, str) and url.lower().startswith(("https://", "http://"))

@functools.lru_cache(maxsize=4)
def _provider_urls(field: str) -> dict[str, str]:
    """``field`` URL per provider name / slug from the neutral provider config (never hardcoded here, NR-03)."""
    out: dict[str, str] = {}
    for path in sorted((ROOT / "config").glob("providers*.json")):
        try:
            provs = [p for p in json.loads(path.read_text(encoding="utf-8")).get("providers") or [] if isinstance(p, dict)]
        except (OSError, ValueError, AttributeError):
            continue
        for p in (p for p in provs if _http(p.get(field))):
            out.update({str(k).lower(): p[field] for k in (p.get("name"), p.get("slug")) if k and str(k).lower() not in out})
    return out
def _provider_docs() -> dict[str, str]:
    return _provider_urls("docs_url")
def _provider_pricing() -> dict[str, str]:
    return _provider_urls("pricing_url")

def _row_url(row: dict[str, Any], field: str, table: dict[str, str]) -> str | None:
    if _http(row.get(field)):
        return row[field]
    return table.get(str(row.get("provider") or "").lower()) or table.get(str(row.get("slug") or "").lower())
def docs_url(row: dict[str, Any]) -> str | None:
    return _row_url(row, "docs_url", _provider_docs())
def pricing_url(row: dict[str, Any]) -> str | None:
    return _row_url(row, "pricing_url", _provider_pricing())
def human(v: Any) -> str:
    s = str(v or "").strip()
    return LABELS.get(s) or (s.replace("_", " ").title() if "_" in s and " " not in s else s)

def fmt_ts(v: Any) -> str:
    """Unix seconds or ISO-8601 -> ``YYYY-MM-DD HH:MM:SS UTC``; anything else is shown verbatim."""
    n = ai.num(v)
    try:
        t = (_dt.datetime.fromtimestamp(n, _dt.timezone.utc) if n is not None
             else _dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00")))
    except (TypeError, ValueError, OverflowError, OSError):
        return str(v or "")
    return (t.astimezone(_dt.timezone.utc) if t.tzinfo else t).strftime("%Y-%m-%d %H:%M:%S UTC")

def _time(v: Any) -> str:
    return f'<time datetime="{esc(v)}">{esc(fmt_ts(v))}</time>' if v else NA
def provider_slug(row: dict[str, Any]) -> str:
    s = str(row.get("slug") or "")
    return s if re.fullmatch(r"[a-z0-9][a-z0-9-]*", s) else ai.slugify_provider(str(row.get("provider")))
def provider_path(row: dict[str, Any]) -> str:
    return f"/providers/{provider_slug(row)}/"
def chain_path(chain: str) -> str:
    return f"/chains/{ai.slugify_provider(chain)}/"
def chain_label(chain: str) -> str:
    c = str(chain)
    return c.upper() if len(c) <= 3 else c[:1].upper() + c[1:]
def all_chains(lb: dict[str, Any]) -> list[str]:
    return sorted(set(ai.workload_chains(lb)) | {str(c) for c in (lb.get("multichain_matrix") or {})})
def _chain_support(lb: dict[str, Any], prov: str, chain: str) -> bool | None:
    """True = measured working, False = unsupported, None = not measured yet."""
    cov = ((lb.get("real_workload") or {}).get("chain_coverage") or {}).get(prov) or {}
    if chain in cov:
        return bool(cov[chain])
    p50 = (lb.get("multichain_matrix") or {}).get(chain) or {}
    return (ai.num(p50.get(prov)) is not None) if prov in p50 else None
def _accepts_kw(fn: Callable[..., Any], kw: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kw in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
def _ext(mod: Any, name: str, fallback: Callable[..., str], *args: Any) -> str:
    fn = getattr(mod, name, None)
    try:
        out = fn(*args) if callable(fn) else None
    except (TypeError, ValueError, KeyError, AttributeError):  # signature drift in the optional module
        out = None
    return out if isinstance(out, str) and out.lstrip().startswith("<svg") else fallback(*args)
def _logo_svg() -> str:
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" aria-hidden="true" focusable="false">'
            '<rect x="1" y="1" width="30" height="30" rx="8" fill="#0f1522" stroke="#38bdf8" stroke-width="2"/>'
            '<polyline points="5,17 11,17 14,9 18,24 21,14 27,14" fill="none" stroke="#38bdf8" stroke-width="2.4" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>')
def render_favicon_svg() -> str:
    return _ext(icons, "favicon_svg", _logo_svg) + "\n"
def _mono_svg(name: str, rect: bool = False) -> str:
    ch = next((c for c in str(name) if c.isalnum()), "?").upper()
    shape = '<rect x="1" y="1" width="22" height="22" rx="6"' if rect else '<circle cx="12" cy="12" r="11"'
    return (f'<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">{shape} fill="#1a2336" stroke="#32476b"/>'
            f'<text x="12" y="16.5" text-anchor="middle" font-size="12" font-weight="700" fill="#cfe0f7">{esc(ch)}</text></svg>')
def _icon(name: str) -> str:
    return f"<span class='prov-icon' aria-hidden='true'>{_ext(icons, 'provider_badge_svg', _mono_svg, name)}</span>"
def _chain_icon(chain: str) -> str:
    return f"<span class='prov-icon' aria-hidden='true'>{_ext(icons, 'chain_badge_svg', lambda c: _mono_svg(c, True), chain)}</span>"
def heat_class(ms: float | int | None, green: float = 20, yellow: float = 80) -> str:
    n = ai.num(ms)
    return "cell-na" if n is None else ("cell-green" if n <= green else ("cell-yellow" if n <= yellow else "cell-red"))
def _dv(v: Any) -> str:
    n = ai.num(v)
    return f' data-v="{n:g}"' if n is not None else ' data-v=""'
def _verify_btn(cmd: str | None) -> str:
    if not cmd:
        return NA
    return (f'<button class="verify-btn" type="button" data-cmd="{html.escape(cmd, quote=True)}" onclick="copyCmd(this)" '
            'aria-expanded="false">Verify</button>')
def _usd(v: Any) -> str:
    return "-" if ai.num(v) is None else "$" + ai.fmt(v, digits=2)
def _sort_th(label: str, cls: str = "") -> str:
    c = f" class='{cls}'" if cls else ""
    return (f'<th{c} aria-sort="none"><button class="sort-btn" type="button">{label}'
            '<span class="sort-ind" aria-hidden="true"></span></button></th>')
def _filter(table_id: str, label: str) -> str:
    return (f'<input class="tbl-filter" type="search" aria-controls="{esc(table_id)}" aria-label="{esc(label)}" '
            f'placeholder="{esc(label)}" />')
def _table(head: list[str], rows: list[str], tid: str = "", attrs: str = "") -> str:
    ths = "".join(h if h.startswith("<th") else f"<th>{h}</th>" for h in head)
    ident = f" id='{tid}'" if tid else ""
    return ("<p class='scroll-hint' aria-hidden='true'>Swipe sideways for more columns &rarr;</p><div class='tbl-wrap' role='region' "
            f"tabindex='0' aria-label='Scrollable table'><table{ident}{attrs}><thead><tr>{ths}</tr></thead><tbody>{''.join(rows)}</tbody>"
            "</table></div>")
def _docs_link(row: dict[str, Any], label: str = "Docs") -> str:
    url = docs_url(row)
    if not url:
        return ""
    return (f"<a class='docs-link' href='{esc(url)}' rel='nofollow noopener noreferrer' target='_blank' "
            f"aria-label='{esc(row.get('provider'))} official docs (external)' "
            f"data-track-provider='{esc(provider_slug(row))}'>{esc(label)}</a>")
def _pricing_link(row: dict[str, Any], label: str = "Pricing") -> str:
    url = pricing_url(row)
    if not url:
        return ""
    return (f"<a class='docs-link pricing-link' href='{esc(url)}' rel='nofollow noopener noreferrer' target='_blank' "
            f"aria-label='{esc(row.get('provider'))} official pricing (external)' "
            f"data-track-provider='{esc(provider_slug(row))}'>{esc(label)}</a>")
def _tier_dims(lb: dict[str, Any] | None) -> list[tuple[str, str, int]]:
    """Tier-effective (key, label, weight%) dims; no snapshot => the published full-weight dims."""
    fn = getattr(ai, "tier_dimensions", None)
    return list(fn(lb)) if lb is not None and callable(fn) else list(ai.DIMENSIONS)
def _plot_num(v: Any) -> float | None:
    """Plottable coordinate: finite, non-negative and bounded (rejects NaN / +-Inf / negatives / 1e308)."""
    n = ai.num(v)
    return n if n is not None and 0.0 <= n <= PLOT_MAX else None

def pareto_points(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    priced, unpriced = [], []
    for r in rows:
        name = str(r.get("provider") or r.get("name") or "?")
        x = _plot_num(r.get("x") if r.get("x") is not None else r.get("global_hub_p50_ms"))
        if x is None:
            continue
        y_raw = (r.get("y") if r.get("y") is not None else
                 (r.get("effective_usd_per_1m_mix") if r.get("effective_usd_per_1m_mix") is not None else
                  (r.get("cost_usd_per_1m_cu") if r.get("has_paid_tier", True) else None)))
        y = _plot_num(y_raw)
        (priced if y is not None else unpriced).append({"name": name, "x": x, "y": y})
    return priced, unpriced

def pareto_front(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_name = {p["name"]: p for p in points}
    return [by_name[n] for n in scoring.compute_pareto_frontier(points, x_key="x", y_key="y", id_key="name")]

def _nice_axis(max_v: float, n: int = 4) -> tuple[float, list[float]]:
    """Round axis max up to a 1/2/2.5/5 x 10^k step so tick labels stay readable."""
    max_v = max_v if math.isfinite(max_v) and max_v > 0 else 1.0  # e.g. all-free tier: every cost is $0
    raw = max_v / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    hi = step * math.ceil(max_v / step - 1e-9)
    return hi, [step * i for i in range(int(round(hi / step)) + 1)]

def _tick(v: float) -> str:
    return ai.fmt(v, digits=2 if v < 10 else 0)
def _label_box(x: float, y: float, w: float, anchor: str) -> tuple[float, float, float, float]:
    x0 = x - w if anchor == "end" else x
    return x0, y - SVG_FONT * 0.8, x0 + w, y + SVG_FONT * 0.25
def _overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]

def _place_labels(dots: list[tuple[float, float, str]], bounds: tuple[float, float, float, float]) -> list[tuple[float, float, str]]:
    """Greedy collision avoidance: first of 6 candidate positions that hits no placed label, dot or the plot edge."""
    placed = [(cx - 7, cy - 7, cx + 7, cy + 7) for cx, cy, _ in dots]  # dots first, then each placed label
    out = []
    for cx, cy, text in dots:
        w = len(text) * SVG_FONT * 0.56
        cands = [(cx + 10, cy - 8, "start"), (cx + 10, cy + 20, "start"), (cx - 10, cy - 8, "end"),
                 (cx - 10, cy + 20, "end"), (cx, cy - 14, "middle"), (cx, cy + 28, "middle")]
        best = None
        for lx, ly, anchor in cands:
            box = _label_box(lx - (w / 2 if anchor == "middle" else 0), ly, w, "start" if anchor == "middle" else anchor)
            inside = bounds[0] <= box[0] and box[2] <= bounds[2] and bounds[1] <= box[1] and box[3] <= bounds[3]
            if inside and not any(_overlaps(box, b) for b in placed):
                best = (lx, ly, anchor, box)
                break
        if best is None:  # crowded: keep inside the canvas, prefer the side with room
            anchor = "end" if cx + 10 + w > bounds[2] else "start"
            lx = cx - 10 if anchor == "end" else cx + 10
            best = (lx, cy - 8, anchor, _label_box(lx, cy - 8, w, anchor))
        placed.append(best[3])
        out.append(best[:3])
    return out

def _short(name: str) -> str:
    return name if len(name) <= LABEL_MAX else name[: LABEL_MAX - 1] + "…"

def render_pareto_svg(providers: list[dict[str, Any]], width: int = SVG_W, height: int = SVG_H) -> str:
    """Responsive latency x cost scatter; axes grow with the data (+15% headroom) so no point is ever clipped."""
    pts, unpriced = pareto_points(providers)
    uses_mix = any(ai.num(r.get("effective_usd_per_1m_mix")) is not None for r in providers)
    y_label = "Effective cost ($/1M mix)" if uses_mix else "Est. cost ($/1M CU)"
    head = (f'<svg class="pareto-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
            f'preserveAspectRatio="xMidYMid meet" role="img" aria-label="Pareto frontier: Global P50 latency vs {esc(y_label)}">')
    if not pts and not unpriced:
        return (head + f'<text x="{width / 2:.0f}" y="{height / 2:.0f}" fill="{SVG_MUTED}" font-size="{SVG_FONT}" '
                'text-anchor="middle">No latency/cost pairs in this snapshot yet.</text></svg>')
    ml, mr, mt = 86, 24, 44
    mb = 64 + (40 if unpriced else 0)
    pw, ph = width - ml - mr, height - mt - mb
    x_hi, x_ticks = _nice_axis(max(p["x"] for p in pts + unpriced) * 1.15)
    y_hi, y_ticks = _nice_axis(max((p["y"] for p in pts), default=0.0) * 1.15)
    sx: Callable[[float], float] = lambda x: ml + pw * x / x_hi  # noqa: E731
    sy: Callable[[float], float] = lambda y: mt + ph - ph * y / y_hi  # noqa: E731
    font = f'font-size="{SVG_FONT}"'
    out = [head, f"<title>Pareto frontier: Global P50 (ms) vs {esc(y_label)}</title>"]
    for t in y_ticks:
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{sy(t):.1f}" y2="{sy(t):.1f}" stroke="{SVG_GRID}" stroke-width="1"/>'
                   f'<text x="{ml - 8}" y="{sy(t) + 5:.1f}" fill="{SVG_MUTED}" {font} text-anchor="end">{esc(_usd(t))}</text>')
    for t in x_ticks:
        out.append(f'<text x="{sx(t):.1f}" y="{mt + ph + 22}" fill="{SVG_MUTED}" {font} text-anchor="middle">{esc(_tick(t))}</text>')
    out.append(f'<text x="{ml + pw / 2:.0f}" y="{mt + ph + 46}" fill="{SVG_MUTED}" {font} text-anchor="middle">'
               'Global P50 latency (ms, lower is better)</text>'
               f'<text x="18" y="{mt + ph / 2:.0f}" fill="{SVG_MUTED}" {font} text-anchor="middle" '
               f'transform="rotate(-90 18 {mt + ph / 2:.0f})">{esc(y_label)}</text>')
    front = pareto_front(pts)
    front_names = {p["name"] for p in front}
    if len(front) > 1:
        coords = " ".join(f"{sx(p['x']):.1f},{sy(p['y']):.1f}" for p in front)
        out.append(f'<polyline class="pareto-front-line" points="{coords}" fill="none" stroke="{PARETO_FRONT}" stroke-width="2"/>')
    band_y = mt + ph + 82
    if unpriced:
        out.append(f'<text x="{ml - 8}" y="{band_y + 5}" fill="{SVG_MUTED}" {font} text-anchor="end">Unpriced</text>'
                   f'<line x1="{ml}" x2="{ml + pw}" y1="{band_y}" y2="{band_y}" stroke="{SVG_GRID}" stroke-dasharray="4 4"/>')
    dots: list[tuple[float, float, str, str, dict[str, Any]]] = []
    for p in sorted(pts, key=lambda p: (p["x"], p["y"], p["name"])):
        dots.append((sx(p["x"]), sy(p["y"]), "front" if p["name"] in front_names else "dominated", p["name"], p))
    for p in sorted(unpriced, key=lambda p: (p["x"], p["name"])):
        dots.append((sx(p["x"]), band_y, "unpriced", p["name"], p))
    labels = _place_labels([(cx, cy, _short(n)) for cx, cy, _, n, _ in dots], (4.0, 4.0, width - 4.0, height - 4.0))
    color = {"front": PARETO_FRONT, "dominated": PARETO_DOT, "unpriced": PARETO_UNPRICED}
    for (cx, cy, kind, name, p), (lx, ly, anchor) in zip(dots, labels):
        tip = (f"{name}: P50 {ai.fmt(p['x'], ' ms')} · "
               + ("Unpriced (no verified list price)" if kind == "unpriced" else _usd(p["y"]) + (" /1M mix" if uses_mix else " /1M CU"))
               + (" · Pareto-optimal" if kind == "front" else ""))
        out.append(
            f'<g class="pareto-point" data-pareto="{kind}">'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{7 if kind == "front" else 6}" fill="{color[kind]}" '
            f'stroke="{SVG_SURFACE}" stroke-width="2"><title>{esc(tip)}</title></circle>'
            f'<text x="{lx:.1f}" y="{ly:.1f}" fill="{SVG_TEXT}" {font} text-anchor="{anchor}">{esc(_short(name))}</text></g>'
        )
    present = [k for k in ("front", "dominated", "unpriced") if any(d[2] == k for d in dots)]
    names = {"front": "Pareto-optimal", "dominated": "Dominated", "unpriced": "Unpriced"}
    legend, lx = ['<g class="pareto-legend">'], float(ml)
    for k in present:
        legend.append(f'<circle data-legend="{k}" cx="{lx + 6:.0f}" cy="20" r="6" fill="{color[k]}"/>'
                      f'<text x="{lx + 18:.0f}" y="26" fill="{SVG_TEXT}" {font}>{names[k]}</text>')
        lx += 30 + len(names[k]) * SVG_FONT * 0.56
    out.append("".join(legend) + "</g></svg>")
    return "".join(out)

def _stack_svg(scores: dict[str, Any], lb: dict[str, Any] | None = None) -> str:
    """Stacked bar over the tier's weighted dims (0%-weight dims skipped, weights renormalised to a 100-wide bar)."""
    segs, x, dims = ['<rect width="100" height="8" rx="2" fill="#1a2336"/>'], 0.0, _tier_dims(lb)
    total = sum(w for _, _, w in dims if w > 0) or 100
    for (k, label, w), color in zip(dims, DIM_COLORS):
        s = ai.num(scores.get(k))
        if w <= 0:
            continue
        width = 0.0 if s is None else max(0.0, min(s, 100.0)) * w / total
        if width > 0:
            segs.append(f'<rect x="{x:.2f}" y="0" width="{max(width - 1, 0.5):.2f}" height="8" rx="1.5" fill="{color}">'
                        f'<title>{esc(label)}: {ai.fmt(s)} x {w}%</title></rect>')
            x += width
    return ('<svg class="stack-svg" viewBox="0 0 100 8" preserveAspectRatio="none" role="img" '
            f'aria-label="{sum(1 for d in dims if d[2] > 0)}-dim weighted contribution to the composite score">{"".join(segs)}</svg>')

def _pair_bars_svg(label: str, ka: str, kb: str, cls: str, hi: float | None, unit: str, rows: list[dict[str, Any]], na_: str,
                   nb: str) -> str:
    """Local fallback: paired A/B bars on one shared axis. The optional ``charts`` module draws the butterfly / dumbbell."""
    vals = [v for r in rows for v in (_plot_num(r.get(ka)), _plot_num(r.get(kb))) if v is not None]
    hi = hi or _nice_axis(max(vals, default=0.0) * 1.1)[0]
    out = [f'<svg class="chart-svg {cls}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 {16 + 34 * len(rows)}" role="img" '
           f'aria-label="{esc(na_)} vs {esc(nb)}"><title>{esc(na_)} vs {esc(nb)}</title>']
    for i, r in enumerate(rows):
        y = 8 + i * 34
        out.append(f'<text x="150" y="{y + 18}" fill="{SVG_TEXT}" font-size="12" text-anchor="end">{esc(_short(str(r.get(label))))}</text>')
        for j, (k, color, name) in enumerate(((ka, SERIES_A, na_), (kb, SERIES_B, nb))):
            v = _plot_num(r.get(k))
            w, txt = (0.0, f"- ({NOT_MEASURED})") if v is None else (480 * min(v, hi) / hi, ai.fmt(v, unit))
            out.append(f'<rect x="160" y="{y + 2 + j * 14}" width="{w:.1f}" height="12" rx="3" fill="{color}"><title>{esc(name)}: '
                       f'{txt}</title></rect><text x="{166 + w:.1f}" y="{y + 12 + j * 14}" fill="{SVG_MUTED}" font-size="11">{txt}</text>')
    return "".join(out) + "</svg>"

def _delta(d: Any, empty: str = NA) -> str:
    n = ai.num(d)
    return empty if n is None else ("+" if n > 0 else "") + ai.fmt(n, " ms")

def render_compare_og_svg(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any]) -> str:
    cfg, txt = site_cfg(lb), '<text x="{}" y="{}" fill="{}" font-size="{}" text-anchor="{}" font-family="sans-serif">{}</text>'
    rows = [(60, 90, "#38bdf8", 36, "start", cfg["brand_name"]), (60, 380, SVG_MUTED, 40, "start", "vs"),
            (60, 580, SVG_MUTED, 28, "start", f"6-Dim Score · {cfg['tagline']}")]
    for y, r, color in zip((300, 460), ai.canonical_pair(prov_a, prov_b), (SERIES_A, SERIES_B)):
        rows += [(60, y, "#e6edf7", 64, "start", _short(str(r.get("provider")))), (1140, y, color, 72, "end", ai.fmt(ai.provider_score(r)))]
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" height="630"><rect width="1200" '
            'height="630" fill="#0b0f17"/>' + "".join(txt.format(x, y, c, s, a, esc(t)) for x, y, c, s, a, t in rows) + "</svg>\n")

def _topbar(lb: dict[str, Any], cfg: dict[str, str], current: str) -> str:
    on, n = ai.online_probes(lb), len(ai.hubs_of(lb)) or 8
    paid = ai.is_paid(lb.get("tier"))
    items = [(("/paid/" if paid and h == "/compare/" else h), t) for h, t in PRIMARY_NAV] + [("/status/", f"Probes ({on}/{n})")]
    nav = "".join(f'<a href="{h}"{" aria-current=" + chr(34) + "page" + chr(34) if h == current else ""}>{esc(t)}</a>'
                  for h, t in items)
    api = "".join(f'<li><a href="{h}">{esc(t)}</a></li>' for h, t in API_LINKS)
    return (f'    <header class="topbar"><a class="brand" href="/" aria-label="{esc(cfg["brand_name"])} home">'
            f'{_ext(icons, "brand_logo_svg", _logo_svg, 24)}<span>{esc(cfg["brand_name"])}</span></a>'
            f'<nav class="primary-nav" aria-label="Primary">{nav}</nav>'
            '<details class="api-menu"><summary aria-label="API and AI endpoints" aria-expanded="false">API / AI &#9662;</summary>'
            f'<ul class="api-list">{api}</ul></details></header>')

def _status_pill(lb: dict[str, Any]) -> str:
    on, n = ai.online_probes(lb), len(ai.hubs_of(lb)) or 8
    segs = [f'<span class="pill-seg">{on}/{n} Hubs Online</span>', '<span class="pill-seg">Details &rarr;</span>']
    if ai.is_baseline_preview(lb):
        head = ['<span class="pill-seg">BASELINE PREVIEW</span>', '<span class="pill-seg">Single-Vantage</span>']
        return (f'    <a class="status-pill" href="/status/" title="Single-Vantage Baseline Preview (not live {n}-city '
                'multi-region cloud): numbers come from one vantage point."><span class="pill-dot" aria-hidden="true"></span>'
                + "".join(head + segs) + "</a>")
    mode_lbl = ("SINGLE-HUB" if on == 1 else ("MULTI-HUB" if 1 < on < n else human(ai.collection_mode(lb)).upper()))
    head = ['<span class="pill-seg">LIVE</span>', f'<span class="pill-seg">{esc(mode_lbl)}</span>']
    return ('    <a class="status-pill live" href="/status/" title="Live third-party probe collection">'
            '<span class="pill-dot" aria-hidden="true"></span>' + "".join(head + segs) + "</a>")

def _footer(cfg: dict[str, str]) -> str:
    dock = "".join(f'<a href="{h}">{esc(t)}</a>' for h, t in API_LINKS)
    repo, mail = esc(cfg["public_repo_url"]), esc(cfg["contact_email"])
    stew_fn = getattr(ai, "stewardship_text", None)
    stew = str(stew_fn(cfg) or "").strip() if callable(stew_fn) else ""
    stew = "" if "sponsorship" in stew.lower() else stew
    return (f"<footer><nav class='dev-dock' aria-label='Developer Dock'><strong>Developer Dock</strong>{dock}</nav>"
            f"<p><strong>Neutrality &amp; Disclosure</strong> &middot; Methodology &amp; Transparency Disclosure: {esc(ai.DISCLOSURE)}"
            f' Open-source and reproducible: scoring code, provider config and redacted evidence live at <a href="{repo}" rel="me noopener">'
            f'{repo}</a>; corrections are welcome via <a href="{repo}/pulls" rel="noopener">pull request</a>, and Paid-tier '
            f'test keys go privately to <a href="mailto:{mail}">{mail}</a> (never in a public PR).{" " + esc(stew) if stew else ""}</p>'
            f"<p>{esc(cfg['brand_name'])} &middot; {esc(cfg['tagline'])} &middot; <a href=\"/methodology/\">Methodology</a>"
            " &middot; <a href=\"/real-workload/\">Real-Workload</a> &middot; Probe fleet: <a href=\"/status/\">/status/</a>"
            f" &middot; machine-readable digest: <a href=\"/llms.txt\">/llms.txt</a>{ai.footer_doi_html(cfg)}</p></footer>")

def _page(title: str, description: str, canonical: str, body: str, json_ld: dict[str, Any] | None = None,
          noindex: bool = False, *, lb: dict[str, Any] | None = None, og_image: str | None = None, current: str = "", extra_css: str = "", extra_js: str = "") -> str:
    lb = lb or {}
    cfg, t, d = site_cfg(lb), esc(title), esc(description)
    url = esc(cfg["site_origin"] + canonical)
    og_url = (cfg["site_origin"] + og_image) if (og_image and og_image.startswith("/")) else og_image
    org_url = f"https://github.com/{cfg.get('public_org', 'rpcvitals')}"
    meta = [f'<meta name="description" content="{d}" />',
            '<meta name="robots" content="noindex" />' if noindex else f'<link rel="canonical" href="{url}" />',
            f'<link rel="icon" type="image/svg+xml" href="/favicon.svg" /><link rel="me" href="{esc(org_url)}" /><link rel="me" href="{esc(cfg["public_repo_url"])}" />',
            f'<meta property="og:site_name" content="{esc(cfg["brand_name"])}" />', f'<meta property="og:title" content="{t}" />',
            f'<meta property="og:description" content="{d}" />', '<meta property="og:type" content="website" />',
            f'<meta property="og:url" content="{url}" />']
    if og_url:
        mime = "image/svg+xml" if og_url.endswith(".svg") else "image/png"
        meta += [f'<meta property="og:image" content="{esc(og_url)}" />',
                 '<meta property="og:image:width" content="1200" />',
                 '<meta property="og:image:height" content="630" />',
                 f'<meta property="og:image:type" content="{mime}" />',
                 f'<meta property="og:image:alt" content="{t}" />',
                 f'<meta name="twitter:image" content="{esc(og_url)}" />']
    meta += [f'<meta name="twitter:card" content="{"summary_large_image" if og_url else "summary"}" />',
             f'<meta name="twitter:title" content="{t}" />', f'<meta name="twitter:description" content="{d}" />']
    if json_ld:
        raw = json.dumps(json_ld, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        meta.append(f'<script type="application/ld+json">{raw}</script>')
    head = "\n  ".join(meta)
    spec = "" if noindex else f'  <script type="speculationrules">{assets.SPECULATION_RULES}</script>\n'
    return (f'<!DOCTYPE html>\n<html lang="en">\n<head>\n  <meta charset="utf-8" />\n'
            f'  <meta name="viewport" content="width=device-width, initial-scale=1" />\n  <title>{t}</title>\n  {head}\n'
            f'  <style>{assets.SITE_CSS}{extra_css}</style>\n</head>\n<body>\n  <div class="wrap">\n{_topbar(lb, cfg, current)}\n'
            f"{_status_pill(lb)}\n{body}\n    {_footer(cfg)}\n  </div>\n{spec}  <script>{assets.SITE_JS}{extra_js}</script>\n</body>\n</html>\n")

def _header(title: str, meta: str) -> str:
    return f'    <div class="page-head"><div><h1>{esc(title)}</h1><div class="meta">{meta}</div></div></div>'
def _ld_page(lb: dict[str, Any], name: str, path: str, desc: str, trail: list[tuple[str, str]],
             extra: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    o = (cfg := site_cfg(lb))["site_origin"]
    crumbs = [{"@type": "ListItem", "position": i, "name": n, "item": o + p} for i, (n, p) in enumerate(trail, 1)]
    page = {"@type": "WebPage", "name": name, "url": o + path, "description": desc,
            "isPartOf": {"@type": "WebSite", "@id": o + "/#website", "name": cfg["brand_name"], "url": o + "/"}}
    return {"@context": "https://schema.org", "@graph": [page, {"@type": "BreadcrumbList", "itemListElement": crumbs}, *extra]}
def _snap(lb: dict[str, Any]) -> str:
    return f"Snapshot: {_time(lb.get('snapshot_timestamp_utc'))}"
def _section(title: str, *parts: str, attrs: str = "") -> str:
    return f"<section{attrs}><h2>{title}</h2>{''.join(parts)}</section>"
def _compare_href(lb: dict[str, Any], row: dict[str, Any]) -> str:
    rival = next((r for r in lb.get("providers") or [] if r.get("provider") != row.get("provider")), None)
    if rival is None:
        return ""
    slug = ai.compare_slug(str(row.get("provider")), str(rival.get("provider")))
    return f'<a href="{esc(ai.compare_html_path(lb.get("tier"), slug))}">vs {esc(rival.get("provider"))}</a>'

def _score_pop(lb: dict[str, Any], r: dict[str, Any]) -> str:
    dims, m = r.get("scores") or {}, ai.provider_meta(lb, r)
    rows = "".join(f"<dt>{esc(label)} ({w}%)</dt><dd>{ai.fmt(dims.get(k)) if w else 'N/A (Paid only)'}</dd>"
                   for k, label, w in _tier_dims(lb))
    rows += (f"<dt>Coverage</dt><dd>{ai.fmt(m['coverage_pct'], '%')}</dd><dt>Rank status</dt><dd>{esc(m['rank_status'])}</dd>"
             f"<dt>Provisional</dt><dd>{'yes' if m['provisional'] else 'no'}</dd><dt>Score range</dt><dd>{esc(ai.score_range(m))}"
             f"</dd><dt>Sample N</dt><dd>{ai.fmt(m['sample_n'])} / {len(ai.hubs_of(lb)) or 8} hubs</dd>")
    return (f"<details class='score-pop'><summary>{ai.fmt(ai.provider_score(r))}</summary>"
            f"<div class='pop' role='tooltip'><dl>{rows}</dl></div></details>")

def _rank_badge(m: dict[str, Any]) -> str:
    return f"<span class='rank-badge{' top' if m['rank'] == 1 else ''}'>{esc(ai.rank_label(m))}</span>"
def _prov_cell(lb: dict[str, Any], r: dict[str, Any], link: bool = True) -> str:
    m, name = ai.provider_meta(lb, r), str(r.get("provider"))
    strong = f"<strong>{esc(name)}</strong>"
    strong = f"<a href='{esc(provider_path(r))}'>{strong}</a>" if link else strong
    badge = f"<span class='badge'>{esc(m['rank_status'])}</span>" if m["provisional"] else ""
    return f"<div class='prov'>{_rank_badge(m)}{_icon(name)}{strong}{badge}{_docs_link(r)}{_pricing_link(r)}</div>"

def _toolbar(lb: dict[str, Any], tid: str) -> str:
    opts = "".join(f"<option value='{esc(c)}'>{esc(chain_label(c))}</option>" for c in all_chains(lb))
    tier_w = {k: w for k, _, w in _tier_dims(lb)}  # Public tier: Balanced (Official) carries efficiency_value = 0
    btns = "".join(f'<button class="preset-btn" type="button" data-preset="{k}" '
                   f'data-weights="{esc(json.dumps(tier_w if k == "balanced" else w))}" '
                   f'aria-pressed="{"true" if k == "balanced" else "false"}">{esc(label)}</button>' for k, label, w in PRESETS)
    return (f"<div class='toolbar' data-target='{tid}' role='group' aria-label='Preview controls'>"
            f"<label class='meta' for='chain-{tid}'>Chain</label><select id='chain-{tid}' class='chain-select'>"
            f"<option value='all'>All chains</option>{opts}</select><span class='meta'>Weights</span>{btns}"
            "<p class='note preset-note'>Preview only &mdash; official ranking unchanged. Presets re-weight the published "
            "6-dim scores in your browser and the chain filter hides providers without that chain.</p></div>")

def _pm() -> Any:
    try:
        import render_pricing_page as m
        return m
    except ImportError:
        return None
def _main_table(lb: dict[str, Any], anchor: bool) -> str:
    n, tier, paid, pm = len(ai.hubs_of(lb)), esc(lb.get("tier", "public")), ai.is_paid(lb.get("tier")), _pm()
    m_hubs = ai.measured_hubs_of(lb)
    m = len(m_hubs)
    hub_col = "Latency P50" if m == 0 else (f"1/{n}-Hub ({m_hubs[0]}) P50" if m == 1 else (f"{m}/{n}-Hub Avg / P50" if m < n else f"{n}-Hub Avg / P50"))
    base, tid, trs = "/paid/compare/" if paid else "/compare/", f"lb-{tier}", []
    for i, r in enumerate(lb.get("providers") or [], 1):
        m_meta, name, dims = ai.provider_meta(lb, r), str(r.get("provider")), r.get("scores") or {}
        dj = json.dumps({k: ai.num(dims.get(k)) for k in _DIM_KEYS if ai.num(dims.get(k)) is not None})
        chains = " ".join(c for c in all_chains(lb) if _chain_support(lb, name, c))
        c, f, rel = (f"<td{_dv(v)}>{_val(v, u, dg)}</td>" for v, u, dg in (
            (m_meta["coverage_pct"], "%", 1), (r.get("total_data_freshness_ms"), " ms", 1), (r.get("reliability_pct"), "%", 2)))
        lat_cell = (_val(r.get("global_hub_p50_ms"), " ms") if m <= 1
                    else f"{_val(r.get('global_hub_avg_ms'))} / {_val(r.get('global_hub_p50_ms'), ' ms')}")
        mix_cell = pm.paid_mix_cell(r) if pm and hasattr(pm, "paid_mix_cell") else f"<td data-v=''>{NA}</td>"
        trs.append(
            f"<tr data-q=\"{esc(name)}\" data-rank=\"{i}\" data-dims=\"{esc(dj)}\" data-chains=\"{esc(chains)}\">"
            f"<td{_dv(m_meta['rank'])}>{_prov_cell(lb, r, link=not paid)}</td><td{_dv(ai.provider_score(r))}><span class='score-cell'>"
            f"{_stack_svg(dims, lb)}{_score_pop(lb, r)}<span class='pv' hidden></span></span></td>{mix_cell}{c}"
            f"<td{_dv(r.get('global_hub_p50_ms' if m <= 1 else 'global_hub_avg_ms'))}>{lat_cell}</td>"
            f"{f}{rel}<td class='l'>{_verify_btn(r.get('verify_curl'))}</td><td class='l'><label class='pick'><input type='checkbox' "
            f"class='compare-pick' data-slug='{esc(ai.slugify_provider(name))}' data-name='{esc(name)}' data-base='{base}' "
            f"aria-label='Select {esc(name)} to compare' />Pick</label> {_compare_href(lb, r)}</td></tr>")
    weights = ", ".join(f"{label} {w}%" for _, label, w in _tier_dims(lb))
    head = [_sort_th("Provider", "l"), _sort_th("6-Dim Score"), _sort_th("Paid $/1M Mix"), _sort_th("Coverage"), _sort_th(hub_col),
            _sort_th("Total Data Freshness"), _sort_th("Reliability"), "<th class='l'>Self-Verify</th>", "<th class='l'>Compare</th>"]
    return _section("1. 6-Dim Composite Leaderboard",
                    f"<p class='note'>Weights: {esc(weights)}. Hover, tap or focus a score for its 6-dim breakdown (bar segments "
                    "use the same order); click a column header to sort; tick two providers to compare them. Rows below "
                    f"{int(scoring.MIN_RANK_COVERAGE * 100)}% measured coverage are provisional and unranked.</p>",
                    _toolbar(lb, tid), _filter(tid, "Filter providers"), _table(head, trs, tid), NA_FOOTNOTE,
                    attrs=" id='compare'" if anchor else "")

def _kpis(lb: dict[str, Any]) -> str:
    rows, pm = lb.get("providers") or [], _pm()
    pool = [r for r in rows if not ai.provider_meta(lb, r)["provisional"]] or rows
    out = [_card("Lowest Paid $/1M Mix", *pm.lowest_paid_mix_kpi(lb))] if pm and hasattr(pm, "lowest_paid_mix_kpi") else []
    for label, fn, sign, unit in (("Fastest Global P50", lambda r: r.get("global_hub_p50_ms"), 1, " ms"),
                                  ("Freshest Block Data", lambda r: r.get("total_data_freshness_ms"), 1, " ms"),
                                  ("Top Core Vitals", ai.provider_score, -1, " / 100")):
        cand = [(sign * ai.num(fn(r)), i, r) for i, r in enumerate(pool) if ai.num(fn(r)) is not None]
        best = min(cand, key=lambda c: c[:2]) if cand else None
        val, sub = (ai.fmt(sign * best[0], unit), _icon(str(best[2].get("provider"))) + esc(best[2].get("provider"))) \
            if best else (NA, NOT_MEASURED)
        out.append(_card(label, val, sub))
    return "    <div class='kpis'>" + "".join(out) + "</div>"

def _card(head: str, value: str, sub: str) -> str:
    return f"<div class='kpi'><div class='kpi-label'>{head}</div><div class='kpi-value'>{value}</div><div class='kpi-sub'>{sub}</div></div>"

def _excluded_section(lb: dict[str, Any]) -> str:
    rows = ai.excluded_providers(lb)
    trs = []
    for e in rows:
        links = " ".join(x for x in (_docs_link(e), _pricing_link(e)) if x) or NA
        trs.append(f"<tr><td><strong>{esc(e['provider'])}</strong></td><td class='l'>{esc(human(e['kind_label']))}</td>"
                   f"<td class='l'>{esc(human(e['reason'])) or NA}</td><td class='l'>{links}</td></tr>")
    return _section("Not Ranked (Excluded From This Tier)", "<p class='note'>No keyless public endpoint, documentation demo "
                    "endpoint or keyed-only access: listed for transparency, never scored or ranked.</p>",
                    _table(["Provider", "<th class='l'>Endpoint</th>", "<th class='l'>Reason</th>", "<th class='l'>Links</th>"], trs),
                    attrs=" class='excluded'") if rows else ""

def _heatmap(lb: dict[str, Any]) -> str:
    rows, hubs, tid = lb.get("providers") or [], ai.hubs_of(lb), f"heat-{esc(lb.get('tier', 'public'))}"
    trs = [f"<tr><td><strong>{esc(city)}</strong></td>"
           + "".join(f"<td class='{heat_class(v)}'{_dv(v)}>{_val(v, ' ms')}</td>" for v in ((r.get("hubs_ms") or {}).get(city) for r in rows))
           + "</tr>" for city in hubs]
    return _section(f"3. {len(hubs)}-Hub Regional Latency Heatmap (Real POST ms: Green &le;20ms, Yellow &le;80ms, Red &gt;80ms)",
                    _filter(tid, "Filter provider columns"),
                    _table([_sort_th("Hub City")] + [_sort_th(esc(r.get("provider"))) for r in rows], trs, tid, " data-filter='cols'"))

def _support_cell(v: bool | None) -> str:
    return "<td class='cell-green'>yes</td>" if v else f"<td>{na(UNSUPPORTED if v is False else NOT_MEASURED)}</td>"

def _workload_section(lb: dict[str, Any], anchor: bool) -> str:
    provs, attrs = ai.workload_providers(lb), " class='real-workload'" + (" id='workloads'" if anchor else "")
    title = "4. Real-Workload Track (Deep Archive + eth_getLogs 1M-Block Backfill + Multi-Chain Coverage)"
    if not provs:
        return _section(title, "<p class='empty'>No Real-Workload samples in this snapshot yet. Deep Archive success, eth_getLogs "
                        "span and estimated 1M-block backfill bills appear here once the 15-minute workload probes report.</p>",
                        attrs=attrs)
    cols = [("success_pct", "%"), ("oldest_block", ""), ("max_block_span", ""), ("backfill_1m_seconds", " s")]
    trs = []
    for p in provs:
        w = ai.workload_for(lb, p)
        usd = NA if ai.num(w.get("backfill_1m_usd")) is None else _usd(w.get("backfill_1m_usd"))
        trs.append(f"<tr><td><strong>{esc(p)}</strong></td>" + "".join(f"<td{_dv(w.get(k))}>{_val(w.get(k), u)}</td>" for k, u in cols)
                   + f"<td{_dv(w.get('backfill_1m_usd'))}>{usd}</td></tr>")
    head = [_sort_th(h) for h in ("Provider", "Deep Archive Success", "Oldest Block OK", "getLogs Max Span",
                                  "1M-Block Backfill estimated (lower-bound)", "Backfill Bill estimated (lower-bound)")]
    parts = [f"<p class='note'>{esc(ai.ESTIMATE_NOTE)}</p>", _table(head, trs)]
    chains = ai.workload_chains(lb)
    if chains:
        rows = [f"<tr><td><strong>{esc(p)}</strong></td>{''.join(_support_cell(_chain_support(lb, p, c)) for c in chains)}</tr>"
                for p in provs]
        parts += ["<h3>Multi-Chain Coverage Matrix</h3>",
                  _table(["Provider"] + [f"<a class='chain-th' href='{esc(chain_path(c))}'>{_chain_icon(c)}{esc(chain_label(c))}</a>"
                                         for c in chains], rows)]
    return _section(title, *parts, NA_FOOTNOTE, attrs=attrs)

def _pareto_section(lb: dict[str, Any]) -> str:
    rows = lb.get("providers") or []
    has_priced = any(r.get("is_pareto_optimal") is not None for r in rows) or ai.is_paid(lb.get("tier"))
    note = ("<p class='note'>Lower-left is better: measured P50 latency vs verified published effective $/1M requests. "
            "Pareto-optimal points are not beaten on both latency and price by any other provider; quote-only and community "
            "public-only endpoints are shown as Unpriced. <a href=\"/pricing/\">Full pricing &amp; TCO &rarr;</a></p>"
            f"<div class='chart-wrap'>{render_pareto_svg(rows)}</div>") if has_priced else (
        "<p class='note pareto-public-note'>No verified paid list prices in this snapshot. <a href=\"/pricing/\">Compare published "
        "effective $/1M requests, CU math &amp; full TCO across all providers &rarr;</a></p>")
    return _section("5. Latency &times; Cost Pareto Frontier", note, attrs=" class='pareto'")

def _race_section(lb: dict[str, Any]) -> str:
    samples, provs = ai.race_providers(lb)
    vfn = getattr(ai, "freshness_vantage_label", None)
    vantage = str(vfn(lb) or "").strip() if callable(vfn) else ""
    title = f"6. Live Head Freshness Race ({esc(vantage) + ', ' if vantage else ''}&Delta; vs first-seen)"
    if not samples or not provs:
        return _section(title, "<p class='empty'>No live freshness race samples in this snapshot yet.</p>")
    trs = []
    for s in samples:
        d = s.get("deltas_ms") or {}
        tds = "".join(f"<td class='{heat_class(d.get(p))}'{_dv(d.get(p))}>+{ai.fmt(d[p], ' ms')}</td>" if ai.num(d.get(p)) is not None
                      else f"<td data-v=''>{NA}</td>" for p in provs)
        trs.append(f"<tr><td{_dv(s.get('block'))}>#{esc(s.get('block'))}</td><td class='l'>{esc(s.get('leader')) or NA}</td>{tds}"
                   f"<td class='l'>{_time(s.get('slot_timestamp'))}</td></tr>")
    head = [_sort_th("Block"), _sort_th("Leader (#1)", "l")] + [_sort_th(f"&Delta; {esc(p)}") for p in provs]
    return _section(title, _table(head + ["<th class='l'>Slot Time (UTC)</th>"], trs), NA_FOOTNOTE)

def _has_num(v: Any) -> bool:
    if isinstance(v, dict):
        return any(_has_num(x) for x in v.values())
    if isinstance(v, (list, tuple)):
        return any(_has_num(x) for x in v)
    return not isinstance(v, bool) and ai.num(v) is not None

def _trend_section(lb: dict[str, Any]) -> str:
    trend = lb.get("trend_7d") if isinstance(lb.get("trend_7d"), dict) else {}
    if not _has_num(trend.get("p50_ms")):
        return ""
    svg = _ext(charts, "render_trend_7d_svg", lambda t: "", trend)
    return _section("7. 7-Day ETH P50 Trend", "<p class='note'>Daily ETH head P50 per provider over the last 7 days (lower is "
                    "better), from the same published snapshots.</p><p class='scroll-hint' aria-hidden='true'>Swipe chart sideways "
                    f"for full detail &rarr;</p><div class='chart-wrap'>{svg}</div>", attrs=" class='trend-7d'") if svg else ""

def _tier_sections(lb: dict[str, Any], anchors: bool = False) -> str:
    trend, pm = _trend_section(lb), _pm()
    pricing_sec = pm.render_home_pricing_section(lb) if pm and hasattr(pm, "render_home_pricing_section") else ""
    return "\n".join(x for x in (_main_table(lb, anchors), _excluded_section(lb), pricing_sec, _heatmap(lb),
                                 _workload_section(lb, anchors), _pareto_section(lb), _race_section(lb), trend) if x)

def _json_ld(lb: dict[str, Any]) -> dict[str, Any]:
    cfg, o = site_cfg(lb), site_cfg(lb)["site_origin"]
    ranked = [r for r in lb.get("providers") or [] if not ai.provider_meta(lb, r)["provisional"]]
    dist = [("application/json", "/api/v1/leaderboard.json"), ("text/markdown", "/api/v1/leaderboard.md"),
            ("application/json", "/api/v1/workloads.json"), ("application/x-ndjson", "/api/v1/evidence/latest.jsonl")]
    return {"@context": "https://schema.org", "@graph": [
        {"@type": "Dataset", "name": f"{cfg['brand_name']} Global Web3 RPC Latency, Freshness & Real-Workload Leaderboard",
         "description": "Independent multi-region Web3 RPC benchmark: 6-dim composite score, real JSON-RPC POST latency, "
                        "head freshness, reliability and real-workload cost.", "url": o + "/",
         "license": cfg.get("data_license_url") or f"{cfg['public_repo_url']}/blob/main/LICENSE", "creator": {"@type": "Organization", "name": cfg["brand_name"], "url": o + "/"}, "dateModified": lb.get("generated_at_utc"), "temporalCoverage": lb.get("snapshot_timestamp_utc"), "isAccessibleForFree": True,
         "distribution": [{"@type": "DataDownload", "encodingFormat": f, "contentUrl": o + u} for f, u in dist]},
        {"@type": "ItemList", "name": f"{cfg['brand_name']} {lb.get('tier', 'public')} tier ranking (6-dim composite, ranked rows only)",
         "itemListOrder": "https://schema.org/ItemListOrderAscending",
         "itemListElement": [{"@type": "ListItem", "position": r.get("rank") or i, "name": str(r.get("provider"))}
                             for i, r in enumerate(ranked, 1)]}]}

def _seo_mod() -> Any:
    try:
        import render_seo_pages as m
        return m
    except ImportError:
        try:
            from . import render_seo_pages as m  # type: ignore[no-redef]
            return m
        except ImportError:
            return None

def render_index_html(lb: dict[str, Any], paid_lb: dict[str, Any] | None = None) -> str:
    cfg, hubs, seo = site_cfg(lb), ai.hubs_of(lb), _seo_mod()
    p_rows = [r for r in ((paid_lb or {}).get("providers") or []) if isinstance(r, dict)]
    if p_rows:
        top = next((r for r in p_rows if r.get("rank") is not None), p_rows[0])
        paid = _section("Paid / Production Tier", f"<p class='note'>Dedicated Paid / Production Tier benchmark ({len(p_rows)} configured providers, never mixed with Public). Top measured: <strong>{esc(top.get('provider'))}</strong> (6-Dim {ai.fmt(ai.provider_score(top))}, P50 {ai.fmt(top.get('global_hub_p50_ms'), ' ms')}). <a href='/paid/'><strong>Open full Paid / Production Tier leaderboard &amp; Pareto frontier &rarr;</strong></a> &middot; <a href='/api/v1/paid/leaderboard.json'>Paid JSON</a> &middot; <a href='/api/v1/paid/evidence/latest.jsonl'>Paid Evidence</a></p>")
    else:
        paid = _section("Paid / Production Tier", "<p class='empty'>The Paid Tier is a strictly separate view and is pending onboarding of standard paid keys for every provider under identical request rates. Paid results are never mixed or cross-ranked with Public / Free results.</p>")
    tiers = "".join(f'<button class="tier-btn" type="button" data-tier="{k}" aria-pressed="{p}" onclick="showTier(this)">{t}</button>'
                    for k, p, t in (("public", "true", "Public / Free Tier"), ("paid", "false", "Paid / Production Tier")))
    meta = f"{_snap(lb)} &middot; Open-source reproducible telemetry &middot; {ai.online_probes(lb)}/{len(hubs)} third-party cloud hubs live &middot; Mode: {esc(human(ai.collection_mode(lb)))}"
    faq_html = seo.render_home_faq_section(lb, cfg)[0] if seo is not None else ""
    ld = seo.build_home_json_ld(lb, cfg) if seo is not None else _json_ld(lb)
    body = "\n".join([
        _header(f"{cfg['brand_name']} — {cfg['tagline']}", meta), _kpis(lb),
        f'    <div class="tiers" role="group" aria-label="Benchmark tier">{tiers}</div>',
        f'    <div id="tier-public">\n{_tier_sections(lb, anchors=True)}\n    </div>', f'    <div id="tier-paid" hidden>\n{paid}\n    </div>',
        faq_html,
        '    <div id="compare-bar" class="compare-bar" role="region" aria-label="Compare selection" aria-live="polite" hidden>'
        '<span class="cb-text"></span><a class="cb-go" href="/compare/" hidden>Compare A vs B &rarr;</a>'
        '<button type="button" class="cb-clear" aria-label="Clear compare selection">Clear</button></div>'])
    return _page(f"{cfg['brand_name']} — Web3 RPC Latency & Freshness Benchmark",
                 f"Independent Web3 RPC benchmark across {len(hubs) or 8} third-party cloud hubs: 6-dim score, head freshness, "
                 "eth_getLogs backfill and open verify commands.",
                 "/", body, ld, lb=lb, og_image="/og/home.png", current="/")

def _win_cell(value: str, name: str, winner: str | None, cls: str = "") -> str:
    if winner == name:
        return f"<td class='{(cls + ' ').lstrip()}win'><span class='win-pill' title='Better'><span aria-hidden='true'>✓</span> {value}</span></td>"
    return f"<td class='{cls}'>{value}</td>" if cls else f"<td>{value}</td>"
def _winner_text(w: str | None) -> str:
    return {None: NA, "tie": "Tie"}.get(w) or esc(w)

def _metric_table(title: str, rows: list[dict[str, Any]], na_: str, nb: str, *extra: str) -> str:
    trs = []
    for m in rows:
        fa, fb = (NA if ai.num(v) is None else (_usd(v) if "($)" in m["label"] else ai.fmt(v, "%" if "(%)" in m["label"] else ""))
                  for v in (m["a"], m["b"]))
        label = m["label"] + (f" ({m['weight_pct']}%)" if "weight_pct" in m else "")
        if m.get("weight_pct") == 0 and m.get("a") is None and m.get("b") is None:  # Public-tier 0%-weight dim
            cell = "<td><span class=\"cell-na\" title=\"Weighted 0% in Public tier\">N/A (Paid only)</span></td>"
            trs.append(f"<tr><td>{esc(label)}</td>{cell}{cell}<td class='l'>{NA}</td></tr>")
            continue
        trs.append(f"<tr><td>{esc(label)}</td>{_win_cell(fa, na_, m['winner'])}{_win_cell(fb, nb, m['winner'])}"
                   f"<td class='l'>{_winner_text(m['winner'])}</td></tr>")
    return _section(esc(title), _table(["Metric", esc(na_), esc(nb), "<th class='l'>Better</th>"], trs), *extra)

def _pairs(lb: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    try:
        import build_site  # lazy: build_site imports this module; reuse its SSOT pair list so links never 404
    except ImportError:
        return []
    return build_site.compare_pairs(lb)
def _pair_link(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> tuple[str, str]:
    x, y = ai.canonical_pair(a, b)
    s = ai.compare_slug(str(x.get("provider")), str(y.get("provider")))
    return s, f'<a href="{esc(ai.compare_html_path(lb.get("tier"), s))}">{esc(x.get("provider"))} vs {esc(y.get("provider"))}</a>'
def _pair_nav(lb: dict[str, Any], slug: str, pairs: list[tuple[dict[str, Any], dict[str, Any]]] | None) -> str:
    links = [link for s, link in (_pair_link(lb, a, b) for a, b in (_pairs(lb) if pairs is None else pairs)) if s != slug]
    return f"    <nav class='pair-nav' aria-label='Other comparisons'><strong>Other comparisons:</strong> {''.join(links)}</nav>" if links else ""

def verdict(ra: dict[str, Any], rb: dict[str, Any]) -> str:
    """Mechanical, objective one-liner from three published headline metrics (no editorial weighting)."""
    na_, nb = str(ra.get("provider")), str(rb.get("provider"))
    leads: dict[str, list[str]] = {na_: [], nb: []}
    ties: list[str] = []
    for label, fn, higher in (("6-Dim score", ai.provider_score, True), ("Global P50 latency", lambda r: r.get("global_hub_p50_ms"), False),
                              ("total data freshness", lambda r: r.get("total_data_freshness_ms"), False)):
        x, y = ai.num(fn(ra)), ai.num(fn(rb))
        if x is not None and y is not None:
            (ties if x == y else leads[na_ if (x > y) == higher else nb]).append(label)
    join = lambda xs: xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]  # noqa: E731
    parts = [f"{n} leads on {join(ls)}" for n, ls in leads.items() if ls] + ([f"tied on {join(ties)}"] if ties else [])
    return ("; ".join(parts) + ".") if parts else "Insufficient overlapping data for an objective verdict yet."

def _vs_side(lb: dict[str, Any], r: dict[str, Any]) -> str:
    name = str(r.get("provider"))
    return (f"<div class='vs-side'>{_icon(name)}<span class='vs-name'>{esc(name)}</span><span class='vs-score' "
            f"aria-label='6-Dim score'>{ai.fmt(ai.provider_score(r))}</span>{_rank_badge(ai.provider_meta(lb, r))}</div>")

def render_compare_html(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any],
                        pairs: list[tuple[dict[str, Any], dict[str, Any]]] | None = None) -> str:
    prov_a, prov_b = ai.canonical_pair(prov_a, prov_b)
    cfg, cj = site_cfg(lb), ai.render_compare_json(lb, prov_a, prov_b)
    na_, nb = cj["providers"][0]["name"], cj["providers"][1]["name"]
    o, paid, n_hubs, wins = cfg["site_origin"], ai.is_paid(cj["tier"]), len(cj["hubs"]), cj["hub_wins"]
    hub_rows = [f"<tr><td><strong>{esc(h['city'])}</strong></td>{_win_cell(_val(h['a_ms'], ' ms'), na_, h['faster'], heat_class(h['a_ms']))}"
                f"{_win_cell(_val(h['b_ms'], ' ms'), nb, h['faster'], heat_class(h['b_ms']))}<td>{_delta(h['delta_ms'])}</td>"
                f"<td class='l'>{_winner_text(h['faster'])}</td></tr>" for h in cj["hubs"]]
    chains = sorted(set(cj["chains"][na_]) | set(cj["chains"][nb]))
    chain_rows = [f"<tr><td>{esc(chain_label(c))}</td>{_support_cell(cj['chains'][na_].get(c))}{_support_cell(cj['chains'][nb].get(c))}</tr>"
                  for c in chains]
    chain_html = "<h3>Multi-Chain Coverage</h3>" + _table(["Chain", esc(na_), esc(nb)], chain_rows) if chains else ""
    lb_api = "/api/v1/leaderboard-paid.json" if paid else "/api/v1/leaderboard.json"
    meta = "".join(f'<span class="meta-item">{x}</span>' for x in (
        _snap(lb), f"Tier: {esc(cj['tier'])}", f"<a href=\"{'/paid/' if paid else '/'}\">&larr; Back to leaderboard</a>",
        f"<a href=\"{esc(cj['api_url'])}\">Compare JSON</a>", f"<a href=\"{esc(cj['markdown_url'])}\">Compare MD</a>", f"<a href=\"{lb_api}\">Leaderboard JSON</a>"))
    delta = f"&Delta; ({esc(na_)} &minus; {esc(nb)})"
    delta_th = (f'<th aria-label="{delta}"><span class="th-full">{delta}</span>'
                '<span class="th-short" aria-hidden="true">&Delta;</span></th>')
    legend = "<p class='legend'>" + "".join(f"<span><span class='swatch sw-{k}'></span>{esc(n)}</span>" for k, n in (("a", na_), ("b", nb)))
    bfly_fb = lambda a, b: _pair_bars_svg("label", "a", "b", "butterfly-svg", 100.0, "", cj["dimensions"], na_, nb)  # noqa: E731
    bfly_fn = getattr(charts, "render_butterfly_svg", None)
    if any(k == "efficiency" and w == 0 for k, _, w in _tier_dims(lb)) and callable(bfly_fn) and _accepts_kw(bfly_fn, "public_tier"):
        bfly_fn = functools.partial(bfly_fn, public_tier=True)
    bfly = _ext(types.SimpleNamespace(render_butterfly_svg=bfly_fn), "render_butterfly_svg", bfly_fb, prov_a, prov_b)
    dumb = _ext(charts, "render_dumbbell_svg", lambda h, a, b: _pair_bars_svg("city", "a_ms", "b_ms", "dumbbell-svg", None, " ms",
                cj["hubs"], na_, nb), ai.hubs_of(lb), prov_a, prov_b)
    hint = "<p class='scroll-hint' aria-hidden='true'>Swipe chart sideways for full detail &rarr;</p>"
    charts_html = (f"{hint}<div class='chart-wrap'><h3>6-Dim Score Butterfly</h3>{bfly}</div>"
                   f"{hint}<div class='chart-wrap'><h3>{n_hubs}-City Latency Dumbbell</h3>{dumb}</div>")
    repro = "".join(f"<tr><td>{esc(n)}</td><td class='l'>{_verify_btn(r.get('verify_curl'))}</td></tr>"
                    for n, r in ((na_, prov_a), (nb, prov_b)))
    seo = _seo_mod()  # lazy pricing & citation helpers (render_seo_pages -> optional pricing_model)
    price = seo.pricing_compare_section(lb, prov_a, prov_b) if seo and hasattr(seo, "pricing_compare_section") else ""
    takeaway = seo.compare_answer_box(lb, prov_a, prov_b) if seo and hasattr(seo, "compare_answer_box") else ""
    pricing_only = cj.get("benchmark_scope") == "pricing_and_capabilities" and bool(price)
    vs_sec = (f"<section class='vs'><div class='vs-hero'>{_vs_side(lb, prov_a)}<div class='vs-mid'><span class='vs-tag'>VS</span>"
              f"<p class='verdict'>{esc(verdict(prov_a, prov_b))}</p><p class='note'>Verdict derived mechanically from the published "
              f"metrics below.</p></div>{_vs_side(lb, prov_b)}</div></section>")
    perf_secs = [] if pricing_only else [
        _section(f"6-Dim Butterfly &amp; {n_hubs}-City Latency Dumbbell", legend + "</p>", charts_html),
        _metric_table("Head-to-Head Summary", cj["summary"], na_, nb),
        _metric_table("6-Dim Score Breakdown", cj["dimensions"], na_, nb),
        _section(f"{n_hubs}-Hub Per-City Latency (faster hubs: {esc(na_)} {wins[na_]} &middot; {esc(nb)} {wins[nb]})",
                 _table(["Hub City", esc(na_), esc(nb), delta_th, "<th class='l'>Faster</th>"], hub_rows))]
    body = "\n".join([
        _header(f"{na_} vs {nb}", meta), _pair_nav(lb, cj["slug"], pairs), *([takeaway] if takeaway else []),
        *([price, vs_sec] if pricing_only else [vs_sec, *perf_secs, *([price] if price else [])]),
        *([] if pricing_only else [_metric_table("Real-Workload Comparison", cj["real_workload"], na_, nb,
                                                 f"<p class='note'>{esc(ai.ESTIMATE_NOTE)}</p>", chain_html, NA_FOOTNOTE)]),
        _section("Reproduce Locally", f"<table><tbody>{repro}</tbody></table>")])
    desc = (f"Paid-tier Web3 RPC benchmark & pricing comparison of {na_} vs {nb}: 6-dim score, effective $/1M cost, monthly TCO and {n_hubs}-city latency." if paid else f"Independent head-to-head Web3 RPC benchmark & pricing comparison of {na_} vs {nb}: effective $/1M cost, monthly TCO, 6-dim score and {n_hubs}-city latency.")
    dataset = (seo._dataset(lb, f"{na_} vs {nb} RPC benchmark", desc, cj["html_url"],
                            (("application/json", cj["api_url"]), ("text/markdown", cj["markdown_url"])))
               if seo and hasattr(seo, "_dataset") else {"@type": "Dataset", "name": f"{na_} vs {nb} RPC benchmark", "description": desc, "url": o + cj["html_url"], "license": cfg.get("data_license_url") or f"{cfg['public_repo_url']}/blob/main/LICENSE", "creator": {"@type": "Organization", "name": cfg["brand_name"], "url": o + "/"}})
    extra_ld = (dataset, seo.compare_faq_ld(lb, prov_a, prov_b, cj)) if seo and hasattr(seo, "compare_faq_ld") else (dataset,)
    ld = _ld_page(lb, f"{na_} vs {nb}", cj["html_url"], desc, [("Leaderboard", "/"), ("Compare", "/compare/"), (f"{na_} vs {nb}", cj["html_url"])], extra_ld)
    title = f"{na_} vs {nb} Paid RPC Benchmark — {cfg['brand_name']}" if paid else (f"{na_} vs {nb} RPC Pricing & Cost per 1M — {cfg['brand_name']}" if pricing_only else f"{na_} vs {nb} RPC Benchmark — {cfg['brand_name']}")
    return _page(title, desc, cj["html_url"], body, ld, lb=lb, og_image=f"/og{cj['html_url'].rstrip('/')}.png", current="/compare/")

def _find_row(lb: dict[str, Any], prov: Any) -> dict[str, Any]:
    if isinstance(prov, dict):
        return prov
    key = str(prov).lower()
    return next((r for r in lb.get("providers") or [] if key in (str(r.get("provider")).lower(), provider_slug(r))),
                {"provider": str(prov)})
def _seo_page(lb: dict[str, Any], title: str, h1: str, meta: str, path: str, trail: list[tuple[str, str]], desc: str,
              body: list[str], current: str, og_image: str | None = None) -> str:
    cfg = site_cfg(lb)
    ld = _ld_page(lb, trail[-1][0], path, desc, [("Leaderboard", "/")] + trail)
    return _page(f"{title} — {cfg['brand_name']}", desc, path, "\n".join([_header(h1, meta), *body]), ld, lb=lb,
                 og_image=og_image, current=current)

def render_providers_index_html(lb: dict[str, Any]) -> str:
    rows = lb.get("providers") or []
    links = lambda r: f"{_docs_link(r, 'Official Docs')} {_pricing_link(r, 'Pricing')}".strip()  # noqa: E731  equal weight
    cards = [_card(f"{esc(ai.rank_label(ai.provider_meta(lb, r)))} &middot; 6-Dim Score",
                   f"<a href='{esc(provider_path(r))}'>{_icon(str(r.get('provider')))}{esc(r.get('provider'))}</a>",
                   f"{_val(ai.provider_score(r))} &middot; P50 {_val(r.get('global_hub_p50_ms'), ' ms')} {links(r)}")
             for r in rows] + [_card("Not ranked", esc(e["provider"]), f"{esc(human(e['kind_label']))} {links(e)}".strip())
                               for e in ai.excluded_providers(lb)]
    body = ["<section><h2>All Benchmarked Endpoints</h2><p class='note'>Every provider is measured with identical third-party "
            "cloud probes, JSON-RPC POST methods, and request rates. Docs and pricing links carry equal weight with zero "
            "commercial bias. "
            "Open any provider profile for full 6-dim scores, per-city latency, chain coverage, and reproducible curl checks, "
            "or review the <a href='/methodology/'>methodology</a> and <a href='/real-workload/'>real-workload track</a>.</p>"
            f"<div class='cards'>{''.join(cards)}</div></section>"]
    return _seo_page(lb, "Web3 RPC Providers Directory", f"Benchmarked Web3 RPC Providers ({len(rows)})", _snap(lb), "/providers/",
                     [("Providers", "/providers/")],
                     f"Browse all {len(rows)} independently benchmarked Web3 RPC providers with 6-dim scores, global P50 latency, "
                     "freshness, chain coverage and official docs.", body, "/providers/", og_image="/og/providers.png")

def render_compare_index_html(lb: dict[str, Any]) -> str:
    seo = _seo_mod()
    if seo and hasattr(seo, "render_compare_index_body"):
        n, body = seo.render_compare_index_body(lb)
    else:
        links = [link for _, link in (_pair_link(lb, a, b) for a, b in _pairs(lb))]
        n, body = len(links), [f"<section><h2>Head-to-Head Provider Comparisons</h2><ul>{''.join(f'<li>{x}</li>' for x in links)}</ul></section>"]
    return _seo_page(lb, "Web3 RPC Head-to-Head Comparisons", f"Head-to-Head Web3 RPC Comparisons ({n})", _snap(lb), "/compare/",
                     [("Compare", "/compare/")], f"Compare all {n} independent Web3 RPC provider pairs side by side on effective $/1M pricing, monthly TCO, 6-dim score and latency.", body, "/compare/", og_image="/og/compare.png")

def render_provider_html(lb: dict[str, Any], prov: Any, compare_routes: list[str] | None = None) -> str:
    seo = _seo_mod()
    if seo is not None and hasattr(seo, "render_provider_detail_html"):
        return seo.render_provider_detail_html(lb, prov, compare_routes=compare_routes)
    r = _find_row(lb, prov)
    name = str(r.get("provider"))
    return _seo_page(lb, f"{name} RPC Benchmark", name, _snap(lb), provider_path(r), [("Providers", "/providers/"), (name, provider_path(r))],
                     f"Independent {name} Web3 RPC benchmark: 6-dim composite score, global P50 latency, head freshness and chain coverage.",
                     [], "/providers/", og_image=f"/og/providers/{provider_slug(r)}.png")

def render_chains_index_html(lb: dict[str, Any]) -> str:
    rows, chains = lb.get("providers") or [], all_chains(lb)
    cards = [_card(f"{_chain_icon(c)}Chain", f"<a href='{esc(chain_path(c))}'>{esc(chain_label(c))}</a>",
                   f"{sum(1 for r in rows if _chain_support(lb, str(r.get('provider')), c))} providers measured working") for c in chains]
    body = ["<section><h2>Per-Chain RPC Latency &amp; Coverage</h2><p class='note'>Each chain page lists every benchmarked "
            "provider with measured P50 JSON-RPC latency, support status, and local verification commands. Explore individual "
            "chains below or compare providers across the <a href='/real-workload/'>real-workload track</a> and "
            "<a href='/compare/'>head-to-head matrix</a>.</p>"
            f"<div class='cards'>{''.join(cards) or '<p class=empty>No per-chain samples yet.</p>'}</div></section>"]
    return _seo_page(lb, "Web3 RPC Benchmarks by Chain", f"Benchmarked Chains ({len(chains)})", _snap(lb), "/chains/", [("Chains", "/chains/")],
                     f"Per-chain Web3 RPC latency and provider coverage across {len(chains)} networks, measured with identical "
                     "open-source JSON-RPC POST probes.", body, "/chains/", og_image="/og/chains.png")

def render_chain_html(lb: dict[str, Any], chain: str, compare_routes: list[str] | None = None) -> str:
    seo = _seo_mod()
    if seo is not None and hasattr(seo, "render_chain_detail_html"):
        return seo.render_chain_detail_html(lb, chain, compare_routes=compare_routes)
    path, label = chain_path(chain), chain_label(chain)
    return _seo_page(lb, f"{label} RPC Latency & Providers", f"{label} RPC Providers", _snap(lb), path,
                     [("Chains", "/chains/"), (label, path)],
                     f"Independent {label} Web3 RPC providers ranked by measured P50 latency, support status and reproducible verification.",
                     [], "/chains/", og_image=f"/og/chains/{ai.slugify_provider(chain)}.png")

def render_methodology_html(lb: dict[str, Any]) -> str:
    seo = _seo_mod()
    if seo is not None and hasattr(seo, "render_methodology_html"):
        return seo.render_methodology_html(lb)
    return _seo_page(lb, "RPC Benchmark Methodology", "RPCVitals Benchmark Methodology", _snap(lb), "/methodology/",
                     [("Methodology", "/methodology/")],
                     "Open-source Web3 RPC benchmark methodology: 6-dim scoring weights, 8-city third-party probes and neutrality rules.",
                     [], "/methodology/", og_image="/og/methodology.png")

def render_real_workload_html(lb: dict[str, Any]) -> str:
    seo = _seo_mod()
    if seo is not None and hasattr(seo, "render_real_workload_html"):
        return seo.render_real_workload_html(lb)
    return _seo_page(lb, "Real-Workload RPC Benchmarks", "Real-Workload Track", _snap(lb), "/real-workload/",
                     [("Real-Workload", "/real-workload/")],
                     "Web3 RPC real-workload benchmarks: Deep Archive verification, eth_getLogs max block span and 1M-block backfill cost.",
                     [], "/real-workload/", og_image="/og/real-workload.png")

def render_status_html(lb: dict[str, Any]) -> str:
    cfg = site_cfg(lb)
    by_city = {str(p.get("city")): p for p in lb.get("probes_status") or [] if isinstance(p, dict)}
    hubs = ai.hubs_of(lb)
    cities = hubs + [c for c in by_city if c not in hubs]
    trs, healthy = [], 0
    for city in cities:
        p = by_city.get(city) or {}
        cls, drift = STATUS_CLASS.get(str(p.get("status") or "").lower(), "cell-na"), ai.num(p.get("ntp_drift_ms"))
        healthy += cls == "cell-green"
        drift_txt = NA if drift is None else ("+" if drift > 0 else "") + ai.fmt(drift, " ms", 2)
        trs.append(f"<tr><td><strong>{esc(city)}</strong></td>" + "".join(f"<td class='l'>{esc(p.get(k)) or NA}</td>"
                                                                          for k in ("cloud", "region", "asn"))
                   + f"<td class='l'>{_time(p.get('last_heartbeat_utc'))}</td>"
                   f"<td class='{heat_class(drift if drift is None else abs(drift), 5, 50)}'{_dv(drift)}>{drift_txt}</td>"
                   f"<td class='l {cls}'>{esc(p.get('status') or 'unknown')}</td></tr>")
    meta = (f'<span class="meta-item">{_snap(lb)}</span>'
            f'<span class="meta-item">{healthy}/{len(cities)} probes healthy</span>'
            f'<span class="meta-item">Mode: {esc(human(ai.collection_mode(lb)))}</span>'
            '<span class="meta-item"><a href="/">&larr; Back to leaderboard</a></span>')
    head = [_sort_th("City")] + [_sort_th(h, "l") for h in ("Cloud", "Region", "ASN", "Last Heartbeat (UTC)")]
    body = [_section(f"{len(cities)}-City Third-Party Cloud Probes", "<p class='note'>Every probe runs on a mainstream "
                     "third-party public cloud, never inside any benchmarked provider's own facility. Cloud, region and ASN are "
                     "published for independent verification; NTP drift bounds freshness timing error (green &le;5 ms, yellow "
                     "&le;50 ms). See <a href='/methodology/'>methodology</a> for scoring rules and <a href='/providers/'>providers</a> "
                     "for per-endpoint telemetry.</p>", _filter("probes", "Filter probes"),
                     _table(head + [_sort_th("NTP Drift"), _sort_th("Health", "l")], trs, "probes"), NA_FOOTNOTE)]
    return _seo_page(lb, "Third-Party Cloud Probe Fleet Status", f"{cfg['brand_name']} — Third-Party Probe Fleet Status", meta, "/status/",
                     [("Probes", "/status/")],
                     f"Live health status of the {len(cities)} third-party cloud Web3 RPC benchmark probes: cloud, region, "
                     "ASN, heartbeat UTC and NTP drift.", body, "/status/", og_image="/og/status.png")

def render_404_html(lb: dict[str, Any] | None = None) -> str:
    cfg = site_cfg(lb)
    body = "\n".join([_header("404 — Page Not Found", '<a href="/">&larr; Back to leaderboard</a>'), _section(
        "This page does not exist", "<p class='note'>Comparison pages use alphabetically sorted provider slugs. Try the "
        '<a href="/">leaderboard</a>, <a href="/providers/">providers</a>, <a href="/chains/">chains</a>, the <a href="/status/">'
        'probe status</a>, <a href="/llms.txt">/llms.txt</a> or the <a href="/sitemap.xml">sitemap</a>.</p>')])
    return _page(f"404 — {cfg['brand_name']}", f"Page not found on {cfg['brand_name']}, the independent Web3 RPC benchmark.",
                 "/404", body, noindex=True, lb=lb)

def render_robots_txt(base_url: str | None = None) -> str:
    return ai.render_robots_txt({"site": {**site_cfg(), "site_origin": (base_url or site_cfg()["site_origin"]).rstrip("/")}})
def _canonical_path(path: str) -> str:
    p = "/" + str(path).strip().lstrip("/")
    if p.endswith("/index.html"):
        return p[: -len("index.html")]
    return p[: -len(".html")] if p.endswith(".html") else p
def render_sitemap_xml(paths: list[str], base_url: str | None = None) -> str:
    base = (base_url or site_cfg()["site_origin"]).rstrip("/")
    urls = dict.fromkeys(p for p in map(_canonical_path, paths) if p != "/404")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{html.escape(base + p, quote=False)}</loc></url>\n" for p in urls) + "</urlset>\n")
