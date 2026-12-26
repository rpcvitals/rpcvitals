"""/pricing/ page: effective Web3 RPC cost per 1M requests, a browser-side monthly TCO estimator and a pricing x
capability x live-performance panorama.

Every provider, price, allowance and limit comes from ``pricing_doc["providers"]`` (built from the public provider
configuration, NR-03); nothing provider-specific is hardcoded here. No ``style=`` or inline handlers: the estimator
reads compact ``data-*`` JSON from the pinned site script, so the CSP hashes stay valid. Each FAQ string feeds both the
visible ``<details>`` and the FAQPage JSON-LD.
"""

from __future__ import annotations

import json
import math
from typing import Any

try:
    import render_ai as ai
    import render_html as rh
    import render_seo_pages as seo
    import charts
except ImportError:  # package-style import
    from . import charts, render_ai as ai, render_html as rh, render_seo_pages as seo  # type: ignore[no-redef]

PATH, OG = "/pricing/", "/og/pricing.png"
API_JSON, API_MD = "/api/v1/pricing.json", "/api/v1/pricing.md"
DEFAULT_PRESET, DEFAULT_VOL = "defi_bot", 50
PRICING_KEYS = ("has_paid_tier", "usd_per_1m_cu", "entry_base_usd_mo", "free_included_units", "block_number_cu", "eth_call_cu",
                "getlogs_cu_per_call", "archive_cu_multiplier")
MIX_LABELS = {"eth_call": "eth_call", "eth_blockNumber": "eth_blockNumber", "eth_getLogs": "eth_getLogs",
              "archive_read": "archive reads"}
QUOTE = "<span class='cell-na' title='Quote / Console pricing only'>Quote</span>"
PUBLIC_ONLY = "<span class='cell-na' title='Community public-only endpoint; no commercial paid tier or SLA'>Public-only ($0)</span>"
NO_PAID_SLA = "<span class='cell-na' title='No commercial paid tier or SLA for high-volume production'>No Paid SLA</span>"


# ---------------------------------------------------------------- small helpers
def _usd(v: Any, zero: str = "Free ($0)") -> str:
    n = ai.num(v)
    return QUOTE if n is None else zero if n == 0 else f"${n:,.2f}"


def _txt(v: Any) -> str:
    s = str(v or "").strip()
    return rh.esc(s) if s else rh.NA


def _jnum(v: Any) -> float | int | None:
    n = ai.num(v)
    return None if n is None else int(n) if float(n).is_integer() else round(float(n), 6)


def _jattr(obj: Any) -> str:
    """Compact JSON in a single-quoted attribute (only ``& ' < >`` escaped, no ``&quot;`` bloat)."""
    raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=True)
    return "'" + raw.replace("&", "&amp;").replace("'", "&#39;").replace("<", "&lt;").replace(">", "&gt;") + "'"


def _x(v: float) -> str:
    return f"{v:,.0f}" if v >= 10 else f"{round(v, 1):g}"


def _who(p: dict[str, Any], linked: set[str], icon: bool = False) -> str:
    name = str(p.get("provider"))
    s = f"<strong>{rh.esc(name)}</strong>"
    s = f"<a href='{rh.esc(rh.provider_path(p))}'>{s}</a>" if name in linked else s
    return f"<div class='prov'>{rh._icon(name)}{s}</div>" if icon else s


def _order(p: dict[str, Any]) -> tuple[bool, bool, float, str]:
    mix = ai.num(p.get("effective_usd_per_1m_mix"))
    return not bool(p.get("has_paid_tier", True)), mix is None, mix or 0.0, str(p.get("provider")).lower()


def _lowest(provs: list[dict[str, Any]], key: str) -> tuple[float, str] | None:
    pool = [(n, str(p.get("provider"))) for p in provs if (n := ai.num(p.get(key))) is not None and n > 0]
    return min(pool) if pool else None


def _mix_text(weights: Any) -> str:
    w = [(k, n) for k, v in (weights.items() if isinstance(weights, dict) else ()) if (n := ai.num(v)) is not None]
    return ", ".join(f"{n * 100:.0f}% {MIX_LABELS.get(k, k)}" for k, n in sorted(w, key=lambda kv: -kv[1])) \
        or "a fixed published blend of head, call, log and archive requests"


def _multiplier_range(provs: list[dict[str, Any]]) -> tuple[float, float] | None:
    """Heavy-call multiplier (eth_getLogs units / eth_blockNumber units) across providers with both published."""
    r = [g / b for p in provs if (b := ai.num(p.get("block_number_cu"))) and (g := ai.num(p.get("getlogs_cu_per_call")))]
    return (min(r), max(r)) if len(r) > 1 and max(r) > min(r) else None


def _usd_label(v: float | None) -> str:
    return "Quote" if v is None else "$0" if v == 0 else f"${v:,.2f}"


def _compact_axis(max_val: float) -> tuple[float, list[float]]:
    step = 5.0 if max_val <= 20 else (10.0 if max_val <= 50 else 20.0)
    hi = max(step, math.ceil(max_val / 5.0) * 5.0)
    ticks = [0.0]
    v = step
    while v < hi - 1e-6:
        ticks.append(v)
        v += step
    ticks.append(hi)
    return hi, ticks


def render_pricing_bars_svg(rows: list[dict[str, Any]], width: int = 720) -> str:
    """Grouped horizontal bars per priced commercial provider on one compact USD axis, with non-list providers footnoted."""
    width = charts._size(width, 720, 360, 2400)
    head = "Effective USD per 1M requests: Standard Mix vs eth_getLogs (lower is better)"
    data = [(charts._name(p, ""), charts._num(p.get("effective_usd_per_1m_mix")), charts._num(p.get("usd_per_1m_getlogs")),
             bool(p.get("has_paid_tier", True))) for p in (charts._prov(r) for r in rows or [])]
    data = [d for d in data if d[0]]
    priced = [d for d in data if d[3] and (d[1] is not None or d[2] is not None)]
    unpriced = [d for d in data if d not in priced]
    vals = [v for _n, a, b, _paid in priced for v in (a, b) if v is not None]
    if not vals:
        return (charts._open(width, 140, "chart-svg pricing-svg", head, panel=True)
                + charts._text(width / 2, 76, "No published per-request prices in this snapshot yet.", 16, charts.MUTED, "middle")
                + "</svg>")
    ml, mr, top, row_h, bar_h, gap = 158, 160, 74, 50, 16, 4
    pw, bottom = width - ml - mr, top + row_h * len(priced)
    hi, ticks = _compact_axis(max(vals))
    sx = lambda v: ml + pw * v / hi  # noqa: E731
    foot_h = 26 if unpriced else 0
    out = [charts._open(width, bottom + 52 + foot_h, "chart-svg pricing-svg", head, panel=True),
           f'<g class="pr-legend">{charts._dot(24, 24, 6, charts.SERIES_A, charts.PANEL)}{charts._text(36, 30, "Standard Mix $/1M reqs", 15)}'
           f'{charts._dot(252, 24, 6, charts.SERIES_B, charts.PANEL)}{charts._text(264, 30, "eth_getLogs $/1M reqs", 15)}</g>',
           charts._text(width - 14, 30, "Mix / getLogs", 15, charts.MUTED, "end"),
           charts._text(24, 54, "Published commercial list rates · lower is better", 14, charts.MUTED)]
    for t in ticks:
        out.append(f'<line x1="{sx(t):.1f}" x2="{sx(t):.1f}" y1="{top - 8}" y2="{bottom}" stroke="{charts.GRID}" '
                   'stroke-width="1"/>' + charts._text(sx(t), bottom + 20, "$" + charts._tick(t), 15, charts.MUTED, "middle"))
    out.append(charts._text(ml + pw / 2, bottom + 42, "USD per 1M requests (lower is better)", 15, charts.MUTED, "middle"))
    for i, (name, a, b, _paid) in enumerate(priced):
        y0 = top + i * row_h + (row_h - 2 * bar_h - gap) / 2
        tip = f"{name}: Standard Mix {_usd_label(a)} · eth_getLogs {_usd_label(b)} per 1M requests"
        g = [f'<g class="pr-row" data-provider="{charts.esc(name)}"><title>{charts.esc(tip)}</title>',
             charts._text(ml - 12, y0 + bar_h + 7, charts._short(name, 16), 15, charts.TEXT, "end")]
        for j, (v, color) in enumerate(((a, charts.SERIES_A), (b, charts.SERIES_B))):
            by = y0 + j * (bar_h + gap)
            if v is None:
                g.append(f'<rect x="{ml}" y="{by:.1f}" width="{pw}" height="{bar_h}" rx="3" fill="{charts.MISSING_TRACK}" '
                         f'fill-opacity="0.06" stroke="{charts.MISSING_TRACK}" stroke-opacity="0.35" stroke-dasharray="4 4"/>'
                         + charts._text(ml + 8, by + bar_h - 3, "Quote / Console", 14, charts.MUTED))
            elif v == 0:
                g.append(f'<rect x="{ml}" y="{by:.1f}" width="3" height="{bar_h}" rx="1.5" fill="{color}"/>'
                         + charts._text(ml + 10, by + bar_h - 3, "Free ($0)", 15, charts.TEXT))
            else:
                g.append(charts._hbar(ml, sx(v), by, bar_h, color))
        g.append(charts._text(width - 14, y0 + bar_h + 7, f"{_usd_label(a)} / {_usd_label(b)}", 15, charts.TEXT, "end") + "</g>")
        out.append("".join(g))
    if unpriced:
        notes = [f"{n} ({'Public-only (No Paid SLA)' if not paid else 'Quote / Console'})" for n, _a, _b, paid in unpriced]
        out.append(charts._text(24, bottom + 68, "Not plotted (no public $/1M list rate): " + " · ".join(notes), 13, charts.MUTED))
    return "".join(out) + "</svg>"


# ---------------------------------------------------------------- page
def render_pricing_html(lb: dict[str, Any], pricing_doc: dict[str, Any]) -> str:
    lb, doc = lb if isinstance(lb, dict) else {}, pricing_doc if isinstance(pricing_doc, dict) else {}
    cfg = rh.site_cfg(lb)
    brand, o, repo = cfg["brand_name"], cfg["site_origin"], cfg["public_repo_url"]
    provs = sorted((p for p in doc.get("providers") or [] if isinstance(p, dict) and p.get("provider")), key=_order)
    n = len(provs)
    by_name = {str(r.get("provider")): r for r in lb.get("providers") or [] if isinstance(r, dict)}
    linked = set(by_name)
    verified_at = str(doc.get("verified_at") or "").strip() or "not yet verified"
    presets = {str(k): v for k, v in (doc.get("workload_presets") or {}).items() if isinstance(v, dict)}
    dflt = DEFAULT_PRESET if DEFAULT_PRESET in presets else next(iter(presets), "")
    vol = _jnum((presets.get(dflt) or {}).get("monthly_reqs_m")) or DEFAULT_VOL
    mix_text, mult = _mix_text(doc.get("standard_mix_weights")), _multiplier_range(provs)
    mult_txt = (f"the heavy-call multiplier (eth_getLogs versus eth_blockNumber units) ranges from {_x(mult[0])}x to "
                f"{_x(mult[1])}x across the {n} providers below" if mult else
                "per-method multipliers differ widely between providers")

    # ---- KPIs
    def win(t: tuple[float, str] | None) -> tuple[str, str]:
        return (f"${t[0]:,.2f}", rh._icon(t[1]) + rh.esc(t[1])) if t else (rh.NA, "No paid list price published")

    n_ver = sum(1 for p in provs if p.get("verified") is True)
    free = [p for p in provs if ai.num(p.get("entry_base_usd_mo")) == 0 and (ai.num(p.get("free_included_units")) or 0) > 0]
    big = max(free, key=lambda p: (ai.num(p.get("free_included_units")) or 0, str(p.get("provider")))) if free else None
    big_sub = (f"Largest: {rh._icon(str(big.get('provider')))}{rh.esc(big.get('provider'))} "
               f"({rh.esc(big.get('free_allowance') or 'free allowance')})" if big else "No $0 entry tier published")
    kpis = "".join(rh._card(h, v, s) for h, v, s in [
        ("Lowest Paid Standard Mix /1M", *win(_lowest(provs, "effective_usd_per_1m_mix"))),
        ("Lowest Paid eth_getLogs /1M", *win(_lowest(provs, "usd_per_1m_getlogs"))),
        ("Published Pricing Verified", f"{n_ver} / {n}", f"Checked {rh.esc(verified_at)}"),
        ("Free Public Option", f"{len(free)} / {n}", big_sub)])
    import render_agent as ag
    takeaway = ag.render_answer_box_html(ag.answer_first_pricing_summary(doc), "Pricing Summary (Citation-Ready)")
    intro = takeaway + seo._p(
        f"{rh.esc(brand)} turns every published Web3 RPC price list into the number that actually lands on your invoice: "
        "US dollars per one million real requests. Headline prices are quoted per compute unit or credit, but each "
        "provider charges its own number of units per method, so the cheapest-looking plan is often the most expensive "
        f"for log-heavy or archive-heavy traffic. This page compares {n} providers on per-method cost, estimates a full "
        "monthly bill for common production workloads, and places every price next to the measured score and latency "
        f"from the same benchmark snapshot. List prices were last checked on {rh.esc(verified_at)}.")

    # ---- 1. effective cost per 1M requests
    cost_keys = ("usd_per_1m_cu", "usd_per_1m_block_number", "usd_per_1m_eth_call", "usd_per_1m_getlogs",
                 "effective_usd_per_1m_mix")
    t1 = [f"<tr><td>{_who(p, linked, True)}</td><td>{_txt(p.get('billing_unit'))}</td>"
          + "".join(f"<td{rh._dv(p.get(k) if p.get('has_paid_tier', True) else None)}>"
                    f"{_usd(p.get(k)) if p.get('has_paid_tier', True) else PUBLIC_ONLY}</td>" for k in cost_keys)
          + f"<td class='l'>{' '.join(x for x in (rh._docs_link(p), rh._pricing_link(p)) if x) or rh.NA}</td></tr>"
          for p in provs]
    s1 = rh._section(
        "1. Effective Cost per 1M Requests (Beyond Headline $/1M CU)",
        seo._p("Comparing headline $/1M CU prices is misleading because a compute unit is not a shared standard: every "
               f"provider weights each JSON-RPC method differently, and {rh.esc(mult_txt)}. Below, every published "
               "schedule is converted into USD per 1M actual requests for eth_blockNumber, eth_call and eth_getLogs, then "
               f"blended into a Standard Mix of {rh.esc(mix_text)}. Lower is better; Quote means no self-serve list "
               "price is published for that method."),
        "<p class='scroll-hint' aria-hidden='true'>Swipe sideways for the full chart &rarr;</p>"
        f"<div class='chart-wrap'>{render_pricing_bars_svg(provs)}</div>",
        rh._table([rh._sort_th("Provider", "l"), rh._sort_th("Unit"), rh._sort_th("Nominal $/1M Unit"),
                   rh._sort_th("eth_blockNumber /1M"), rh._sort_th("eth_call /1M"), rh._sort_th("eth_getLogs /1M"),
                   rh._sort_th("Standard Mix /1M"), "<th class='l'>Official Links</th>"], t1, "pricing-table")
        if provs else "<p class='empty'>No published pricing in this snapshot yet.</p>")

    import render_pricing_matrix as pm
    s_mat = pm.render_method_matrix_section(doc, "2. Per-Method Pricing Matrix (15 RPC Methods)")

    # ---- 3. monthly TCO estimator
    def mix_of(v: dict[str, Any]) -> dict[str, Any]:
        m = v.get("mix") if isinstance(v.get("mix"), dict) else {}
        return {str(k): j for k, w in m.items() if (j := _jnum(w)) is not None}

    btns = "".join(f"<button class='tco-preset' type='button' data-preset='{rh.esc(k)}' "
                   f"data-vol='{_jnum(v.get('monthly_reqs_m')) or ''}' data-mix={_jattr(mix_of(v))} "
                   f"aria-pressed='{'true' if k == dflt else 'false'}'>{rh.esc(v.get('label') or k)}</button>"
                   for k, v in presets.items())
    controls = (f"<div class='tco-controls' role='group' aria-label='Workload scenario'>{btns}"
                "<label class='tco-vol-label' for='tco-vol'>Monthly volume</label>"
                f"<input id='tco-vol' class='tco-vol' type='number' min='1' max='500' step='1' value='{vol}' inputmode='numeric' />"
                "<span class='tco-unit'>M requests / month</span></div>")
    t2 = []
    for p in provs:
        paid = bool(p.get("has_paid_tier", True))
        bills = p.get("preset_monthly_usd") if isinstance(p.get("preset_monthly_usd"), dict) else {}
        bill = ai.num(bills.get(dflt)) if paid else None
        eff = bill / vol if bill is not None and vol else None
        payload = {k: (bool(p.get(k)) if k == "has_paid_tier" else _jnum(p.get(k))) for k in PRICING_KEYS}
        t2.append(f"<tr data-pricing={_jattr(payload)}><td>{_who(p, linked)} {rh._pricing_link(p)}</td>"
                  f"<td class='tco-bill'{rh._dv(bill)}>{_usd(bill, '$0') if paid else NO_PAID_SLA}</td>"
                  f"<td class='tco-eff'{rh._dv(eff)}>{(_usd(eff, '$0') if eff is not None else rh.NA) if paid else rh.NA}</td>"
                  f"<td{rh._dv(p.get('entry_base_usd_mo') if paid else None)}>{_usd(p.get('entry_base_usd_mo'), '$0') if paid else NO_PAID_SLA}</td>"
                  f"<td class='l'>{_txt(p.get('free_allowance'))}</td><td class='l'>{_txt(p.get('billing_model'))}</td></tr>")
    scen = "; ".join(f"{v.get('label') or k} ({_jnum(v.get('monthly_reqs_m')) or '-'}M requests)" for k, v in presets.items())
    dflt_label = str((presets.get(dflt) or {}).get("label") or dflt or "the default scenario")
    s2 = rh._section(
        "3. Production Scenario Monthly TCO Estimator",
        seo._p("A per-request price only matters at your volume and method mix. Pick a workload preset or type a "
               "monthly volume: your browser converts the volume and mix into billed units with each provider's "
               "published per-method weights, subtracts the included free allowance, applies the unit price and takes "
               f"the greater of that overage or any fixed entry plan base fee. Presets: {rh.esc(scen) or 'none published'}."),
        controls,
        rh._table([rh._sort_th("Provider", "l"), rh._sort_th("Est. Monthly Bill"), rh._sort_th("Effective $/1M Reqs"),
                   rh._sort_th("Entry Base Fee"), "<th class='l'>Free Allowance</th>", "<th class='l'>Billing Model</th>"],
                  t2, "tco-table"),
        seo._p(f"Default view: {rh.esc(dflt_label)} at {vol}M requests per month. Community public-only endpoints are "
               "listed as reference only (No Paid SLA) and cannot be assumed to absorb 10M-100M/mo commercial traffic "
               "under fair-use limits. Estimates exclude volume discounts, committed-use contracts and taxes."))

    # ---- 3. capability x live performance panorama
    text_keys = ("free_rate_limit", "paid_rate_limit", "archive_policy", "ws_policy", "failed_req_policy", "onboarding")
    t3 = []
    for p in provs:
        row = by_name.get(str(p.get("provider")), {})
        score = p.get("score_6d") if ai.num(p.get("score_6d")) is not None else ai.provider_score(row) if row else None
        p50 = p.get("global_hub_p50_ms") if ai.num(p.get("global_hub_p50_ms")) is not None else row.get("global_hub_p50_ms")
        t3.append(f"<tr><td>{_who(p, linked)}</td>" + "".join(f"<td class='l'>{_txt(p.get(k))}</td>" for k in text_keys)
                  + f"<td{rh._dv(score)}>{rh._val(score)}</td><td{rh._dv(p50)}>{rh._val(p50, ' ms')}</td>"
                  f"<td{rh._dv(p.get('chains_covered'))}>{rh._val(p.get('chains_covered'), '', 0)}</td></tr>")
    s3 = rh._section(
        "4. Rate Limits, Capabilities &amp; Live Performance Panorama",
        seo._p("A low price is only useful if the endpoint keeps up. This table puts each provider's published free and "
               "paid rate limits, archive and WebSocket policy, failed-request billing and onboarding requirements next "
               "to its live 6-dim score, measured global hub P50 latency and number of measured chains from the same "
               "snapshot, so cost and engineering fit can be judged together."),
        rh._table([rh._sort_th("Provider", "l"), "<th class='l'>Free Rate Limit</th>", "<th class='l'>Paid Rate Limit</th>",
                   "<th class='l'>Archive Policy</th>", "<th class='l'>WebSocket</th>",
                   "<th class='l'>Failed Req Billing</th>", "<th class='l'>Onboarding</th>", rh._sort_th("Live 6-Dim Score"),
                   rh._sort_th("Live Hub P50"), rh._sort_th("Measured Chains")], t3, "pricing-panorama"),
        seo._p("Focused studies &amp; citation APIs: <a href='/benchmarks/rpc-cost/'>RPC Cost Study</a> &middot; "
               "<a href='/benchmarks/rpc-free-tier/'>Free Tiers Study</a> &middot; "
               "<a href='/benchmarks/'>All Benchmarks</a> &middot; "
               "<a href='/api/citable.json'>/api/citable.json</a> &middot; "
               f"<a href='{rh.esc(repo)}/issues/new?template=pricing-correction.yml' rel='noopener'>Submit a pricing correction on GitHub</a>"),
        rh.NA_FOOTNOTE)

    # ---- 4. FAQ (visible text == FAQPage JSON-LD)
    faq = [("Why is the headline price per 1M compute units misleading?",
            "Compute units are not a shared standard. Each provider assigns its own unit weight to every JSON-RPC method, "
            f"so two plans with the same headline price can differ several times over once real traffic is billed; {mult_txt}. "
            "Converting each schedule into USD per 1M actual requests per method, and into one weighted Standard Mix, "
            "makes the plans directly comparable."),
           ("How is the Standard Mix cost per 1M requests calculated?",
            f"The Standard Mix blends per-method prices with fixed published weights: {mix_text}. Each method costs its "
            "published unit weight times the price per 1M units, and archive reads apply the provider's published "
            f"archive multiplier. The same weights apply to every provider; all inputs are published at {o}{API_JSON}."),
           ("How accurate is the monthly TCO estimate?",
            "It is an estimate from published list prices: monthly volume times the scenario's method mix gives billed "
            "units, the included free allowance is subtracted, the unit price is applied and the greater of that overage "
            "or any fixed entry plan base fee is taken. Volume discounts, committed-use contracts, overage tiers, "
            "dedicated plans and taxes are not modelled, so confirm the final figure on each provider's official pricing page."),
           ("How often is pricing verified and how can it be corrected?",
            f"Published prices were last checked on {verified_at}; {n_ver} of {n} pricing entries are marked verified "
            "against the provider's official pricing page. Any provider or reader can submit a correction with a source "
            f"link through a pull request at {repo}, handled under the same rules for every provider.")]
    faq_html, faq_ld = seo._faq(faq)

    # ---- SEO shell
    desc = seo._fit([f"Real Web3 RPC cost per 1M requests across {n} providers: eth_call, eth_getLogs and a standard mix.",
                     "Monthly TCO estimator, rate limits and live latency."])
    title = seo._title(brand, "Web3 RPC Pricing & Real Cost per 1M Requests", "Web3 RPC Pricing & Cost Comparison",
                       "Web3 RPC Pricing Comparison")
    ds = seo._dataset(lb, f"{brand} Web3 RPC pricing and effective cost per 1M requests", desc, PATH,
                      (("application/json", API_JSON), ("text/markdown", API_MD)))
    ds["variableMeasured"] = ["Nominal USD per 1M billing units", "eth_blockNumber USD per 1M requests",
                              "eth_call USD per 1M requests", "eth_getLogs USD per 1M requests",
                              "Standard Mix USD per 1M requests", "Estimated monthly bill per workload preset"]
    ld = rh._ld_page(lb, "Pricing", PATH, desc, [("Leaderboard", "/"), ("Pricing", PATH)],
                     (ds, {"@type": "FAQPage", "mainEntity": faq_ld}))
    meta = (f"<span class='meta-item'>{rh._snap(lb)}</span>"
            f"<span class='meta-item'>Pricing verified {rh.esc(verified_at)}</span>"
            f"<span class='meta-item'><a href='{API_JSON}'>Pricing JSON</a></span>"
            f"<span class='meta-item'><a href='{API_MD}'>Pricing Markdown</a></span>"
            "<span class='meta-item'><a href='/'>&larr; Back to leaderboard</a></span>")
    body = "\n".join([rh._header("Web3 RPC Pricing & Real Cost per 1M Requests", meta), f"<div class='kpis'>{kpis}</div>",
                      intro, s1, s_mat, s2, s3, faq_html])
    return rh._page(title, desc, PATH, body, ld, lb=lb, og_image=OG, current="/pricing/",
                    extra_css=rh.assets.PRICING_CSS, extra_js=rh.assets.PRICING_JS)


def _home_pricing_doc(lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(pricing_doc, dict) and pricing_doc.get("providers"):
        return pricing_doc
    if isinstance(lb.get("pricing_panorama"), dict) and lb["pricing_panorama"].get("providers"):
        return lb["pricing_panorama"]
    try:
        import pricing_model
    except ImportError:
        from . import pricing_model  # type: ignore[no-redef]
    return pricing_model.compute_pricing_catalog(lb)


def lowest_paid_mix_kpi(lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return (value, sub_html) for the homepage 'Lowest Paid $/1M Mix' KPI card."""
    doc = _home_pricing_doc(lb, pricing_doc)
    provs = [p for p in doc.get("providers") or [] if isinstance(p, dict) and p.get("provider")]
    win = _lowest(provs, "effective_usd_per_1m_mix")
    if not win:
        return rh.NA, "No paid list price published"
    priced = sorted(float(p["effective_usd_per_1m_mix"]) for p in provs
                    if p.get("has_paid_tier", True) and ai.num(p.get("effective_usd_per_1m_mix")) is not None)
    peers = f" &middot; vs ${priced[1]:,.0f}&ndash;${priced[-1]:,.0f} peers" if len(priced) >= 2 else ""
    return (f"<a href='/pricing/'>${win[0]:,.2f}</a>",
            f"{rh._icon(win[1])}{rh.esc(win[1])}{peers}")


def paid_mix_cell(row: dict[str, Any]) -> str:
    """Compact sortable 'Paid $/1M Mix' cell for the homepage main leaderboard."""
    if row.get("has_paid_tier") is False:
        return f"<td data-v=''>{PUBLIC_ONLY}</td>"
    v = ai.num(row.get("effective_usd_per_1m_mix"))
    if v is not None:
        return f"<td{rh._dv(v)}><a href='/pricing/'>${v:,.2f}</a></td>"
    return f"<td data-v=''>{QUOTE}</td>"


def render_home_pricing_section(lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None) -> str:
    """Homepage Section 2: full 8-provider effective $/1M requests chart + 50M/mo TCO summary + /pricing/ CTA."""
    doc = _home_pricing_doc(lb, pricing_doc)
    provs = sorted((p for p in doc.get("providers") or [] if isinstance(p, dict) and p.get("provider")), key=_order)
    if not provs:
        return ""
    svg = render_pricing_bars_svg(provs)
    bills = []
    for p in provs:
        if not p.get("has_paid_tier", True):
            continue
        b = ai.num((p.get("preset_monthly_usd") or {}).get("defi_bot"))
        if b is not None:
            bills.append((b, str(p["provider"])))
    bills.sort()
    bill_txt = (" &middot; ".join(f"<strong>{rh.esc(n)}</strong> ${b:,.2f}/mo" for b, n in bills[:6])
                if bills else "")
    tco_line = (f"<p class='note'>50M reqs/mo DeFi Bot est. bill: {bill_txt}. "
                "<a href='/pricing/'>Open interactive Monthly TCO Calculator &amp; full CU breakdown &rarr;</a></p>"
                if bill_txt else
                "<p class='note'><a href='/pricing/'>Open interactive Monthly TCO Calculator &amp; full CU breakdown &rarr;</a></p>")
    return rh._section(
        "2. Effective Cost per 1M Requests (Standard Mix vs eth_getLogs)",
        "<p class='note'>Published list prices normalized into actual USD per 1M requests (Standard Mix: 40% eth_call, "
        "30% eth_blockNumber, 20% eth_getLogs, 10% archive). Lower is better; every provider is priced under the same "
        "open formula in <code>config/workloads.json</code>.</p>",
        f"<div class='chart-wrap'>{svg}</div>", tco_line, attrs=" id='pricing-overview' class='pricing-overview'")
