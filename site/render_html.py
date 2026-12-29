#!/usr/bin/env python3
"""Static HTML/SVG page assemblers: dashboard, compare, providers/chains index, status & 404 (pure stdlib).

Shared shell, table/card/KPI primitives and Pareto SVG live in ``page_shell``; pair enumeration lives in
``compare_pairs``; config SSOT lives in ``site_config``. This module depends strictly downward (zero cycles).
"""

from __future__ import annotations

import functools
import html
import types
from typing import Any

import charts
import compare_pairs as cp
import page_shell as ps
import render_ai as ai
import render_pricing_page as rpp
import render_sections as rs
import render_seo_pages as seo
import site_config as sc

# Re-export shell & config symbols used by tests and external callers for backwards compatibility.
ROOT = ps.ROOT
SITE_DEFAULTS = ps.SITE_DEFAULTS
PRIMARY_NAV = ps.PRIMARY_NAV
API_LINKS = ps.API_LINKS
DIM_COLORS = ps.DIM_COLORS
SERIES_A, SERIES_B = ps.SERIES_A, ps.SERIES_B
PRESETS = ps.PRESETS
LABELS = ps.LABELS
NOT_MEASURED, UNSUPPORTED = ps.NOT_MEASURED, ps.UNSUPPORTED
PARETO_DOT, PARETO_FRONT, PARETO_UNPRICED = ps.PARETO_DOT, ps.PARETO_FRONT, ps.PARETO_UNPRICED
SVG_SURFACE, SVG_GRID, SVG_TEXT, SVG_MUTED = ps.SVG_SURFACE, ps.SVG_GRID, ps.SVG_TEXT, ps.SVG_MUTED
SVG_W, SVG_H, SVG_FONT = ps.SVG_W, ps.SVG_H, ps.SVG_FONT
PLOT_MAX, LABEL_MAX = ps.PLOT_MAX, ps.LABEL_MAX
STATUS_CLASS = ps.STATUS_CLASS
NA, NA_FOOTNOTE = ps.NA, ps.NA_FOOTNOTE

esc = ps.esc
na = ps.na
_val = ps._val
site_cfg = ps.site_cfg
docs_url = ps.docs_url
pricing_url = ps.pricing_url
human = ps.human
fmt_ts = ps.fmt_ts
_time = ps._time
provider_slug = ps.provider_slug
provider_path = ps.provider_path
chain_path = ps.chain_path
chain_label = ps.chain_label
all_chains = ps.all_chains
_chain_support = ps._chain_support
_accepts_kw = ps._accepts_kw
_ext = ps._ext
render_favicon_svg = ps.render_favicon_svg
_icon = ps._icon
_chain_icon = ps._chain_icon
heat_class = ps.heat_class
_dv = ps._dv
_verify_btn = ps._verify_btn
_usd = ps._usd
_sort_th = ps._sort_th
_filter = ps._filter
_table = ps._table
_docs_link = ps._docs_link
_pricing_link = ps._pricing_link
_tier_dims = ps._tier_dims
_plot_num = ps._plot_num
_nice_axis = ps._nice_axis
_short = ps._short
_place_labels = rs._place_labels
_label_box = rs._label_box
_overlaps = rs._overlaps
_site_file = sc._site_file
pareto_points = rs.pareto_points
pareto_front = rs.pareto_front
render_pareto_svg = rs.render_pareto_svg
_stack_svg = ps._stack_svg
_topbar = ps._topbar
_status_pill = ps._status_pill
_footer = ps._footer
_page = ps._page
_header = ps._header
_ld_page = ps._ld_page
_snap = ps._snap
_section = ps._section
_card = ps._card
_rank_badge = ps._rank_badge
_prov_cell = ps._prov_cell
_support_cell = ps._support_cell
_pair_link = ps._pair_link
_pairs = cp.top_pairs


def _kpis(lb: dict[str, Any]) -> str:
    return rs._kpis(lb, lowest_mix_kpi=rpp.lowest_paid_mix_kpi(lb))


def _tier_sections(lb: dict[str, Any], anchors: bool = False) -> str:
    return rs._tier_sections(lb, anchors=anchors, pricing_sec=rpp.render_home_pricing_section(lb))


def _pair_bars_svg(
    label: str,
    ka: str,
    kb: str,
    cls: str,
    hi: float | None,
    unit: str,
    rows: list[dict[str, Any]],
    na_: str,
    nb: str,
) -> str:
    vals = [v for r in rows for v in (_plot_num(r.get(ka)), _plot_num(r.get(kb))) if v is not None]
    hi = hi or _nice_axis(max(vals, default=0.0) * 1.1)[0]
    out = [
        f'<svg class="chart-svg {cls}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 {16 + 34 * len(rows)}" role="img" '
        f'aria-label="{esc(na_)} vs {esc(nb)}"><title>{esc(na_)} vs {esc(nb)}</title>'
    ]
    for i, r in enumerate(rows):
        y = 8 + i * 34
        out.append(f'<text x="150" y="{y + 18}" fill="{SVG_TEXT}" font-size="12" text-anchor="end">{esc(_short(str(r.get(label))))}</text>')
        for j, (k, color, name) in enumerate(((ka, SERIES_A, na_), (kb, SERIES_B, nb))):
            v = _plot_num(r.get(k))
            w, txt = (0.0, f"- ({NOT_MEASURED})") if v is None else (480 * min(v, hi) / hi, ai.fmt(v, unit))
            out.append(
                f'<rect x="160" y="{y + 2 + j * 14}" width="{w:.1f}" height="12" rx="3" fill="{color}"><title>{esc(name)}: '
                f'{txt}</title></rect><text x="{166 + w:.1f}" y="{y + 12 + j * 14}" fill="{SVG_MUTED}" font-size="11">{txt}</text>'
            )
    return "".join(out) + "</svg>"


def _delta(d: Any, empty: str = NA) -> str:
    n = ai.num(d)
    return empty if n is None else ("+" if n > 0 else "") + ai.fmt(n, " ms")


def render_compare_og_svg(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any]) -> str:
    cfg, txt = site_cfg(lb), '<text x="{}" y="{}" fill="{}" font-size="{}" text-anchor="{}" font-family="sans-serif">{}</text>'
    rows = [
        (60, 90, "#38bdf8", 36, "start", cfg["brand_name"]),
        (60, 380, SVG_MUTED, 40, "start", "vs"),
        (60, 580, SVG_MUTED, 28, "start", f"6-Dim Score · {cfg['tagline']}"),
    ]
    for y, r, color in zip((300, 460), ai.canonical_pair(prov_a, prov_b), (SERIES_A, SERIES_B)):
        rows += [
            (60, y, "#e6edf7", 64, "start", _short(str(r.get("provider")))),
            (1140, y, color, 72, "end", ai.fmt(ai.provider_score(r))),
        ]
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" height="630"><rect width="1200" '
        'height="630" fill="#0b0f17"/>' + "".join(txt.format(x, y, c, s, a, esc(t)) for x, y, c, s, a, t in rows) + "</svg>\n"
    )


def _json_ld(lb: dict[str, Any]) -> dict[str, Any]:
    cfg, o = site_cfg(lb), site_cfg(lb)["site_origin"]
    ranked = [r for r in lb.get("providers") or [] if not ai.provider_meta(lb, r)["provisional"]]
    dist = [
        ("application/json", "/api/v1/leaderboard.json"),
        ("text/markdown", "/api/v1/leaderboard.md"),
        ("application/json", "/api/v1/workloads.json"),
        ("application/x-ndjson", "/api/v1/evidence/latest.jsonl"),
    ]
    return {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Dataset",
                "name": f"{cfg['brand_name']} Global Web3 RPC Latency, Freshness & Real-Workload Leaderboard",
                "description": (
                    "Independent multi-region Web3 RPC benchmark: 6-dim composite score, real JSON-RPC POST latency, "
                    "head freshness, reliability and real-workload cost."
                ),
                "url": o + "/",
                "license": cfg.get("data_license_url") or f"{cfg['public_repo_url']}/blob/main/LICENSE",
                "creator": {"@type": "Organization", "name": cfg["brand_name"], "url": o + "/"},
                "dateModified": lb.get("generated_at_utc"),
                "temporalCoverage": lb.get("snapshot_timestamp_utc"),
                "isAccessibleForFree": True,
                "distribution": [{"@type": "DataDownload", "encodingFormat": f, "contentUrl": o + u} for f, u in dist],
            },
            *([] if ai.ranking_paused(lb) else [{
                "@type": "ItemList",
                "name": f"{cfg['brand_name']} {lb.get('tier', 'public')} tier ranking (6-dim composite, ranked rows only)",
                "itemListOrder": "https://schema.org/ItemListOrderAscending",
                "itemListElement": [
                    {"@type": "ListItem", "position": r["rank"], "name": str(r.get("provider"))} for r in ranked
                ],
            }]),
        ],
    }


def render_index_html(lb: dict[str, Any], paid_lb: dict[str, Any] | None = None) -> str:
    cfg, hubs = site_cfg(lb), ai.hubs_of(lb)
    p_rows = [r for r in ((paid_lb or {}).get("providers") or []) if isinstance(r, dict)]
    if p_rows:
        top = next((r for r in p_rows if r.get("rank") is not None), None)
        lead = (
            f"{esc(ai.ranking_notice(paid_lb) or 'No provider is ranked in this snapshot.')} " if top is None else
            f"Top measured: <strong>{esc(top.get('provider'))}</strong> (6-Dim {ai.fmt(ai.provider_score(top))}, "
            f"P50 {ai.fmt(top.get('global_hub_p50_ms'), ' ms')}). "
        )
        paid = _section(
            "Paid / Production Tier",
            f"<p class='note'>Dedicated Paid / Production Tier benchmark ({len(p_rows)} configured providers, never mixed with Public). "
            f"{lead}"
            "<a href='/paid/'><strong>Open full Paid / Production Tier leaderboard &amp; Pareto frontier &rarr;</strong></a> "
            "&middot; <a href='/api/v1/paid/leaderboard.json'>Paid JSON</a> &middot; <a href='/api/v1/paid/evidence/latest.jsonl'>Paid Evidence</a></p>",
        )
    else:
        paid = _section(
            "Paid / Production Tier",
            "<p class='empty'>The Paid Tier is a strictly separate view and is pending onboarding of standard paid keys for every "
            "provider under identical request rates. Paid results are never mixed or cross-ranked with Public / Free results.</p>",
        )
    tiers = "".join(
        f'<button class="tier-btn" type="button" data-tier="{k}" aria-pressed="{p}" onclick="showTier(this)">{t}</button>'
        for k, p, t in (("public", "true", "Public / Free Tier"), ("paid", "false", "Paid / Production Tier"))
    )
    meta = (
        f"{_snap(lb)} &middot; Open-source reproducible telemetry &middot; {ai.online_probes(lb)}/{len(hubs)} "
        f"third-party cloud hubs live &middot; Mode: {esc(human(ai.collection_mode(lb)))}"
    )
    faq_html = seo.render_home_faq_section(lb, cfg)[0]
    ld = seo.build_home_json_ld(lb, cfg)
    body = "\n".join(
        [
            _header(f"{cfg['brand_name']} — {cfg['tagline']}", meta),
            _kpis(lb),
            f'    <div class="tiers" role="group" aria-label="Benchmark tier">{tiers}</div>',
            f'    <div id="tier-public">\n{_tier_sections(lb, anchors=True)}\n    </div>',
            f'    <div id="tier-paid" hidden>\n{paid}\n    </div>',
            faq_html,
            '    <div id="compare-bar" class="compare-bar" role="region" aria-label="Compare selection" aria-live="polite" hidden>'
            '<span class="cb-text"></span><a class="cb-go" href="/compare/" hidden>Compare A vs B &rarr;</a>'
            '<button type="button" class="cb-clear" aria-label="Clear compare selection">Clear</button></div>',
        ]
    )
    return _page(
        f"{cfg['brand_name']} — Web3 RPC Latency & Freshness Benchmark",
        f"Independent Web3 RPC benchmark across {len(hubs) or 8} third-party cloud hubs: 6-dim score, head freshness, "
        "eth_getLogs backfill and open verify commands.",
        "/",
        body,
        ld,
        lb=lb,
        og_image="/og/home.png",
        current="/",
    )


def _win_cell(value: str, name: str, winner: str | None, cls: str = "") -> str:
    if winner == name:
        return f"<td class='{(cls + ' ').lstrip()}win'><span class='win-pill' title='Better'><span aria-hidden='true'>✓</span> {value}</span></td>"
    return f"<td class='{cls}'>{value}</td>" if cls else f"<td>{value}</td>"


def _winner_text(w: str | None) -> str:
    return {None: NA, "tie": "Tie"}.get(w) or esc(w)


def _metric_table(title: str, rows: list[dict[str, Any]], na_: str, nb: str, *extra: str) -> str:
    trs = []
    for m in rows:
        fa, fb = (
            NA if ai.num(v) is None else (_usd(v) if "($)" in m["label"] else ai.fmt(v, "%" if "(%)" in m["label"] else ""))
            for v in (m["a"], m["b"])
        )
        label = m["label"] + (f" ({m['weight_pct']}%)" if "weight_pct" in m else "")
        if m.get("weight_pct") == 0 and m.get("a") is None and m.get("b") is None:
            cell = '<td><span class="cell-na" title="Weighted 0% in Public tier">N/A (Paid only)</span></td>'
            trs.append(f"<tr><td>{esc(label)}</td>{cell}{cell}<td class='l'>{NA}</td></tr>")
            continue
        trs.append(
            f"<tr><td>{esc(label)}</td>{_win_cell(fa, na_, m['winner'])}{_win_cell(fb, nb, m['winner'])}"
            f"<td class='l'>{_winner_text(m['winner'])}</td></tr>"
        )
    return _section(esc(title), _table(["Metric", esc(na_), esc(nb), "<th class='l'>Better</th>"], trs), *extra)


def _pair_nav(lb: dict[str, Any], slug: str, pairs: list[tuple[dict[str, Any], dict[str, Any]]] | None) -> str:
    links = [link for s, link in (_pair_link(lb, a, b) for a, b in (cp.top_pairs(lb) if pairs is None else pairs)) if s != slug]
    return f"    <nav class='pair-nav' aria-label='Other comparisons'><strong>Other comparisons:</strong> {''.join(links)}</nav>" if links else ""


def verdict(ra: dict[str, Any], rb: dict[str, Any], lb: dict[str, Any] | None = None) -> str:
    """Mechanical, objective one-liner from three published headline metrics (no editorial weighting); none while paused."""
    if ai.ranking_paused(lb):
        return ai.ranking_notice(lb)
    na_, nb = str(ra.get("provider")), str(rb.get("provider"))
    leads: dict[str, list[str]] = {na_: [], nb: []}
    ties: list[str] = []
    for label, fn, higher in (
        ("6-Dim score", ai.provider_score, True),
        ("Global P50 latency", lambda r: r.get("global_hub_p50_ms"), False),
        ("total data freshness", lambda r: r.get("total_data_freshness_ms"), False),
    ):
        x, y = ai.num(fn(ra)), ai.num(fn(rb))
        if x is not None and y is not None:
            (ties if x == y else leads[na_ if (x > y) == higher else nb]).append(label)
    join = lambda xs: xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]  # noqa: E731
    parts = [f"{n} leads on {join(ls)}" for n, ls in leads.items() if ls] + ([f"tied on {join(ties)}"] if ties else [])
    return ("; ".join(parts) + ".") if parts else "Insufficient overlapping data for an objective verdict yet."


def _vs_side(lb: dict[str, Any], r: dict[str, Any]) -> str:
    name = str(r.get("provider"))
    return (
        f"<div class='vs-side'>{_icon(name)}<span class='vs-name'>{esc(name)}</span><span class='vs-score' "
        f"aria-label='6-Dim score'>{ai.fmt(ai.provider_score(r))}</span>{_rank_badge(ai.provider_meta(lb, r))}</div>"
    )


def render_compare_html(
    lb: dict[str, Any],
    prov_a: dict[str, Any],
    prov_b: dict[str, Any],
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> str:
    prov_a, prov_b = ai.canonical_pair(prov_a, prov_b)
    cfg, cj = site_cfg(lb), ai.render_compare_json(lb, prov_a, prov_b)
    na_, nb = cj["providers"][0]["name"], cj["providers"][1]["name"]
    paid, n_hubs, wins = ai.is_paid(cj["tier"]), len(cj["hubs"]), cj["hub_wins"]
    hub_rows = [
        f"<tr><td><strong>{esc(h['city'])}</strong></td>{_win_cell(_val(h['a_ms'], ' ms'), na_, h['faster'], heat_class(h['a_ms']))}"
        f"{_win_cell(_val(h['b_ms'], ' ms'), nb, h['faster'], heat_class(h['b_ms']))}<td>{_delta(h['delta_ms'])}</td>"
        f"<td class='l'>{_winner_text(h['faster'])}</td></tr>"
        for h in cj["hubs"]
    ]
    chains = sorted(set(cj["chains"][na_]) | set(cj["chains"][nb]))
    chain_rows = [
        f"<tr><td>{esc(chain_label(c))}</td>{_support_cell(cj['chains'][na_].get(c))}{_support_cell(cj['chains'][nb].get(c))}</tr>"
        for c in chains
    ]
    chain_html = "<h3>Multi-Chain Coverage</h3>" + _table(["Chain", esc(na_), esc(nb)], chain_rows) if chains else ""
    lb_api = "/api/v1/paid/leaderboard.json" if paid else "/api/v1/leaderboard.json"
    meta = "".join(
        f'<span class="meta-item">{x}</span>'
        for x in (
            _snap(lb),
            f"Tier: {esc(cj['tier'])}",
            f"<a href=\"{'/paid/' if paid else '/'}\">&larr; Back to leaderboard</a>",
            f"<a href=\"{esc(cj['api_url'])}\">Compare JSON</a>",
            f"<a href=\"{esc(cj['markdown_url'])}\">Compare MD</a>",
            f"<a href=\"{lb_api}\">Leaderboard JSON</a>",
        )
    )
    delta = f"&Delta; ({esc(na_)} &minus; {esc(nb)})"
    delta_th = (
        f'<th aria-label="{delta}"><span class="th-full">{delta}</span>'
        '<span class="th-short" aria-hidden="true">&Delta;</span></th>'
    )
    legend = "<p class='legend'>" + "".join(
        f"<span><span class='swatch sw-{k}'></span>{esc(n)}</span>" for k, n in (("a", na_), ("b", nb))
    )
    bfly_fb = lambda a, b: _pair_bars_svg("label", "a", "b", "butterfly-svg", 100.0, "", cj["dimensions"], na_, nb)  # noqa: E731
    bfly_fn = getattr(charts, "render_butterfly_svg", None)
    if any(k == "efficiency" and w == 0 for k, _, w in _tier_dims(lb)) and callable(bfly_fn) and _accepts_kw(bfly_fn, "public_tier"):
        bfly_fn = functools.partial(bfly_fn, public_tier=True)
    bfly = _ext(types.SimpleNamespace(render_butterfly_svg=bfly_fn), "render_butterfly_svg", bfly_fb, prov_a, prov_b)
    dumb = _ext(
        charts,
        "render_dumbbell_svg",
        lambda h, a, b: _pair_bars_svg("city", "a_ms", "b_ms", "dumbbell-svg", None, " ms", cj["hubs"], na_, nb),
        ai.hubs_of(lb),
        prov_a,
        prov_b,
    )
    hint = "<p class='scroll-hint' aria-hidden='true'>Swipe chart sideways for full detail &rarr;</p>"
    charts_html = (
        f"{hint}<div class='chart-wrap'><h3>6-Dim Score Butterfly</h3>{bfly}</div>"
        f"{hint}<div class='chart-wrap'><h3>{n_hubs}-City Latency Dumbbell</h3>{dumb}</div>"
    )
    repro = "".join(
        f"<tr><td>{esc(n)}</td><td class='l'>{_verify_btn(r.get('verify_curl'))}</td></tr>"
        for n, r in ((na_, prov_a), (nb, prov_b))
    )
    price = seo.pricing_compare_section(lb, prov_a, prov_b)
    takeaway = seo.compare_answer_box(lb, prov_a, prov_b)
    pricing_only = cj.get("benchmark_scope") == "pricing_and_capabilities" and bool(price)
    vs_sec = (
        f"<section class='vs'><div class='vs-hero'>{_vs_side(lb, prov_a)}<div class='vs-mid'><span class='vs-tag'>VS</span>"
        f"<p class='verdict'>{esc(verdict(prov_a, prov_b, lb))}</p><p class='note'>Verdict derived mechanically from the published "
        f"metrics below.</p></div>{_vs_side(lb, prov_b)}</div></section>"
    )
    perf_secs = (
        []
        if pricing_only
        else [
            _section(f"6-Dim Butterfly &amp; {n_hubs}-City Latency Dumbbell", legend + "</p>", charts_html),
            _metric_table("Head-to-Head Summary", cj["summary"], na_, nb),
            _metric_table("6-Dim Score Breakdown", cj["dimensions"], na_, nb),
            _section(
                f"{n_hubs}-Hub Per-City Latency (faster hubs: {esc(na_)} {wins[na_]} &middot; {esc(nb)} {wins[nb]})",
                _table(["Hub City", esc(na_), esc(nb), delta_th, "<th class='l'>Faster</th>"], hub_rows),
            ),
        ]
    )
    body = "\n".join(
        [
            _header(f"{na_} vs {nb}", meta),
            _pair_nav(lb, cj["slug"], pairs),
            *([takeaway] if takeaway else []),
            *([price, vs_sec] if pricing_only else [vs_sec, *perf_secs, *([price] if price else [])]),
            *(
                []
                if pricing_only
                else [
                    _metric_table(
                        "Real-Workload Comparison",
                        cj["real_workload"],
                        na_,
                        nb,
                        f"<p class='note'>{esc(ai.ESTIMATE_NOTE)}</p>",
                        chain_html,
                        NA_FOOTNOTE,
                    )
                ]
            ),
            _section("Reproduce Locally", f"<table><tbody>{repro}</tbody></table>"),
        ]
    )
    desc = (
        f"Paid-tier Web3 RPC benchmark & pricing comparison of {na_} vs {nb}: 6-dim score, effective $/1M cost, monthly TCO and {n_hubs}-city latency."
        if paid
        else f"Independent head-to-head Web3 RPC benchmark & pricing comparison of {na_} vs {nb}: effective $/1M cost, monthly TCO, 6-dim score and {n_hubs}-city latency."
    )
    dataset = seo._dataset(
        lb,
        f"{na_} vs {nb} RPC benchmark",
        desc,
        cj["html_url"],
        (("application/json", cj["api_url"]), ("text/markdown", cj["markdown_url"])),
    )
    extra_ld = (dataset, seo.compare_faq_ld(lb, prov_a, prov_b, cj))
    ld = _ld_page(
        lb,
        f"{na_} vs {nb}",
        cj["html_url"],
        desc,
        [("Leaderboard", "/"), ("Compare", "/compare/"), (f"{na_} vs {nb}", cj["html_url"])],
        extra_ld,
    )
    title = (
        f"{na_} vs {nb} Paid RPC Benchmark — {cfg['brand_name']}"
        if paid
        else (
            f"{na_} vs {nb} RPC Pricing & Cost per 1M — {cfg['brand_name']}"
            if pricing_only
            else f"{na_} vs {nb} RPC Benchmark — {cfg['brand_name']}"
        )
    )
    return _page(title, desc, cj["html_url"], body, ld, lb=lb, og_image=f"/og{cj['html_url'].rstrip('/')}.png", current="/compare/")


def _find_row(lb: dict[str, Any], prov: Any) -> dict[str, Any]:
    if isinstance(prov, dict):
        return prov
    key = str(prov).lower()
    return next(
        (r for r in lb.get("providers") or [] if key in (str(r.get("provider")).lower(), provider_slug(r))),
        {"provider": str(prov)},
    )


def _seo_page(
    lb: dict[str, Any],
    title: str,
    h1: str,
    meta: str,
    path: str,
    trail: list[tuple[str, str]],
    desc: str,
    body: list[str],
    current: str,
    og_image: str | None = None,
) -> str:
    cfg = site_cfg(lb)
    ld = _ld_page(lb, trail[-1][0], path, desc, [("Leaderboard", "/")] + trail)
    return _page(f"{title} — {cfg['brand_name']}", desc, path, "\n".join([_header(h1, meta), *body]), ld, lb=lb, og_image=og_image, current=current)


def render_providers_index_html(lb: dict[str, Any]) -> str:
    rows = lb.get("providers") or []
    links = lambda r: f"{_docs_link(r, 'Official Docs')} {_pricing_link(r, 'Pricing')}".strip()  # noqa: E731
    cards = [
        _card(
            f"{esc(ai.rank_label(ai.provider_meta(lb, r)))} &middot; 6-Dim Score",
            f"<a href='{esc(provider_path(r))}'>{_icon(str(r.get('provider')))}{esc(r.get('provider'))}</a>",
            f"{_val(ai.provider_score(r))} &middot; P50 {_val(r.get('global_hub_p50_ms'), ' ms')} {links(r)}",
        )
        for r in rows
    ] + [
        _card("Not ranked", esc(e["provider"]), f"{esc(human(e['kind_label']))} {links(e)}".strip())
        for e in ai.excluded_providers(lb)
    ]
    body = [
        "<section><h2>All Benchmarked Endpoints</h2><p class='note'>Every provider is measured with identical third-party "
        "cloud probes, JSON-RPC POST methods, and request rates. Docs and pricing links carry equal weight with zero "
        "commercial bias. "
        "Open any provider profile for full 6-dim scores, per-city latency, chain coverage, and reproducible curl checks, "
        "or review the <a href='/methodology/'>methodology</a> and <a href='/real-workload/'>real-workload track</a>.</p>"
        f"<div class='cards'>{''.join(cards)}</div></section>"
    ]
    return _seo_page(
        lb,
        "Web3 RPC Providers Directory",
        f"Benchmarked Web3 RPC Providers ({len(rows)})",
        _snap(lb),
        "/providers/",
        [("Providers", "/providers/")],
        f"Browse all {len(rows)} independently benchmarked Web3 RPC providers with 6-dim scores, global P50 latency, "
        "freshness, chain coverage and official docs.",
        body,
        "/providers/",
        og_image="/og/providers.png",
    )


def render_compare_index_html(lb: dict[str, Any]) -> str:
    n, body = seo.render_compare_index_body(lb)
    return _seo_page(
        lb,
        "Web3 RPC Head-to-Head Comparisons",
        f"Head-to-Head Web3 RPC Comparisons ({n})",
        _snap(lb),
        "/compare/",
        [("Compare", "/compare/")],
        f"Compare all {n} independent Web3 RPC provider pairs side by side on effective $/1M pricing, monthly TCO, 6-dim score and latency.",
        body,
        "/compare/",
        og_image="/og/compare.png",
    )


def render_provider_html(lb: dict[str, Any], prov: Any, compare_routes: list[str] | None = None) -> str:
    return seo.render_provider_detail_html(lb, prov, compare_routes=compare_routes)


def render_chains_index_html(lb: dict[str, Any]) -> str:
    rows, chains = lb.get("providers") or [], all_chains(lb)
    cards = [
        _card(
            f"{_chain_icon(c)}Chain",
            f"<a href='{esc(chain_path(c))}'>{esc(chain_label(c))}</a>",
            f"{sum(1 for r in rows if _chain_support(lb, str(r.get('provider')), c))} providers measured working",
        )
        for c in chains
    ]
    body = [
        "<section><h2>Per-Chain RPC Latency &amp; Coverage</h2><p class='note'>Each chain page lists every benchmarked "
        "provider with measured P50 JSON-RPC latency, support status, and local verification commands. Explore individual "
        "chains below or compare providers across the <a href='/real-workload/'>real-workload track</a> and "
        "<a href='/compare/'>head-to-head matrix</a>.</p>"
        f"<div class='cards'>{''.join(cards) or '<p class=empty>No per-chain samples yet.</p>'}</div></section>"
    ]
    return _seo_page(
        lb,
        "Web3 RPC Benchmarks by Chain",
        f"Benchmarked Chains ({len(chains)})",
        _snap(lb),
        "/chains/",
        [("Chains", "/chains/")],
        f"Per-chain Web3 RPC latency and provider coverage across {len(chains)} networks, measured with identical "
        "open-source JSON-RPC POST probes.",
        body,
        "/chains/",
        og_image="/og/chains.png",
    )


def render_chain_html(lb: dict[str, Any], chain: str, compare_routes: list[str] | None = None) -> str:
    return seo.render_chain_detail_html(lb, chain, compare_routes=compare_routes)


def render_methodology_html(lb: dict[str, Any]) -> str:
    return seo.render_methodology_html(lb)


def render_real_workload_html(lb: dict[str, Any]) -> str:
    return seo.render_real_workload_html(lb)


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
        trs.append(
            f"<tr><td><strong>{esc(city)}</strong></td>"
            + "".join(f"<td class='l'>{esc(p.get(k)) or NA}</td>" for k in ("cloud", "region", "asn"))
            + f"<td class='l'>{_time(p.get('last_heartbeat_utc'))}</td>"
            f"<td class='{heat_class(drift if drift is None else abs(drift), 5, 50)}'{_dv(drift)}>{drift_txt}</td>"
            f"<td class='l {cls}'>{esc(p.get('status') or 'unknown')}</td></tr>"
        )
    meta = (
        f'<span class="meta-item">{_snap(lb)}</span>'
        f'<span class="meta-item">{healthy}/{len(cities)} probes healthy</span>'
        f'<span class="meta-item">Mode: {esc(human(ai.collection_mode(lb)))}</span>'
        '<span class="meta-item"><a href="/">&larr; Back to leaderboard</a></span>'
    )
    head = [_sort_th("City")] + [_sort_th(h, "l") for h in ("Cloud", "Region", "ASN", "Last Heartbeat (UTC)")]
    body = [
        _section(
            f"{len(cities)}-City Third-Party Cloud Probes",
            "<p class='note'>Every probe runs on a mainstream third-party public cloud, never inside any benchmarked provider's own "
            "facility. Cloud, region and ASN are published for independent verification; NTP drift bounds freshness timing error "
            "(green &le;5 ms, yellow &le;50 ms). See <a href='/methodology/'>methodology</a> for scoring rules and "
            "<a href='/providers/'>providers</a> for per-endpoint telemetry.</p>",
            _filter("probes", "Filter probes"),
            _table(head + [_sort_th("NTP Drift"), _sort_th("Health", "l")], trs, "probes"),
            NA_FOOTNOTE,
        )
    ]
    return _seo_page(
        lb,
        "Third-Party Cloud Probe Fleet Status",
        f"{cfg['brand_name']} — Third-Party Probe Fleet Status",
        meta,
        "/status/",
        [("Probes", "/status/")],
        f"Live health status of the {len(cities)} third-party cloud Web3 RPC benchmark probes: cloud, region, "
        "ASN, heartbeat UTC and NTP drift.",
        body,
        "/status/",
        og_image="/og/status.png",
    )


def render_404_html(lb: dict[str, Any] | None = None) -> str:
    cfg = site_cfg(lb)
    body = "\n".join(
        [
            _header("404 — Page Not Found", '<a href="/">&larr; Back to leaderboard</a>'),
            _section(
                "This page does not exist",
                "<p class='note'>Comparison pages use alphabetically sorted provider slugs. Try the "
                '<a href="/">leaderboard</a>, <a href="/providers/">providers</a>, <a href="/chains/">chains</a>, the '
                '<a href="/status/">probe status</a>, <a href="/llms.txt">/llms.txt</a> or the <a href="/sitemap.xml">sitemap</a>.</p>',
            ),
        ]
    )
    return _page(
        f"404 — {cfg['brand_name']}",
        f"Page not found on {cfg['brand_name']}, the independent Web3 RPC benchmark.",
        "/404",
        body,
        noindex=True,
        lb=lb,
    )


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
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{html.escape(base + p, quote=False)}</loc></url>\n" for p in urls)
        + "</urlset>\n"
    )
