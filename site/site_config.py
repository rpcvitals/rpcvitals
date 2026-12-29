#!/usr/bin/env python3
"""Single source of truth for site config loading, pure normalization helpers, and cross-layer boundary types.

Pure stdlib; zero dependencies on renderers, leaderboard, or collectors so every site module can depend on
``site_config`` unidirectionally with zero import cycles.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import math
import pathlib
import re
import unicodedata
from typing import Any, Literal, TypedDict
from urllib.parse import urlparse

SITE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = SITE_DIR.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "providers.example.json"
DEFAULT_WORKLOADS_PATH = REPO_ROOT / "config" / "workloads.json"
DEFAULT_SITE_CONFIG_PATH = REPO_ROOT / "config" / "site.json"

SITE_DEFAULTS: dict[str, str] = {
    "brand_name": "RPCVitals",
    "tagline": "Core RPC Vitals",
    "site_origin": "https://rpcvitals.com",
    "contact_email": "submit@rpcvitals.com",
    "public_repo_url": "https://github.com/rpcvitals/rpcvitals",
}

HEALTHY_STATUSES = frozenset({"healthy", "ok", "up", "online"})
BASELINE_PREVIEW = "baseline_preview"
PAUSED_RANK_STATUS = "paused_insufficient_coverage"  # rank_status of every row while the global ranking is paused
# ``curl -w`` format of every published Verify command. It times one cold request, so unlike the ranked warm
# keep-alive samples the figure includes DNS, TCP and TLS setup, and the output says so itself.
VERIFY_WRITE_OUT = " total=%{time_total}s (single request incl. connection setup)\\n"

# (key, label, weight %) — mirrors docs/architecture.md section 2.
DIMENSIONS: list[tuple[str, str, int]] = [
    ("latency", "Global E2E Latency", 25),
    ("freshness", "Block Freshness", 20),
    ("total_freshness", "Total Data Freshness", 20),
    ("consistency", "Method Consistency", 15),
    ("reliability", "Reliability & WS", 10),
    ("efficiency", "Efficiency & Value", 10),
]

DISCLOSURE = (
    "Independent third-party multi-region cloud vantage points; zero provider-colocated probes; strict Paid vs Public tier "
    "isolation (never cross-tier ranked); real JSON-RPC POST with result/error semantic validation; every provider "
    "is ranked under identical, published rules."
)

# ------------------------------------------------------------------ cross-layer boundary types
MetricValue = float | Literal["failed", "inconclusive"] | None
Tier = Literal["public", "paid"]


class ProbeSample(TypedDict, total=False):
    record_id: str
    kind: str
    ts_epoch: float
    ts_utc: str
    env: str
    region_id: str
    city: str
    continent: str
    tier: Tier
    provider: str
    chain: str
    method: str
    ok: bool
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    samples: int
    error: str | None
    raw_samples_ms: list[float]
    attempted_count: int
    success_count: int
    warmup_ok: bool
    reused_count: int
    transport: str


class HubObservation(TypedDict, total=False):
    p50: MetricValue
    p95: MetricValue
    p99: MetricValue
    samples: int
    status: Literal["ok", "failed", "unmeasured"]


class ScoreInput(TypedDict, total=False):
    latency_p50_ms: MetricValue
    latency_p95_ms: MetricValue
    freshness_delta_ms: MetricValue
    freshness_rpc_p95_ms: MetricValue
    total_data_freshness_ms: MetricValue
    method_cv: MetricValue
    method_success_rate: MetricValue
    uptime_pct: MetricValue
    error_rate: MetricValue
    jitter_ratio: MetricValue
    ws_disconnects_per_hour: MetricValue
    cost_usd_per_1m_cu: MetricValue
    backfill_1m_usd: MetricValue
    city_latency_ms: dict[str, HubObservation | Literal["failed"]]


class ProviderScore(TypedDict, total=False):
    provider: str
    overall_score: float | None
    score_lo: float | None
    score_hi: float | None
    rankable: bool
    provisional: bool
    rank: int | None
    dimension_scores: dict[str, float | None]
    dimension_coverage_pct: float
    effective_weights: dict[str, float]


class PricingRow(TypedDict, total=False):
    provider: str
    slug: str
    has_paid_tier: bool
    verified: bool
    billing_unit: str
    usd_per_1m_cu: float | None
    effective_usd_per_1m_mix: float | None
    usd_per_1m_eth_call: float | None
    usd_per_1m_getlogs: float | None
    usd_per_1m_block_number: float | None
    free_included_units: float | None
    entry_base_usd_mo: float | None
    preset_monthly_usd: dict[str, float | None]


# ------------------------------------------------------------------ config & time helpers
def utc_now_iso(fixed_utc: str | None = None) -> str:
    if fixed_utc is not None and str(fixed_utc).strip():
        return str(fixed_utc).strip()
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


@functools.lru_cache(maxsize=1)
def _site_file() -> dict[str, Any]:
    try:
        data = json.loads(DEFAULT_SITE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def site_cfg(lb: dict[str, Any] | None = None) -> dict[str, str]:
    """Brand SSOT: non-empty ``lb["site"]`` strings win over ``config/site.json``, which wins over defaults."""
    cfg = {**SITE_DEFAULTS, "contact_email": ""}
    for src in (_site_file(), (lb or {}).get("site") or {}):
        if isinstance(src, dict):
            cfg.update({k: v.strip() for k, v in src.items() if isinstance(v, str) and v.strip()})
    cfg["site_origin"] = cfg["site_origin"].rstrip("/")
    cfg["contact_email"] = cfg["contact_email"] or "submit@" + (urlparse(cfg["site_origin"]).hostname or "localhost")
    return cfg


def site_config(lb: dict[str, Any] | None = None) -> dict[str, Any]:
    """Snapshot's ``lb["site"]`` merged over ``config/site.json`` defaults so required keys always exist."""
    base = load_site_config()
    snap_site = (lb or {}).get("site")
    if isinstance(snap_site, dict) and snap_site:
        merged = {**base, **{k: v for k, v in snap_site.items() if v is not None and (not isinstance(v, str) or v.strip())}}
        for k in ("site_origin", "public_repo_url"):
            if isinstance(merged.get(k), str):
                merged[k] = merged[k].rstrip("/")
        return merged
    return base


def reproduce_text(site: dict[str, Any]) -> str:
    repo, contact = site["public_repo_url"], site["contact_email"]
    return (
        f"Open-source and reproducible: scoring code, provider config and redacted evidence are public at {repo}; "
        f"file corrections via pull request ({repo}/pulls), or send Paid-tier test keys privately to {contact} "
        "(never in a public PR or issue), all handled under the same rules."
    )


def concept_doi(cfg: dict[str, Any]) -> str:
    """SSOT for every DOI on dynamic pages and APIs: the Zenodo concept DOI, else the version DOI, else empty.

    Rolling snapshots are identified by concept DOI + ``asOf``; a version DOI names one frozen archive only.
    """
    dois = (str(cfg.get(k) or "").strip() for k in ("zenodo_concept_doi", "zenodo_doi"))
    return next((doi for doi in dois if doi), "")


# ------------------------------------------------------------------ pure formatting & routing helpers
def num(v: Any) -> float | None:
    """Finite float or ``None`` (bools, NaN and +/-Infinity are rejected)."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def fmt(v: Any, unit: str = "", digits: int = 1) -> str:
    n = num(v)
    if n is None:
        return "-"
    return (f"{int(n):,}" if n.is_integer() else f"{n:,.{digits}f}".rstrip("0").rstrip(".")) + unit


def slugify_provider(name: str) -> str:
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "provider"


def compare_slug(prov_a: str, prov_b: str) -> str:
    a, b = sorted((slugify_provider(prov_a), slugify_provider(prov_b)))
    return f"{a}-vs-{b}"


def ranking_paused(lb: dict[str, Any] | None) -> bool:
    """The one switch every renderer obeys; the verdict itself is made only in ``leaderboard.global_ranking``."""
    return ((lb or {}).get("global_ranking") or {}).get("status") == "paused"


def ranking_notice(lb: dict[str, Any] | None) -> str:
    """Plain-text pause notice shared by every surface; empty while the global ranking is active."""
    if not ranking_paused(lb):
        return ""
    g = (lb or {})["global_ranking"]
    return (f"Global ranking paused: insufficient probe coverage ({g.get('verified_regions')}/{g.get('required_regions')} "
            f"regions, {g.get('distinct_continents')}/{g.get('required_continents')} continents verified). "
            "Only per-region measurements are shown.")


def is_benchmarked(row: dict[str, Any]) -> bool:
    """Measured in this snapshot, whether or not a composite score is published (it is withheld while paused)."""
    return provider_score(row) is not None or (num(row.get("dimension_coverage_pct")) or 0.0) > 0.0


def canonical_pair(prov_a: dict[str, Any], prov_b: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Order a pair like its URL slug so slug, H1 and A/B columns always agree."""
    sa, sb = slugify_provider(str(prov_a.get("provider"))), slugify_provider(str(prov_b.get("provider")))
    return (prov_b, prov_a) if sb < sa else (prov_a, prov_b)


def is_paid(tier: Any) -> bool:
    return str(tier or "").strip().lower() == "paid"


def compare_html_path(tier: Any, slug: str) -> str:
    return f"/paid/compare/{slug}/" if is_paid(tier) else f"/compare/{slug}/"


def compare_api_path(tier: Any, slug: str) -> str:
    return f"/api/v1/paid/compare/{slug}.json" if is_paid(tier) else f"/api/v1/compare/{slug}.json"


def hubs_of(lb: dict[str, Any]) -> list[str]:
    hubs = list(lb.get("hubs") or [])
    if not hubs:
        hubs = [p["city"] for p in lb.get("probes_status") or [] if p.get("city")]
    if not hubs:
        seen: dict[str, None] = {}
        for r in lb.get("providers") or []:
            seen.update(dict.fromkeys((r.get("hubs_ms") or {}).keys()))
        hubs = list(seen)
    return hubs


def provider_score(row: dict[str, Any]) -> float | None:
    """Official 6-dim composite score from ``scoring.score_providers``."""
    v = num(row.get("overall_score"))
    if v is not None:
        return round(v, 2)
    scores = row.get("scores") or {}
    pairs = [(num(scores.get(k)), w) for k, _, w in DIMENSIONS]
    vals = [(s, w) for s, w in pairs if s is not None]
    return round(sum(s * w for s, w in vals) / sum(w for _, w in vals), 2) if vals else None
