#!/usr/bin/env python3
"""Agent-first discovery manifests, Answer-First summaries, and Markdown pairwise comparisons.

Pure stdlib; zero hardcoded provider names, domains, or prices (NR-03). Every fact comes from the
neutral ``lb`` snapshot and ``pricing_doc`` computed from ``config/workloads.json``.
"""

from __future__ import annotations

import html
import re
from typing import Any

import site_config as ai


def _usd(v: Any, digits: int = 2) -> str:
    n = ai.num(v)
    if n is None:
        return "-"
    return "$0" if n == 0 else "$" + f"{n:,.{digits}f}".rstrip("0").rstrip(".")


def _md(v: Any) -> str:
    return "-" if v is None or v == "" else str(v).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _norm_key(v: Any) -> str:
    return ai.slugify_provider(str(v or ""))


def _defi_preset(pricing_doc: dict[str, Any] | None) -> tuple[str | None, str]:
    presets = (pricing_doc or {}).get("workload_presets") or {}
    for k, meta in presets.items():
        if "defi" in str(k).lower() or "defi" in str((meta or {}).get("label") or "").lower():
            m = ai.num((meta or {}).get("monthly_reqs_m"))
            lbl = (meta or {}).get("label") or k
            return k, f"{lbl} ({ai.fmt(m)}M/mo)" if m else str(lbl)
    first = next(iter(presets.items()), None)
    if not first:
        return None, "50M/mo Est."
    k, meta = first
    m = ai.num((meta or {}).get("monthly_reqs_m"))
    lbl = (meta or {}).get("label") or k
    return k, f"{lbl} ({ai.fmt(m)}M/mo)" if m else str(lbl)


def find_pricing_row(pricing_doc: dict[str, Any] | None, row: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(pricing_doc, dict):
        return None
    keys = {_norm_key(row.get(k)) for k in ("slug", "provider", "name", "pricing_key") if row.get(k)}
    for p in pricing_doc.get("providers") or []:
        if not isinstance(p, dict):
            continue
        pkeys = {_norm_key(p.get(k)) for k in ("slug", "provider", "pricing_key") if p.get(k)}
        if keys & pkeys:
            return p
    return None


def pricing_snapshot_for(row: dict[str, Any], pricing_doc: dict[str, Any] | None) -> dict[str, Any] | None:
    p = find_pricing_row(pricing_doc, row)
    if p is None:
        return None
    return {
        "has_paid_tier": bool(p.get("has_paid_tier", True)),
        "billing_unit": p.get("billing_unit"),
        "billing_model": p.get("billing_model"),
        "usd_per_1m_cu": p.get("usd_per_1m_cu"),
        "effective_usd_per_1m_mix": p.get("effective_usd_per_1m_mix"),
        "usd_per_1m_getlogs": p.get("usd_per_1m_getlogs"),
        "usd_per_1m_eth_call": p.get("usd_per_1m_eth_call"),
        "usd_per_1m_block_number": p.get("usd_per_1m_block_number"),
        "entry_base_usd_mo": p.get("entry_base_usd_mo"),
        "free_allowance": p.get("free_allowance"),
        "paid_rate_limit": p.get("paid_rate_limit"),
        "monthly_bills_usd": dict(p.get("preset_monthly_usd") or {}),
        "verified": bool(p.get("verified")),
        "verified_at": p.get("verified_at"),
    }


def render_llms_pricing_section(pricing_doc: dict[str, Any] | None) -> list[str]:
    """Compact citation-ready pricing & TCO table embedded directly in /llms.txt."""
    rows = (pricing_doc or {}).get("providers") or []
    if not rows:
        return []
    pk, plabel = _defi_preset(pricing_doc)
    lines = [
        "## Published Effective Pricing & Monthly TCO (Verified List Prices)",
        f"- Formula: Standard Mix (40% `eth_call`, 30% `eth_blockNumber`, 20% `eth_getLogs`, 10% archive) verified as of `{_md((pricing_doc or {}).get('verified_at'))}`.",
        "",
        f"| Provider | Billing Unit | Standard Mix (USD per 1M) | eth_getLogs (USD per 1M) | {_md(plabel)} | Free Tier | Verified |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for r in rows:
        paid = r.get("has_paid_tier", True)
        mix = "Public-only ($0, no SLA)" if not paid else (_usd(r.get("effective_usd_per_1m_mix")) if r.get("effective_usd_per_1m_mix") is not None else "Quote")
        logs = "Public-only" if not paid else (_usd(r.get("usd_per_1m_getlogs")) if r.get("usd_per_1m_getlogs") is not None else "Quote")
        bill = "No Paid SLA" if not paid else (_usd((r.get("preset_monthly_usd") or {}).get(pk)) if pk and (r.get("preset_monthly_usd") or {}).get(pk) is not None else "Quote")
        lines.append(
            f"| {_md(r.get('provider'))} | {_md(r.get('billing_unit'))} | {mix} | {logs} | {bill} | "
            f"{_md(r.get('free_allowance'))} | {'yes' if r.get('verified') else 'no'} |"
        )
    if disc := (pricing_doc or {}).get("disclosure"):
        lines += ["", f"- Disclosure: {_md(str(disc).replace('$/1M', 'USD per 1M'))}"]
    return lines


def answer_first_pricing_summary(pricing_doc: dict[str, Any] | None) -> str:
    """Two-sentence, citation-ready Answer-First summary for /pricing/."""
    rows = (pricing_doc or {}).get("providers") or []
    commercial = [r for r in rows if r.get("has_paid_tier", True) and ai.num(r.get("effective_usd_per_1m_mix")) is not None]
    if not commercial:
        return ""
    commercial.sort(key=lambda r: float(r["effective_usd_per_1m_mix"]))
    lo, hi = commercial[0], commercial[-1]
    pk, plabel = _defi_preset(pricing_doc)
    bill_part = ""
    if pk:
        billed = [r for r in commercial if ai.num((r.get("preset_monthly_usd") or {}).get(pk)) is not None]
        if billed:
            billed.sort(key=lambda r: float(r["preset_monthly_usd"][pk]))
            b_lo, b_hi = billed[0], billed[-1]
            bill_part = (f" For a {plabel} workload, estimated monthly bills span "
                         f"{_usd(b_lo['preset_monthly_usd'][pk])}/mo ({b_lo['provider']}) to "
                         f"{_usd(b_hi['preset_monthly_usd'][pk])}/mo ({b_hi['provider']}).")
    ver = (pricing_doc or {}).get("verified_at") or "latest snapshot"
    return (f"Across {len(commercial)} commercial Web3 RPC providers with verified public list prices (as of {ver}), "
            f"normalized Standard Mix effective cost ranges from {_usd(lo['effective_usd_per_1m_mix'])}/1M requests "
            f"({lo['provider']}) to {_usd(hi['effective_usd_per_1m_mix'])}/1M ({hi['provider']}).{bill_part} "
            "Every provider is normalized under the same open formula in config/workloads.json; quote-only and "
            "community public-only endpoints are listed separately.")


def answer_first_compare_summary(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any],
                                 pricing_doc: dict[str, Any] | None = None) -> str:
    """Self-contained 2-3 sentence summary suitable for direct AI citation and compare headers."""
    a, b = ai.canonical_pair(prov_a, prov_b)
    na, nb = str(a.get("provider")), str(b.get("provider"))
    pa, pb = find_pricing_row(pricing_doc, a), find_pricing_row(pricing_doc, b)
    parts: list[str] = []
    if pa or pb:
        def _price_phrase(name: str, p: dict[str, Any] | None) -> str:
            if not p:
                return f"{name} has no published list price"
            if not p.get("has_paid_tier", True):
                return f"{name} is a community public-only endpoint ($0, no paid SLA)"
            m, g = p.get("effective_usd_per_1m_mix"), p.get("usd_per_1m_getlogs")
            if m is None:
                return f"{name} uses quote/console pricing"
            return f"{name} costs {_usd(m)}/1M Standard Mix ({_usd(g)}/1M eth_getLogs)"
        parts.append(f"On published list prices, {_price_phrase(na, pa)} vs {_price_phrase(nb, pb)}.")
        pk, plabel = _defi_preset(pricing_doc)
        if pk and pa and pb and pa.get("has_paid_tier", True) and pb.get("has_paid_tier", True):
            ba, bb = ai.num((pa.get("preset_monthly_usd") or {}).get(pk)), ai.num((pb.get("preset_monthly_usd") or {}).get(pk))
            if ba is not None and bb is not None:
                parts.append(f"Estimated {plabel} monthly bill: {na} {_usd(ba)}/mo vs {nb} {_usd(bb)}/mo.")
    sa, sb = ai.provider_score(a), ai.provider_score(b)
    if sa is not None and sb is not None:
        parts.append(f"In the keyless Public tier snapshot ({lb.get('snapshot_timestamp_utc')}), "
                     f"{na} scores {ai.fmt(sa)}/100 (P50 {ai.fmt(a.get('global_hub_p50_ms'), ' ms')}) vs "
                     f"{nb} {ai.fmt(sb)}/100 (P50 {ai.fmt(b.get('global_hub_p50_ms'), ' ms')}).")
    elif ai.ranking_paused(lb) and ai.is_benchmarked(a) and ai.is_benchmarked(b):
        parts.append(f"{ai.ranking_notice(lb)} No composite score or overall latency lead is published for {na} vs {nb}.")
    else:
        unm = [n for n, r in ((na, a), (nb, b)) if not ai.is_benchmarked(r)]
        parts.append(f"Keyless Public latency is not measured for {', '.join(unm)} (no keyless production endpoint); "
                     "this comparison covers verified commercial pricing, CU math, monthly TCO, and capabilities only.")
    return " ".join(parts)


def render_compare_md(lb: dict[str, Any], prov_a: dict[str, Any], prov_b: dict[str, Any],
                      pricing_doc: dict[str, Any] | None = None) -> str:
    """Zero-parse GFM Markdown pairwise comparison served at /api/v1/compare/{slug}.md."""
    a, b = ai.canonical_pair(prov_a, prov_b)
    na, nb = str(a.get("provider")), str(b.get("provider"))
    slug = ai.compare_slug(na, nb)
    site = ai.site_config(lb)
    pa, pb = find_pricing_row(pricing_doc, a), find_pricing_row(pricing_doc, b)
    summary = answer_first_compare_summary(lb, a, b, pricing_doc)
    lines = [
        f"# {_md(na)} vs {_md(nb)} — Web3 RPC Benchmark & Pricing Comparison",
        "",
        f"> {summary}",
        "",
        f"- Snapshot UTC: `{lb.get('snapshot_timestamp_utc')}`",
        f"- Canonical HTML: {site['site_origin']}{ai.compare_html_path(lb.get('tier'), slug)}",
        f"- Structured JSON: {site['site_origin']}{ai.compare_api_path(lb.get('tier'), slug)}",
        "",
    ]
    if pa or pb:
        def _cell(p: dict[str, Any] | None, k: str, money: bool = False) -> str:
            if not p:
                return "-"
            if not p.get("has_paid_tier", True) and money:
                return "Public-only ($0, no SLA)"
            v = p.get(k)
            return _usd(v, 4 if "cu" in k else 2) if money else _md(v)

        lines += [
            "## 1. Published Pricing & Monthly TCO Comparison", "",
            f"| Metric | {_md(na)} | {_md(nb)} |",
            "|---|---|---|",
            f"| Billing Model | {_cell(pa, 'billing_model')} | {_cell(pb, 'billing_model')} |",
            f"| Standard Mix $/1M | {_cell(pa, 'effective_usd_per_1m_mix', True)} | {_cell(pb, 'effective_usd_per_1m_mix', True)} |",
            f"| eth_getLogs $/1M | {_cell(pa, 'usd_per_1m_getlogs', True)} | {_cell(pb, 'usd_per_1m_getlogs', True)} |",
            f"| eth_call $/1M | {_cell(pa, 'usd_per_1m_eth_call', True)} | {_cell(pb, 'usd_per_1m_eth_call', True)} |",
            f"| eth_blockNumber $/1M | {_cell(pa, 'usd_per_1m_block_number', True)} | {_cell(pb, 'usd_per_1m_block_number', True)} |",
            f"| Entry Base $/mo | {_cell(pa, 'entry_base_usd_mo', True)} | {_cell(pb, 'entry_base_usd_mo', True)} |",
            f"| Free Allowance | {_cell(pa, 'free_allowance')} | {_cell(pb, 'free_allowance')} |",
            f"| Paid Rate Limit | {_cell(pa, 'paid_rate_limit')} | {_cell(pb, 'paid_rate_limit')} |",
            f"| Archive Policy | {_cell(pa, 'archive_policy')} | {_cell(pb, 'archive_policy')} |",
        ]
        presets = (pricing_doc or {}).get("workload_presets") or {}
        for k, meta in presets.items():
            lbl = (meta or {}).get("label") or k
            reqs = ai.fmt((meta or {}).get("monthly_reqs_m"))
            ba = "No Paid SLA" if pa and not pa.get("has_paid_tier", True) else _usd(((pa or {}).get("preset_monthly_usd") or {}).get(k))
            bb = "No Paid SLA" if pb and not pb.get("has_paid_tier", True) else _usd(((pb or {}).get("preset_monthly_usd") or {}).get(k))
            lines.append(f"| Monthly Est. — {_md(lbl)} ({reqs}M/mo) | {ba} | {bb} |")
        lines.append("")

    if ai.is_benchmarked(a) or ai.is_benchmarked(b):
        lines += [
            "## 2. Keyless Public Tier Telemetry (6-Dim & Regional Latency)", "",
            *([ai.ranking_notice(lb), ""] if ai.ranking_paused(lb) else []),
            f"| Metric | {_md(na)} | {_md(nb)} |",
            "|---|---:|---:|",
            f"| 6-Dim Score | {ai.fmt(ai.provider_score(a))} | {ai.fmt(ai.provider_score(b))} |",
            f"| {'Measured' if ai.ranking_paused(lb) else 'Global'} Hub P50 | {ai.fmt(a.get('global_hub_p50_ms'), ' ms')} | {ai.fmt(b.get('global_hub_p50_ms'), ' ms')} |",
            f"| Total Data Freshness | {ai.fmt(a.get('total_data_freshness_ms'), ' ms')} | {ai.fmt(b.get('total_data_freshness_ms'), ' ms')} |",
            f"| Reliability | {ai.fmt(a.get('reliability_pct'), '%', 2)} | {ai.fmt(b.get('reliability_pct'), '%', 2)} |",
        ]
        for city in ai.hubs_of(lb):
            ha, hb = (a.get("hubs_ms") or {}).get(city), (b.get("hubs_ms") or {}).get(city)
            if ha is not None or hb is not None:
                lines.append(f"| Hub — {_md(city)} | {ai.fmt(ha, ' ms')} | {ai.fmt(hb, ' ms')} |")
        lines.append("")

    lines += ["## Official Links & Disclosure", ""]
    for name, r in ((na, a), (nb, b)):
        links = [f"[{lbl}]({r[k]})" for lbl, k in (("Docs", "docs_url"), ("Pricing", "pricing_url")) if r.get(k)]
        if links:
            lines.append(f"- **{_md(name)}**: {' · '.join(links)}")
        if r.get("verify_curl"):
            lines.append(f"  - Verify: `{r['verify_curl']}`")
    lines += ["", f"_{ai.DISCLOSURE}_", ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def render_well_known_mcp(lb: dict[str, Any]) -> dict[str, Any]:
    site = ai.site_config(lb)
    o = site["site_origin"]
    return {
        "schema_version": "2025-11-25",
        "name": "rpcvitals-mcp",
        "title": site["brand_name"],
        "version": "0.1.0",
        "description": (f"Read-only Model Context Protocol server for {site['brand_name']}: independent multi-region "
                        "Web3 RPC latency, head freshness, real-workload, pricing TCO, and provider recommendations. "
                        "No API keys required."),
        "endpoint": f"{o}/mcp",
        "homepage": o,
        "repository": site["public_repo_url"],
        "documentation": f"{o}/methodology/",
        "license": "MIT",
        "data_license": str(site.get("data_license") or "CC-BY-4.0"),
        "transport": {"type": "streamable-http", "sessions": False, "server_push": False},
        "auth": {"type": "none"},
        "protocol_versions": ["2025-11-25", "2025-06-18", "2024-11-05"],
        "tools": [
            {"name": "get_rpc_leaderboard", "summary": "6-dim composite leaderboard ordered by score or regional hub latency."},
            {"name": "compare_rpc_providers", "summary": "Head-to-head benchmark and published pricing comparison of two providers."},
            {"name": "get_real_workload_benchmarks", "summary": "Deep Archive success, eth_getLogs max span, and 1M-block backfill."},
            {"name": "get_probe_evidence", "summary": "Redacted raw probe JSONL samples and third-party cloud hub health."},
            {"name": "get_rpc_pricing", "summary": "Normalized $/1M requests and custom monthly bill estimates across workload profiles."},
            {"name": "recommend_rpc_provider", "summary": "Deterministic provider ranking by cost, latency, freshness, or balanced constraints."},
        ],
        "resources": [
            {"uri": "rpcvitals://leaderboard", "mimeType": "text/markdown"},
            {"uri": "rpcvitals://pricing", "mimeType": "text/markdown"},
            {"uri": "rpcvitals://workloads", "mimeType": "text/markdown"},
            {"uri": "rpcvitals://llms", "mimeType": "text/markdown"},
        ],
        "llms_txt": f"{o}/llms.txt",
        "openapi_url": f"{o}/openapi.json",
        "snapshot_timestamp_utc": lb.get("snapshot_timestamp_utc"),
    }


def render_well_known_agent(lb: dict[str, Any]) -> dict[str, Any]:
    site = ai.site_config(lb)
    o = site["site_origin"]
    return {
        "name": site["brand_name"],
        "description": ("Independent, open-source Web3 RPC benchmark & pricing intelligence service. Exposes live "
                        "multi-region latency, head freshness, eth_getLogs capacity, normalized $/1M pricing, and "
                        "deterministic provider recommendations via MCP, OpenAPI, and Markdown."),
        "url": o,
        "version": "0.1.0",
        "documentationUrl": f"{o}/methodology/",
        "sourceCodeUrl": site["public_repo_url"],
        "provider": {"organization": site["brand_name"], "url": o, "repository": site["public_repo_url"]},
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/markdown"],
        "authentication": {"schemes": ["none"]},
        "interfaces": [
            {"type": "mcp", "url": f"{o}/mcp", "discoveryUrl": f"{o}/.well-known/mcp.json"},
            {"type": "openapi", "url": f"{o}/openapi.json"},
            {"type": "llms-txt", "url": f"{o}/llms.txt"},
        ],
        "skills": [
            {"id": "rpc_leaderboard", "name": "Global & Regional RPC Leaderboard", "tags": ["web3", "rpc", "latency", "benchmark"],
             "description": "Rank Web3 RPC providers by 6-dim Core Vitals score or city-level JSON-RPC POST latency.",
             "examples": ["Which Web3 RPC provider has the lowest latency in Frankfurt?"]},
            {"id": "rpc_pricing_tco", "name": "Effective $/1M Pricing & Monthly TCO", "tags": ["pricing", "tco", "eth_getLogs", "cu"],
             "description": "Calculate normalized $/1M requests and monthly bills for custom RPC traffic volumes and mixes.",
             "examples": ["Estimate monthly RPC bills for a 50M req/mo DeFi bot."]},
            {"id": "rpc_compare", "name": "Head-to-Head Provider Comparison", "tags": ["compare", "pricing", "latency"],
             "description": "Compare two Web3 RPC providers across pricing, CU multipliers, latency, and real-workload limits.",
             "examples": ["Compare effective cost and eth_getLogs pricing between two RPC providers."]},
            {"id": "rpc_recommend", "name": "Constraint-Based Provider Recommendation", "tags": ["recommend", "selection", "cost"],
             "description": "Recommend Web3 RPC providers transparently by cost, latency, freshness, chain, or paid SLA requirements.",
             "examples": ["Recommend the most cost-effective paid-SLA RPC provider for 100M req/mo."]},
        ],
    }


def render_openapi_json(lb: dict[str, Any]) -> dict[str, Any]:
    site = ai.site_config(lb)
    o = site["site_origin"]
    def _ref(name: str) -> dict[str, Any]:
        return {"200": {"description": "OK", "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}}}}
    ok_md = {"200": {"description": "OK", "content": {"text/markdown": {"schema": {"type": "string"}}}}}
    slug_param = [{"name": "slug", "in": "path", "required": True, "schema": {"type": "string"},
                   "description": "Alphabetical pair slug: {providerA}-vs-{providerB}"}]
    stat_param = [{"name": "slug", "in": "path", "required": True, "schema": {"type": "string"},
                   "description": "Atomic stat slug (e.g. rpc-standard-mix-cost, rpc-getlogs-cost, rpc-public-latency-p50)"}]
    bm_param = [{"name": "slug", "in": "path", "required": True,
                 "schema": {"type": "string", "enum": ["rpc-cost", "rpc-free-tier", "getlogs-latency", "ws-head-freshness"]},
                 "description": "Single-metric benchmark study slug"}]
    return {
        "openapi": "3.1.0",
        "info": {
            "title": f"{site['brand_name']} Public Telemetry, Pricing & Citation API",
            "version": "1.1.0",
            "description": ("Read-only, unauthenticated Web3 RPC benchmark, real-workload, normalized pricing, and "
                            "CC-BY-4.0 atomic citation API. HTML routes also support Accept: text/markdown content negotiation."),
            "contact": {"email": site["contact_email"], "url": site["public_repo_url"]},
            "license": {"name": str(site.get("data_license") or "CC-BY-4.0"),
                        "url": str(site.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/")},
        },
        "externalDocs": {"description": "Methodology, scoring formulas, and NR-01..NR-08 neutrality rules", "url": f"{o}/methodology/"},
        "x-repository": site["public_repo_url"],
        "servers": [{"url": o, "description": "Production static & edge API"}],
        "tags": [
            {"name": "Telemetry", "description": "Live multi-region latency, head freshness, probe health and raw evidence"},
            {"name": "Pricing", "description": "Normalized $/1M request costs, 15-method CU matrix and monthly TCO"},
            {"name": "Citations", "description": "Pre-formatted CC-BY-4.0 atomic statistics for LLMs and technical authors"},
            {"name": "Discovery", "description": "LLM digests, Markdown studies and Hosted MCP JSON-RPC 2.0 endpoint"},
        ],
        "paths": {
            "/api/v1/leaderboard.json": {"get": {"tags": ["Telemetry"], "operationId": "getLeaderboardJson", "summary": "6-dim composite leaderboard (JSON)", "responses": _ref("LeaderboardResponse")}},
            "/api/v1/leaderboard.md": {"get": {"tags": ["Telemetry"], "operationId": "getLeaderboardMd", "summary": "6-dim composite leaderboard (Markdown)", "responses": ok_md}},
            "/api/v1/pricing.json": {"get": {"tags": ["Pricing"], "operationId": "getPricingJson", "summary": "Normalized $/1M pricing & monthly TCO (JSON)", "responses": _ref("PricingResponse")}},
            "/api/v1/pricing.md": {"get": {"tags": ["Pricing"], "operationId": "getPricingMd", "summary": "Normalized $/1M pricing & monthly TCO (Markdown)", "responses": ok_md}},
            "/api/v1/workloads.json": {"get": {"tags": ["Telemetry"], "operationId": "getWorkloadsJson", "summary": "Real-workload & multi-chain matrix (JSON)", "responses": _ref("GenericSnapshot")}},
            "/api/v1/workloads.md": {"get": {"tags": ["Telemetry"], "operationId": "getWorkloadsMd", "summary": "Real-workload & multi-chain matrix (Markdown)", "responses": ok_md}},
            "/api/v1/probes.json": {"get": {"tags": ["Telemetry"], "operationId": "getProbesJson", "summary": "Third-party cloud probe fleet health", "responses": _ref("ProbesResponse")}},
            "/api/v1/compare/{slug}.json": {"get": {"tags": ["Pricing", "Telemetry"], "operationId": "getCompareJson", "summary": "Pairwise comparison (JSON)", "parameters": slug_param, "responses": _ref("CompareResponse")}},
            "/api/v1/compare/{slug}.md": {"get": {"tags": ["Pricing", "Telemetry"], "operationId": "getCompareMd", "summary": "Pairwise comparison (Markdown)", "parameters": slug_param, "responses": ok_md}},
            "/api/citable.json": {"get": {"tags": ["Citations"], "operationId": "getCitableIndex", "summary": "All citation-ready atomic statistics with CC-BY-4.0 metadata", "responses": _ref("CitableResponse")}},
            "/api/stat/{slug}.json": {"get": {"tags": ["Citations"], "operationId": "getCitableStat", "summary": "Single atomic citation statistic by slug", "parameters": stat_param, "responses": _ref("CitableStat")}},
            "/api/v1/benchmarks/{slug}.md": {"get": {"tags": ["Discovery"], "operationId": "getBenchmarkStudyMd", "summary": "Single-metric benchmark study (Markdown)", "parameters": bm_param, "responses": ok_md}},
            "/api/v1/evidence/latest.jsonl": {"get": {"tags": ["Telemetry"], "operationId": "getEvidenceJsonl", "summary": "Redacted raw probe evidence (NDJSON)",
                                                      "responses": {"200": {"description": "OK", "content": {"application/x-ndjson": {"schema": {"type": "string"}}}}}}},
            "/llms.txt": {"get": {"tags": ["Discovery"], "operationId": "getLlmsTxt", "summary": "Concise LLM-ready benchmark & pricing digest", "responses": ok_md}},
            "/mcp": {
                "get": {"tags": ["Discovery"], "operationId": "getMcpDiscovery", "summary": "Hosted MCP server capability & tool discovery", "responses": _ref("GenericSnapshot")},
                "post": {"tags": ["Discovery"], "operationId": "postMcpJsonRpc", "summary": "Streamable HTTP MCP JSON-RPC 2.0 endpoint",
                         "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["jsonrpc", "method"],
                                         "properties": {"jsonrpc": {"type": "string", "const": "2.0"}, "id": {}, "method": {"type": "string"}, "params": {"type": "object"}}}}}},
                         "responses": _ref("GenericSnapshot")},
            },
        },
        "components": {
            "schemas": {
                "GenericSnapshot": {
                    "type": "object",
                    "properties": {"schema_version": {"type": "integer"}, "snapshot_timestamp_utc": {"type": "string", "format": "date-time"}},
                },
                "LeaderboardResponse": {
                    "type": "object",
                    "required": ["schema_version", "tier", "snapshot_timestamp_utc", "providers"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "tier": {"type": "string", "enum": ["public", "paid"]},
                        "collection_mode": {"type": "string"},
                        "snapshot_timestamp_utc": {"type": "string", "format": "date-time"},
                        "latest_valid_eth_utc": {"type": ["string", "null"], "format": "date-time"},
                        "providers": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "PricingResponse": {
                    "type": "object",
                    "required": ["schema_version", "verified_at", "providers"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "verified_at": {"type": "string"},
                        "providers": {"type": "array", "items": {"type": "object"}},
                        "method_matrix": {"type": "object"},
                        "workload_presets": {"type": "object"},
                    },
                },
                "ProbesResponse": {
                    "type": "object",
                    "required": ["schema_version", "kind", "healthy", "probes"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "kind": {"type": "string", "const": "probes"},
                        "healthy": {"type": "integer"},
                        "probes": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "CompareResponse": {
                    "type": "object",
                    "required": ["schema_version", "kind", "slug", "providers", "answer_summary"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "kind": {"type": "string", "const": "compare"},
                        "slug": {"type": "string"},
                        "benchmark_scope": {"type": "string"},
                        "answer_summary": {"type": "string"},
                        "providers": {"type": "array", "items": {"type": "object"}},
                        "pricing": {"type": "object"},
                    },
                },
                "CitableStat": {
                    "type": "object",
                    "required": ["schema_version", "slug", "category", "title", "headline", "quote", "value", "sample_n", "asOf", "cite"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "slug": {"type": "string"},
                        "category": {"type": "string"},
                        "title": {"type": "string"},
                        "headline": {"type": "string"},
                        "quote": {"type": "string"},
                        "value": {"type": "object"},
                        "sample_n": {"type": "integer"},
                        "evidence_scope": {"type": "string"},
                        "asOf": {"type": "string"},
                        "benchmark_url": {"type": "string", "format": "uri"},
                        "api_url": {"type": "string", "format": "uri"},
                        "cite": {
                            "type": "object",
                            "required": ["text", "url", "methodology", "license", "asOf"],
                            "properties": {
                                "text": {"type": "string"},
                                "doi": {"type": ["string", "null"]},
                                "doi_url": {"type": ["string", "null"]},
                                "url": {"type": "string", "format": "uri"},
                                "methodology": {"type": "string", "format": "uri"},
                                "license": {"type": "string"},
                                "license_url": {"type": "string", "format": "uri"},
                                "asOf": {"type": "string"},
                            },
                        },
                    },
                },
                "CitableResponse": {
                    "type": "object",
                    "required": ["schema_version", "kind", "asOf", "license", "count", "stats"],
                    "properties": {
                        "schema_version": {"type": "integer"},
                        "kind": {"type": "string", "const": "citable"},
                        "asOf": {"type": "string"},
                        "license": {"type": "string"},
                        "doi": {"type": ["string", "null"]},
                        "count": {"type": "integer"},
                        "by_slug": {"type": "object"},
                        "stats": {"type": "array", "items": {"$ref": "#/components/schemas/CitableStat"}},
                    },
                },
            },
        },
    }


def render_apis_json(lb: dict[str, Any]) -> dict[str, Any]:
    """Render APIs.json 0.16 discovery manifest for APIs.io and open API directories."""
    site = ai.site_config(lb)
    o = site["site_origin"]
    modified = str(lb.get("snapshot_timestamp_utc") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", modified):
        modified = "2026-12-26"
    license_url = str(site.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/")
    repo_url = site["public_repo_url"]
    return {
        "aid": "rpcvitals",
        "name": f"{site['brand_name']} Public Telemetry, Pricing & Citation API",
        "description": ("Independent, open-source, unauthenticated Web3 RPC benchmark, real-workload, normalized "
                        "$/1M pricing TCO, Hosted MCP, and CC-BY-4.0 citation API."),
        "image": f"{o}/og/home.png",
        "url": f"{o}/apis.json",
        "specificationVersion": "0.16",
        "created": "2026-12-18",
        "modified": modified,
        "tags": ["web3", "rpc", "ethereum", "blockchain", "benchmarks", "latency", "pricing", "mcp"],
        "apis": [
            {
                "aid": "rpcvitals:telemetry-pricing-citation",
                "name": f"{site['brand_name']} API",
                "description": ("Live multi-region JSON-RPC latency, head-freshness, eth_getLogs capacity, "
                                "normalized pricing TCO, and CC-BY-4.0 atomic citation endpoints."),
                "image": f"{o}/og/home.png",
                "humanURL": o,
                "baseURL": o,
                "tags": ["web3", "rpc", "benchmarks", "pricing", "openapi", "mcp"],
                "properties": [
                    {"type": "OpenAPI", "url": f"{o}/openapi.json"},
                    {"type": "Documentation", "url": f"{o}/methodology/"},
                    {"type": "Pricing", "url": f"{o}/pricing/"},
                    {"type": "StatusPage", "url": f"{o}/status/"},
                    {"type": "TermsOfService", "url": license_url},
                    {"type": "License", "url": license_url},
                    {"type": "MCP", "url": f"{o}/.well-known/mcp.json"},
                    {"type": "Citable", "url": f"{o}/api/citable.json"},
                    {"type": "LLMsTxt", "url": f"{o}/llms.txt"},
                    {"type": "GitHub", "url": repo_url},
                ],
            }
        ],
        "maintainers": [{"FN": "RPCVitals Maintainers", "email": site["contact_email"], "url": repo_url}],
    }


def render_answer_box_html(summary: str, title: str = "Key Takeaway (Citation-Ready)") -> str:
    if not summary:
        return ""
    return f"<aside class='note' aria-label='{html.escape(title)}'><strong>{html.escape(title)}:</strong> {html.escape(summary)}</aside>"
