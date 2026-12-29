#!/usr/bin/env python3
"""Static atomic citation endpoints: /api/citable.json and /api/stat/<slug>.json.

Pure stdlib; zero hardcoded provider names, prices, or DOIs (NR-03 / NR-08). Every headline, quote,
and value is derived strictly from the live snapshot ``lb`` and ``pricing_doc`` computed from
``config/workloads.json``. DOI fields stay ``null`` until a real Zenodo DOI is configured in
``config/site.json``.
"""

from __future__ import annotations

from typing import Any

import render_ai as ai
import site_config as sc


def _usd(v: Any, digits: int = 2) -> str:
    n = ai.num(v)
    if n is None:
        return "-"
    return "$0" if n == 0 else "$" + f"{n:,.{digits}f}".rstrip("0").rstrip(".")


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return f"{n} {singular if n == 1 else (plural or singular + 's')}"


def _doi_fields(cfg: dict[str, Any]) -> tuple[str | None, str | None]:
    doi = sc.concept_doi(cfg)
    return (doi, f"https://doi.org/{doi}") if doi else (None, None)


def _cite_block(cfg: dict[str, Any], title: str, benchmark_url: str, as_of: str) -> dict[str, Any]:
    doi, doi_url = _doi_fields(cfg)
    lic = str(cfg.get("data_license") or "CC-BY-4.0")
    lic_url = str(cfg.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/")
    origin = str(cfg["site_origin"]).rstrip("/")
    year = as_of[:4] if len(as_of) >= 4 and as_of[:4].isdigit() else "2026"
    doi_part = f" DOI: {doi_url}." if doi_url else ""
    text = f"{cfg['brand_name']} ({year}). {title}. Snapshot {as_of}.{doi_part} {benchmark_url} ({lic})"
    return {
        "text": text,
        "doi": doi,
        "doi_url": doi_url,
        "url": benchmark_url,
        "repository": str(cfg.get("public_repo_url") or ""),
        "methodology": f"{origin}/methodology/",
        "license": lic,
        "license_url": lic_url,
        "asOf": as_of,
    }


def _stat_record(cfg: dict[str, Any], *, slug: str, category: str, title: str, headline: str,
                 quote: str, value: dict[str, Any], sample_n: int, evidence_scope: str,
                 as_of: str, benchmark_path: str, tier: str = "public", api_prefix: str = "/api") -> dict[str, Any]:
    origin = str(cfg["site_origin"]).rstrip("/")
    benchmark_url = f"{origin}{benchmark_path}"
    return {
        "schema_version": 1,
        "tier": tier,
        "slug": slug,
        "category": category,
        "title": title,
        "headline": headline,
        "quote": quote,
        "value": value,
        "sample_n": int(sample_n),
        "evidence_scope": evidence_scope,
        "asOf": as_of,
        "benchmark_url": benchmark_url,
        "api_url": f"{origin}{api_prefix}/stat/{slug}.json",
        "cite": _cite_block(cfg, title, benchmark_url, as_of),
    }


def _verified_commercial(pricing_doc: dict[str, Any] | None, field: str) -> list[tuple[float, dict[str, Any]]]:
    rows = (pricing_doc or {}).get("providers") or []
    out: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("has_paid_tier", True) or not r.get("verified"):
            continue
        v = ai.num(r.get(field))
        if v is not None and v > 0:
            out.append((v, r))
    out.sort(key=lambda x: (x[0], str(x[1].get("provider") or "")))
    return out


def _verified_preset(pricing_doc: dict[str, Any] | None, preset_key: str) -> list[tuple[float, dict[str, Any]]]:
    rows = (pricing_doc or {}).get("providers") or []
    out: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("has_paid_tier", True) or not r.get("verified"):
            continue
        v = ai.num((r.get("preset_monthly_usd") or {}).get(preset_key))
        if v is not None and v >= 0:
            out.append((v, r))
    out.sort(key=lambda x: (x[0], str(x[1].get("provider") or "")))
    return out


def _hub_scope_label(lb: dict[str, Any]) -> tuple[str, int, int, list[str]]:
    """``(label, online probes, configured hubs, measured hubs)``; online is the live probe count, never the measured one."""
    return ai.hub_scope_text(lb), ai.online_probes(lb), len(ai.hubs_of(lb)), ai.measured_hubs_of(lb)


def build_citable_bundle(lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None
                         ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return ``(citable_index_doc, {slug: stat_doc})`` for static materialization."""
    cfg = ai.site_config(lb)
    paid = ai.is_paid(lb.get("tier"))
    tier_key = "paid" if paid else "public"
    tier_label = "Paid Production" if paid else "keyless Public"
    tier_title = "Paid Production" if paid else "Keyless Public"
    telemetry_scope = "paid_production_telemetry" if paid else "keyless_public_telemetry"
    api_prefix = "/api/v1/paid" if paid else "/api"
    lat_slug = "rpc-paid-latency-p50" if paid else "rpc-public-latency-p50"
    origin = str(cfg["site_origin"]).rstrip("/")
    as_of = str(lb.get("snapshot_timestamp_utc") or lb.get("generated_at_utc") or "unknown")
    pdoc = pricing_doc or lb.get("pricing_panorama") or {}
    verified_at = str(pdoc.get("verified_at") or as_of[:10])
    stats: list[dict[str, Any]] = []

    # 1. Standard Mix effective USD/1M
    mix = _verified_commercial(pdoc, "effective_usd_per_1m_mix")
    if mix:
        lo_v, lo_r = mix[0]
        hi_v, hi_r = mix[-1]
        spread = round(hi_v / lo_v, 2) if len(mix) >= 2 and lo_v > 0 else None
        sp_txt = f" ({spread:.1f}x spread)" if spread is not None else ""
        if len(mix) == 1:
            headline = (f"Normalized Standard Mix Web3 RPC pricing is {_usd(lo_v)} per 1M requests "
                        f"({lo_r['provider']}) across 1 verified commercial provider.")
            quote = (f"As of {verified_at}, {cfg['brand_name']} normalizes verified commercial Web3 RPC list prices "
                     f"under an open 40/30/20/10 Standard Mix formula: the 1 verified commercial provider "
                     f"({lo_r['provider']}) lists {_usd(lo_v)}/1M. Quote-only and community public-only endpoints "
                     "are separated rather than estimated.")
        else:
            headline = (f"Normalized Standard Mix Web3 RPC pricing spans {_usd(lo_v)} to {_usd(hi_v)} per 1M requests"
                        f"{sp_txt} across {_plural(len(mix), 'verified commercial provider')}.")
            quote = (f"As of {verified_at}, {cfg['brand_name']} normalizes verified commercial Web3 RPC list prices "
                     f"under an open 40/30/20/10 Standard Mix formula: effective cost ranges from {_usd(lo_v)}/1M "
                     f"({lo_r['provider']}) to {_usd(hi_v)}/1M ({hi_r['provider']}){sp_txt}. Quote-only and community "
                     "public-only endpoints are separated rather than estimated.")
        val = {"min_usd_per_1m": round(lo_v, 4), "min_provider": lo_r["provider"],
               "max_usd_per_1m": round(hi_v, 4), "max_provider": hi_r["provider"],
               "spread_x": spread, "verified_at": verified_at}
    else:
        headline = "No verified commercial Standard Mix RPC list prices are published in this snapshot."
        quote = headline
        val = {"min_usd_per_1m": None, "max_usd_per_1m": None, "spread_x": None, "verified_at": verified_at}
    stats.append(_stat_record(cfg, slug="rpc-standard-mix-cost", category="pricing",
                              title="Web3 RPC Standard Mix Effective Cost (USD per 1M Requests)",
                              headline=headline, quote=quote, value=val, sample_n=len(mix),
                              evidence_scope="verified_list_prices", as_of=as_of,
                              benchmark_path="/benchmarks/rpc-cost/"))

    # 2. eth_getLogs USD/1M
    logs = _verified_commercial(pdoc, "usd_per_1m_getlogs")
    if logs:
        lo_v, lo_r = logs[0]
        hi_v, hi_r = logs[-1]
        spread = round(hi_v / lo_v, 2) if len(logs) >= 2 and lo_v > 0 else None
        sp_txt = f" ({spread:.1f}x spread)" if spread is not None else ""
        if len(logs) == 1:
            headline = (f"Commercial eth_getLogs RPC pricing is {_usd(lo_v)} per 1M requests "
                        f"({lo_r['provider']}) across 1 verified provider.")
            quote = (f"On verified public list prices as of {verified_at}, 1M eth_getLogs calls cost {_usd(lo_v)} "
                     f"on {lo_r['provider']} (1 verified commercial provider). Compute-unit multipliers drive "
                     "effective-cost divergence on event-log heavy workloads.")
        else:
            headline = (f"Commercial eth_getLogs RPC pricing spans {_usd(lo_v)} to {_usd(hi_v)} per 1M requests"
                        f"{sp_txt} across {_plural(len(logs), 'verified provider')}.")
            quote = (f"On verified public list prices as of {verified_at}, 1M eth_getLogs calls cost from {_usd(lo_v)} "
                     f"({lo_r['provider']}) up to {_usd(hi_v)} ({hi_r['provider']}){sp_txt}. Compute-unit multipliers "
                     "drive wide effective-cost divergence on event-log heavy workloads.")
        val = {"min_usd_per_1m": round(lo_v, 4), "min_provider": lo_r["provider"],
               "max_usd_per_1m": round(hi_v, 4), "max_provider": hi_r["provider"],
               "spread_x": spread, "verified_at": verified_at}
    else:
        headline = "No verified commercial eth_getLogs list prices are published in this snapshot."
        quote = headline
        val = {"min_usd_per_1m": None, "max_usd_per_1m": None, "spread_x": None, "verified_at": verified_at}
    stats.append(_stat_record(cfg, slug="rpc-getlogs-cost", category="pricing",
                              title="Web3 RPC eth_getLogs Effective Cost (USD per 1M Requests)",
                              headline=headline, quote=quote, value=val, sample_n=len(logs),
                              evidence_scope="verified_list_prices", as_of=as_of,
                              benchmark_path="/benchmarks/rpc-cost/"))

    # 3. 50M/mo DeFi Bot monthly TCO
    presets = pdoc.get("workload_presets") or {}
    for slug, pkey, fallback_lbl in (
        ("rpc-defi-bot-monthly-tco", "defi_bot", "DeFi / MEV Bot (50M reqs/mo)"),
        ("rpc-indexer-monthly-tco", "indexer", "Indexer / Log Backfill (20M reqs/mo)"),
    ):
        meta = presets.get(pkey) or {}
        reqs_m = ai.num(meta.get("monthly_reqs_m"))
        lbl = f"{meta.get('label') or pkey} ({ai.fmt(reqs_m)}M reqs/mo)" if reqs_m else fallback_lbl
        bills = _verified_preset(pdoc, pkey)
        tco_note = ("Published free included units and entry plan base fees are accounted for per provider; "
                    "custom enterprise volume discounts are excluded.")
        if bills:
            lo_v, lo_r = bills[0]
            hi_v, hi_r = bills[-1]
            spread = round(hi_v / lo_v, 2) if len(bills) >= 2 and lo_v > 0 else None
            sp_txt = f" ({spread:.1f}x spread)" if spread is not None else ""
            if len(bills) == 1:
                headline = f"Estimated {lbl} monthly RPC bill is {_usd(lo_v)}/mo ({lo_r['provider']})."
                quote = (f"Under the open {lbl} request mix in config/workloads.json (list prices verified "
                         f"{verified_at}), estimated monthly spend for 1 commercial provider ({lo_r['provider']}) "
                         f"is {_usd(lo_v)}/mo. {tco_note}")
            else:
                headline = f"Estimated {lbl} monthly RPC bill spans {_usd(lo_v)}/mo to {_usd(hi_v)}/mo{sp_txt}."
                quote = (f"Under the open {lbl} request mix in config/workloads.json (list prices verified "
                         f"{verified_at}), estimated monthly spend across {_plural(len(bills), 'commercial provider')} "
                         f"ranges from {_usd(lo_v)}/mo ({lo_r['provider']}) to {_usd(hi_v)}/mo "
                         f"({hi_r['provider']}){sp_txt}. {tco_note}")
            val = {"preset": pkey, "monthly_reqs_m": reqs_m, "min_usd_mo": round(lo_v, 2),
                   "min_provider": lo_r["provider"], "max_usd_mo": round(hi_v, 2),
                   "max_provider": hi_r["provider"], "spread_x": spread, "verified_at": verified_at}
        else:
            headline = f"No verified commercial monthly estimates are available for {lbl}."
            quote = headline
            val = {"preset": pkey, "monthly_reqs_m": reqs_m, "min_usd_mo": None, "max_usd_mo": None}
        stats.append(_stat_record(cfg, slug=slug, category="pricing",
                                  title=f"Estimated Monthly RPC Cost — {lbl}",
                                  headline=headline, quote=quote, value=val, sample_n=len(bills),
                                  evidence_scope="verified_list_prices", as_of=as_of,
                                  benchmark_path="/benchmarks/rpc-cost/"))

    # 5. Free Tier & Public-only coverage (Public tier catalog only; never emit under Paid telemetry)
    if not paid:
        p_rows = [r for r in (pdoc.get("providers") or []) if isinstance(r, dict)]
        keyless_n = len(lb.get("providers") or [])
        paid_free = [r for r in p_rows if r.get("has_paid_tier", True) and (ai.num(r.get("free_included_units")) or 0) > 0]
        pub_only = [r for r in p_rows if not r.get("has_paid_tier", True)]
        pf_pub_verb = "publishes" if len(paid_free) == 1 else "publish"
        pf_list_verb = "lists" if len(paid_free) == 1 else "list"
        pub_verb = "offers" if len(pub_only) == 1 else "offer"
        headline = (f"{_plural(len(paid_free), 'commercial RPC provider')} {pf_pub_verb} a free tier alongside "
                    f"{_plural(len(pub_only), 'community public-only endpoint')} and "
                    f"{_plural(keyless_n, 'benchmarked keyless public endpoint')}.")
        quote = (f"In the {as_of} {cfg['brand_name']} snapshot, {_plural(len(paid_free), 'commercial provider')} {pf_list_verb} "
                 f"explicit free allowances (with documented rate limits and getLogs caps), while "
                 f"{_plural(len(pub_only), 'community public-only provider')} {pub_verb} $0 access with no paid SLA. "
                 "Paid and keyless Public tiers are never cross-ranked.")
        stats.append(_stat_record(
            cfg, slug="rpc-free-tier-coverage", category="free-tier",
            title="Web3 RPC Free-Tier Allowances & Keyless Public Coverage",
            headline=headline, quote=quote,
            value={"commercial_with_free_tier": len(paid_free), "public_only_providers": len(pub_only),
                   "benchmarked_keyless_providers": keyless_n, "total_catalog_providers": len(p_rows)},
            sample_n=len(p_rows), evidence_scope="verified_list_prices", as_of=as_of,
            benchmark_path="/benchmarks/rpc-free-tier/",
        ))

    # 6. Tier latency P50 (honest hub scope & strict tier disclosure)
    hub_scope, online_m, total_n, measured_hubs = _hub_scope_label(lb)
    lat_rows = sorted(
        ((ai.num(r.get("global_hub_p50_ms")), r) for r in (lb.get("providers") or [])
         if ai.num(r.get("global_hub_p50_ms")) is not None),
        key=lambda x: (x[0], str(x[1].get("provider") or "")),
    )
    sep_note = "Keyless Public endpoints are benchmarked separately." if paid else "Paid SLA endpoints are benchmarked separately."
    paused, notice = ai.ranking_paused(lb), ai.ranking_notice(lb)
    if paused and lat_rows:  # no cross-hub range and no named provider: only the per-region matrix is citable
        headline = f"{tier_title} Web3 RPC P50 latency is published per region only. {notice}"
        quote = (f"Measured via real JSON-RPC POST with result/error validation on {as_of} from {hub_scope}. {notice} "
                 f"{sep_note}")
        val = {"min_p50_ms": None, "min_provider": None, "max_p50_ms": None, "max_provider": None,
               "online_hubs": online_m, "total_hubs": total_n, "measured_hubs": measured_hubs,
               "regional_p50_ms": {c: (lb.get("hub_matrix_ms") or {}).get(c) for c in measured_hubs},
               "collection_mode": ai.collection_mode(lb)}
    elif lat_rows:
        lo_v, lo_r = lat_rows[0]
        hi_v, hi_r = lat_rows[-1]
        if len(lat_rows) == 1:
            headline = (f"{tier_title} Web3 RPC P50 latency is {ai.fmt(lo_v, ' ms')} ({lo_r['provider']}) "
                        f"across 1 measured provider ({hub_scope}).")
            quote = (f"Measured via real JSON-RPC POST with result/error validation on {as_of} from {hub_scope}, "
                     f"{tier_label} tier P50 latency is {ai.fmt(lo_v, ' ms')} on {lo_r['provider']} "
                     f"(1 measured provider). {sep_note}")
        else:
            headline = (f"{tier_title} Web3 RPC P50 latency spans {ai.fmt(lo_v, ' ms')} to {ai.fmt(hi_v, ' ms')} "
                        f"across {_plural(len(lat_rows), 'measured provider')} ({hub_scope}).")
            quote = (f"Measured via real JSON-RPC POST with result/error validation on {as_of} from {hub_scope}, "
                     f"{tier_label} tier P50 latency ranges from {ai.fmt(lo_v, ' ms')} ({lo_r['provider']}) to "
                     f"{ai.fmt(hi_v, ' ms')} ({hi_r['provider']}). {sep_note}")
        val = {"min_p50_ms": lo_v, "min_provider": lo_r["provider"], "max_p50_ms": hi_v,
               "max_provider": hi_r["provider"], "online_hubs": online_m, "total_hubs": total_n,
               "measured_hubs": measured_hubs, "collection_mode": ai.collection_mode(lb)}
    else:
        headline = f"No {tier_label} latency samples are measured in this snapshot ({hub_scope})."
        quote = headline
        val = {"min_p50_ms": None, "max_p50_ms": None, "online_hubs": online_m, "total_hubs": total_n}
    stats.append(_stat_record(cfg, slug=lat_slug, category="latency",
                              title=f"{tier_title} Web3 RPC Real POST P50 Latency",
                              headline=headline, quote=quote, value=val, sample_n=len(lat_rows),
                              evidence_scope=telemetry_scope, as_of=as_of,
                              benchmark_path="/paid/" if paid else "/benchmarks/ws-head-freshness/",
                              tier=tier_key, api_prefix=api_prefix))

    # 7. WS Head / Total Data Freshness
    vantage = ai.freshness_vantage_label(lb)
    fresh_rows = sorted(
        ((ai.num(r.get("total_data_freshness_ms")), r) for r in (lb.get("providers") or [])
         if ai.num(r.get("total_data_freshness_ms")) is not None),
        key=lambda x: (x[0], str(x[1].get("provider") or "")),
    )
    if paused and fresh_rows:
        headline = (f"Total Data Freshness (head lag + RPC P95) is measured for "
                    f"{_plural(len(fresh_rows), f'{tier_label} provider')} from one vantage ({vantage}).")
        quote = f"In the {as_of} snapshot: {headline} {notice}"
        val = {"min_total_freshness_ms": None, "min_provider": None, "max_total_freshness_ms": None, "max_provider": None,
               "vantage": vantage, "online_hubs": online_m, "total_hubs": total_n,
               "by_provider_ms": {str(r["provider"]): v for v, r in sorted(fresh_rows, key=lambda x: str(x[1]["provider"]).casefold())}}
    elif fresh_rows:
        lo_v, lo_r = fresh_rows[0]
        hi_v, hi_r = fresh_rows[-1]
        if len(fresh_rows) == 1:
            headline = (f"Total Data Freshness (head lag + RPC P95) is {ai.fmt(lo_v, ' ms')} ({lo_r['provider']}) "
                        f"across 1 {tier_label} provider ({vantage}).")
            quote = (f"In the {as_of} snapshot observed from {vantage}, Total Data Freshness for the 1 measured "
                     f"{tier_label} provider ({lo_r['provider']}) is {ai.fmt(lo_v, ' ms')}. Total Data Freshness "
                     "penalizes stale cached heads that look artificially fast on raw ping alone.")
        else:
            headline = (f"Total Data Freshness (head lag + RPC P95) spans {ai.fmt(lo_v, ' ms')} to "
                        f"{ai.fmt(hi_v, ' ms')} across {_plural(len(fresh_rows), f'{tier_label} provider')} "
                        f"({vantage}).")
            quote = (f"In the {as_of} snapshot observed from {vantage}, Total Data Freshness across "
                     f"{_plural(len(fresh_rows), f'{tier_label} provider')} ranges from {ai.fmt(lo_v, ' ms')} "
                     f"({lo_r['provider']}) to {ai.fmt(hi_v, ' ms')} ({hi_r['provider']}). Total Data Freshness "
                     "penalizes stale cached heads that look artificially fast on raw ping alone.")
        val = {"min_total_freshness_ms": lo_v, "min_provider": lo_r["provider"],
               "max_total_freshness_ms": hi_v, "max_provider": hi_r["provider"],
               "vantage": vantage, "online_hubs": online_m, "total_hubs": total_n}
    else:
        headline = f"No Total Data Freshness samples are measured in this snapshot ({vantage})."
        quote = headline
        val = {"min_total_freshness_ms": None, "max_total_freshness_ms": None, "vantage": vantage}
    stats.append(_stat_record(cfg, slug="rpc-ws-head-freshness", category="freshness",
                              title=f"{tier_title} Web3 RPC Head Freshness & Total Data Freshness" if paid else "Web3 RPC Head Freshness & Total Data Freshness",
                              headline=headline, quote=quote, value=val, sample_n=len(fresh_rows),
                              evidence_scope=telemetry_scope, as_of=as_of,
                              benchmark_path="/paid/" if paid else "/benchmarks/ws-head-freshness/",
                              tier=tier_key, api_prefix=api_prefix))

    # 8. Real-Workload eth_getLogs max block span & 1M backfill lower bound
    span_rows = []
    for r in lb.get("providers") or []:
        name = str(r.get("provider") or "")
        w = ai.workload_for(lb, name)
        sp = ai.num(w.get("max_block_span"))
        if sp is not None and sp > 0:
            span_rows.append((sp, name, w))
    span_rows.sort(key=lambda x: (-x[0], x[1]))
    if span_rows:
        hi_sp, hi_name, hi_w = span_rows[0]
        lo_sp, lo_name, _ = span_rows[-1]
        if len(span_rows) == 1:
            headline = (f"Measured {tier_label} eth_getLogs max block span is {ai.fmt(hi_sp)} blocks "
                        f"({hi_name}) across 1 measured provider.")
            quote = (f"Under identical cross-checked eth_getLogs ladder probes ({as_of}), the 1 measured {tier_label} "
                     f"provider ({hi_name}) accepted up to {ai.fmt(hi_sp)} blocks per call (estimated "
                     f"lower-bound 1M-block backfill {ai.fmt(hi_w.get('backfill_1m_seconds'), ' s')}). "
                     "Silent truncation is rejected as a mismatch.")
        elif hi_sp == lo_sp:
            headline = (f"Measured {tier_label} eth_getLogs max block span is {ai.fmt(hi_sp)} blocks "
                        f"across {_plural(len(span_rows), 'measured provider')} ({lo_name} and {hi_name}).")
            quote = (f"Under identical cross-checked eth_getLogs ladder probes ({as_of}), all "
                     f"{_plural(len(span_rows), f'{tier_label} provider')} accepted up to {ai.fmt(hi_sp)} blocks "
                     f"per call (estimated lower-bound 1M-block backfill "
                     f"{ai.fmt(hi_w.get('backfill_1m_seconds'), ' s')} on {hi_name}). "
                     "Silent truncation is rejected as a mismatch.")
        else:
            headline = (f"Measured {tier_label} eth_getLogs max block span reaches {ai.fmt(hi_sp)} blocks "
                        f"({hi_name}) vs {ai.fmt(lo_sp)} blocks ({lo_name}) across "
                        f"{_plural(len(span_rows), 'measured provider')}.")
            quote = (f"Under identical cross-checked eth_getLogs ladder probes ({as_of}), accepted block spans across "
                     f"{_plural(len(span_rows), f'{tier_label} provider')} range from {ai.fmt(lo_sp)} blocks "
                     f"({lo_name}) to {ai.fmt(hi_sp)} blocks ({hi_name}; estimated lower-bound 1M-block backfill "
                     f"{ai.fmt(hi_w.get('backfill_1m_seconds'), ' s')}). Silent truncation is rejected as a mismatch.")
        val = {"max_block_span": int(hi_sp), "max_provider": hi_name,
               "min_block_span": int(lo_sp), "min_provider": lo_name,
               "best_est_1m_backfill_s": hi_w.get("backfill_1m_seconds")}
        if paused:
            headline = (f"Measured {tier_label} eth_getLogs max block span ranges from {ai.fmt(lo_sp)} to {ai.fmt(hi_sp)} "
                        f"blocks across {_plural(len(span_rows), 'measured provider')}.")
            quote = f"{headline} Silent truncation is rejected as a mismatch ({as_of}). {notice}"
            val.update(max_provider=None, min_provider=None, best_est_1m_backfill_s=None)
    else:
        headline = f"No {tier_label} eth_getLogs max block span samples are measured in this snapshot."
        quote = headline
        val = {"max_block_span": None, "min_block_span": None}
    stats.append(_stat_record(cfg, slug="rpc-getlogs-max-span", category="workload",
                              title=f"{tier_title} Web3 RPC eth_getLogs Max Block Span & 1M-Block Backfill" if paid else "Web3 RPC eth_getLogs Max Block Span & 1M-Block Backfill",
                              headline=headline, quote=quote, value=val, sample_n=len(span_rows),
                              evidence_scope=telemetry_scope, as_of=as_of,
                              benchmark_path="/paid/" if paid else "/benchmarks/getlogs-latency/",
                              tier=tier_key, api_prefix=api_prefix))

    if paid:
        stats = [s for s in stats if s.get("tier") == "paid"]

    doi, doi_url = _doi_fields(cfg)
    index_doc = {
        "schema_version": 1,
        "kind": "citable",
        "tier": tier_key,
        "asOf": as_of,
        "snapshot_timestamp_utc": lb.get("snapshot_timestamp_utc"),
        "generated_at_utc": lb.get("generated_at_utc"),
        "global_ranking": lb.get("global_ranking"),
        "license": str(cfg.get("data_license") or "CC-BY-4.0"),
        "license_url": str(cfg.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/"),
        "doi": doi,
        "doi_url": doi_url,
        "repository": str(cfg.get("public_repo_url") or ""),
        "methodology_url": f"{origin}/methodology/",
        "disclosure": ai.DISCLOSURE,
        "stewardship_disclosure": cfg.get("stewardship_disclosure"),
        "count": len(stats),
        "by_slug": {s["slug"]: s["api_url"] for s in stats},
        "stats": stats,
    }
    return index_doc, {s["slug"]: s for s in stats}
