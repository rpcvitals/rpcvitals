#!/usr/bin/env python3
"""Dashboard section renderers (main leaderboard table, KPIs, Pareto SVG, heatmap, workloads, race, 7d trend).

Depends strictly downward on ``page_shell``, ``render_ai``, and ``scoring`` (zero import cycles).
"""

from __future__ import annotations

import json
from typing import Any, Callable

import page_shell as ps
import render_ai as ai

NA = ps.NA
NA_FOOTNOTE = ps.NA_FOOTNOTE
NOT_MEASURED = ps.NOT_MEASURED
PARETO_DOT, PARETO_FRONT, PARETO_UNPRICED = ps.PARETO_DOT, ps.PARETO_FRONT, ps.PARETO_UNPRICED
PRESETS = ps.PRESETS
SVG_FONT, SVG_GRID, SVG_H, SVG_MUTED, SVG_SURFACE, SVG_TEXT, SVG_W = (
    ps.SVG_FONT, ps.SVG_GRID, ps.SVG_H, ps.SVG_MUTED, ps.SVG_SURFACE, ps.SVG_TEXT, ps.SVG_W,
)
_DIM_KEYS = ps._DIM_KEYS
all_chains = ps.all_chains
chain_label = ps.chain_label
chain_path = ps.chain_path
charts = ps.charts
esc = ps.esc
heat_class = ps.heat_class
human = ps.human
paid_mix_cell = ps.paid_mix_cell
_card = ps._card
_chain_icon = ps._chain_icon
_chain_support = ps._chain_support
_docs_link = ps._docs_link
_dv = ps._dv
_ext = ps._ext
_filter = ps._filter
_icon = ps._icon
_nice_axis = ps._nice_axis
_plot_num = ps._plot_num
_pricing_link = ps._pricing_link
_prov_cell = ps._prov_cell
_section = ps._section
_short = ps._short
_sort_th = ps._sort_th
_stack_svg = ps._stack_svg
_support_cell = ps._support_cell
_table = ps._table
_tier_dims = ps._tier_dims
_time = ps._time
_usd = ps._usd
_val = ps._val
_verify_btn = ps._verify_btn

import scoring  # noqa: E402


def pareto_points(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    priced, unpriced = [], []
    for r in rows:
        name = str(r.get("provider") or r.get("name") or "?")
        x = _plot_num(r.get("x") if r.get("x") is not None else r.get("global_hub_p50_ms"))
        if x is None:
            continue
        y_raw = (
            r.get("y")
            if r.get("y") is not None
            else (
                r.get("effective_usd_per_1m_mix")
                if r.get("effective_usd_per_1m_mix") is not None
                else (r.get("cost_usd_per_1m_cu") if r.get("has_paid_tier", True) else None)
            )
        )
        y = _plot_num(y_raw)
        (priced if y is not None else unpriced).append({"name": name, "x": x, "y": y})
    return priced, unpriced


def pareto_front(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_name = {p["name"]: p for p in points}
    return [by_name[n] for n in scoring.compute_pareto_frontier(points, x_key="x", y_key="y", id_key="name")]


def _tick(v: float) -> str:
    return ai.fmt(v, digits=2 if v < 10 else 0)


def _label_box(x: float, y: float, w: float, anchor: str) -> tuple[float, float, float, float]:
    x0 = x - w if anchor == "end" else x
    return x0, y - SVG_FONT * 0.8, x0 + w, y + SVG_FONT * 0.25


def _overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _place_labels(
    dots: list[tuple[float, float, str]], bounds: tuple[float, float, float, float]
) -> list[tuple[float, float, str]]:
    placed = [(cx - 7, cy - 7, cx + 7, cy + 7) for cx, cy, _ in dots]
    out = []
    for cx, cy, text in dots:
        w = len(text) * SVG_FONT * 0.56
        cands = [
            (cx + 10, cy - 8, "start"),
            (cx + 10, cy + 20, "start"),
            (cx - 10, cy - 8, "end"),
            (cx - 10, cy + 20, "end"),
            (cx, cy - 14, "middle"),
            (cx, cy + 28, "middle"),
        ]
        best = None
        for lx, ly, anchor in cands:
            box = _label_box(lx - (w / 2 if anchor == "middle" else 0), ly, w, "start" if anchor == "middle" else anchor)
            inside = bounds[0] <= box[0] and box[2] <= bounds[2] and bounds[1] <= box[1] and box[3] <= bounds[3]
            if inside and not any(_overlaps(box, b) for b in placed):
                best = (lx, ly, anchor, box)
                break
        if best is None:
            anchor = "end" if cx + 10 + w > bounds[2] else "start"
            lx = cx - 10 if anchor == "end" else cx + 10
            best = (lx, cy - 8, anchor, _label_box(lx, cy - 8, w, anchor))
        placed.append(best[3])
        out.append(best[:3])
    return out


def render_pareto_svg(providers: list[dict[str, Any]], width: int = SVG_W, height: int = SVG_H) -> str:
    pts, unpriced = pareto_points(providers)
    uses_mix = any(ai.num(r.get("effective_usd_per_1m_mix")) is not None for r in providers)
    y_label = "Effective cost ($/1M mix)" if uses_mix else "Est. cost ($/1M CU)"
    head = (
        f'<svg class="pareto-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'preserveAspectRatio="xMidYMid meet" role="img" aria-label="Pareto frontier: Global P50 latency vs {esc(y_label)}">'
    )
    if not pts and not unpriced:
        return (
            head
            + f'<text x="{width / 2:.0f}" y="{height / 2:.0f}" fill="{SVG_MUTED}" font-size="{SVG_FONT}" '
            'text-anchor="middle">No latency/cost pairs in this snapshot yet.</text></svg>'
        )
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
        out.append(
            f'<line x1="{ml}" x2="{ml + pw}" y1="{sy(t):.1f}" y2="{sy(t):.1f}" stroke="{SVG_GRID}" stroke-width="1"/>'
            f'<text x="{ml - 8}" y="{sy(t) + 5:.1f}" fill="{SVG_MUTED}" {font} text-anchor="end">{esc(_usd(t))}</text>'
        )
    for t in x_ticks:
        out.append(
            f'<text x="{sx(t):.1f}" y="{mt + ph + 22}" fill="{SVG_MUTED}" {font} text-anchor="middle">{esc(_tick(t))}</text>'
        )
    out.append(
        f'<text x="{ml + pw / 2:.0f}" y="{mt + ph + 46}" fill="{SVG_MUTED}" {font} text-anchor="middle">'
        "Global P50 latency (ms, lower is better)</text>"
        f'<text x="18" y="{mt + ph / 2:.0f}" fill="{SVG_MUTED}" {font} text-anchor="middle" '
        f'transform="rotate(-90 18 {mt + ph / 2:.0f})">{esc(y_label)}</text>'
    )
    # Dots sit at the measured P50; a row the scored verdict already ruled out (a failed hub) never joins the drawn frontier.
    ruled_out = {str(r.get("provider") or r.get("name") or "?") for r in providers if r.get("is_pareto_optimal") is False}
    front = pareto_front([p for p in pts if p["name"] not in ruled_out])
    front_names = {p["name"] for p in front}
    if len(front) > 1:
        coords = " ".join(f"{sx(p['x']):.1f},{sy(p['y']):.1f}" for p in front)
        out.append(
            f'<polyline class="pareto-front-line" points="{coords}" fill="none" stroke="{PARETO_FRONT}" stroke-width="2"/>'
        )
    band_y = mt + ph + 82
    if unpriced:
        out.append(
            f'<text x="{ml - 8}" y="{band_y + 5}" fill="{SVG_MUTED}" {font} text-anchor="end">Unpriced</text>'
            f'<line x1="{ml}" x2="{ml + pw}" y1="{band_y}" y2="{band_y}" stroke="{SVG_GRID}" stroke-dasharray="4 4"/>'
        )
    dots: list[tuple[float, float, str, str, dict[str, Any]]] = []
    for p in sorted(pts, key=lambda p: (p["x"], p["y"], p["name"])):
        dots.append((sx(p["x"]), sy(p["y"]), "front" if p["name"] in front_names else "dominated", p["name"], p))
    for p in sorted(unpriced, key=lambda p: (p["x"], p["name"])):
        dots.append((sx(p["x"]), band_y, "unpriced", p["name"], p))
    labels = _place_labels([(cx, cy, _short(n)) for cx, cy, _, n, _ in dots], (4.0, 4.0, width - 4.0, height - 4.0))
    color = {"front": PARETO_FRONT, "dominated": PARETO_DOT, "unpriced": PARETO_UNPRICED}
    for (cx, cy, kind, name, p), (lx, ly, anchor) in zip(dots, labels):
        tip = (
            f"{name}: P50 {ai.fmt(p['x'], ' ms')} · "
            + ("Unpriced (no verified list price)" if kind == "unpriced" else _usd(p["y"]) + (" /1M mix" if uses_mix else " /1M CU"))
            + (" · Pareto-optimal" if kind == "front" else "")
        )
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
        legend.append(
            f'<circle data-legend="{k}" cx="{lx + 6:.0f}" cy="20" r="6" fill="{color[k]}"/>'
            f'<text x="{lx + 18:.0f}" y="26" fill="{SVG_TEXT}" {font}>{names[k]}</text>'
        )
        lx += 30 + len(names[k]) * SVG_FONT * 0.56
    out.append("".join(legend) + "</g></svg>")
    return "".join(out)


def _compare_href(lb: dict[str, Any], row: dict[str, Any]) -> str:
    rival = next((r for r in lb.get("providers") or [] if r.get("provider") != row.get("provider")), None)
    if rival is None:
        return ""
    slug = ai.compare_slug(str(row.get("provider")), str(rival.get("provider")))
    return f'<a href="{esc(ai.compare_html_path(lb.get("tier"), slug))}">vs {esc(rival.get("provider"))}</a>'


def _score_pop(lb: dict[str, Any], r: dict[str, Any]) -> str:
    dims, m = r.get("scores") or {}, ai.provider_meta(lb, r)
    rows = "".join(
        f"<dt>{esc(label)} ({w}%)</dt><dd>{ai.fmt(dims.get(k)) if w else 'N/A (Paid only)'}</dd>"
        for k, label, w in _tier_dims(lb)
    )
    rows += (
        f"<dt>Coverage</dt><dd>{ai.fmt(m['coverage_pct'], '%')}</dd><dt>Rank status</dt><dd>{esc(m['rank_status'])}</dd>"
        f"<dt>Provisional</dt><dd>{'yes' if m['provisional'] else 'no'}</dd><dt>Score range</dt><dd>{esc(ai.score_range(m))}"
        f"</dd><dt>Sample N</dt><dd>{ai.fmt(m['sample_n'])} / {len(ai.hubs_of(lb)) or 8} hubs</dd>"
    )
    return (
        f"<details class='score-pop'><summary>{ai.fmt(ai.provider_score(r))}</summary>"
        f"<div class='pop' role='tooltip'><dl>{rows}</dl></div></details>"
    )


def _toolbar(lb: dict[str, Any], tid: str) -> str:
    opts = "".join(f"<option value='{esc(c)}'>{esc(chain_label(c))}</option>" for c in all_chains(lb))
    tier_w = {k: w for k, _, w in _tier_dims(lb)}
    presets = "<p class='note preset-note'>The chain filter hides providers without that chain.</p>"
    if not ai.ranking_paused(lb):  # a paused snapshot publishes no dimension scores to re-weight
        presets = "<span class='meta'>Weights</span>" + "".join(
            f'<button class="preset-btn" type="button" data-preset="{k}" '
            f'data-weights="{esc(json.dumps(tier_w if k == "balanced" else w))}" '
            f'aria-pressed="{"true" if k == "balanced" else "false"}">{esc(label)}</button>'
            for k, label, w in PRESETS
        ) + (
            "<p class='note preset-note'>Preview only &mdash; official ranking unchanged. Presets re-weight the published "
            "6-dim scores in your browser and the chain filter hides providers without that chain.</p>"
        )
    return (
        f"<div class='toolbar' data-target='{tid}' role='group' aria-label='Preview controls'>"
        f"<label class='meta' for='chain-{tid}'>Chain</label><select id='chain-{tid}' class='chain-select'>"
        f"<option value='all'>All chains</option>{opts}</select>{presets}</div>"
    )


def _main_table(lb: dict[str, Any], anchor: bool) -> str:
    n, tier, paid = len(ai.hubs_of(lb)), esc(lb.get("tier", "public")), ai.is_paid(lb.get("tier"))
    m_hubs = ai.measured_hubs_of(lb)
    m = len(m_hubs)
    hub_col = (
        "Latency P50"
        if m == 0
        else (f"1/{n}-Hub ({m_hubs[0]}) P50" if m == 1 else (f"{m}/{n}-Hub Avg / P50" if m < n else f"{n}-Hub Avg / P50"))
    )
    base, tid, trs = "/paid/compare/" if paid else "/compare/", f"lb-{tier}", []
    paused = ai.ranking_paused(lb)
    for i, r in enumerate(lb.get("providers") or [], 1):
        m_meta, name, dims = ai.provider_meta(lb, r), str(r.get("provider")), r.get("scores") or {}
        dj = json.dumps({k: ai.num(dims.get(k)) for k in _DIM_KEYS if ai.num(dims.get(k)) is not None})
        chains = " ".join(c for c in all_chains(lb) if _chain_support(lb, name, c))
        c, f, rel = (
            f"<td{_dv(v)}>{_val(v, u, dg)}</td>"
            for v, u, dg in (
                (m_meta["coverage_pct"], "%", 1),
                (r.get("total_data_freshness_ms"), " ms", 1),
                (r.get("reliability_pct"), "%", 2),
            )
        )
        lat_cell = (
            _val(r.get("global_hub_p50_ms"), " ms")
            if m <= 1
            else f"{_val(r.get('global_hub_avg_ms'))} / {_val(r.get('global_hub_p50_ms'), ' ms')}"
        )
        mix_cell = paid_mix_cell(r)
        trs.append(
            f"<tr data-q=\"{esc(name)}\" data-rank=\"{'' if paused else i}\" data-dims=\"{esc(dj)}\" data-chains=\"{esc(chains)}\">"
            f"<td{_dv(m_meta['rank'])}>{_prov_cell(lb, r, link=not paid)}</td><td{_dv(ai.provider_score(r))}><span class='score-cell'>"
            f"{_stack_svg(dims, lb)}{_score_pop(lb, r)}<span class='pv' hidden></span></span></td>{mix_cell}{c}"
            f"<td{_dv(r.get('global_hub_p50_ms' if m <= 1 else 'global_hub_avg_ms'))}>{lat_cell}</td>"
            f"{f}{rel}<td class='l'>{_verify_btn(r.get('verify_curl'))}</td><td class='l'><label class='pick'><input type='checkbox' "
            f"class='compare-pick' data-slug='{esc(ai.slugify_provider(name))}' data-name='{esc(name)}' data-base='{base}' "
            f"aria-label='Select {esc(name)} to compare' />Pick</label> {_compare_href(lb, r)}</td></tr>"
        )
    weights = ", ".join(f"{label} {w}%" for _, label, w in _tier_dims(lb))
    head = [
        _sort_th("Provider", "l"),
        _sort_th("6-Dim Score"),
        _sort_th("Paid $/1M Mix"),
        _sort_th("Coverage"),
        _sort_th(hub_col),
        _sort_th("Total Data Freshness"),
        _sort_th("Reliability"),
        "<th class='l'>Self-Verify</th>",
        "<th class='l'>Compare</th>",
    ]
    return _section(
        "1. 6-Dim Composite Leaderboard",
        f"<p class='note rank-paused'>{esc(ai.ranking_notice(lb))} Providers are listed alphabetically.</p>" if paused else
        f"<p class='note'>Weights: {esc(weights)}. Hover, tap or focus a score for its 6-dim breakdown (bar segments "
        "use the same order); click a column header to sort; tick two providers to compare them. Rows below "
        f"{int(scoring.MIN_RANK_COVERAGE * 100)}% measured coverage are provisional and unranked.</p>",
        _toolbar(lb, tid),
        _filter(tid, "Filter providers"),
        _table(head, trs, tid),
        NA_FOOTNOTE,
        attrs=" id='compare'" if anchor else "",
    )


def _kpis(lb: dict[str, Any], lowest_mix_kpi: tuple[str, str] | None = None) -> str:
    """Headline cards. Only formally ranked rows can lead one: with none, the card stays empty instead of promoting a row."""
    pool = [r for r in lb.get("providers") or [] if not ai.provider_meta(lb, r)["provisional"]]
    out = [_card("Lowest Paid $/1M Mix", *lowest_mix_kpi)] if lowest_mix_kpi else []
    if ai.ranking_paused(lb):
        return "    <div class='kpis'>" + "".join(out) + _card("Global Ranking", "Paused", esc(ai.ranking_notice(lb))) + "</div>"
    for label, fn, sign, unit in (
        ("Fastest Global P50", lambda r: r.get("global_hub_p50_ms"), 1, " ms"),
        ("Freshest Block Data", lambda r: r.get("total_data_freshness_ms"), 1, " ms"),
        ("Top Core Vitals", ai.provider_score, -1, " / 100"),
    ):
        cand = [(sign * ai.num(fn(r)), i, r) for i, r in enumerate(pool) if ai.num(fn(r)) is not None]
        best = min(cand, key=lambda c: c[:2]) if cand else None
        val, sub = (
            (ai.fmt(sign * best[0], unit), _icon(str(best[2].get("provider"))) + esc(best[2].get("provider")))
            if best
            else (NA, NOT_MEASURED)
        )
        out.append(_card(label, val, sub))
    return "    <div class='kpis'>" + "".join(out) + "</div>"


def _excluded_section(lb: dict[str, Any]) -> str:
    rows = ai.excluded_providers(lb)
    trs = []
    for e in rows:
        links = " ".join(x for x in (_docs_link(e), _pricing_link(e)) if x) or NA
        trs.append(
            f"<tr><td><strong>{esc(e['provider'])}</strong></td><td class='l'>{esc(human(e['kind_label']))}</td>"
            f"<td class='l'>{esc(human(e['reason'])) or NA}</td><td class='l'>{links}</td></tr>"
        )
    return (
        _section(
            "Not Ranked (Excluded From This Tier)",
            "<p class='note'>No keyless public endpoint, documentation demo endpoint or keyed-only access: "
            "listed for transparency, never scored or ranked.</p>",
            _table(["Provider", "<th class='l'>Endpoint</th>", "<th class='l'>Reason</th>", "<th class='l'>Links</th>"], trs),
            attrs=" class='excluded'",
        )
        if rows
        else ""
    )


def _heatmap(lb: dict[str, Any]) -> str:
    rows, hubs, tid = lb.get("providers") or [], ai.hubs_of(lb), f"heat-{esc(lb.get('tier', 'public'))}"
    trs = [
        f"<tr><td><strong>{esc(city)}</strong></td>"
        + "".join(
            f"<td class='{heat_class(v)}'{_dv(v)}>{_val(v, ' ms')}</td>"
            for v in ((r.get("hubs_ms") or {}).get(city) for r in rows)
        )
        + "</tr>"
        for city in hubs
    ]
    return _section(
        f"3. {len(hubs)}-Hub Regional Latency Heatmap (Real POST ms: Green &le;20ms, Yellow &le;80ms, Red &gt;80ms)",
        _filter(tid, "Filter provider columns"),
        _table([_sort_th("Hub City")] + [_sort_th(esc(r.get("provider"))) for r in rows], trs, tid, " data-filter='cols'"),
    )


def _workload_section(lb: dict[str, Any], anchor: bool) -> str:
    provs, attrs = ai.workload_providers(lb), " class='real-workload'" + (" id='workloads'" if anchor else "")
    title = "4. Real-Workload Track (Deep Archive + eth_getLogs 1M-Block Backfill + Multi-Chain Coverage)"
    if not provs:
        return _section(
            title,
            "<p class='empty'>No Real-Workload samples in this snapshot yet. Deep Archive success, eth_getLogs "
            "span and estimated 1M-block backfill bills appear here once the 15-minute workload probes report.</p>",
            attrs=attrs,
        )
    cols = [("success_pct", "%"), ("oldest_block", ""), ("max_block_span", ""), ("backfill_1m_seconds", " s")]
    trs = []
    for p in provs:
        w = ai.workload_for(lb, p)
        usd = NA if ai.num(w.get("backfill_1m_usd")) is None else _usd(w.get("backfill_1m_usd"))
        trs.append(
            f"<tr><td><strong>{esc(p)}</strong></td>"
            + "".join(f"<td{_dv(w.get(k))}>{_val(w.get(k), u)}</td>" for k, u in cols)
            + f"<td{_dv(w.get('backfill_1m_usd'))}>{usd}</td></tr>"
        )
    head = [
        _sort_th(h)
        for h in (
            "Provider",
            "Deep Archive Success",
            "Oldest Block OK",
            "getLogs Max Span",
            "1M-Block Backfill estimated (lower-bound)",
            "Backfill Bill estimated (lower-bound)",
        )
    ]
    parts = [f"<p class='note'>{esc(ai.ESTIMATE_NOTE)}</p>", _table(head, trs)]
    chains = ai.workload_chains(lb)
    if chains:
        rows = [
            f"<tr><td><strong>{esc(p)}</strong></td>{''.join(_support_cell(_chain_support(lb, p, c)) for c in chains)}</tr>"
            for p in provs
        ]
        parts += [
            "<h3>Multi-Chain Coverage Matrix</h3>",
            _table(
                ["Provider"]
                + [
                    f"<a class='chain-th' href='{esc(chain_path(c))}'>{_chain_icon(c)}{esc(chain_label(c))}</a>"
                    for c in chains
                ],
                rows,
            ),
        ]
    return _section(title, *parts, NA_FOOTNOTE, attrs=attrs)


def _pareto_section(lb: dict[str, Any]) -> str:
    rows = lb.get("providers") or []
    title, attrs = "5. Latency &times; Cost Pareto Frontier", " class='pareto'"
    if ai.ranking_paused(lb):
        return _section(title, f"<p class='note pareto-public-note'>{esc(ai.ranking_notice(lb))} "
                        "<a href=\"/pricing/\">Compare published effective $/1M requests &rarr;</a></p>", attrs=attrs)
    has_priced = any(r.get("is_pareto_optimal") is not None for r in rows) or ai.is_paid(lb.get("tier"))
    note = (
        "<p class='note'>Lower-left is better: measured P50 latency vs verified published effective $/1M requests. "
        "Pareto-optimal points are not beaten on both latency and price by any other provider; quote-only and community "
        "public-only endpoints are shown as Unpriced. <a href=\"/pricing/\">Full pricing &amp; TCO &rarr;</a></p>"
        f"<div class='chart-wrap'>{render_pareto_svg(rows)}</div>"
        if has_priced
        else "<p class='note pareto-public-note'>No verified paid list prices in this snapshot. <a href=\"/pricing/\">Compare published "
        "effective $/1M requests, CU math &amp; full TCO across all providers &rarr;</a></p>"
    )
    return _section(title, note, attrs=attrs)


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
        tds = "".join(
            f"<td class='{heat_class(d.get(p))}'{_dv(d.get(p))}>+{ai.fmt(d[p], ' ms')}</td>"
            if ai.num(d.get(p)) is not None
            else f"<td data-v=''>{NA}</td>"
            for p in provs
        )
        trs.append(
            f"<tr><td{_dv(s.get('block'))}>#{esc(s.get('block'))}</td><td class='l'>{esc(s.get('leader')) or NA}</td>{tds}"
            f"<td class='l'>{_time(s.get('slot_timestamp'))}</td></tr>"
        )
    leader = "First Seen" if ai.ranking_paused(lb) else "Leader (#1)"
    head = [_sort_th("Block"), _sort_th(leader, "l")] + [_sort_th(f"&Delta; {esc(p)}") for p in provs]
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
    return (
        _section(
            "7. 7-Day ETH P50 Trend",
            "<p class='note'>Daily ETH head P50 per provider over the last 7 days (lower is "
            "better), from the same published snapshots.</p><p class='scroll-hint' aria-hidden='true'>Swipe chart sideways "
            f"for full detail &rarr;</p><div class='chart-wrap'>{svg}</div>",
            attrs=" class='trend-7d'",
        )
        if svg
        else ""
    )


def _tier_sections(lb: dict[str, Any], anchors: bool = False, pricing_sec: str = "") -> str:
    trend = _trend_section(lb)
    return "\n".join(
        x
        for x in (
            _main_table(lb, anchors),
            _excluded_section(lb),
            pricing_sec,
            _heatmap(lb),
            _workload_section(lb, anchors),
            _pareto_section(lb),
            _race_section(lb),
            trend,
        )
        if x
    )
