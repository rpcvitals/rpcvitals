#!/usr/bin/env python3
"""Shared HTML/SVG page shell, table/card/KPI primitives, and SEO metadata helpers.

Depends only downward on ``assets``, ``site_config``, ``compare_pairs``, ``render_ai``, and optional ``icons``/``charts``.
Never imports ``render_html``, ``render_seo_pages``, ``render_pricing_page``, or ``build_site``.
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
import re
from typing import Any, Callable

import assets
import compare_pairs as cp
import render_ai as ai
import site_config as sc

icons, charts = (importlib.import_module(m) if importlib.util.find_spec(m) else None for m in ("icons", "charts"))

ROOT = sc.REPO_ROOT
SITE_DEFAULTS = sc.SITE_DEFAULTS
PRIMARY_NAV = [
    ("/", "Leaderboard"),
    ("/compare/", "Compare"),
    ("/real-workload/", "Workloads"),
    ("/providers/", "Providers"),
    ("/pricing/", "Pricing"),
    ("/chains/", "Chains"),
    ("/methodology/", "Methodology"),
]
API_LINKS = [
    ("/llms.txt", "llms.txt"),
    ("/llms-full.txt", "llms-full.txt"),
    ("/mcp", "Hosted MCP (/mcp)"),
    ("/api/citable.json", "Citable API"),
    ("/openapi.json", "OpenAPI"),
    ("/api/v1/leaderboard.json", "JSON API"),
    ("/api/v1/leaderboard.md", "Markdown API"),
    ("/api/v1/workloads.json", "Workloads API"),
    ("/api/v1/pricing.json", "Pricing API"),
    ("/api/v1/evidence/latest.jsonl", "Evidence JSONL"),
    (SITE_DEFAULTS["public_repo_url"], "GitHub"),
]
DIM_COLORS = ("#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300")
SERIES_A, SERIES_B = DIM_COLORS[0], DIM_COLORS[1]
_DIM_KEYS = [k for k, _, _ in ai.DIMENSIONS]
PRESETS = [
    ("balanced", "Balanced (Official)", {k: w for k, _, w in ai.DIMENSIONS}),
    ("value", "Cost-Optimized", dict(zip(_DIM_KEYS, (20, 10, 10, 10, 15, 35)))),
    ("low-latency", "Low-Latency Trading", dict(zip(_DIM_KEYS, (40, 25, 15, 10, 10, 0)))),
    ("archive", "Archive & Indexer", dict(zip(_DIM_KEYS, (10, 5, 15, 30, 25, 15)))),
]
LABELS = {
    "baseline_preview": "Baseline Preview",
    "live_multi_cloud": "Live Multi-Region",
    "demo_endpoint_not_production": "Docs demo endpoint (not production tier)",
    "no_keyless_public_endpoint": "Requires API key (no keyless public endpoint)",
}
NOT_MEASURED, UNSUPPORTED = "Not measured yet", "Unsupported"
PARETO_DOT, PARETO_FRONT, PARETO_UNPRICED = "#3987e5", "#d95926", "#8a94a6"
SVG_SURFACE, SVG_GRID, SVG_TEXT, SVG_MUTED = "#121826", "#243047", "#c3c2b7", "#8fa1bd"
SVG_W, SVG_H, SVG_FONT = 960, 420, 16
PLOT_MAX = 1e9
LABEL_MAX = 22
STATUS_CLASS = {
    **dict.fromkeys(("degraded", "warn", "warning", "lagging"), "cell-yellow"),
    **dict.fromkeys(("down", "offline", "stale", "error"), "cell-red"),
    **dict.fromkeys(ai.HEALTHY_STATUSES, "cell-green"),
}
TITLE_RANGE, DESC_RANGE = (35, 60), (115, 158)
_PADS = ("Same rules for every provider.", "Open data and reproducible.", "Real JSON-RPC POST probes.", "Independent third-party benchmark.")
_FILLER = "Open data, published anchors and identical rules for every benchmarked provider"
_NBSP_UNIT_RE = re.compile(r"(?<=\d) (?=(?:ms|blocks?|hubs?|CU|reqs?|requests?|days?|cities)\b)")
QUOTE = "<span class='cell-na' title='Quote-only / unlisted public unit rate'>Quote</span>"
PUBLIC_ONLY = "<span class='cell-na' title='Community public-only endpoint (no paid SLA tier)'>Public-only</span>"

site_cfg = sc.site_cfg


def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def na(why: str = NOT_MEASURED) -> str:
    """Uniform empty cell: always ``-``; the tooltip tells 'not measured yet' apart from 'unsupported'."""
    return f"<span class='cell-na' title='{why}' aria-label='{why}'>-</span>"


NA = na()
NA_FOOTNOTE = (
    f"<p class='note na-key'><strong>-</strong> = {NOT_MEASURED} or {UNSUPPORTED} "
    "(hover or focus a dash for which one).</p>"
)


def _val(v: Any, unit: str = "", digits: int = 1) -> str:
    return NA if ai.num(v) is None else ai.fmt(v, unit, digits)


def _http(url: Any) -> bool:
    return isinstance(url, str) and url.lower().startswith(("https://", "http://"))


@functools.lru_cache(maxsize=4)
def _provider_urls(field: str) -> dict[str, str]:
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
    n = ai.num(v)
    try:
        t = (
            _dt.datetime.fromtimestamp(n, _dt.timezone.utc)
            if n is not None
            else _dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        )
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
    except (TypeError, ValueError, KeyError, AttributeError):
        out = None
    return out if isinstance(out, str) and out.lstrip().startswith("<svg") else fallback(*args)


def _logo_svg() -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" aria-hidden="true" focusable="false">'
        '<rect x="1" y="1" width="30" height="30" rx="8" fill="#0f1522" stroke="#38bdf8" stroke-width="2"/>'
        '<polyline points="5,17 11,17 14,9 18,24 21,14 27,14" fill="none" stroke="#38bdf8" stroke-width="2.4" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )


def render_favicon_svg() -> str:
    return _ext(icons, "favicon_svg", _logo_svg) + "\n"


def _mono_svg(name: str, rect: bool = False) -> str:
    ch = next((c for c in str(name) if c.isalnum()), "?").upper()
    shape = '<rect x="1" y="1" width="22" height="22" rx="6"' if rect else '<circle cx="12" cy="12" r="11"'
    return (
        f'<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">{shape} fill="#1a2336" stroke="#32476b"/>'
        f'<text x="12" y="16.5" text-anchor="middle" font-size="12" font-weight="700" fill="#cfe0f7">{esc(ch)}</text></svg>'
    )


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
    return (
        f'<button class="verify-btn" type="button" data-cmd="{html.escape(cmd, quote=True)}" onclick="copyCmd(this)" '
        'aria-expanded="false">Verify</button>'
    )


def _usd(v: Any) -> str:
    return "-" if ai.num(v) is None else "$" + ai.fmt(v, digits=2)


def _sort_th(label: str, cls: str = "") -> str:
    c = f" class='{cls}'" if cls else ""
    return (
        f'<th{c} aria-sort="none"><button class="sort-btn" type="button">{label}'
        '<span class="sort-ind" aria-hidden="true"></span></button></th>'
    )


def _filter(table_id: str, label: str) -> str:
    return (
        f'<input class="tbl-filter" type="search" aria-controls="{esc(table_id)}" aria-label="{esc(label)}" '
        f'placeholder="{esc(label)}" />'
    )


def _table(head: list[str], rows: list[str], tid: str = "", attrs: str = "") -> str:
    ths = "".join(h if h.startswith("<th") else f"<th>{h}</th>" for h in head)
    ident = f" id='{tid}'" if tid else ""
    return (
        "<p class='scroll-hint' aria-hidden='true'>Swipe sideways for more columns &rarr;</p><div class='tbl-wrap' role='region' "
        f"tabindex='0' aria-label='Scrollable table'><table{ident}{attrs}><thead><tr>{ths}</tr></thead><tbody>{''.join(rows)}</tbody>"
        "</table></div>"
    )


def _docs_link(row: dict[str, Any], label: str = "Docs") -> str:
    url = docs_url(row)
    if not url:
        return ""
    return (
        f"<a class='docs-link' href='{esc(url)}' rel='nofollow noopener noreferrer' target='_blank' "
        f"aria-label='{esc(row.get('provider'))} official docs (external)' "
        f"data-track-provider='{esc(provider_slug(row))}'>{esc(label)}</a>"
    )


def _pricing_link(row: dict[str, Any], label: str = "Pricing") -> str:
    url = pricing_url(row)
    if not url:
        return ""
    return (
        f"<a class='docs-link pricing-link' href='{esc(url)}' rel='nofollow noopener noreferrer' target='_blank' "
        f"aria-label='{esc(row.get('provider'))} official pricing (external)' "
        f"data-track-provider='{esc(provider_slug(row))}'>{esc(label)}</a>"
    )


def _tier_dims(lb: dict[str, Any] | None) -> list[tuple[str, str, int]]:
    fn = getattr(ai, "tier_dimensions", None)
    return list(fn(lb)) if lb is not None and callable(fn) else list(ai.DIMENSIONS)


def _short(name: str) -> str:
    return name if len(name) <= LABEL_MAX else name[: LABEL_MAX - 1] + "…"


def _plot_num(v: Any) -> float | None:
    n = ai.num(v)
    return n if n is not None and 0.0 <= n <= PLOT_MAX else None


def _nice_axis(max_v: float, n: int = 4) -> tuple[float, list[float]]:
    max_v = max_v if math.isfinite(max_v) and max_v > 0 else 1.0
    raw = max_v / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    hi = step * math.ceil(max_v / step - 1e-9)
    return hi, [step * i for i in range(int(round(hi / step)) + 1)]


def _stack_svg(scores: dict[str, Any], lb: dict[str, Any] | None = None) -> str:
    segs, x, dims = ['<rect width="100" height="8" rx="2" fill="#1a2336"/>'], 0.0, _tier_dims(lb)
    total = sum(w for _, _, w in dims if w > 0) or 100
    for (k, label, w), color in zip(dims, DIM_COLORS):
        s = ai.num(scores.get(k))
        if w <= 0:
            continue
        width = 0.0 if s is None else max(0.0, min(s, 100.0)) * w / total
        if width > 0:
            segs.append(
                f'<rect x="{x:.2f}" y="0" width="{max(width - 1, 0.5):.2f}" height="8" rx="1.5" fill="{color}">'
                f'<title>{esc(label)}: {ai.fmt(s)} x {w}%</title></rect>'
            )
            x += width
    return (
        '<svg class="stack-svg" viewBox="0 0 100 8" preserveAspectRatio="none" role="img" '
        f'aria-label="{sum(1 for d in dims if d[2] > 0)}-dim weighted contribution to the composite score">{"".join(segs)}</svg>'
    )


def _topbar(lb: dict[str, Any], cfg: dict[str, str], current: str) -> str:
    on, n = ai.online_probes(lb), len(ai.hubs_of(lb)) or 8
    paid = ai.is_paid(lb.get("tier"))
    items = [(("/paid/" if paid and h == "/compare/" else h), t) for h, t in PRIMARY_NAV] + [("/status/", f"Probes ({on}/{n})")]
    nav = "".join(
        f'<a href="{h}"{" aria-current=" + chr(34) + "page" + chr(34) if h == current else ""}>{esc(t)}</a>'
        for h, t in items
    )
    api = "".join(f'<li><a href="{h}">{esc(t)}</a></li>' for h, t in API_LINKS)
    return (
        f'    <header class="topbar"><a class="brand" href="/" aria-label="{esc(cfg["brand_name"])} home">'
        f'{_ext(icons, "brand_logo_svg", _logo_svg, 24)}<span>{esc(cfg["brand_name"])}</span></a>'
        f'<nav class="primary-nav" aria-label="Primary">{nav}</nav>'
        '<details class="api-menu"><summary aria-label="API and AI endpoints" aria-expanded="false">API / AI &#9662;</summary>'
        f'<ul class="api-list">{api}</ul></details></header>'
    )


def _status_pill(lb: dict[str, Any]) -> str:
    on, n = ai.online_probes(lb), len(ai.hubs_of(lb)) or 8
    segs = [f'<span class="pill-seg">{on}/{n} Hubs Online</span>', '<span class="pill-seg">Details &rarr;</span>']
    if ai.is_baseline_preview(lb):
        head = ['<span class="pill-seg">BASELINE PREVIEW</span>', '<span class="pill-seg">Single-Vantage</span>']
        return (
            f'    <a class="status-pill" href="/status/" title="Single-Vantage Baseline Preview (not live {n}-city '
            'multi-region cloud): numbers come from one vantage point."><span class="pill-dot" aria-hidden="true"></span>'
            + "".join(head + segs)
            + "</a>"
        )
    mode_lbl = "SINGLE-HUB" if on == 1 else ("MULTI-HUB" if 1 < on < n else human(ai.collection_mode(lb)).upper())
    head = ['<span class="pill-seg">LIVE</span>', f'<span class="pill-seg">{esc(mode_lbl)}</span>']
    return (
        '    <a class="status-pill live" href="/status/" title="Live third-party probe collection">'
        '<span class="pill-dot" aria-hidden="true"></span>' + "".join(head + segs) + "</a>"
    )


def _footer(cfg: dict[str, str]) -> str:
    dock = "".join(f'<a href="{h}">{esc(t)}</a>' for h, t in API_LINKS)
    repo, mail = esc(cfg["public_repo_url"]), esc(cfg["contact_email"])
    stew_fn = getattr(ai, "stewardship_text", None)
    stew = str(stew_fn(cfg) or "").strip() if callable(stew_fn) else ""
    stew = "" if "sponsorship" in stew.lower() else stew
    return (
        f"<footer><nav class='dev-dock' aria-label='Developer Dock'><strong>Developer Dock</strong>{dock}</nav>"
        f"<p><strong>Neutrality &amp; Disclosure</strong> &middot; Methodology &amp; Transparency Disclosure: {esc(ai.DISCLOSURE)}"
        f' Open-source and reproducible: scoring code, provider config and redacted evidence live at <a href="{repo}" rel="me noopener">'
        f'{repo}</a>; corrections are welcome via <a href="{repo}/pulls" rel="noopener">pull request</a>, and Paid-tier '
        f'test keys go privately to <a href="mailto:{mail}">{mail}</a> (never in a public PR).{" " + esc(stew) if stew else ""}</p>'
        f"<p>{esc(cfg['brand_name'])} &middot; {esc(cfg['tagline'])} &middot; <a href=\"/methodology/\">Methodology</a>"
        " &middot; <a href=\"/real-workload/\">Real-Workload</a> &middot; Probe fleet: <a href=\"/status/\">/status/</a>"
        f" &middot; machine-readable digest: <a href=\"/llms.txt\">/llms.txt</a>{ai.footer_doi_html(cfg)}</p></footer>"
    )


def _page(
    title: str,
    description: str,
    canonical: str,
    body: str,
    json_ld: dict[str, Any] | None = None,
    noindex: bool = False,
    *,
    lb: dict[str, Any] | None = None,
    og_image: str | None = None,
    current: str = "",
    extra_css: str = "",
    extra_js: str = "",
) -> str:
    lb = lb or {}
    cfg, t, d = site_cfg(lb), esc(title), esc(description)
    url = esc(cfg["site_origin"] + canonical)
    og_url = (cfg["site_origin"] + og_image) if (og_image and og_image.startswith("/")) else og_image
    org_url = f"https://github.com/{cfg.get('public_org', 'rpcvitals')}"
    meta = [
        f'<meta name="description" content="{d}" />',
        '<meta name="robots" content="noindex" />' if noindex else f'<link rel="canonical" href="{url}" />',
        f'<link rel="icon" type="image/svg+xml" href="/favicon.svg" /><link rel="me" href="{esc(org_url)}" /><link rel="me" href="{esc(cfg["public_repo_url"])}" />',
        f'<meta property="og:site_name" content="{esc(cfg["brand_name"])}" />',
        f'<meta property="og:title" content="{t}" />',
        f'<meta property="og:description" content="{d}" />',
        '<meta property="og:type" content="website" />',
        f'<meta property="og:url" content="{url}" />',
    ]
    if og_url:
        mime = "image/svg+xml" if og_url.endswith(".svg") else "image/png"
        meta += [
            f'<meta property="og:image" content="{esc(og_url)}" />',
            '<meta property="og:image:width" content="1200" />',
            '<meta property="og:image:height" content="630" />',
            f'<meta property="og:image:type" content="{mime}" />',
            f'<meta property="og:image:alt" content="{t}" />',
            f'<meta name="twitter:image" content="{esc(og_url)}" />',
        ]
    meta += [
        f'<meta name="twitter:card" content="{"summary_large_image" if og_url else "summary"}" />',
        f'<meta name="twitter:title" content="{t}" />',
        f'<meta name="twitter:description" content="{d}" />',
    ]
    if json_ld:
        raw = json.dumps(json_ld, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        ld = f'<script type="application/ld+json">{raw}</script>'
        if canonical == "/":
            # Keep the FAQ and its structured copy within the same 32 KiB DEFLATE window.
            body += "\n    " + ld
        else:
            meta.append(ld)
    head = "\n  ".join(meta)
    spec = "" if noindex else f'  <script type="speculationrules">{assets.SPECULATION_RULES}</script>\n'
    return (
        f'<!DOCTYPE html>\n<html lang="en">\n<head>\n  <meta charset="utf-8" />\n'
        f'  <meta name="viewport" content="width=device-width, initial-scale=1" />\n  <title>{t}</title>\n  {head}\n'
        f'  <style>{assets.SITE_CSS}{extra_css}</style>\n</head>\n<body>\n  <div class="wrap">\n{_topbar(lb, cfg, current)}\n'
        f"{_status_pill(lb)}\n{body}\n    {_footer(cfg)}\n  </div>\n{spec}  <script>{assets.SITE_JS}{extra_js}</script>\n</body>\n</html>\n"
    )


def _header(title: str, meta: str) -> str:
    return f'    <div class="page-head"><div><h1>{esc(title)}</h1><div class="meta">{meta}</div></div></div>'


def _ld_page(
    lb: dict[str, Any],
    name: str,
    path: str,
    desc: str,
    trail: list[tuple[str, str]],
    extra: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    o = (cfg := site_cfg(lb))["site_origin"]
    crumbs = [{"@type": "ListItem", "position": i, "name": n, "item": o + p} for i, (n, p) in enumerate(trail, 1)]
    page = {
        "@type": "WebPage",
        "name": name,
        "url": o + path,
        "description": desc,
        "isPartOf": {"@type": "WebSite", "@id": o + "/#website", "name": cfg["brand_name"], "url": o + "/"},
    }
    return {"@context": "https://schema.org", "@graph": [page, {"@type": "BreadcrumbList", "itemListElement": crumbs}, *extra]}


def _snap(lb: dict[str, Any]) -> str:
    """Snapshot time for the page header, followed by the pause notice so no page can omit it."""
    notice = f" &middot; <strong class='rank-paused'>{esc(ai.ranking_notice(lb))}</strong>" if ai.ranking_paused(lb) else ""
    return f"Snapshot: {_time(lb.get('snapshot_timestamp_utc'))}{notice}"


def _section(title: str, *parts: str, attrs: str = "") -> str:
    return f"<section{attrs}><h2>{title}</h2>{''.join(parts)}</section>"


def _card(head: str, value: str, sub: str) -> str:
    return f"<div class='kpi'><div class='kpi-label'>{head}</div><div class='kpi-value'>{value}</div><div class='kpi-sub'>{sub}</div></div>"


def _rank_badge(m: dict[str, Any]) -> str:
    return f"<span class='rank-badge{' top' if m['rank'] == 1 else ''}'>{esc(ai.rank_label(m))}</span>"


def _prov_cell(lb: dict[str, Any], r: dict[str, Any], link: bool = True) -> str:
    m, name = ai.provider_meta(lb, r), str(r.get("provider"))
    strong = f"<strong>{esc(name)}</strong>"
    strong = f"<a href='{esc(provider_path(r))}'>{strong}</a>" if link else strong
    badge = f"<span class='badge'>{esc(m['rank_status'])}</span>" if m["provisional"] else ""
    return f"<div class='prov'>{_rank_badge(m)}{_icon(name)}{strong}{badge}{_docs_link(r)}{_pricing_link(r)}</div>"


def _support_cell(v: bool | None) -> str:
    return "<td class='cell-green'>yes</td>" if v else f"<td>{na(UNSUPPORTED if v is False else NOT_MEASURED)}</td>"


def _find_row(lb: dict[str, Any], prov: Any) -> dict[str, Any]:
    if isinstance(prov, dict):
        return prov
    key = str(prov).lower()
    return next(
        (r for r in lb.get("providers") or [] if key in (str(r.get("provider")).lower(), provider_slug(r))),
        {"provider": str(prov)},
    )


def _pairs(lb: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return cp.top_pairs(lb)


def _pair_link(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> tuple[str, str]:
    x, y = ai.canonical_pair(a, b)
    s = ai.compare_slug(str(x.get("provider")), str(y.get("provider")))
    return s, f'<a href="{esc(ai.compare_html_path(lb.get("tier"), s))}">{esc(x.get("provider"))} vs {esc(y.get("provider"))}</a>'


def paid_mix_cell(row: dict[str, Any]) -> str:
    """Compact sortable 'Paid $/1M Mix' cell for the homepage main leaderboard."""
    if row.get("has_paid_tier") is False:
        return f"<td data-v=''>{PUBLIC_ONLY}</td>"
    v = ai.num(row.get("effective_usd_per_1m_mix"))
    if v is not None:
        return f"<td{_dv(v)}><a href='/pricing/'>${v:,.2f}</a></td>"
    return f"<td data-v=''>{QUOTE}</td>"


# ------------------------------------------------------------------ shared SEO copy / JSON-LD helpers
def _nbsp_units(text: str) -> str:
    return _NBSP_UNIT_RE.sub("&nbsp;", text)


def _p(text: str) -> str:
    return f"<p>{_nbsp_units(text)}</p>"


def _fit(parts: list[str], lo: int = DESC_RANGE[0], hi: int = DESC_RANGE[1]) -> str:
    out = ""
    for p in parts:
        if len(cand := f"{out} {p}".strip()) <= hi:
            out = cand
        elif not out:
            out = p[: hi - 1].rsplit(" ", 1)[0].rstrip(",;:") + "."
    for p in (*_PADS, *_FILLER.split()):
        if len(out) >= lo:
            break
        if len(cand := f"{out} {p}".strip()) <= hi:
            out = cand
    return out


def _title(brand: str, *cands: str) -> str:
    lo, hi = TITLE_RANGE
    for c in cands:
        if lo <= len(t := f"{c} — {brand}") <= hi:
            return t
    head = cands[0][: max(1, hi - len(brand) - 3)].rstrip()
    t = f"{head} — {brand}"
    return t if len(t) >= lo else f"{head} Web3 RPC Benchmark — {brand}"[:hi]


def _faq(items: list[tuple[str, str]], title: str = "Frequently Asked Questions") -> tuple[str, list[dict[str, Any]]]:
    html_out = "".join(
        f"<details class='faq-item'><summary>{esc(q)}</summary><p>{_nbsp_units(esc(a))}</p></details>"
        for q, a in items
    )
    ld = [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in items]
    return f"<section class='faq' id='faq'><h2>{esc(title)}</h2>{html_out}</section>", ld


def _dataset(
    lb: dict[str, Any],
    name: str,
    desc: str,
    path: str,
    extra_dist: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    cfg = site_cfg(lb)
    o = cfg["site_origin"]
    dist = [
        ("application/json", "/api/v1/leaderboard.json"),
        ("text/markdown", "/api/v1/leaderboard.md"),
        ("text/plain", "/llms.txt"),
        *extra_dist,
    ]
    doi = sc.concept_doi(cfg)
    hf_url = str(cfg.get("hf_dataset_url") or "").strip()
    same_as = [u for u in (f"https://doi.org/{doi}" if doi else "", hf_url) if u]
    ds: dict[str, Any] = {
        "@type": "Dataset",
        "name": name,
        "description": desc,
        "url": o + path,
        "license": str(cfg.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/"),
        "creator": {"@type": "Organization", "@id": o + "/#organization", "name": cfg["brand_name"], "url": o + "/"},
        "isAccessibleForFree": True,
        "temporalCoverage": lb.get("snapshot_timestamp_utc") or lb.get("observed_at"),
        "dateModified": lb.get("generated_at_utc"),
        "variableMeasured": [label for _, label, _ in ai.DIMENSIONS],
        "distribution": [{"@type": "DataDownload", "encodingFormat": f, "contentUrl": o + u} for f, u in dist],
    }
    if doi:
        ds["identifier"] = f"https://doi.org/{doi}"
    if same_as:
        ds["sameAs"] = same_as
    return ds
