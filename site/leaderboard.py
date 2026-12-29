#!/usr/bin/env python3
"""Snapshot -> leaderboard normalizer for the static benchmark site (6-dim scoring, Pareto front, Real-Workload, probe status).

Accepts the hand-curated baseline format, the ``workload_probe`` suite document and the aggregator snapshot
format, and folds them into the single ``lb`` contract consumed by ``render_html`` / ``render_ai``.
Every provider name, city and chain comes from the snapshot or config SSOT, never from code (NR-03).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib
import shlex
import statistics
import sys
import urllib.parse
from typing import Any

SITE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = SITE_DIR.parent
COLLECTOR_DIR = REPO_ROOT / "collector"
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "providers.example.json"
DEFAULT_WORKLOADS_PATH = REPO_ROOT / "config" / "workloads.json"
DEFAULT_SITE_CONFIG_PATH = REPO_ROOT / "config" / "site.json"

for _p in (SITE_DIR, COLLECTOR_DIR):
    if str(_p) not in sys.path:
        sys.path.append(str(_p))

import sanitizer  # noqa: E402
import scoring  # noqa: E402
import site_config as sc  # noqa: E402
import workload_cost  # noqa: E402

SITE_DEFAULTS = sc.SITE_DEFAULTS

# scoring.DIMENSION_WEIGHTS key -> render_ai.DIMENSIONS key
DIM_KEYS: dict[str, str] = {
    "global_latency": "latency", "block_freshness": "freshness", "total_data_freshness": "total_freshness",
    "method_consistency": "consistency", "reliability_ws": "reliability", "efficiency_value": "efficiency"}
VERIFY_BODY = '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}'
# Config ``endpoint_kind``: only ``product`` endpoints enter the Public ranking; ``demo`` / ``none`` are disclosed apart.
ENDPOINT_KINDS = ("product", "demo", "none")
RANKED, UNRANKED_LOW_COVERAGE = "ranked", "unranked_low_coverage"
UNRANKED_FEW_REGIONS = "unranked_insufficient_regions"
# Published admission rule for any global rank; ``ranking_quorum`` in the provider config overrides it per key.
DEFAULT_RANKING_QUORUM = {"min_regions": 5, "min_continents": 3, "min_provider_regions": 3}
PARETO_TEXT = ("Non-dominated on (scored hub P50 latency, verified published effective $/1M requests), both lower-is-better; "
               "quote-only and community public-only endpoints never join the frontier (is_pareto_optimal=null).")
ENDPOINT_POLICY_TEXT = ("Public ranking admits only keyless production endpoints (endpoint_kind=product); demo endpoints "
                        "and providers without a keyless public endpoint are disclosed in excluded_providers.")
SCORE_KEYS = ("overall_score", "score_lo", "score_hi", "rankable", "provisional", "rank", "dimension_scores",
              "dimension_coverage_pct", "effective_weights")
DEPTH_COUNTS = (("supported_depths", "supported"), ("unverified_depths", "unverified"), ("inconclusive_depths", "inconclusive"))
DEEP_STATUS_KEYS = ("supported_depths", "total_depths", "unverified_depths", "inconclusive_depths", "depth_status", "status")
LOGS_STATUS_KEYS = ("status", "max_span_censored", "stop_reason")
RANKING_TEXT = (
    "6-dim weighted composite (0-100) on fixed published anchors with prior shrinkage: an unmeasured metric is shrunk to "
    f"the fixed NEUTRAL_PRIOR={scoring.NEUTRAL_PRIOR:g} (never renormalised away), a failed metric scores 0; score_lo/score_hi "
    f"bound the unmeasured share. Only coverage >= MIN_RANK_COVERAGE={scoring.MIN_RANK_COVERAGE:.2f} is ranked (competition "
    "ranks, ties share a rank); the rest are disclosed with rank=null (rank_status=unranked_low_coverage, provisional).")
QUORUM_TEXT = (
    "Global ranks need at least {min_regions} verified probe regions on {min_continents} continents, and {min_provider_regions} "
    "of them freshly measured for the provider itself. A region is verified when its probe is online and returned fresh valid "
    "Ethereum samples of a production endpoint in this tier; a heartbeat or a demo endpoint alone never counts. Below the "
    "quorum the global ranking is paused and only per-region measurements are published.")
HUB_FAILURE_TEXT = (
    f"A verified hub where every request sent to this provider failed counts as {scoring.HUB_FAILURE_PENALTY_MS:g} ms in its "
    "scored cross-hub P50 and P95 only (penalized_hubs); published P50 / average latencies are always real measurements. "
    "A hub where every provider failed is treated as a probe fault.")


def utc_now_iso(fixed_utc: str | None = None) -> str:
    return sc.utc_now_iso(fixed_utc)


def load_json(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_config(config_path: pathlib.Path | None = None) -> dict[str, Any]:
    return load_json(config_path or DEFAULT_CONFIG_PATH)


def load_site_config(site_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Brand SSOT ``config/site.json`` (absent file -> defaults); origin / repo URL never end with ``/``."""
    path = pathlib.Path(site_path) if site_path else DEFAULT_SITE_CONFIG_PATH
    raw = load_json(path) if path.is_file() else {}
    site = {**raw, **{k: str(raw.get(k) or "").strip() or v for k, v in SITE_DEFAULTS.items()}}
    for k in ("site_origin", "public_repo_url"):
        site[k] = site[k].rstrip("/")
    return site


def load_workloads(config_path: pathlib.Path | None = None) -> dict[str, Any]:
    """``workloads.json`` next to the provider config wins; else the repo default; else empty."""
    for cand in ((config_path.parent / "workloads.json") if config_path else None, DEFAULT_WORKLOADS_PATH):
        if cand is not None and cand.is_file():
            return load_json(cand)
    return {}


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _r(v: float | None, digits: int = 1) -> float | None:
    return None if v is None else round(v, digits)


def _valid_public_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip() or sanitizer.contains_secret(url):
        return False
    parts = urllib.parse.urlsplit(url.strip())
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def docs_url(p: dict[str, Any]) -> str | None:
    """Vendor documentation URL from config (``docs_url``), or ``None`` when absent / not a clean http(s) URL."""
    url = p.get("docs_url")
    return url.strip() if _valid_public_url(url) else None


def pricing_url(prov: dict[str, Any]) -> str | None:
    """Vendor pricing-page URL from config (``pricing_url``), same equal-terms rules as ``docs_url``."""
    url = prov.get("pricing_url")
    return url.strip() if _valid_public_url(url) else None


def endpoint_kind(p: dict[str, Any]) -> str:
    """Declared ``endpoint_kind``; undeclared falls back to ``product`` iff a valid public URL is configured."""
    kind = str(p.get("endpoint_kind") or "").strip().lower()
    if kind in ENDPOINT_KINDS:
        return kind
    return "product" if _valid_public_url(p.get("public_eth_url")) else "none"


def verify_curl(url: str) -> str:
    """Copy-paste reproducible command; every argument is ``shlex.quote``d so no URL can break out of the shell word."""
    if not _valid_public_url(url):
        return ""
    return " ".join(["curl -sS -w", shlex.quote(sc.VERIFY_WRITE_OUT), "-H",
                     shlex.quote("Content-Type: application/json"), "-d", shlex.quote(VERIFY_BODY),
                     shlex.quote(url.strip())])


def _pricing_entries(cfg: dict[str, Any], workloads: dict[str, Any]) -> dict[str, dict[str, Any]]:
    catalog = ((workloads.get("pricing_catalog") or {}).get("providers")) or {}
    out: dict[str, dict[str, Any]] = {}
    for p in cfg.get("providers") or []:
        if p.get("name") and (key := p.get("pricing_key") or p.get("slug")) in catalog:
            out[str(p["name"])] = catalog[key]
    return out


def pricing_usd_per_1m_cu(doc: dict[str, Any], cfg: dict[str, Any], workloads: dict[str, Any]) -> dict[str, float | None]:
    explicit = doc.get("pricing_usd_per_1m_cu") or {}
    out = {name: _num(e.get("usd_per_1m_cu")) for name, e in _pricing_entries(cfg, workloads).items()}
    out.update({str(k): _num(v) for k, v in explicit.items()})
    return out


def _coverage_from_matrix(matrix: dict[str, Any]) -> dict[str, dict[str, bool]]:
    cov: dict[str, dict[str, bool]] = {}
    for chain, provs in (matrix or {}).items():
        for prov, p50 in (provs or {}).items():
            cov.setdefault(str(prov), {})[str(chain)] = _num(p50) is not None
    return cov


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _hub_stats(vals: list[float]) -> dict[str, float | None]:
    """Spread of the per-hub P50s; a request-level tail is ``request_p95_ms``, never a quantile of these."""
    return dict.fromkeys(("global_hub_p50_ms", "global_hub_avg_ms", "best_hub_ms", "worst_hub_ms")) \
        if not vals else {"global_hub_p50_ms": round(float(statistics.median(vals)), 1), "global_hub_avg_ms": round(sum(vals) / len(vals), 1),
            "best_hub_ms": round(min(vals), 1), "worst_hub_ms": round(max(vals), 1)}


def guard_deep_archive(entry: dict[str, Any]) -> dict[str, Any]:
    """Keep per-depth verdicts; ``unverified`` / ``inconclusive`` depths never count, so ``supported_depths == 0``
    publishes ``success_pct`` 0.0 (all failed) or ``None`` -- never 100%."""
    e = dict(entry)
    st = e.get("depth_status") if isinstance(e.get("depth_status"), dict) else {}
    for key, label in DEPTH_COUNTS + (("total_depths", None),) if st else ():
        if _int(e.get(key)) is None:
            e[key] = sum(1 for v in st.values() if label is None or v == label)
    sup, total = _int(e.get("supported_depths")), _int(e.get("total_depths"))
    if sup is None:
        return e
    elif sup == 0:
        e["oldest_block"], e["success_pct"] = None, None if (_num(e.get("success_pct")) or 0.0) > 0.0 else e.get("success_pct")
        status = ("inconclusive" if e.get("inconclusive_depths") else "unverified" if e.get("unverified_depths")
                  else "failed" if total else "not_measured")
    else:
        status = "supported" if total is not None and sup >= total else "partial"
    e["status"] = e.get("status") or status
    return e


def _from_suite(rw: dict[str, Any]) -> dict[str, Any]:
    deep, logs, cov = {}, {}, {}
    for p in rw.get("providers") or []:
        name, da, gl = str(p.get("name")), p.get("deep_archive") or {}, p.get("getlogs") or {}
        st = da.get("depth_status") if isinstance(da.get("depth_status"), dict) else None
        ok_blocks = [int(d["block_hex"], 16) for d in da.get("details") or [] if d.get("ok") and d.get("block_hex")
                     and (st is None or st.get(str(d.get("depth"))) == "supported")]
        deep[name] = {"success_pct": da.get("success_rate_pct"), "oldest_block": min(ok_blocks) if ok_blocks else None,
                      "samples": len(da.get("details") or []) or da.get("total_depths"), "p50_ms": da.get("p50_ms"),
                      **{k: da[k] for k in DEEP_STATUS_KEYS if k in da}}
        logs[name] = {"max_block_span": gl.get("max_block_span"), "backfill_1m_seconds": gl.get("est_duration_1m_s_1x"),
                      "backfill_1m_usd": gl.get("est_cost_1m_usd"), "requests_1m": gl.get("est_requests_1m"),
                      **{k: gl[k] for k in LOGS_STATUS_KEYS if k in gl}}
    for p in (rw.get("multichain") or {}).get("providers") or []:
        cells = {c: v.get("status") == "ok" for c, v in (p.get("cells") or {}).items()
                 if (v or {}).get("status") not in (None, "not_configured")}
        if cells:
            cov[str(p.get("name"))] = cells
    return {"deep_archive": deep, "get_logs": logs, "chain_coverage": cov}


def _oldest_probe_block(workloads: dict[str, Any] | None) -> int | None:
    """Smallest configured ETH deep-archive ``block_hex`` that carries a non-empty ``expected_result``."""
    blocks = []
    for p in ((workloads or {}).get("deep_archive_probes") or {}).get("eth") or []:
        if isinstance(p, dict) and p.get("expected_result") and isinstance(p.get("block_hex"), str):
            try:
                blocks.append(int(p["block_hex"], 16))
            except ValueError:
                continue
    return min(blocks) if blocks else None


def _from_aggregator(rw: dict[str, Any], pricing: dict[str, dict[str, Any]],
                     workloads: dict[str, Any] | None = None) -> dict[str, Any]:
    deep, logs = {}, {}
    for name, w in rw.items():
        da, gl = (w or {}).get("deep_archive") or {}, (w or {}).get("getlogs_1000") or {}
        if da:
            sr = _num(da.get("success_rate"))
            deep[name] = {"success_pct": _r(sr * 100.0, 2) if sr is not None else None,
                          "samples": da.get("samples"), "p50_ms": da.get("p50_ms"),
                          **{k: da[k] for k in DEEP_STATUS_KEYS if k in da}}
            if sr is not None and sr > 0:
                oldest = da.get("oldest_block")
                deep[name]["oldest_block"] = oldest if oldest is not None else _oldest_probe_block(workloads)
        if gl:
            span = gl.get("block_span")
            reqs = math.ceil(1_000_000 / span) if isinstance(span, int) and span > 0 else None
            _, usd = workload_cost.estimate_backfill_cost(reqs, pricing.get(name))
            logs[name] = {"max_block_span": span, "backfill_1m_seconds": gl.get("est_1m_backfill_secs"),
                          "backfill_1m_usd": usd, "requests_1m": reqs, **{k: gl[k] for k in LOGS_STATUS_KEYS if k in gl}}
    return {"deep_archive": deep, "get_logs": logs, "chain_coverage": {}}


def normalize_real_workload(doc: dict[str, Any], cfg: dict[str, Any], workloads: dict[str, Any]) -> dict[str, Any]:
    rw = doc.get("real_workload") or {}
    if isinstance(rw.get("providers"), list):
        out = _from_suite(rw)
    elif rw.keys() & {"get_logs", "chain_coverage"} or "success_pct" in json.dumps(rw.get("deep_archive") or {}):
        out = {k: dict(rw.get(k) or {}) for k in ("deep_archive", "get_logs", "chain_coverage")}
    else:
        out = _from_aggregator(rw, _pricing_entries(cfg, workloads), workloads)
    out["deep_archive"] = {k: guard_deep_archive(v or {}) for k, v in out["deep_archive"].items()}
    if not out["chain_coverage"] and doc.get("multichain_matrix"):
        out["chain_coverage"] = _coverage_from_matrix(doc["multichain_matrix"])
    return out if any(out.values()) else {}


DEFAULT_PROBE_STALE_SECS = 10800.0  # 3h grace window matching 2h live-refresh cadence + scheduler jitter


def _parse_iso_epoch(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _is_stale(doc: dict[str, Any], ts_utc: Any, age_secs: Any = None) -> bool:
    """Older than the probe grace window at build time; an unknown timestamp is not evidence of staleness."""
    ref = _parse_iso_epoch(doc.get("build_timestamp_utc") or doc.get("timestamp_utc") or doc.get("snapshot_timestamp_utc"))
    raw_limit = _num(doc.get("probe_stale_secs"))
    limit = min(raw_limit, DEFAULT_PROBE_STALE_SECS) if raw_limit and raw_limit > 0 else DEFAULT_PROBE_STALE_SECS
    epoch, age = _parse_iso_epoch(ts_utc), _num(age_secs)
    return (epoch is not None and ref is not None and ref - epoch > limit) or (age is not None and age > limit)


def _config_region(p: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Config ``probe_regions`` entry of one probe: by id, by city only for a hand-curated probe that carries no id."""
    key = "id" if p.get("region_id") else "city"
    want = p.get("region_id") or p.get("city")
    return next((r for r in cfg.get("probe_regions") or [] if want and r.get(key) == want), {})


def normalize_probes_status(doc: dict[str, Any], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for p in (x for x in doc.get("probes_status") or [] if isinstance(x, dict)):
        reg = _config_region(p, cfg)
        asn = p.get("asn")
        status = p.get("status")
        if str(status or "").lower() in sc.HEALTHY_STATUSES and _is_stale(doc, p.get("last_heartbeat_utc"), p.get("heartbeat_age_secs")):
            status = "stale"
        out.append({
            "city": reg.get("city") or p.get("city"), "country": reg.get("country") or p.get("country"),
            "cloud": p.get("cloud") or p.get("cloud_provider") or reg.get("cloud_hint"),
            "region": p.get("region") or p.get("region_id"), "asn": f"AS{asn}" if isinstance(asn, int) else asn,
            "last_heartbeat_utc": p.get("last_heartbeat_utc"),
            **({"last_eth_sample_utc": p["last_eth_sample_utc"]} if "last_eth_sample_utc" in p else {}),
            "ntp_drift_ms": p.get("ntp_drift_ms", p.get("ntp_offset_ms")), "status": status})
    return out


def ranking_quorum(cfg: dict[str, Any]) -> dict[str, int]:
    """``ranking_quorum`` from config; an absent or malformed value keeps the published default, never a weaker gate."""
    raw = cfg.get("ranking_quorum")
    raw = raw if isinstance(raw, dict) else {}
    return {k: v if (v := _int(raw.get(k))) is not None and v >= 1 else d for k, d in DEFAULT_RANKING_QUORUM.items()}


def fresh_eth_providers(doc: dict[str, Any], cfg: dict[str, Any], hub_matrix: dict[str, Any]) -> dict[str, set[str]]:
    """``{config region id: providers}`` freshly measured there: the probe is online, the provider's own newest valid
    Ethereum sample is dated inside the probe grace window, and ``hub_matrix`` (production endpoints of this tier only)
    holds its latency. The one evidence set behind regional and provider admission; undated evidence admits nobody."""
    out: dict[str, set[str]] = {}
    probes = [x for x in doc.get("probes_status") or [] if isinstance(x, dict)]
    for p, norm in zip(probes, normalize_probes_status(doc, cfg)):
        reg, dated = _config_region(p, cfg), p.get("eth_sample_utc_by_provider")
        if not reg.get("id") or not isinstance(dated, dict) or str(norm["status"] or "").lower() not in sc.HEALTHY_STATUSES:
            continue
        cells = hub_matrix.get(reg.get("city")) or {}
        fresh = {str(name) for name, ts in dated.items() if _num(cells.get(name)) is not None
                 and _parse_iso_epoch(ts) is not None and not _is_stale(doc, ts)}
        if fresh:
            out[str(reg["id"])] = fresh
    return out


def global_ranking(verified: dict[str, dict[str, Any]], quorum: dict[str, int]) -> dict[str, Any]:
    """The only place that decides whether this snapshot may publish global ranks at all."""
    continents = {str(r["continent"]) for r in verified.values() if r.get("continent")}
    active = len(verified) >= quorum["min_regions"] and len(continents) >= quorum["min_continents"]
    return {"status": "active" if active else "paused", "reason": None if active else "insufficient_regional_coverage",
            "verified_regions": len(verified), "distinct_continents": len(continents),
            "required_regions": quorum["min_regions"], "required_continents": quorum["min_continents"],
            "required_provider_regions": quorum["min_provider_regions"], "verified_region_ids": sorted(verified)}


def _all_requests_failed(counts: Any) -> bool:
    """Requests were really sent and none succeeded. Nothing sent, unknown counts, or answers that merely never came over a
    reusable warm connection are no failure; a null latency cell alone cannot tell these apart."""
    counts = counts if isinstance(counts, dict) else {}
    return (_num(counts.get("request_attempts")) or 0) > 0 and counts.get("request_successes") == 0


def _pause_row(row: dict[str, Any]) -> None:
    """Withhold every composite figure: per-dimension scores too, since any reader could re-weight them into a ranking."""
    row.update(rank=None, rankable=False, provisional=True, overall_score=None, score_6d=None, score_lo=None, score_hi=None,
               is_pareto_optimal=False, rank_status=sc.PAUSED_RANK_STATUS, scores=dict.fromkeys(row["scores"]),
               dimension_scores=dict.fromkeys(row["dimension_scores"]))


def normalize_reliability(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, r in (doc.get("reliability_24h") or {}).items():
        r = r or {}
        sr, uptime = _num(r.get("success_rate")), _num(r.get("uptime_pct"))
        raw_rp95 = r.get("region_p95_ms")
        rp95 = ({str(k): float(v) for k, v in raw_rp95.items() if _num(v) is not None}
                if isinstance(raw_rp95, dict) else {})
        out[str(name)] = {
            "uptime_pct": uptime if uptime is not None else (_r(sr * 100.0, 4) if sr is not None else None),
            "error_rate": _num(r.get("error_rate")), "jitter_ratio": _num(r.get("jitter_ratio", r.get("jitter_p99_p50"))),
            "p95_ms": _num(r.get("p95_ms")), "p99_ms": _num(r.get("p99_ms")),
            "tail_source": r.get("tail_source"), "region_p95_ms": rp95,
            "request_attempts": _int(r.get("request_attempts")), "request_successes": _int(r.get("request_successes")),
            "ws_disconnects_per_hour": _num(r.get("ws_disconnects_per_hour")), "samples": r.get("samples")}
    return out


def _p95(vals: list[float]) -> float:
    s = sorted(vals)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def _race_deltas(race_doc: dict[str, Any], region: str | None = None) -> dict[str, list[float]]:
    """Head deltas per provider, optionally only of the races run in probe region ``region``."""
    out: dict[str, list[float]] = {}
    for s in race_doc.get("eth_mainnet_samples") or []:
        if region is not None and str(s.get("region_id")) != region:
            continue
        valid = [(str(k), float(v)) for k, v in (s.get("deltas_ms") or {}).items()
                 if _num(v) is not None and float(v) >= 0.0]
        if len(valid) < 2:
            continue  # single-provider block cannot award a relative freshness win
        for prov, d in valid:
            out.setdefault(prov, []).append(d)
    return out


def _method_stats(post_all: dict[str, Any], prov: str,
                  method_rel: dict[str, Any] | None = None) -> tuple[dict[str, float], dict[str, float] | float | None]:
    """Per-method P50 and success rates. A supplied ``method_rel`` (even empty) is authoritative: a provider without a
    rate in it is unmeasured. Only a snapshot without that section falls back to the share of non-null P50 cells, and
    all-null cells prove nothing (failed and never sent look the same), so they never fabricate a 0% rate."""
    by_method = {k: float(v) for k, v in ((post_all.get("eu_vantage") or {}).get(prov) or {}).items() if _num(v) is not None}
    if not by_method:
        for vantage in post_all.values():
            by_method = {k: float(v) for k, v in ((vantage or {}).get(prov) or {}).items() if _num(v) is not None}
            if by_method:
                break
    if method_rel is not None:
        explicit = method_rel.get(prov)
        rates = {str(m): float(v) for m, v in explicit.items() if _num(v) is not None} if isinstance(explicit, dict) else {}
        return by_method, rates or None
    cells = [v for vantage in post_all.values() for v in ((vantage or {}).get(prov) or {}).values()]
    answered = sum(1 for v in cells if _num(v) is not None)
    return by_method, answered / len(cells) if answered else None


def excluded_public_providers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Config providers with no keyless production endpoint (``demo`` / ``none``): disclosed, never ranked."""
    return [{"provider": str(p["name"]), "slug": str(p.get("slug") or sc.slugify_provider(str(p["name"]))),
             "endpoint_kind": kind, "docs_url": docs_url(p), "endpoint_note": sanitizer.sanitize_text(str(p.get("endpoint_note") or "")),
             "reason": "demo_endpoint_not_production" if kind == "demo" else "no_keyless_public_endpoint"}
            for p in cfg.get("providers") or [] if p.get("name") and (kind := endpoint_kind(p)) != "product"]


def _drop(mapping: Any, names: set[str], nested: bool = False) -> Any:
    """Remove excluded providers from ``{provider: ...}`` (or ``{section: {provider: ...}}`` when ``nested``)."""
    if not isinstance(mapping, dict):
        return mapping if mapping is not None or not nested else {}
    return {k: _drop(v, names) for k, v in mapping.items()} if nested else {k: v for k, v in mapping.items() if k not in names}


def _drop_race(race: dict[str, Any], names: set[str]) -> dict[str, Any]:
    samples = []
    for s in race.get("eth_mainnet_samples") or []:
        deltas = _drop(s.get("deltas_ms") or {}, names)
        nums = [(k, float(v)) for k, v in deltas.items() if _num(v) is not None and float(v) >= 0.0]
        if len(nums) >= 2:
            floor = min(v for _, v in nums)
            norm = {k: round(v - floor, 1) for k, v in nums}
            leader: str | None = min(nums, key=lambda kv: (kv[1], kv[0]))[0]
            samples.append(dict(s, deltas_ms=norm, leader=leader))
        elif len(nums) == 1:
            norm = {k: round(v, 1) for k, v in nums}
            samples.append(dict(s, deltas_ms=norm, leader=None, single_provider=True))
        else:
            samples.append(dict(s, deltas_ms={}, leader=None))
    return dict(race, eth_mainnet_samples=samples) if race else {}


def _verified_prices(cfg: dict[str, Any], workloads: dict[str, Any]) -> dict[str, float]:
    return {n: v for n, e in _pricing_entries(cfg, workloads).items()
            if e.get("verified") is True and e.get("has_paid_tier", True) is not False
            and (v := _num(e.get("usd_per_1m_cu"))) is not None}


def _pricing_lookup(cfg: dict[str, Any], workloads: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Compute effective $/1M requests & monthly estimates from config SSOT; empty when pricing_catalog is absent."""
    if not ((workloads or {}).get("pricing_catalog") or {}).get("providers"):
        return {}, None
    try:
        import pricing_model
    except ImportError:
        try:
            from . import pricing_model  # type: ignore[no-redef]
        except ImportError:
            return {}, None
    pdoc = pricing_model.compute_pricing_catalog({}, cfg=cfg, workloads=workloads)
    by_name = {str(p["provider"]): p for p in pdoc.get("providers") or [] if isinstance(p, dict) and p.get("provider")}
    return by_name, pdoc


def _provenance(doc: dict[str, Any]) -> dict[str, Any]:
    wh = _num(doc.get("window_hours"))
    return {"collection_mode": doc.get("collection_mode") or (
                "probe_fleet_aggregate" if doc.get("kind") == "aggregate_snapshot" else "baseline_snapshot"),
            "observed_at": doc.get("observed_at") or doc.get("timestamp_utc") or doc.get("snapshot_timestamp_utc"),
            "measurement_window": doc.get("measurement_window") or ({"window_hours": wh} if wh is not None else None)}


def compute_leaderboard(doc: dict[str, Any], cfg: dict[str, Any] | None = None,
                        workloads: dict[str, Any] | None = None, site: dict[str, Any] | None = None,
                        generated_at_utc: str | None = None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else load_config()
    site = site if site is not None else load_site_config()
    if str(site.get("zenodo_concept_doi") or "").strip():  # a rolling snapshot never publishes a frozen version DOI
        site = {k: v for k, v in site.items() if k != "zenodo_doi"}
    workloads = workloads if workloads is not None else load_workloads()
    tier = str(doc.get("tier") or "public")
    public = tier == "public"
    hub_order = [r["city"] for r in (cfg.get("probe_regions") or []) if r.get("city")]
    excluded = excluded_public_providers(cfg) if public else []
    ex = {e["provider"] for e in excluded}  # excluded endpoints are scrubbed from every Public section, not just the table
    verify_urls = {str(p["name"]): str(p["public_eth_url"]) for p in cfg.get("providers") or []
                   if p.get("name") and p.get("public_eth_url")} if public else {}
    hub_matrix = _drop(doc.get("competitor_8hub_post_p50_ms") or doc.get("competitor_7hub_first_byte_ms"), ex, True)
    hub_requests = _drop(doc.get("hub_requests"), ex, True)
    post_all = _drop(doc.get("post_p50_ms"), ex, True)
    post_eu, post_ap = post_all.get("eu_vantage") or {}, post_all.get("apac_vantage") or {}
    rw = {k: _drop(v, ex) for k, v in normalize_real_workload(doc, cfg, workloads).items()}
    reliability = _drop(normalize_reliability(doc), ex)
    prices = _drop(pricing_usd_per_1m_cu(doc, cfg, workloads), ex)
    race_doc = _drop_race(doc.get("freshness_race_eu") or {}, ex)
    race, prov = _race_deltas(race_doc), _provenance(doc)
    slugs = {str(p["name"]): str(p["slug"]) for p in cfg.get("providers") or [] if p.get("name") and p.get("slug")}
    docs = {str(p["name"]): docs_url(p) for p in cfg.get("providers") or [] if p.get("name")}
    pricing_urls = {str(p["name"]): pricing_url(p) for p in cfg.get("providers") or [] if p.get("name")}
    names = list(dict.fromkeys(n for c in hub_order + [c for c in hub_matrix if c not in hub_order]
                               for n in (hub_matrix.get(c) or {}) if n not in ex))
    if public:  # survivorship: every configured product endpoint is listed, even when every probe failed
        names += [str(p["name"]) for p in cfg.get("providers") or [] if p.get("name") and str(p["name"]) not in ex
                  and str(p["name"]) not in names]

    pricing_by_name, pricing_doc = _pricing_lookup(cfg, workloads)
    method_rel_all = _drop(doc.get("method_reliability"), ex) if isinstance(doc.get("method_reliability"), dict) else None
    fresh_regions = [str(s.get("region_id")) for s in (race_doc.get("eth_mainnet_samples") or []) if s.get("region_id")]
    primary_fresh_region = max(sorted(set(fresh_regions)), key=fresh_regions.count) if fresh_regions else None
    region_race = _race_deltas(race_doc, primary_fresh_region) if primary_fresh_region else {}
    fresh_eth, quorum = fresh_eth_providers(doc, cfg, hub_matrix), ranking_quorum(cfg)
    verified = {str(r["id"]): r for r in cfg.get("probe_regions") or [] if str(r.get("id")) in fresh_eth}
    ranking = global_ranking(verified, quorum)
    verified_cities = [c for c in hub_order if c in {r["city"] for r in verified.values()}]
    admitted = {n for n in names if sum(n in fresh for fresh in fresh_eth.values()) >= quorum["min_provider_regions"]}
    base_rows: list[dict[str, Any]] = []
    for name in names:
        hubs_ms = {c: (hub_matrix.get(c) or {}).get(name) for c in hub_order}
        vals = [float(v) for v in hubs_ms.values() if _num(v) is not None]
        # Survivorship: a verified hub answered someone, so requests that all failed there are this provider's own failure.
        # The penalty only ever enters the score inputs below, and a paused ranking has no score to penalise.
        failed_hubs = [c for c in verified_cities if _num(hubs_ms[c]) is None and _all_requests_failed(
            (hub_requests.get(c) or {}).get(name))] if vals and ranking["status"] == "active" else []
        scored_vals = vals + [scoring.HUB_FAILURE_PENALTY_MS] * len(failed_hubs)
        rel = reliability.get(name) or {}
        all_failed = not vals and _all_requests_failed(rel)
        lat_miss = scoring.FAILED if all_failed else None
        gl = (rw.get("get_logs") or {}).get(name) or {}
        cov = (rw.get("chain_coverage") or {}).get(name)
        method_p50, method_rate = _method_stats(post_all, name, method_rel_all)
        url = verify_urls.get(name, "")
        cmd = verify_curl(url)
        pe = pricing_by_name.get(name) or {}
        has_paid = bool(pe.get("has_paid_tier", True))
        ver = pe.get("verified") is True
        eff_mix = _num(pe.get("effective_usd_per_1m_mix")) if has_paid else None
        gl_1m = _num(pe.get("usd_per_1m_getlogs")) if has_paid else None
        m50 = _num((pe.get("preset_monthly_usd") or {}).get("defi_bot")) if has_paid else None
        raw_cu = prices.get(name) if has_paid else None
        score_mix = eff_mix if (has_paid and ver) else None
        score_cu = raw_cu if (score_mix is None and has_paid and (ver or not pe)) else None
        score_bf = gl.get("backfill_1m_usd")  # strictly $/1M blocks; never substitute $/1M calls
        req_p95 = _num(rel.get("p95_ms"))
        # Too few pooled samples for a tail is "not measured" (neutral prior), only a provider that never answered failed.
        scoring_p95 = req_p95 if req_p95 is not None else (None if vals else lat_miss)
        if failed_hubs and req_p95 is not None:  # one whole hub is over 5% of the requests, so it owns the true P95
            scoring_p95 = max(req_p95, scoring.HUB_FAILURE_PENALTY_MS)
        # Total Data Freshness: head deltas and request P95 of one and the same region, else not measured.
        reg_deltas = region_race.get(name)
        same_reg_p95 = (rel.get("region_p95_ms") or {}).get(primary_fresh_region) if reg_deltas else None
        total_fresh = scoring.compute_total_data_freshness(statistics.median(reg_deltas), same_reg_p95) if reg_deltas else None
        base_rows.append({
            "provider": name, "tier": tier, "slug": slugs.get(name) or sc.slugify_provider(name),
            "docs_url": docs.get(name), "pricing_url": pricing_urls.get(name),
            "endpoint_kind": "product" if public else None,  # demo / none never reach this list on the Public tier
            "measurement_status": "measured" if vals else ("all_probes_failed" if all_failed else "not_measured"),
            **_hub_stats(vals), "penalized_hubs": failed_hubs, "cross_hub_p50_p95_ms": _r(_p95(vals)) if vals else None,
            "request_p95_ms": _r(req_p95),
            "eu_post_blocknum_ms": (post_eu.get(name) or {}).get("eth_blockNumber"),
            "apac_post_blocknum_ms": (post_ap.get(name) or {}).get("eth_blockNumber"),
            "apac_post_balance_ms": (post_ap.get(name) or {}).get("eth_getBalance"),
            "reliability_pct": rel.get("uptime_pct"), "cost_usd_per_1m_cu": raw_cu,
            "has_paid_tier": has_paid, "effective_usd_per_1m_mix": eff_mix,
            "usd_per_1m_getlogs": gl_1m, "monthly_50m_usd": m50,
            "backfill_1m_usd": gl.get("backfill_1m_usd"),
            "verify_url": url if cmd else "", "verify_curl": cmd, "hubs_ms": hubs_ms,
            **prov, "sample_n": len(vals), "reliability_samples": rel.get("samples"),
            "_metrics": {
                "provider": name, "latency_p50_ms": float(statistics.median(scored_vals)) if vals else lat_miss,
                "latency_p95_ms": scoring_p95,
                "freshness_rpc_p95_ms": same_reg_p95, "total_data_freshness_ms": total_fresh,
                "freshness_deltas_ms": race.get(name) or None, "method_p50_ms": method_p50 or None,
                "method_success_rate": method_rate, "uptime_pct": rel.get("uptime_pct"),
                "error_rate": rel.get("error_rate"), "jitter_ratio": rel.get("jitter_ratio"),
                "ws_disconnects_per_hour": rel.get("ws_disconnects_per_hour"),
                "effective_usd_per_1m_mix": score_mix, "cost_usd_per_1m_cu": score_cu,
                "backfill_cost_usd": score_bf,
                "chains_supported": sum(1 for v in cov.values() if v) if cov else None}})

    weights = dict(scoring.TIER_WEIGHTS.get(tier) or scoring.DIMENSION_WEIGHTS)
    scored_p50 = {r["provider"]: r["_metrics"]["latency_p50_ms"] for r in base_rows}
    scored = {s["provider"]: s for s in scoring.compute_six_dim_scores([r["_metrics"] for r in base_rows], weights, admitted)}
    for row in base_rows:
        s = scored[row.pop("_metrics")["provider"]]  # admission verdicts pass through verbatim (never re-ranked here)
        few_regions = row["provider"] not in admitted and s["dimension_coverage_pct"] >= scoring.MIN_RANK_COVERAGE * 100.0
        row.update({k: s[k] for k in SCORE_KEYS}, rank_status=RANKED if s["rank"] is not None else
                   UNRANKED_FEW_REGIONS if few_regions else UNRANKED_LOW_COVERAGE,
                   coverage=round(s["dimension_coverage_pct"] / 100.0, 4), score_6d=_r(s["overall_score"]),
                   scores={DIM_KEYS[d]: _r(v) for d, v in s["dimension_scores"].items()},
                   total_data_freshness_ms=_r(s["total_data_freshness_ms"]))
    # Pareto: verified commercial published prices (effective $/1M mix preferred, else verified $/1M CU).
    verified_cu = _verified_prices(cfg, workloads)
    verified_prices = {}
    for row in base_rows:
        p = row["provider"]
        pe = pricing_by_name.get(p) or {}
        if pe.get("verified") is True and pe.get("has_paid_tier", True) is not False and _num(pe.get("effective_usd_per_1m_mix")) is not None:
            verified_prices[p] = float(pe["effective_usd_per_1m_mix"])
        elif p in verified_cu:
            verified_prices[p] = verified_cu[p]
    # A frontier over global P50 is a global claim: only providers measured in enough verified regions can be on it, and it
    # reads the scored latency, so losing a slow hub never buys a place on it.
    pts = [{"provider": r["provider"], "latency_ms": scored_p50[r["provider"]], "cost_usd": verified_prices[r["provider"]]}
           for r in base_rows if r["provider"] in verified_prices and r["provider"] in admitted
           and r["global_hub_p50_ms"] is not None]
    eligible, front = {pt["provider"] for pt in pts}, set(scoring.compute_pareto_frontier(pts))
    for row in base_rows:
        row["price_verified"] = row["provider"] in verified_prices
        row["is_pareto_optimal"] = (row["provider"] in front) if row["provider"] in eligible else None
    base_rows.sort(key=lambda r: (*scoring.rank_sort_key(r), r["global_hub_avg_ms"] is None,
                                  r["global_hub_avg_ms"] or 0.0, r["provider"]))
    if ranking["status"] == "paused":
        for row in base_rows:
            _pause_row(row)
        base_rows.sort(key=lambda r: (r["provider"].casefold(), r["provider"]))

    methodology = {
        "hubs": hub_order, "scoring": {
            "weights": weights, "tier_weights": {t: dict(w) for t, w in scoring.TIER_WEIGHTS.items()},
            "anchors": {k: list(v) for k, v in scoring.ANCHORS.items()}, "neutral_prior": scoring.NEUTRAL_PRIOR,
            "min_rank_coverage": scoring.MIN_RANK_COVERAGE, "methodology_version": scoring.METHODOLOGY_VERSION,
            "ranking": RANKING_TEXT, "hub_failure": HUB_FAILURE_TEXT},
        "ranking_quorum": {**quorum, "rule": QUORUM_TEXT.format(**quorum)},
        "pareto": PARETO_TEXT,
        "endpoint_policy": ENDPOINT_POLICY_TEXT,
        "tier_policy": "Strict Apple-to-Apple separation between Paid Production and Public Free tiers.",
        "probe_policy": "Independent third-party multi-region cloud vantage points; zero provider-colocated probes.",
        "sample_n_definition": {"provider_row": "Measured hubs count for this provider",
                                "snapshot_total": "Sum of measured provider-hub observations across all listed providers"},
        "disclosure": f"{sc.DISCLOSURE} {sc.reproduce_text(site)}",
        **({"data_provenance": doc["provenance"]} if doc.get("provenance") else {})}
    return {
        "schema_version": 1, "tier": tier, "generated_at_utc": utc_now_iso(generated_at_utc), "site": site,
        "snapshot_timestamp_utc": doc.get("observed_at") or doc.get("timestamp_utc") or doc.get("snapshot_timestamp_utc"),
        "latest_valid_eth_utc": doc.get("latest_valid_eth_utc"),  # null: no dated Ethereum measurement, never publishable
        **prov, "global_ranking": ranking, "sample_n": sum(r["sample_n"] for r in base_rows),
        "methodology": methodology, "providers": base_rows, "excluded_providers": excluded,
        "hub_matrix_ms": hub_matrix, "post_p50_ms": post_all, "freshness_race_eu": race_doc,
        "real_workload": rw if any(rw.values()) else {}, "multichain_matrix": _drop(doc.get("multichain_matrix"), ex, True),
        "reliability_24h": reliability, "pricing_usd_per_1m_cu": prices, "probes_status": normalize_probes_status(doc, cfg),
        "trend_7d": _drop(doc.get("trend_7d"), ex, True),
        **({"pricing_panorama": pricing_doc} if pricing_doc is not None else {}),
    }


def evidence_sample_lines(lb: dict[str, Any]) -> list[dict[str, Any]]:
    """Redacted, URL-free per-hub samples reconstructed from the snapshot (used when no raw evidence is supplied)."""
    ts, tier = lb.get("snapshot_timestamp_utc"), lb.get("tier", "public")
    lines = [{"schema_version": 1, "kind": "latency", "ts_utc": ts, "tier": tier, "region": city, "provider": r["provider"],
              "method": "eth_blockNumber", "metric": "post_p50_ms", "value": v, "redacted": True,
              "source": "snapshot_reconstruction"}
             for r in lb.get("providers") or [] for city, v in (r.get("hubs_ms") or {}).items() if _num(v) is not None]
    for s in (lb.get("freshness_race_eu") or {}).get("eth_mainnet_samples") or []:
        for prov, d in (s.get("deltas_ms") or {}).items():
            lines.append({"schema_version": 1, "kind": "freshness", "ts_utc": ts, "tier": tier,
                          "region": s.get("region_id") or "eu_vantage",
                          "provider": prov,
                          "block": s.get("block"), "metric": "head_delta_ms", "value": d, "redacted": True,
                          "source": "snapshot_reconstruction"})
    return lines
