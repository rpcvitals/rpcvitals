#!/usr/bin/env python3
"""Single-metric benchmark study pages (/benchmarks/ and /benchmarks/<slug>/) + GFM Markdown.

Pure stdlib; zero hardcoded provider names, domains, or prices (NR-03). Reuses existing CSS classes
from ``site/assets.py`` so homepage and shared bundle gzip size stays completely untouched.
"""

from __future__ import annotations

from typing import Any

import render_agent as ag
import render_ai as ai
import render_html as rh
import render_seo_pages as seo

BENCHMARK_SPECS: tuple[dict[str, str], ...] = (
    {
        "slug": "rpc-cost",
        "label": "Web3 RPC Effective Cost & Monthly TCO",
        "short": "RPC Cost & TCO",
        "og_sub": "Standard Mix $/1M, eth_getLogs $/1M & 4 workload bills",
        "stat_slug": "rpc-standard-mix-cost",
    },
    {
        "slug": "rpc-free-tier",
        "label": "Web3 RPC Free Tiers & Rate Limits",
        "short": "RPC Free Tiers",
        "og_sub": "Free allowances, rate limits, getLogs caps & SLA boundaries",
        "stat_slug": "rpc-free-tier-coverage",
    },
    {
        "slug": "getlogs-latency",
        "label": "eth_getLogs Block Span, Backfill & Cost",
        "short": "eth_getLogs Span & Cost",
        "og_sub": "Max block span, 1M-block backfill lower bound & $/1M cost",
        "stat_slug": "rpc-getlogs-max-span",
    },
    {
        "slug": "ws-head-freshness",
        "label": "WebSocket Head Freshness & Latency",
        "short": "WS Head Freshness",
        "og_sub": "Head arrival lag, Total Data Freshness & Real POST P50",
        "stat_slug": "rpc-ws-head-freshness",
    },
)


def _usd(v: Any, digits: int = 2) -> str:
    n = ai.num(v)
    if n is None:
        return "-"
    return "$0" if n == 0 else "$" + f"{n:,.{digits}f}".rstrip("0").rstrip(".")


def _md(v: Any) -> str:
    return "-" if v is None or v == "" else str(v).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _spec_by_slug(slug: str) -> dict[str, str]:
    for s in BENCHMARK_SPECS:
        if s["slug"] == slug:
            return s
    raise KeyError(f"unknown benchmark slug: {slug}")


def _stat_for(citable_doc: dict[str, Any] | None, slug: str) -> dict[str, Any]:
    for s in (citable_doc or {}).get("stats") or []:
        if isinstance(s, dict) and s.get("slug") == slug:
            return s
    return {}


def _pricing_rows(pricing_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [r for r in (pricing_doc or {}).get("providers") or [] if isinstance(r, dict) and r.get("provider")]


def _prov_link(lb: dict[str, Any], name: str, slug: str | None = None) -> str:
    s = slug or ai.slugify_provider(name)
    return f"{rh._icon(name)}<a href='/providers/{rh.esc(s)}/'>{rh.esc(name)}</a>"


def _related_links(lb: dict[str, Any], current_slug: str, compare_routes: list[str] | None) -> str:
    peers = [(f"/benchmarks/{s['slug']}/", rh.esc(s["short"])) for s in BENCHMARK_SPECS if s["slug"] != current_slug]
    cmps = [(href, rh.esc(seo._cmp_text(lb, a, b))) for a, b, href in seo._compares(lb, compare_routes)[:6]]
    provs = [(f"/providers/{rh.esc(ai.slugify_provider(str(r.get('provider'))))}/", rh.esc(str(r.get("provider"))))
             for r in (lb.get("providers") or [])[:6]]
    return rh._section(
        "Related Benchmarks, Comparisons & Provider Pages",
        seo._p("Explore sibling single-metric studies, head-to-head provider comparisons, and per-provider detail pages."),
        seo._nav(peers + [("/benchmarks/", "All Benchmarks"), ("/pricing/", "Pricing Panorama"),
                          ("/real-workload/", "Real-Workload")], "Benchmark Studies"),
        seo._nav(cmps, "Pairwise Comparisons"),
        seo._nav(provs, "Provider Benchmarks"),
    )


def _cite_section(stat: dict[str, Any], slug: str) -> str:
    if not stat:
        return ""
    cite = stat.get("cite") or {}
    doi_txt = (f" &middot; DOI: <a href='{rh.esc(cite['doi_url'])}' rel='noopener'>{rh.esc(cite['doi'])}</a>"
               if cite.get("doi_url") else "")
    return rh._section(
        "Machine-Readable Citation & Open Data",
        seo._p(f"Every figure on this page is exported as deterministic JSON and GFM Markdown under "
               f"<code>{rh.esc(cite.get('license') or 'CC-BY-4.0')}</code>. Send <code>Accept: text/markdown</code> "
               f"(or append <code>?format=md</code>) to this URL for direct LLM ingestion.{doi_txt}"),
        seo._pre(str(cite.get("text") or "")),
        seo._p(f"<a href='/api/stat/{rh.esc(stat['slug'])}.json'>Atomic Stat JSON</a> &middot; "
               f"<a href='/api/citable.json'>All Citable Stats JSON</a> &middot; "
               f"<a href='/api/v1/benchmarks/{rh.esc(slug)}.md'>Markdown Export</a> &middot; "
               f"<a href='/methodology/'>Methodology &amp; Rules</a>"),
    )


def _build_rpc_cost(lb: dict[str, Any], pdoc: dict[str, Any] | None, stat: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    provs = sorted(_pricing_rows(pdoc), key=lambda r: (
        not r.get("has_paid_tier", True), ai.num(r.get("effective_usd_per_1m_mix")) is None,
        ai.num(r.get("effective_usd_per_1m_mix")) or 1e9, str(r.get("provider"))))
    presets = (pdoc or {}).get("workload_presets") or {}
    trs = []
    for r in provs:
        paid = r.get("has_paid_tier", True)
        mix = "Public-only ($0)" if not paid else (_usd(r.get("effective_usd_per_1m_mix")) if r.get("effective_usd_per_1m_mix") is not None else "Quote")
        logs = "Public-only" if not paid else (_usd(r.get("usd_per_1m_getlogs")) if r.get("usd_per_1m_getlogs") is not None else "Quote")
        call = "Public-only" if not paid else (_usd(r.get("usd_per_1m_eth_call")) if r.get("usd_per_1m_eth_call") is not None else "Quote")
        defi = "No Paid SLA" if not paid else _usd((r.get("preset_monthly_usd") or {}).get("defi_bot"))
        idx = "No Paid SLA" if not paid else _usd((r.get("preset_monthly_usd") or {}).get("indexer"))
        trs.append(f"<tr><td>{_prov_link(lb, str(r['provider']), r.get('slug'))}</td><td>{rh.esc(str(r.get('billing_unit') or '-'))}</td>"
                   f"<td>{rh.esc(mix)}</td><td>{rh.esc(call)}</td><td>{rh.esc(logs)}</td>"
                   f"<td>{rh.esc(defi)}</td><td>{rh.esc(idx)}</td></tr>")
    sec1 = rh._section(
        "Normalized Effective Cost per 1M Requests & Monthly TCO",
        seo._p("Nominal $/1M compute-unit sticker rates cannot be compared directly because each provider assigns different "
               "CU or credit weights to eth_blockNumber, eth_call, eth_getLogs, and archive calls. This study applies one "
               "open Standard Mix formula (40% eth_call, 30% eth_blockNumber, 20% eth_getLogs, 10% archive) across every "
               "configured provider using verified public list prices in <code>config/workloads.json</code>."),
        rh._table(["Provider", "Unit", "Standard Mix /1M", "eth_call /1M", "eth_getLogs /1M",
                   "DeFi Bot 50M/mo", "Indexer 20M/mo"], trs),
        seo._p("Community public-only endpoints ($0, no paid SLA) and quote-only enterprise providers are listed separately "
               "rather than guessed. See the <a href='/pricing/'>interactive 15-method pricing matrix &amp; TCO calculator</a> "
               "for custom monthly request volumes."),
    )
    preset_lines = [f"<li><strong>{rh.esc(str((m or {}).get('label') or k))}</strong> "
                    f"({ai.fmt((m or {}).get('monthly_reqs_m'))}M reqs/mo): standardized workload profile used identically "
                    "across all commercial providers.</li>" for k, m in presets.items()]
    sec2 = rh._section("Open Workload Mixes & Pricing Verification", seo._ul(preset_lines),
                       seo._p("Any provider or reader can audit or update list rates via pull request to "
                              "<code>config/workloads.json</code> with a public pricing-page link."))
    faq = [
        ("How does RPCVitals normalize Web3 RPC pricing across CU, credit, and flat-request billing?",
         "Every provider's published per-method unit multiplier is multiplied by its public $/1M unit rate and combined under "
         "one open Standard Mix (40% eth_call, 30% eth_blockNumber, 20% eth_getLogs, 10% archive) in config/workloads.json."),
        ("Why are quote-only and community public-only endpoints excluded from commercial price spreads?",
         "Quote-only providers do not publish a verifiable list rate, and community public-only endpoints carry no paid SLA; "
         "excluding both prevents artificial $0 distortions or guessed numbers."),
        ("Where can I inspect per-method costs for trace, simulation, and WebSocket calls?",
         "Open /pricing/ for the 15-method vertical matrix across all five workload groups, or fetch /api/v1/pricing.json "
         "and /api/stat/rpc-standard-mix-cost.json programmatically."),
    ]
    md = [
        "| Provider | Unit | Standard Mix /1M | eth_call /1M | eth_getLogs /1M | DeFi Bot 50M/mo | Indexer 20M/mo |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in provs:
        paid = r.get("has_paid_tier", True)
        mix = "Public-only ($0)" if not paid else (_usd(r.get("effective_usd_per_1m_mix")) if r.get("effective_usd_per_1m_mix") is not None else "Quote")
        logs = "Public-only" if not paid else (_usd(r.get("usd_per_1m_getlogs")) if r.get("usd_per_1m_getlogs") is not None else "Quote")
        call = "Public-only" if not paid else (_usd(r.get("usd_per_1m_eth_call")) if r.get("usd_per_1m_eth_call") is not None else "Quote")
        defi = "No Paid SLA" if not paid else _usd((r.get("preset_monthly_usd") or {}).get("defi_bot"))
        idx = "No Paid SLA" if not paid else _usd((r.get("preset_monthly_usd") or {}).get("indexer"))
        md.append(f"| {_md(r['provider'])} | {_md(r.get('billing_unit'))} | {mix} | {call} | {logs} | {defi} | {idx} |")
    return [sec1, sec2], faq, md


def _build_free_tier(lb: dict[str, Any], pdoc: dict[str, Any] | None, stat: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    provs = sorted(_pricing_rows(pdoc), key=lambda r: (not r.get("has_paid_tier", True), str(r.get("provider"))))
    trs = []
    for r in provs:
        tier_type = "Commercial (Paid SLA)" if r.get("has_paid_tier", True) else "Public-only (No Paid SLA)"
        trs.append(f"<tr><td>{_prov_link(lb, str(r['provider']), r.get('slug'))}</td><td>{rh.esc(tier_type)}</td>"
                   f"<td>{rh.esc(str(r.get('free_allowance') or '-'))}</td><td>{rh.esc(str(r.get('free_rate_limit') or '-'))}</td>"
                   f"<td>{rh.esc(str(r.get('getlogs_free_cap') or '-'))}</td><td>{rh.esc(str(r.get('archive_policy') or '-'))}</td>"
                   f"<td>{rh.esc(str(r.get('ws_policy') or '-'))}</td></tr>")
    sec1 = rh._section(
        "Free-Tier Quotas, Rate Limits & Public-Only Boundaries",
        seo._p("Free Web3 RPC tiers vary sharply in monthly quota, per-second rate limits, eth_getLogs block range caps, "
               "and whether archive state or WebSocket subscriptions are included. This study compiles every provider's "
               "published free-tier terms side by side while keeping community public-only endpoints clearly separated "
               "from commercial tiers with paid SLAs."),
        rh._table(["Provider", "Tier Type", "Free Allowance", "Free Rate Limit", "eth_getLogs Free Cap",
                   "Archive Policy", "WebSocket Policy"], trs),
        seo._p("Production workloads that depend on sustained eth_getLogs scans, archive reads, or predictable rate limits "
               "should compare paid SLA tiers on <a href='/pricing/'>/pricing/</a> rather than relying on keyless public pools."),
    )
    faq = [
        ("What is the difference between a commercial free tier and a community public-only endpoint?",
         "Commercial free tiers provide an API-keyed sandbox with documented upgrade paths to paid SLAs, whereas community "
         "public-only endpoints offer $0 shared access with no paid SLA or contractual uptime guarantee."),
        ("Why do free tiers restrict eth_getLogs block ranges?",
         "Wide eth_getLogs scans consume disproportionate disk and memory I/O on RPC nodes, so many providers cap free-tier "
         "block spans (for example to 10 blocks) while lifting limits on paid plans."),
        ("Are keyless public endpoints cross-ranked against paid SLA endpoints?",
         "No. Under NR-05 and our tier isolation policy, keyless Public endpoints and API-keyed Paid endpoints are always "
         "measured, stored, and displayed on strictly separate tracks."),
    ]
    md = [
        "| Provider | Tier Type | Free Allowance | Free Rate Limit | eth_getLogs Free Cap | Archive Policy | WebSocket Policy |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in provs:
        tier_type = "Commercial (Paid SLA)" if r.get("has_paid_tier", True) else "Public-only (No Paid SLA)"
        md.append(f"| {_md(r['provider'])} | {tier_type} | {_md(r.get('free_allowance'))} | {_md(r.get('free_rate_limit'))} "
                  f"| {_md(r.get('getlogs_free_cap'))} | {_md(r.get('archive_policy'))} | {_md(r.get('ws_policy'))} |")
    return [sec1], faq, md


def _build_getlogs(lb: dict[str, Any], pdoc: dict[str, Any] | None, stat: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    provs = list(lb.get("providers") or [])
    trs = []
    for r in provs:
        name = str(r.get("provider"))
        w = ai.workload_for(lb, name)
        pr = ag.find_pricing_row(pdoc, r)
        logs_cost = "Public-only" if pr and not pr.get("has_paid_tier", True) else _usd((pr or {}).get("usd_per_1m_getlogs"))
        trs.append(f"<tr><td>{_prov_link(lb, name, r.get('slug'))}</td>"
                   f"<td{rh._dv(w.get('max_block_span'))}>{rh._val(w.get('max_block_span'))}</td>"
                   f"<td{rh._dv(w.get('requests_1m'))}>{rh._val(w.get('requests_1m'))}</td>"
                   f"<td{rh._dv(w.get('backfill_1m_seconds'))}>{rh._val(w.get('backfill_1m_seconds'), ' s')}</td>"
                   f"<td{rh._dv(w.get('success_pct'))}>{rh._val(w.get('success_pct'), '%')}</td>"
                   f"<td>{rh.esc(logs_cost)}</td></tr>")
    sec1 = rh._section(
        "eth_getLogs Max Block Span, 1M-Block Backfill & Archive Verification",
        seo._p("Indexers, analytics pipelines, and DeFi bots spend most of their RPC budget and wall-clock time on "
               "<code>eth_getLogs</code> and historical archive reads. Each provider is probed across the same ascending "
               "span ladder (10 to 10,000 blocks) with cross-checked expected log counts so silent truncation is rejected "
               "as a mismatch rather than rewarded as a larger span."),
        rh._table(["Provider", "Max Block Span", "Est. Reqs (1M Blocks)", "Est. 1M Backfill (lower-bound)",
                   "Deep Archive Success", "Published eth_getLogs /1M"], trs),
        seo._p(rh.esc(ai.ESTIMATE_NOTE) + " Full multi-chain matrix and verification commands live at "
               "<a href='/real-workload/'>/real-workload/</a>."),
    )
    faq = [
        ("How does RPCVitals verify that an eth_getLogs response was not silently truncated?",
         "Every span on the ladder is checked against exact expected log counts cross-checked across independent archive "
         "endpoints in config/workloads.json. Returning fewer logs than expected fails as result_mismatch."),
        ("Is the 1M-block backfill duration a measured end-to-end run?",
         "No. It is a deterministic lower-bound extrapolation computed from the largest accepted block span and measured "
         "response latency at that span; real production backfills may also encounter rate limits."),
        ("How does eth_getLogs pricing interact with max block span?",
         "A smaller block span multiplies the number of requests needed to scan 1,000,000 blocks, so both request count "
         "and per-1M eth_getLogs price directly determine total indexing cost."),
    ]
    md = [
        "| Provider | Max Block Span | Est. Reqs (1M Blocks) | Est. 1M Backfill (s) | Deep Archive Success | Published eth_getLogs /1M |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in provs:
        name = str(r.get("provider"))
        w = ai.workload_for(lb, name)
        pr = ag.find_pricing_row(pdoc, r)
        logs_cost = "Public-only" if pr and not pr.get("has_paid_tier", True) else _usd((pr or {}).get("usd_per_1m_getlogs"))
        md.append(f"| {_md(name)} | {ai.fmt(w.get('max_block_span'))} | {ai.fmt(w.get('requests_1m'))} "
                  f"| {ai.fmt(w.get('backfill_1m_seconds'), ' s')} | {ai.fmt(w.get('success_pct'), '%')} | {logs_cost} |")
    return [sec1], faq, md


def _build_freshness(lb: dict[str, Any], pdoc: dict[str, Any] | None, stat: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    vantage = ai.freshness_vantage_label(lb)
    m_hubs = ai.measured_hubs_of(lb)
    n_hubs = len(ai.hubs_of(lb))
    provs = sorted(lb.get("providers") or [], key=lambda r: (
        ai.num(r.get("total_data_freshness_ms")) is None, ai.num(r.get("total_data_freshness_ms")) or 1e9))
    trs = []
    for r in provs:
        name = str(r.get("provider"))
        sc = r.get("scores") or {}
        trs.append(f"<tr><td>{_prov_link(lb, name, r.get('slug'))}</td>"
                   f"<td{rh._dv(r.get('total_data_freshness_ms'))}>{rh._val(r.get('total_data_freshness_ms'), ' ms')}</td>"
                   f"<td{rh._dv(r.get('global_hub_p50_ms'))}>{rh._val(r.get('global_hub_p50_ms'), ' ms')}</td>"
                   f"<td{rh._dv(r.get('reliability_pct'))}>{rh._val(r.get('reliability_pct'), '%', 2)}</td>"
                   f"<td{rh._dv(sc.get('freshness'))}>{rh._val(sc.get('freshness'))}</td>"
                   f"<td{rh._dv(sc.get('reliability'))}>{rh._val(sc.get('reliability'))}</td></tr>")
    hub_note = (f"Currently measured from {len(m_hubs)}/{n_hubs} online hub(s) ({', '.join(m_hubs)})"
                if m_hubs else f"0/{n_hubs} hubs online in this snapshot")
    sec1 = rh._section(
        f"WebSocket Head Freshness & Total Data Freshness ({rh.esc(vantage)})",
        seo._p(f"Raw HTTP latency alone can be gamed by serving stale cached block headers. Total Data Freshness combines "
               f"head-block arrival lag versus the first-seen block with real JSON-RPC POST response latency, measuring the "
               f"true time from an on-chain state change to a usable response. Observation scope: {rh.esc(hub_note)}; "
               "inspect live probe health and NTP clock drift on <a href='/status/'>/status/</a>."),
        rh._table(["Provider", "Total Data Freshness", "Real POST P50", "Reliability",
                   "Freshness Score", "Reliability & WS Score"], trs),
        seo._p("Every sample uses real JSON-RPC POST with result/error semantic validation (NR-07) so rate-limit or "
               "out-of-sync error payloads can never record a fast latency."),
    )
    faq = [
        ("What is Total Data Freshness and why does it matter more than raw ping?",
         "Total Data Freshness adds block-head propagation lag to RPC execution latency. An endpoint serving a 2-second "
         "stale block in 15 ms delivers older state than an endpoint serving the true tip in 80 ms."),
        ("How many probe hubs are active in the current freshness snapshot?",
         f"{hub_note}. Freshness race samples are attributed to {vantage} and every probe's cloud, ASN, and NTP drift "
         "is published openly on /status/."),
        ("Can WebSocket or HTTP error responses distort latency or freshness rankings?",
         "No. Under NR-07, any response lacking a valid JSON-RPC result or carrying an error object is counted as a failure."),
    ]
    md = [
        "| Provider | Total Data Freshness | Real POST P50 | Reliability | Freshness Score | Reliability & WS Score |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in provs:
        sc = r.get("scores") or {}
        md.append(f"| {_md(r.get('provider'))} | {ai.fmt(r.get('total_data_freshness_ms'), ' ms')} "
                  f"| {ai.fmt(r.get('global_hub_p50_ms'), ' ms')} | {ai.fmt(r.get('reliability_pct'), '%', 2)} "
                  f"| {ai.fmt(sc.get('freshness'))} | {ai.fmt(sc.get('reliability'))} |")
    return [sec1], faq, md


_BUILDERS = {
    "rpc-cost": _build_rpc_cost,
    "rpc-free-tier": _build_free_tier,
    "getlogs-latency": _build_getlogs,
    "ws-head-freshness": _build_freshness,
}


def render_benchmarks_index_html(lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None,
                                 citable_doc: dict[str, Any] | None = None) -> str:
    cfg = rh.site_cfg(lb)
    brand, path = cfg["brand_name"], "/benchmarks/"
    cards = []
    for spec in BENCHMARK_SPECS:
        st = _stat_for(citable_doc, spec["stat_slug"])
        cards.append(
            f"<article class='card'><h2><a href='/benchmarks/{rh.esc(spec['slug'])}/'>{rh.esc(spec['label'])}</a></h2>"
            f"<p>{rh.esc(st.get('headline') or spec['og_sub'])}</p>"
            f"<p class='meta'><a href='/benchmarks/{rh.esc(spec['slug'])}/'>Read study &rarr;</a> &middot; "
            f"<a href='/api/stat/{rh.esc(spec['stat_slug'])}.json'>Stat JSON</a> &middot; "
            f"<a href='/api/v1/benchmarks/{rh.esc(spec['slug'])}.md'>Markdown</a></p></article>"
        )
    intro = seo._p(f"Single-metric Web3 RPC benchmark studies from {rh.esc(brand)}. Each study isolates one high-impact "
                   "engineering dimension—normalized $/1M cost, free-tier limits, eth_getLogs backfill capacity, or "
                   "WebSocket head freshness—backed by reproducible open config, deterministic JSON/Markdown exports, "
                   "and strict Paid vs Public tier isolation.")
    grid = f"<section class='kpis'>{''.join(cards)}</section>"
    cite_links = rh._section(
        "Atomic Citation Endpoints",
        seo._p("Every study is paired with zero-auth, CC-BY-4.0 atomic JSON citation endpoints for technical authors and "
               "AI retrieval systems: <a href='/api/citable.json'>/api/citable.json</a> and "
               "<code>/api/stat/&lt;slug&gt;.json</code>."),
    )
    faq = [
        ("How are single-metric benchmark studies different from the 6-dim composite leaderboard?",
         "The composite leaderboard weights six dimensions together, while each /benchmarks/<slug>/ study isolates one "
         "engineering question with dedicated tables, boundaries, and machine-readable citation endpoints."),
        ("Are all benchmark studies available as Markdown and JSON?",
         "Yes. Send Accept: text/markdown (or ?format=md) to any /benchmarks/<slug>/ route for GFM Markdown, or fetch "
         "/api/citable.json for structured headlines, quotes, and citations."),
    ]
    desc = seo._fit(["Single-metric Web3 RPC benchmark studies: normalized $/1M cost, free-tier quotas, eth_getLogs "
                     "backfill span, and WebSocket head freshness.", "Open data and CC-BY-4.0 citation API."])
    meta = f"<span class='meta-item'>{rh._snap(lb)}</span><span class='meta-item'><a href='/api/citable.json'>/api/citable.json</a></span>"
    return seo._render(
        lb, title=seo._title(brand, "Web3 RPC Benchmark Studies", "RPC Benchmarks"),
        desc=desc, path=path, h1="Web3 RPC Single-Metric Benchmark Studies", meta=meta,
        parts=[intro, grid, cite_links], trail=[("Benchmarks", path)], faq=faq,
        dataset=seo._dataset(lb, f"{brand} Single-Metric Web3 RPC Benchmark Studies", desc, path,
                             (("application/json", "/api/citable.json"),)),
        og="/og/benchmarks.png", current="",
    )


def render_benchmark_html(lb: dict[str, Any], slug: str, pricing_doc: dict[str, Any] | None = None,
                          citable_doc: dict[str, Any] | None = None,
                          compare_routes: list[str] | None = None) -> str:
    spec = _spec_by_slug(slug)
    cfg = rh.site_cfg(lb)
    brand, path = cfg["brand_name"], f"/benchmarks/{slug}/"
    stat = _stat_for(citable_doc, spec["stat_slug"])
    sections, faq, _ = _BUILDERS[slug](lb, pricing_doc, stat)
    answer = ag.render_answer_box_html(str(stat.get("quote") or ""), "Key Takeaway (Citation-Ready)")
    parts = [answer, *sections, _cite_section(stat, slug), _related_links(lb, slug, compare_routes)]
    desc = seo._fit([str(stat.get("headline") or spec["og_sub"]),
                     f"{spec['label']} benchmark with open data, Markdown export, and reproducible rules."])
    meta = (f"<span class='meta-item'>{rh._snap(lb)}</span>"
            f"<span class='meta-item'><a href='/benchmarks/'>&larr; All studies</a></span>"
            f"<span class='meta-item'><a href='/api/stat/{rh.esc(spec['stat_slug'])}.json'>Stat JSON</a></span>"
            f"<span class='meta-item'><a href='/api/v1/benchmarks/{rh.esc(slug)}.md'>Markdown</a></span>")
    return seo._render(
        lb, title=seo._title(brand, spec["label"], spec["short"]),
        desc=desc, path=path, h1=spec["label"], meta=meta, parts=parts,
        trail=[("Benchmarks", "/benchmarks/"), (spec["short"], path)], faq=faq,
        dataset=seo._dataset(lb, f"{spec['label']} ({brand})", desc, path,
                             (("application/json", f"/api/stat/{spec['stat_slug']}.json"),
                              ("text/markdown", f"/api/v1/benchmarks/{slug}.md"))),
        og=f"/og/benchmarks/{slug}.png", current="",
    )


def render_benchmark_md(lb: dict[str, Any], slug: str, pricing_doc: dict[str, Any] | None = None,
                        citable_doc: dict[str, Any] | None = None) -> str:
    spec = _spec_by_slug(slug)
    cfg = ai.site_config(lb)
    stat = _stat_for(citable_doc, spec["stat_slug"])
    _, _, table_md = _BUILDERS[slug](lb, pricing_doc, stat)
    cite = stat.get("cite") or {}
    lines = [
        f"# {spec['label']} — {cfg['brand_name']}",
        "",
        f"> {stat.get('quote') or spec['og_sub']}",
        "",
        f"- Snapshot UTC: `{lb.get('snapshot_timestamp_utc')}`",
        f"- Canonical HTML: {cfg['site_origin']}/benchmarks/{slug}/",
        f"- Atomic Stat JSON: {cfg['site_origin']}/api/stat/{spec['stat_slug']}.json",
        f"- Citation: {cite.get('text') or ''}",
        "",
        *table_md,
        "",
        f"_{ai.DISCLOSURE}_",
        "",
    ]
    return "\n".join(lines).rstrip("\n") + "\n"
