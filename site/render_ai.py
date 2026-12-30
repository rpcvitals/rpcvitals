#!/usr/bin/env python3
"""AI-first & edge renderers: llms.txt, GFM Markdown, compare JSON, sitemap/robots, Cloudflare Pages edge files.

Pure stdlib; every provider/city/chain label comes from the `lb` snapshot, never hardcoded (NR-03). Ranking
admission/provenance fields (coverage, rank_status, provisional, sample_n, observed_at, measurement_window,
collection_mode) are rendered identically in Markdown, llms.txt and compare JSON via ``provider_meta``. Brand,
origin, contact and repo URL come only from the site SSOT (``lb["site"]`` / ``config/site.json``), never from code.
"""

from __future__ import annotations

import base64
import hashlib
import html
import pathlib
import re
import sys
from typing import Any

_COLLECTOR_DIR = pathlib.Path(__file__).resolve().parent.parent / "collector"
if str(_COLLECTOR_DIR) not in sys.path:
    sys.path.append(str(_COLLECTOR_DIR))

import scoring  # noqa: E402
import site_config as sc  # noqa: E402

# Module attribute -> site SSOT key, resolved per access by ``__getattr__`` (render_html reads ``ai.SITE_ORIGIN`` etc.).
SITE_ATTRS = {"SITE_ORIGIN": "site_origin", "BRAND_NAME": "brand_name", "CONTACT_EMAIL": "contact_email",
              "PUBLIC_REPO_URL": "public_repo_url", "REPO_URL": "public_repo_url", "CONTACT": "contact_email"}
HEALTHY_STATUSES = sc.HEALTHY_STATUSES
BASELINE_PREVIEW = sc.BASELINE_PREVIEW
DIMENSIONS = sc.DIMENSIONS
ranking_paused, ranking_notice, is_benchmarked = sc.ranking_paused, sc.ranking_notice, sc.is_benchmarked

# (key, label, higher_is_better)
SUMMARY_METRICS: list[tuple[str, str, bool]] = [
    ("score_6d", "6-Dim Score", True), ("global_hub_avg_ms", "Hub Avg (ms)", False), ("global_hub_p50_ms", "Hub P50 (ms)", False),
    ("total_data_freshness_ms", "Total Data Freshness (ms)", False), ("reliability_pct", "Reliability (%)", True)]
WORKLOAD_METRICS: list[tuple[str, str, bool]] = [
    ("success_pct", "Deep Archive Success (%)", True), ("max_block_span", "eth_getLogs Max Block Span", True),
    ("backfill_1m_seconds", "1M-Block Backfill estimated (lower-bound) (s)", False),
    ("backfill_1m_usd", "1M-Block Backfill Bill estimated (lower-bound) ($)", False), ("chains_covered", "Chains Covered", True)]
ESTIMATE_NOTE = ("1M-block backfill time and bill are estimated (lower-bound) extrapolations from the largest accepted "
                 "eth_getLogs span and published list prices — not measured end-to-end runs.")

MACHINE_ENDPOINTS: list[tuple[str, str]] = [
    ("/api/v1/leaderboard.json", "Complete structured JSON telemetry contract (schema_version, tier, hub matrix, freshness)"),
    ("/api/v1/leaderboard.md", "Pure GFM Markdown tables for zero-parse LLM ingestion"),
    ("/api/v1/workloads.json", "Real-Workload track: Deep Archive, eth_getLogs span, estimated 1M-block backfill, chain coverage"),
    ("/api/v1/workloads.md", "Real-Workload track as GFM Markdown"),
    ("/api/v1/pricing.json", "Pricing panorama: per-method USD per 1M requests, standard-mix effective cost, workload-scenario "
     "monthly bills and billing/capability terms joined with live performance"),
    ("/api/v1/pricing.md", "Pricing panorama as GFM Markdown"),
    ("/api/v1/compare/{a}-vs-{b}.json", "Pairwise provider comparison (slugs sorted alphabetically)"),
    ("/api/v1/compare/{a}-vs-{b}.md", "Pairwise provider comparison as zero-parse GFM Markdown"),
    ("/api/v1/evidence/latest.jsonl", "Redacted raw probe samples for independent recomputation"),
    ("/api/citable.json", "Citation-ready atomic statistics bundle with headline, quote, sample_n, asOf and CC-BY-4.0 citation"),
    ("/api/stat/{slug}.json", "Single-metric atomic citation endpoint (e.g. rpc-standard-mix-cost, rpc-getlogs-cost, rpc-public-latency-p50)"),
    ("/benchmarks/", "Single-metric benchmark hub linking cost, free-tier, eth_getLogs, and WS head-freshness studies"),
    ("/benchmarks/rpc-cost/", "Single-metric RPC effective USD per 1M cost & monthly TCO study (supports Accept: text/markdown)"),
    ("/benchmarks/rpc-free-tier/", "Single-metric Web3 RPC free-tier allowance, rate-limit & public-only boundary study"),
    ("/benchmarks/getlogs-latency/", "Single-metric eth_getLogs max block span, 1M-block backfill & cost study"),
    ("/benchmarks/ws-head-freshness/", "Single-metric WebSocket head-freshness & total data freshness study"),
    ("/mcp", "Read-only Hosted MCP endpoint (JSON-RPC 2.0): leaderboard, compare, workloads, evidence, pricing & recommend tools + Markdown resources; no writes"),
    ("/.well-known/mcp.json", "Standard MCP Server discovery manifest (Streamable HTTP endpoint, tools, resources, zero-auth)"),
    ("/.well-known/agent.json", "A2A Agent Card declaring read-only Web3 RPC benchmark & pricing skills"),
    ("/openapi.json", "OpenAPI 3.1.0 specification covering all read-only JSON/Markdown/NDJSON endpoints"),
    ("/llms-full.txt", "Full benchmark & pricing digest in plain Markdown (HTML routes also support Accept: text/markdown)"),
    ("/status/", "Third-party cloud probe fleet status (cloud, region, ASN, heartbeat, NTP drift)"),
    ("/methodology/", "Open scoring formulas, multi-region third-party cloud probe spec, neutrality rules (NR-01..NR-08) and reproduction"),
    ("/real-workload/", "Deep Archive verification, eth_getLogs 1M-block backfill estimates and multi-chain coverage track"),
    ("/pricing/", "Pricing panorama: effective USD per 1M requests and estimated monthly bills per workload scenario"),
    ("/providers/", "Configured provider index; one page per provider at /providers/{slug}/"),
    ("/chains/", "Mainstream chain index; one page per chain at /chains/{chain}/"),
    ("/compare/{a}-vs-{b}/", "Static pairwise comparison landing pages (slugs sorted alphabetically)"),
    ("/", "One-page dashboard with Schema.org Dataset JSON-LD (plus an ordered provider list while the global ranking is active)"),
    ("/sitemap.xml", "Canonical directory-route page list (every URL is materialized)")]
PAID_ENDPOINTS = [
    ("/paid/", "Paid / Production Tier leaderboard & Pareto frontier (listed only once a real Paid snapshot ships)"),
    ("/paid/compare/{a}-vs-{b}/", "Paid-tier comparison pages (listed only once a real Paid snapshot ships)"),
]

DISCLOSURE = ("Independent third-party multi-region cloud vantage points; zero provider-colocated probes; strict Paid vs Public tier "
              "isolation (never cross-tier ranked); real JSON-RPC POST with result/error semantic validation; every provider "
              "is ranked under identical, published rules.")


def site_config(lb: dict[str, Any] | None = None) -> dict[str, Any]:
    """Brand SSOT: the snapshot's ``lb["site"]`` wins, else ``site_config.load_site_config()``."""
    return sc.site_config(lb)


def __getattr__(name: str) -> Any:
    if name not in SITE_ATTRS and name != "REPRODUCE":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return reproduce_text(site_config()) if name == "REPRODUCE" else site_config()[SITE_ATTRS[name]]


def reproduce_text(site: dict[str, Any]) -> str:
    repo, contact = site["public_repo_url"], site["contact_email"]
    return (f"Open-source and reproducible: scoring code, provider config and redacted evidence are public at {repo}; "
            f"file corrections via pull request ({repo}/pulls), or send Paid-tier test keys privately to {contact} "
            "(never in a public PR or issue), all handled under the same rules.")


def num(v: Any) -> float | None:
    """Finite float or ``None`` (bools, NaN and +/-Infinity are rejected)."""
    return sc.num(v)


def fmt(v: Any, unit: str = "", digits: int = 1) -> str:
    return sc.fmt(v, unit, digits)


def slugify_provider(name: str) -> str:
    return sc.slugify_provider(name)


def compare_slug(name_a: str, name_b: str) -> str:
    """Canonical, order-independent pair slug so every pair has exactly one URL."""
    return "-vs-".join(sorted((slugify_provider(name_a), slugify_provider(name_b))))


def is_paid(tier: Any) -> bool:
    return str(tier or "public").lower() == "paid"


def tier_dimensions(lb_or_tier: Any) -> list[tuple[str, str, int]]:
    """Tier-effective 6-dim weights: both Public and Paid apply all 6 published dimensions (Efficiency & Value 10%)."""
    return list(DIMENSIONS)


def freshness_vantage_label(lb: dict[str, Any]) -> str:
    """Freshness-race vantage from sample ``region_id``s (city from ``probes_status``); legacy baselines -> EU Vantage."""
    samples = (lb.get("freshness_race_eu") or {}).get("eth_mainnet_samples") or []
    rids = list(dict.fromkeys(str(s.get("region_id")).strip() for s in samples
                              if isinstance(s, dict) and str(s.get("region_id") or "").strip()))
    if not rids:
        return "EU Vantage"
    cities: dict[str, str] = {}
    for p in lb.get("probes_status") or []:
        if isinstance(p, dict) and p.get("city"):
            for k in ("region", "region_id"):
                if p.get(k):
                    cities.setdefault(str(p[k]), str(p["city"]))
    if len(rids) == 1:
        city = cities.get(rids[0])
        return f"{city} ({rids[0]}) Vantage" if city else f"{rids[0]} Vantage"
    return f"{len(rids)}-Hub ({', '.join(cities.get(r, r) for r in rids)}) Vantage"


def fmt_window(w: Any) -> str:
    """Human-readable measurement window (JSON keeps the raw value; only text/Markdown/llms.txt use this)."""
    if isinstance(w, dict):
        if (wh := num(w.get("window_hours"))) is not None:
            return f"{fmt(wh)}h rolling"
        if w.get("start") and w.get("end"):
            return f"{w['start']}..{w['end']}"
    elif isinstance(w, str) and w.strip():
        return w
    return "unspecified"


def stewardship_text(site: dict[str, Any]) -> str:
    return str(site.get("stewardship_disclosure") or "").strip()


def compare_html_path(tier: Any, slug: str) -> str:
    """Paid-tier pages (and their API twins below) live under a ``paid/`` prefix and never link into Public pages."""
    return f"{'/paid' if is_paid(tier) else ''}/compare/{slug}/"


def compare_api_path(tier: Any, slug: str) -> str:
    return f"/api/v1/{'paid/' if is_paid(tier) else ''}compare/{slug}.json"


def provider_score(row: dict[str, Any]) -> float | None:
    explicit, scores = num(row.get("score_6d")), row.get("scores") or {}
    if explicit is not None:
        return round(explicit, 1)
    pairs = [(s, w) for s, w in ((num(scores.get(k)), w) for k, _, w in DIMENSIONS) if s is not None]
    return round(sum(s * w for s, w in pairs) / sum(w for _, w in pairs), 1) if pairs else None


def hubs_of(lb: dict[str, Any]) -> list[str]:
    return list((lb.get("methodology") or {}).get("hubs") or [])


def measured_hubs_of(lb: dict[str, Any]) -> list[str]:
    """Configured hubs that actually have at least one numeric latency sample in ``hub_matrix_ms``."""
    matrix = lb.get("hub_matrix_ms") or {}
    return [h for h in hubs_of(lb) if isinstance(matrix.get(h), dict) and any(num(v) is not None for v in matrix[h].values())]


def online_probes(lb: dict[str, Any]) -> int:
    return sum(1 for p in lb.get("probes_status") or []
               if isinstance(p, dict) and str(p.get("status") or "").lower() in HEALTHY_STATUSES)


def hub_scope_text(lb: dict[str, Any]) -> str:
    """Measured and online hubs as two separate facts: a latency inside the rolling window says nothing about whether that
    hub's probe is online now."""
    measured = measured_hubs_of(lb)
    names = f" ({', '.join(measured)})" if measured else ""
    return (f"{len(measured)} measured {'hub' if len(measured) == 1 else 'hubs'}{names}, "
            f"{online_probes(lb)}/{len(hubs_of(lb))} online hubs")


def collection_mode(lb: dict[str, Any]) -> str:
    """Explicit ``collection_mode`` wins; without it, zero heartbeating probes means a baseline preview."""
    explicit = lb.get("collection_mode")
    return str(explicit) if explicit else (BASELINE_PREVIEW if online_probes(lb) == 0 else "live_multi_cloud")


def is_baseline_preview(lb: dict[str, Any]) -> bool:
    return collection_mode(lb) == BASELINE_PREVIEW or online_probes(lb) == 0


def coverage_pct(row: dict[str, Any]) -> float | None:
    pct, frac = num(row.get("coverage_pct", row.get("dimension_coverage_pct"))), num(row.get("coverage"))
    if pct is None and frac is not None:
        pct = frac * 100.0 if frac <= 1.0 else frac
    return None if pct is None else round(pct, 1)


def provider_meta(lb: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """Ranking-admission & provenance fields shown identically in HTML, Markdown, llms.txt and compare JSON."""
    cov, prov = coverage_pct(row), row.get("provisional")
    if not isinstance(prov, bool):
        prov = (row.get("rankable") is False or row.get("rank") is None
                or (cov is not None and cov + 1e-9 < scoring.MIN_RANK_COVERAGE * 100.0))
    status = row.get("rank_status") or ("provisional" if prov else "ranked")
    return {"rank": None if prov else row.get("rank"), "rank_status": str(status), "provisional": bool(prov),
            "coverage_pct": cov, "score_lo": num(row.get("score_lo")), "score_hi": num(row.get("score_hi")),
            "sample_n": next((row[k] for k in ("sample_n", "samples", "n_samples") if row.get(k) is not None), None),
            "observed_at": row.get("observed_at") or lb.get("observed_at") or lb.get("snapshot_timestamp_utc"),
            "measurement_window": row.get("measurement_window") or lb.get("measurement_window") or "unspecified"}


def snapshot_meta(lb: dict[str, Any]) -> dict[str, Any]:
    return {"collection_mode": collection_mode(lb), "online_probes": online_probes(lb),
            "observed_at": lb.get("observed_at") or lb.get("snapshot_timestamp_utc"),
            "measurement_window": lb.get("measurement_window") or "unspecified"}


def rank_label(meta: dict[str, Any]) -> str:
    return f"#{meta['rank']}" if meta["rank"] is not None else "—"


def score_range(meta: dict[str, Any]) -> str:
    lo, hi = meta["score_lo"], meta["score_hi"]
    return "-" if lo is None or hi is None else f"[{fmt(lo)}, {fmt(hi)}]"


ENDPOINT_KIND_LABELS = {"none": "No keyless public endpoint", "demo": "Documentation demo endpoint",
                        "keyed": "Keyed testing only", "keyed_only": "Keyed testing only"}


def excluded_providers(lb: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize ``lb["excluded_providers"]`` (list of names/dicts, or name -> reason/dict) to dict rows; extra keys
    (slug, docs_url, endpoint_note) pass through."""
    raw = lb.get("excluded_providers") or []
    items = ([dict(v, provider=k) if isinstance(v, dict) else {"provider": k, "reason": v} for k, v in raw.items()]
             if isinstance(raw, dict) else [x if isinstance(x, dict) else {"provider": x} for x in raw])
    rows = [(i, str(i.get("provider") or i.get("name") or "").strip(), str(i.get("endpoint_kind") or "").lower()) for i in items]
    return [dict(i, provider=n, endpoint_kind=k or None, reason=str(i.get("reason") or i.get("note") or ""),
                 kind_label=ENDPOINT_KIND_LABELS.get(k, k or ENDPOINT_KIND_LABELS["none"])) for i, n, k in rows if n]


def workload_for(lb: dict[str, Any], prov: str) -> dict[str, Any]:
    rw = lb.get("real_workload") or {}
    out: dict[str, Any] = {**((rw.get("deep_archive") or {}).get(prov) or {}), **((rw.get("get_logs") or {}).get(prov) or {})}
    cov = (rw.get("chain_coverage") or {}).get(prov)
    out["chains"], out["chains_covered"] = dict(cov or {}), (sum(1 for v in cov.values() if v) if cov else None)
    return out


def workload_providers(lb: dict[str, Any]) -> list[str]:
    """Exactly the formally benchmarked providers (same rows as the leaderboard) once any workload data exists."""
    rw = lb.get("real_workload") or {}
    has_data = any(rw.get(s) for s in ("deep_archive", "get_logs", "chain_coverage"))
    return [str(r.get("provider")) for r in lb.get("providers") or []] if has_data else []


def workload_chains(lb: dict[str, Any]) -> list[str]:
    cov = (lb.get("real_workload") or {}).get("chain_coverage") or {}
    return sorted({c for m in cov.values() for c in (m or {}).keys()})


def race_providers(lb: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    samples = (lb.get("freshness_race_eu") or {}).get("eth_mainnet_samples") or []
    return samples, sorted({p for s in samples for p in (s.get("deltas_ms") or {}).keys()})


def _md(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _snapshot_md(lb: dict[str, Any]) -> list[str]:
    s, n = snapshot_meta(lb), len(hubs_of(lb))
    lines = [f"> collection_mode=`{_md(s['collection_mode'])}` · observed_at=`{_md(s['observed_at'])}` · "
             f"measurement_window=`{_md(fmt_window(s['measurement_window']))}` · online_probes={s['online_probes']}/{n}", ""]
    preview = [f"> **Single-vantage baseline preview — not live {n}-city multi-region cloud measurement.**", ""]
    paused = [f"> **{ranking_notice(lb)}**", ""] if ranking_paused(lb) else []
    return lines + paused + (preview if is_baseline_preview(lb) else [])


def _workload_tables_md(lb: dict[str, Any], prefix: str = "") -> list[str]:
    provs = workload_providers(lb)
    if not provs:
        return [f"## {prefix}Real-Workload Track", "", "_No Real-Workload samples in this snapshot yet._", ""]
    lines = [
        f"## {prefix}Real-Workload Track (Deep Archive + eth_getLogs 1M-Block Backfill)", "", f"_{ESTIMATE_NOTE}_", "",
        "| Provider | Deep Archive Success | Oldest Block OK | getLogs Max Span | 1M-Block Backfill estimated (lower-bound) "
        "| Backfill Bill estimated (lower-bound) |", "|---|---:|---:|---:|---:|---:|"]
    for p in provs:
        w = workload_for(lb, p)
        usd = "-" if num(w.get("backfill_1m_usd")) is None else "$" + fmt(w.get("backfill_1m_usd"), digits=2)
        lines.append(f"| {_md(p)} | {fmt(w.get('success_pct'), '%')} | {fmt(w.get('oldest_block'))} | "
                     f"{fmt(w.get('max_block_span'))} | {fmt(w.get('backfill_1m_seconds'), ' s')} | {usd} |")
    chains = workload_chains(lb)
    if chains:
        lines += ["", "### Multi-Chain Coverage Matrix", "",
                  "| Provider | " + " | ".join(_md(c) for c in chains) + " |",
                  "|---|" + "|".join([":---:"] * len(chains)) + "|"]
        lines += [f"| {_md(p)} | " + " | ".join("yes" if cov.get(c) else "-" for c in chains) + " |"
                  for p in provs for cov in (workload_for(lb, p)["chains"],)]
    return lines + [""]


def render_leaderboard_md(lb: dict[str, Any]) -> str:
    hubs, rows, tdims = hubs_of(lb), lb.get("providers") or [], tier_dimensions(lb)
    m_hubs = measured_hubs_of(lb)
    n, m = len(hubs), len(m_hubs)
    hub_lbl = "Single-Hub" if m == 0 else (f"{m}/{n}-Hub" if m < n else f"{n}-Hub")
    lines = [
        f"# {site_config(lb)['brand_name']} — Global Web3 RPC Leaderboard (`{lb.get('snapshot_timestamp_utc')}`, "
        f"tier=`{lb.get('tier', 'public')}`)", "",
        *_snapshot_md(lb),
        f"## 1. 6-Dim Composite Leaderboard ({hub_lbl} Real JSON-RPC POST)", "",
        f"| Rank | Provider | 6-Dim Score | Score Range [lo, hi] | Coverage | Rank Status | Provisional | Sample N | "
        f"Observed At | Measurement Window | {hub_lbl} Avg | {hub_lbl} P50 | Total Data Freshness | Reliability | "
        + " | ".join(f"{label} (score)" for _, label, _ in tdims) + " |",
        "|---:|---|---:|---:|---:|---|---|---:|---|---|---:|---:|---:|---:|" + "|".join(["---:"] * len(tdims)) + "|",
    ]
    for r in rows:
        dims, m = r.get("scores") or {}, provider_meta(lb, r)
        lines.append(
            f"| {rank_label(m)} | **{_md(r.get('provider'))}** | {fmt(provider_score(r))} | {score_range(m)} | "
            f"{fmt(m['coverage_pct'], '%')} | {_md(m['rank_status'])} | {'yes' if m['provisional'] else 'no'} | "
            f"{fmt(m['sample_n'])} | {_md(m['observed_at'] or '-')} | {_md(fmt_window(m['measurement_window']))} | "
            f"{fmt(r.get('global_hub_avg_ms'), ' ms')} | {fmt(r.get('global_hub_p50_ms'), ' ms')} | "
            f"{fmt(r.get('total_data_freshness_ms'), ' ms')} | {fmt(r.get('reliability_pct'), '%', 2)} | "
            + " | ".join(fmt(dims.get(k)) for k, _, _ in tdims) + " |")
    lines += ["", f"_Weights: {', '.join(f'{label} {w}%' for _, label, w in tdims)}. Rows below "
              f"{int(scoring.MIN_RANK_COVERAGE * 100)}% measured coverage are provisional and unranked._", "",
              f"## 2. {n}-Hub Regional Latency Matrix (ms)", "",
              "| City | " + " | ".join(_md(r.get("provider")) for r in rows) + " |",
              "|---|" + "|".join(["---:"] * len(rows)) + "|"]
    for city in hubs:
        lines.append(f"| {_md(city)} | " + " | ".join(fmt((r.get("hubs_ms") or {}).get(city)) for r in rows) + " |")
    lines += [""] + _workload_tables_md(lb, "3. ")
    samples, provs = race_providers(lb)
    if samples and provs:
        lines += [f"## 4. Live Head Freshness Race ({freshness_vantage_label(lb)}, Δ vs first-seen)", "",
                  f"| Block | {'First Seen' if ranking_paused(lb) else 'Leader (#1)'} | "
                  + " | ".join(f"Δ {_md(p)}" for p in provs) + " | Notes |",
                  "|---:|---|" + "|".join(["---:"] * len(provs)) + "|---|"]
        for s in samples:
            d = s.get("deltas_ms") or {}
            note = f"slot_ts={s['slot_timestamp']}" if s.get("slot_timestamp") else "-"
            lines.append(f"| #{s.get('block')} | {_md(s.get('leader'))} | "
                         + " | ".join(f"+{fmt(d[p], ' ms')}" if p in d else "-" for p in provs) + f" | {_md(note)} |")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def render_workloads_md(lb: dict[str, Any]) -> str:
    head = [f"# {site_config(lb)['brand_name']} — Real-Workload Track (`{lb.get('snapshot_timestamp_utc')}`, "
            f"tier=`{lb.get('tier', 'public')}`)", "",
            "> Deep Archive historical-state success rate and maximum accepted `eth_getLogs` block span are measured; the "
            "1,000,000-block log backfill time and bill are estimated (lower-bound) extrapolations, never measured runs.", ""]
    return "\n".join(head + _snapshot_md(lb) + _workload_tables_md(lb)).rstrip("\n") + "\n"


def render_llms_txt(lb: dict[str, Any], pages: list[str] | None = None, paid: bool = False,
                    pricing_doc: dict[str, Any] | None = None) -> str:
    hubs, rows, snap, site = hubs_of(lb), lb.get("providers") or [], snapshot_meta(lb), site_config(lb)
    ranked = [r for r in rows if not provider_meta(lb, r)["provisional"]]
    top3 = ", ".join(f"#{r.get('rank')} {r.get('provider')} (6-dim {fmt(provider_score(r))}, "
                     f"avg {fmt(r.get('global_hub_avg_ms'), 'ms')})" for r in ranked[:3]) or "-"
    mode = snap["collection_mode"] + (f" (single-vantage baseline preview, not live {len(hubs)}-city multi-region cloud)"
                                      if is_baseline_preview(lb) else "")
    lines = [
        f"# {site['brand_name']}", "",
        "> Independent, open-source, reproducible global Web3 RPC latency, head-freshness, reliability and real-workload benchmark.",
        "",
        f"- Canonical Site: {site['site_origin']}",
        f"- Source Code & Neutrality Rules (NR-01..NR-08): {site['public_repo_url']}",
        f"- Hosted MCP: {site['site_origin']}/mcp (manifest: {site['site_origin']}/.well-known/mcp.json)",
        f"- Snapshot UTC: `{lb.get('snapshot_timestamp_utc')}`",
        f"- Tier: `{lb.get('tier', 'public')}` (Strict Paid vs Public isolation)",
        f"- collection_mode: `{mode}`; online probes {snap['online_probes']}/{len(hubs)}",
        f"- observed_at: `{snap['observed_at']}`; measurement_window: `{fmt_window(snap['measurement_window'])}`",
        f"- {ranking_notice(lb)}" if ranking_paused(lb) else
        f"- Current Top 3 (6-Dim Composite, ranked rows only): {top3}",
        f"- Probe Regions (Third-Party Multi-Region Cloud, {len(hubs)} hubs): {', '.join(hubs)}",
        f"- Scoring: {', '.join(f'{label} {w}%' for _, label, w in tier_dimensions(lb))}; rows below "
        f"{int(scoring.MIN_RANK_COVERAGE * 100)}% coverage are provisional (unranked)",
        "- Content Negotiation: send `Accept: text/markdown` (or `?format=md`) on `/`, `/pricing/`, `/real-workload/`, `/benchmarks/{slug}/`, or `/compare/{a}-vs-{b}/` for direct GFM Markdown.",
        "- Citation API: fetch `/api/citable.json` or `/api/stat/{slug}.json` for pre-formatted headlines, quotes and CC-BY-4.0 citations.",
        *([f"- Academic DOI: `https://doi.org/{doi}`"] if (doi := sc.concept_doi(site)) else []),
        *([f"- Open Parquet Dataset: {site['hf_dataset_url']}"] if str(site.get("hf_dataset_url") or "").strip() else []),
    ]
    import render_agent as ag
    if pricing_lines := ag.render_llms_pricing_section(pricing_doc or lb.get("pricing_panorama")):
        lines += [""] + pricing_lines
    lines += ["", "## Benchmarked Providers"] + [
        f"- {rank_label(m)} {r.get('provider')}: 6-dim {fmt(provider_score(r))}, score_range={score_range(m)}, "
        f"coverage={fmt(m['coverage_pct'], '%')}, rank_status={m['rank_status']}, provisional="
        f"{'true' if m['provisional'] else 'false'}, sample_n={fmt(m['sample_n'])}, observed_at={m['observed_at'] or '-'}, "
        f"measurement_window={fmt_window(m['measurement_window'])}" for r in rows for m in (provider_meta(lb, r),)]
    excluded = excluded_providers(lb)
    if excluded:
        lines += ["", "## Not Ranked in Keyless Public Tier (API-keyed or docs-demo only — see Commercial Pricing & Paid Tier)"]
        lines += [f"- {e['provider']}: {e['kind_label']}" + (f" — {e['reason']}" if e["reason"] else "") for e in excluded]
    lines += [
        "", "## Neutrality & Disclosure", f"- {DISCLOSURE}",
        *([f"- {st}"] if (st := stewardship_text(site)) else []), f"- {reproduce_text(site)}",
        "- All providers and probe regions are config-driven; every row ships an identical reproducible `curl` Verify command.",
        "", "## Machine-Readable Endpoints",
    ] + [f"- `{path}`: {desc}" for path, desc in MACHINE_ENDPOINTS + (PAID_ENDPOINTS if paid else [])]
    lines += ["", "## Canonical Pages"] + [f"- {site['site_origin']}{r}" for r in dict.fromkeys(pages)] if pages else []
    return "\n".join(lines) + "\n"


def render_llms_full_txt(lb: dict[str, Any], md_table: str, workloads_md: str = "", pages: list[str] | None = None,
                         paid: bool = False, pricing_doc: dict[str, Any] | None = None, pricing_md: str = "") -> str:
    parts = [render_llms_txt(lb, pages, paid, pricing_doc=pricing_doc), "---", "", md_table.rstrip("\n"), ""]
    parts += ["---", "", pricing_md.rstrip("\n"), ""] if pricing_md.strip() else []
    parts += ["---", "", workloads_md.rstrip("\n"), ""] if workloads_md.strip() else []
    verify = [f"- **{_md(r.get('provider'))}**: `{r['verify_curl']}`" for r in lb.get("providers") or [] if r.get("verify_curl")]
    parts += ["## Reproducible Local Verification Commands", ""] + verify + [""] if verify else []
    return "\n".join(parts).rstrip("\n") + "\n"


def _winner(a: Any, b: Any, higher_better: bool, name_a: str, name_b: str) -> str | None:
    x, y = num(a), num(b)
    return None if x is None or y is None else "tie" if x == y else (name_a if (x > y) == higher_better else name_b)


def _metric_rows(specs: list[tuple[str, str, bool]], va: dict, vb: dict, na: str, nb: str) -> list[dict[str, Any]]:
    return [{"key": k, "label": label, "better": "higher" if hi else "lower", "a": va.get(k), "b": vb.get(k),
             "winner": _winner(va.get(k), vb.get(k), hi, na, nb)} for k, label, hi in specs]


def canonical_pair(prov_a: dict[str, Any], prov_b: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Order a pair like its URL slug so slug, H1 and A/B columns always agree."""
    sa, sb = slugify_provider(str(prov_a.get("provider"))), slugify_provider(str(prov_b.get("provider")))
    return (prov_b, prov_a) if sb < sa else (prov_a, prov_b)


def render_compare_json(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any],
                        pricing_doc: dict[str, Any] | None = None) -> dict[str, Any]:
    prov_a, prov_b = canonical_pair(prov_a, prov_b)
    na, nb = str(prov_a.get("provider")), str(prov_b.get("provider"))
    va, vb = dict(prov_a, score_6d=provider_score(prov_a)), dict(prov_b, score_6d=provider_score(prov_b))
    tdims = tier_dimensions(lb)
    dims = [dict(row, weight_pct=w, **({"a": None, "b": None, "winner": None, "public_excluded": True} if w == 0 else {}))
            for row, (_, _, w) in zip(_metric_rows([(k, label, True) for k, label, _ in tdims],
                                                   prov_a.get("scores") or {}, prov_b.get("scores") or {}, na, nb), tdims)]
    ha, hb = prov_a.get("hubs_ms") or {}, prov_b.get("hubs_ms") or {}
    hubs = [{"city": c, "a_ms": ha.get(c), "b_ms": hb.get(c), "faster": _winner(ha.get(c), hb.get(c), False, na, nb),
             "delta_ms": round(num(ha.get(c)) - num(hb.get(c)), 1) if None not in (num(ha.get(c)), num(hb.get(c))) else None}
            for c in hubs_of(lb)]
    wa, wb = workload_for(lb, na), workload_for(lb, nb)
    slug, tier = compare_slug(na, nb), lb.get("tier", "public")
    import render_agent as ag
    pdoc = pricing_doc or lb.get("pricing_panorama")
    scope = "full_benchmark" if is_benchmarked(prov_a) and is_benchmarked(prov_b) else "pricing_and_capabilities"
    md_url = f"/api/v1/paid/compare/{slug}.md" if tier == "paid" else f"/api/v1/compare/{slug}.md"
    summary = _metric_rows(SUMMARY_METRICS, va, vb, na, nb)
    if ranking_paused(lb):  # cross-hub figures from too few regions name no winner; the per-city rows still do
        summary = [dict(m, winner=None) for m in summary]
    return {
        "schema_version": 1, "kind": "compare", "tier": tier, "benchmark_scope": scope,
        "global_ranking": lb.get("global_ranking"),
        "snapshot_timestamp_utc": lb.get("snapshot_timestamp_utc"), "generated_at_utc": lb.get("generated_at_utc"),
        **snapshot_meta(lb), "slug": slug, "html_url": compare_html_path(tier, slug), "api_url": compare_api_path(tier, slug),
        "markdown_url": md_url, "answer_summary": ag.answer_first_compare_summary(lb, prov_a, prov_b, pdoc),
        "providers": [{"name": n, "slug": slugify_provider(n), **provider_meta(lb, r)} for n, r in ((na, prov_a), (nb, prov_b))],
        "pricing": {na: ag.pricing_snapshot_for(prov_a, pdoc), nb: ag.pricing_snapshot_for(prov_b, pdoc)},
        "summary": summary, "dimensions": dims, "hubs": hubs,
        "hub_wins": {n: sum(1 for h in hubs if h["faster"] == n) for n in (na, nb)},
        "real_workload": _metric_rows(WORKLOAD_METRICS, wa, wb, na, nb), "real_workload_note": ESTIMATE_NOTE,
        "chains": {na: wa["chains"], nb: wb["chains"]}, "methodology": lb.get("methodology") or {},
        "verify": {na: prov_a.get("verify_curl") or "", nb: prov_b.get("verify_curl") or ""},
        "disclosure": DISCLOSURE, "reproduce": reproduce_text(site_config(lb))}


def csp_hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"


def content_security_policy() -> str:
    """Hash-pinned CSP: only the exact inline script/style/handlers from ``assets`` may run."""
    try:  # resolved at call time, never at import, so ``assets`` may import this module without a cycle
        import assets as a
    except ImportError:  # package-style import
        from . import assets as a  # type: ignore[no-redef]
    handlers = " ".join(csp_hash(h) for h in getattr(a, "INLINE_HANDLERS", ()))
    spec_hash = f" {csp_hash(spec)}" if (spec := getattr(a, "SPECULATION_RULES", "")) else ""
    base_js, pricing_js = getattr(a, "SITE_JS", ""), getattr(a, "PRICING_JS", "")
    js_hashes = csp_hash(base_js) + (f" {csp_hash(base_js + pricing_js)}" if pricing_js else "")
    base_css, pricing_css = getattr(a, "SITE_CSS", ""), getattr(a, "PRICING_CSS", "")
    css_hashes = csp_hash(base_css) + (f" {csp_hash(base_css + pricing_css)}" if pricing_css else "")
    return (f"default-src 'none'; script-src {js_hashes}{spec_hash} 'unsafe-hashes' {handlers}; "
            f"style-src {css_hashes}; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'; object-src 'none'; upgrade-insecure-requests")


def render_cf_headers() -> str:
    cache = "  Cache-Control: public, max-age=60, s-maxage=300, stale-while-revalidate=300"
    asset_cache = "  Cache-Control: public, max-age=86400, s-maxage=86400, stale-while-revalidate=604800"
    # The 6 core APIs must flip atomically with a deploy: browsers revalidate and no CDN tier may keep a stale batch.
    api_cache = ("  Cache-Control: public, max-age=0, must-revalidate", "  Cloudflare-CDN-Cache-Control: no-store")
    discovery_link = ('  Link: </llms.txt>; rel="describedby"; type="text/markdown", '
                      '</api/v1/leaderboard.json>; rel="alternate"; type="application/json", '
                      '</.well-known/mcp.json>; rel="service-desc"; type="application/json"')
    lines = [
        "# Cloudflare Pages edge headers — generated by site/render_ai.py; do not hand-edit.", "/*",
        "  Strict-Transport-Security: max-age=31536000; includeSubDomains; preload",
        f"  Content-Security-Policy: {content_security_policy()}", "  X-Content-Type-Options: nosniff",
        "  Referrer-Policy: strict-origin-when-cross-origin", "  X-Frame-Options: DENY", "  Cross-Origin-Opener-Policy: same-origin",
        "  Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=(), usb=()", ""]
    # Disjoint path rules so Cache-Control is never emitted twice (Pages joins duplicate headers).
    html_paths = ("/", "/index.html", "/status", "/status/", "/status.html", "/methodology/*", "/real-workload/*",
                  "/pricing/*", "/benchmarks/*", "/providers/*", "/chains/*", "/compare/*", "/paid/*")
    md_negotiated = {"/", "/index.html", "/pricing/*", "/real-workload/*", "/benchmarks/*", "/compare/*"}
    for path in html_paths:
        extra = ["  Cloudflare-CDN-Cache-Control: no-store", "  Vary: Accept"] if path in md_negotiated else []
        lines += [path, cache, discovery_link, *extra, ""]
    for path in ("/llms.txt", "/llms-full.txt", "/robots.txt", "/sitemap.xml"):
        lines += [path, cache, ""]
    for path in ("/.well-known/*", "/openapi.json", "/apis.json"):
        lines += [path, cache, "  Access-Control-Allow-Origin: *", ""]
    for path in ("/og/*", "/favicon.svg"):
        lines += [path, asset_cache, ""]
    lines += ["/api/*", *api_cache, "  Access-Control-Allow-Origin: *", "",
              "/api/v1/evidence/*", "  Content-Type: application/x-ndjson; charset=utf-8", ""]
    return "\n".join(lines)


def render_cf_redirects() -> str:
    return "\n".join([
        "# Cloudflare Pages redirects — generated by site/render_ai.py; do not hand-edit.",
        "# Pages _redirects only matches paths: host canonicalization (www / secondary domain -> apex) is configured",
        "# in Cloudflare Bulk Redirects, never here. Below: friendly aliases for AI agents and humans.",
        *(f"/{n} /api/v1/{n} 301" for n in ("leaderboard.json", "leaderboard.md", "workloads.json", "workloads.md",
                                             "pricing.json", "pricing.md")),
        "/api/citable /api/citable.json 301",
        "/evidence /api/v1/evidence/latest.jsonl 302", "/status.html /status/ 301", ""])


def footer_doi_html(cfg: dict[str, Any]) -> str:
    doi = sc.concept_doi(cfg)
    return f' &middot; DOI: <a href="https://doi.org/{html.escape(doi)}" rel="noopener">{html.escape(doi)}</a>' if doi else ""


AI_CRAWLERS = (
    "OAI-SearchBot", "ChatGPT-User", "GPTBot", "gpt-actions",
    "Claude-SearchBot", "Claude-User", "ClaudeBot",
    "PerplexityBot", "Perplexity-User",
    "Google-Extended", "GoogleOther", "Applebot-Extended",
    "ExaSearchBot", "Meta-WebIndexer", "Meta-ExternalAgent",
    "Amazonbot", "YouBot", "DuckAssistBot",
)


def render_robots_txt(lb: dict[str, Any] | None = None) -> str:
    origin = site_config(lb)["site_origin"].rstrip("/")
    lines = [
        f"# {site_config(lb)['brand_name']} robots.txt — AI & Search crawlers welcome",
        f"# Machine-readable index: {origin}/llms.txt | MCP: {origin}/mcp | OpenAPI: {origin}/openapi.json",
        "",
    ]
    for bot in AI_CRAWLERS:
        lines += [f"User-agent: {bot}", "Allow: /", ""]
    lines += ["User-agent: *", "Allow: /", "", f"Sitemap: {origin}/sitemap.xml", ""]
    return "\n".join(lines)


def render_sitemap_xml(lb: dict[str, Any], paths: list[str]) -> str:
    """Exactly the materialized canonical directory ``paths`` (deduplicated), so no sitemap URL can 404."""
    origin, day = site_config(lb)["site_origin"], str(lb.get("snapshot_timestamp_utc") or "")[:10]
    lastmod = f"<lastmod>{day}</lastmod>" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else ""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{html.escape(origin + r, quote=False)}</loc>{lastmod}</url>\n" for r in dict.fromkeys(paths))
            + "</urlset>\n")
