#!/usr/bin/env python3
"""RPCVitals six-dimension weighted RPC scoring engine (0-100), see docs/architecture.md section 2.

Every raw metric maps onto 0-100 through fixed, published anchors (100 at or better than ``best``,
0 at or worse than ``worst``; log-scale for latency/cost-like quantities), so a provider's *anchored*
metric never depends on which other providers share the cohort.

Missing data is never renormalised away (that would reward low coverage). Instead, with W the total
weight, c the measured share of it (sub-weights included) and K the measured contribution:

    overall = K + (1 - c) * NEUTRAL_PRIOR        score_lo = K        score_hi = K + (1 - c) * 100

* A metric the provider *failed* (``FAILED``: timeout / error / refusal) is a measurement and scores 0. Inside
  per-method / per-hub / per-block lists every ``FAILED`` entry is kept as the worst value (0.0 success rate, the
  ``worst`` latency anchor), so ``[1.0, "failed"]`` averages to 0.5 and never silently survives as 1.0.
* A metric *we* did not measure (``None`` / ``INCONCLUSIVE``) is shrunk to the fixed, versioned ``NEUTRAL_PRIOR`` (50).
* Providers below ``MIN_RANK_COVERAGE`` are scored but get ``rank = None`` (``provisional``).
* Ranks are competition ranks (1, 1, 3): equal scores share a rank; names never break ties.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Literal

MetricValue = float | Literal["failed", "inconclusive"] | None

METHODOLOGY_VERSION = "2026-12-30.v4"  # v4: regional quorum for global ranks, failed hubs count at the worst latency anchor
NEUTRAL_PRIOR = 50.0  # published constant; never tuned per cohort (no cohort medians, no free-riding)
MIN_RANK_COVERAGE = 0.60
FAILED = "failed"  # JSON-safe sentinel: the provider was probed and failed -> the metric scores 0
INCONCLUSIVE = "inconclusive"  # probe outcome unknown (our side): skipped exactly like ``None``

DIMENSION_WEIGHTS: dict[str, float] = {
    "global_latency": 0.25,
    "block_freshness": 0.20,
    "total_data_freshness": 0.20,
    "method_consistency": 0.15,
    "reliability_ws": 0.10,
    "efficiency_value": 0.10,
}

# metric -> (best, worst, scale). best < worst means lower-is-better; best > worst higher-is-better.
ANCHORS: dict[str, tuple[float, float, str]] = {
    "latency_p50_ms": (20.0, 800.0, "log"),
    "latency_p95_ms": (50.0, 2000.0, "log"),
    "freshness_delta_ms": (0.0, 2000.0, "lin"),
    "total_data_freshness_ms": (50.0, 4000.0, "log"),
    "method_cv": (0.0, 1.5, "lin"),
    "method_success_rate": (1.0, 0.8, "lin"),
    "unavailability_pct": (0.01, 5.0, "log"),
    "error_rate": (0.0001, 0.10, "log"),
    "jitter_ratio": (1.5, 10.0, "log"),
    "ws_disconnects_per_hour": (0.0, 6.0, "lin"),
    "cost_usd_per_1m_cu": (0.1, 50.0, "log"),
    "effective_usd_per_1m_mix": (1.0, 30.0, "log"),
    "backfill_cost_usd": (1.0, 500.0, "log"),
    "chains_supported": (50.0, 1.0, "log"),
}
# A verified hub where every request to a provider failed is scored as the worst latency anchor (2000 ms), above the P50
# worst anchor on purpose: losing a far-away hub can never improve a provider's score. Never published as a latency.
HUB_FAILURE_PENALTY_MS = max(ANCHORS["latency_p50_ms"][1], ANCHORS["latency_p95_ms"][1])

# Both Public and Paid tiers apply all 6 published dimensions uniformly; community public-only or
# quote-only providers without a verified commercial price shrink neutrally to NEUTRAL_PRIOR (50).
TIER_WEIGHTS: dict[str, dict[str, float]] = {
    "paid": dict(DIMENSION_WEIGHTS),
    "public": dict(DIMENSION_WEIGHTS),
}

# Raw input keys whose explicit ``FAILED`` marks the derived metric as failed.
_FAILED_ALIASES: dict[str, tuple[str, ...]] = {
    "latency_p50_ms": ("city_latency_ms",), "latency_p95_ms": ("city_latency_ms",),
    "unavailability_pct": ("uptime_pct",), "jitter_ratio": ("latency_p99_ms",),
}

# dimension -> {metric: sub-weight}; unmeasured sub-metrics shrink to NEUTRAL_PRIOR (never renormalised).
SUB_WEIGHTS: dict[str, dict[str, float]] = {
    "global_latency": {"latency_p50_ms": 0.6, "latency_p95_ms": 0.4},
    "block_freshness": {"freshness_delta_ms": 1.0},
    "total_data_freshness": {"total_data_freshness_ms": 1.0},
    "method_consistency": {"method_cv": 0.5, "method_success_rate": 0.5},
    "reliability_ws": {
        "unavailability_pct": 0.40,
        "error_rate": 0.30,
        "jitter_ratio": 0.15,
        "ws_disconnects_per_hour": 0.15,
    },
    "efficiency_value": {"cost_usd_per_1m_cu": 0.4, "backfill_cost_usd": 0.3, "chains_supported": 0.3},
}


def _num(value: Any, upper: float | None = None) -> float | None:
    """Finite non-negative number (bools rejected), optionally capped by ``upper``; else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    if not math.isfinite(v) or v < 0 or (upper is not None and v > upper):
        return None
    return v


def _nums(values: Any, upper: float | None = None, failed: float | None = None) -> list[float]:
    """Valid numbers of a list/dict; ``FAILED`` entries become ``failed`` when given (never dropped silently by
    callers that score failures), ``None`` / ``INCONCLUSIVE`` / junk are skipped."""
    if isinstance(values, dict):
        values = list(values.values())
    if not isinstance(values, (list, tuple)):
        return []
    out = [failed if (failed is not None and x == FAILED) else _num(x, upper) for x in values]
    return [v for v in out if v is not None]


def _all_failed(values: Any) -> bool:
    """Non-empty list/dict whose entries are all ``FAILED`` / unmeasured, with at least one ``FAILED``."""
    vals = list(values.values()) if isinstance(values, dict) else values
    return isinstance(vals, (list, tuple)) and FAILED in vals and not _nums(vals)


def anchor_score(value: float, best: float, worst: float, scale: str = "lin") -> float:
    """Map ``value`` onto 0-100 between ``worst`` (0) and ``best`` (100), clamped."""
    if scale == "log":
        floor = min(best, worst)
        value, best, worst = math.log10(max(value, floor)), math.log10(best), math.log10(worst)
    if best == worst:
        return 100.0 if value == best else 0.0
    frac = (worst - value) / (worst - best)
    return round(100.0 * min(1.0, max(0.0, frac)), 2)


def compute_total_data_freshness(freshness_delta_ms: MetricValue, rpc_p95_ms: MetricValue) -> float | None:
    """``freshness_delta_ms + rpc_p95_ms`` ("fact happened -> response received"); ``None`` if either is missing.
    Both must come from the same probe region: a head race in one region says nothing about RPC latency in another."""
    fresh, p95 = _num(freshness_delta_ms), _num(rpc_p95_ms)
    if fresh is None or p95 is None:
        return None
    return round(fresh + p95, 1)


def _global_latency(m: dict[str, Any]) -> tuple[MetricValue, MetricValue]:
    p50, p95 = _num(m.get("latency_p50_ms")), _num(m.get("latency_p95_ms"))
    cities = m.get("city_latency_ms")
    if isinstance(cities, dict):
        # A hub where the provider failed counts at the worst anchor (scores 0), never as a missing hub.
        rows = [{"p50": FAILED, "p95": FAILED} if c == FAILED else c for c in cities.values()]
        rows = [c for c in rows if isinstance(c, dict)]
        c50 = _nums([c.get("p50") for c in rows], failed=ANCHORS["latency_p50_ms"][1])
        c95 = _nums([c.get("p95") for c in rows], failed=ANCHORS["latency_p95_ms"][1])
        if _all_failed([c.get("p50") for c in rows]):
            return (p50 if p50 is not None else FAILED), (p95 if p95 is not None else FAILED)
        # Every hub weighs the same: the global figure is the median across cities.
        p50 = p50 if p50 is not None else (statistics.median(c50) if c50 else None)
        p95 = p95 if p95 is not None else (statistics.median(c95) if c95 else None)
    return p50, p95


def _method_cv(m: dict[str, Any]) -> float | None:
    explicit = _num(m.get("method_cv"))
    if explicit is not None:
        return explicit
    p50s = _nums(m.get("method_p50_ms"))
    if len(p50s) < 2:
        return None
    mean = statistics.fmean(p50s)
    return statistics.pstdev(p50s) / mean if mean > 0 else None


def _success_rate(m: dict[str, Any]) -> float | None:
    raw = m.get("method_success_rate")
    if isinstance(raw, (dict, list, tuple)):
        rates = _nums(raw, upper=1.0, failed=0.0)  # an explicitly failed method is a 0.0 success rate
        return statistics.fmean(rates) if rates else None
    return _num(raw, upper=1.0)


def _failed(m: dict[str, Any], *keys: str) -> bool:
    return any(m.get(k) == FAILED for k in keys)


def extract_metrics(m: dict[str, Any]) -> dict[str, Any]:
    """Normalise one provider's raw input into the ``ANCHORS`` keys (value, ``None`` or ``FAILED``)."""
    p50, p95 = _global_latency(m)
    fresh: Any = _num(m.get("freshness_delta_ms"))
    raw_deltas = m.get("freshness_deltas_ms")
    deltas = _nums(raw_deltas, failed=ANCHORS["freshness_delta_ms"][1])  # a missed block = worst delta
    if fresh is None and deltas:
        fresh = FAILED if _all_failed(raw_deltas) else float(statistics.median(deltas))
    if fresh is None and _failed(m, "freshness_delta_ms", "freshness_deltas_ms"):
        fresh = FAILED
    total: Any = _num(m.get("total_data_freshness_ms"))
    if total is None:
        # A declared race-region P95 is authoritative even when it is None: never fall back to another population.
        rpc_p95 = m["freshness_rpc_p95_ms"] if "freshness_rpc_p95_ms" in m else p95
        total = (FAILED if (fresh == FAILED or p95 == FAILED or _failed(m, "total_data_freshness_ms"))
                 else compute_total_data_freshness(fresh, rpc_p95))
    uptime = _num(m.get("uptime_pct"), upper=100.0)
    jitter = _num(m.get("jitter_ratio"))
    p99 = _num(m.get("latency_p99_ms"))
    if jitter is None and p99 is not None and isinstance(p50, float) and p50:
        jitter = p99 / p50
    out: dict[str, Any] = {
        "latency_p50_ms": p50,
        "latency_p95_ms": p95,
        "freshness_delta_ms": fresh,
        "total_data_freshness_ms": total,
        "method_cv": _method_cv(m),
        "method_success_rate": _success_rate(m),
        "unavailability_pct": None if uptime is None else round(100.0 - uptime, 6),
        "error_rate": _num(m.get("error_rate"), upper=1.0),
        "jitter_ratio": jitter,
        "ws_disconnects_per_hour": _num(m.get("ws_disconnects_per_hour")),
        "effective_usd_per_1m_mix": _num(m.get("effective_usd_per_1m_mix")),
        "cost_usd_per_1m_cu": _num(m.get("cost_usd_per_1m_cu")),
        "backfill_cost_usd": _num(m.get("backfill_cost_usd")),
        "chains_supported": _num(m.get("chains_supported")),
    }
    for k, v in out.items():
        if v is None and _failed(m, k, *_FAILED_ALIASES.get(k, ())):
            out[k] = FAILED
    return out


def _resolve_weights(weights: dict[str, float] | None) -> dict[str, float]:
    if weights is None:
        return dict(DIMENSION_WEIGHTS)
    unknown = set(weights) - set(DIMENSION_WEIGHTS)
    if unknown:
        raise ValueError(f"unknown scoring dimensions: {sorted(unknown)}")
    out = {d: _num(weights.get(d, DIMENSION_WEIGHTS[d])) for d in DIMENSION_WEIGHTS}
    if any(w is None for w in out.values()) or not sum(w or 0.0 for w in out.values()):
        raise ValueError("dimension weights must be finite, non-negative and not all zero")
    return {d: float(w or 0.0) for d, w in out.items()}


def score_provider(m: dict[str, Any], weights: dict[str, float] | None = None) -> dict[str, Any]:
    """Score one provider with fixed-prior shrinkage (see module docstring); never renormalises."""
    w = _resolve_weights(weights)
    # Scale weights by max weight before summing/multiplying so extreme finite values (e.g. 1e308) never overflow to inf.
    max_w = max(w.values())
    wn = {d: v / max_w for d, v in w.items()}
    total_w = sum(wn.values())
    metrics = extract_metrics(m)
    dim_scores: dict[str, float | None] = {}
    details: dict[str, dict[str, float]] = {}
    known = coverage = 0.0
    effective: dict[str, float] = {}
    for dim, subs in SUB_WEIGHTS.items():
        eff_subs = ({("effective_usd_per_1m_mix" if k == "cost_usd_per_1m_cu" else k): sw for k, sw in subs.items()}
                    if dim == "efficiency_value" and metrics.get("effective_usd_per_1m_mix") is not None else subs)
        parts = {k: (0.0 if metrics[k] == FAILED else anchor_score(metrics[k], *ANCHORS[k]))
                 for k in eff_subs if metrics[k] is not None}
        details[dim] = parts
        sub_w = sum(eff_subs.values())
        c_d = sum(eff_subs[k] for k in parts) / sub_w
        k_d = sum(eff_subs[k] * s for k, s in parts.items()) / sub_w
        dim_scores[dim] = round(k_d + (1.0 - c_d) * NEUTRAL_PRIOR, 2) if parts else None
        if parts and wn[dim] > 0:
            ratio = wn[dim] / total_w
            known += ratio * k_d
            coverage += ratio * c_d
            effective[dim] = round(ratio * c_d, 4)
    coverage = min(1.0, max(0.0, coverage))
    measured = coverage > 0
    if measured:
        effective["neutral_prior"] = round(1.0 - coverage, 4)
    rankable = measured and coverage + 1e-9 >= MIN_RANK_COVERAGE
    overall = round(min(100.0, max(0.0, known + (1.0 - coverage) * NEUTRAL_PRIOR)), 2) if measured else None
    score_lo = round(min(100.0, max(0.0, known)), 2) if measured else None
    score_hi = round(min(100.0, max(0.0, known + (1.0 - coverage) * 100.0)), 2) if measured else None
    return {
        "provider": str(m.get("provider") or m.get("name") or ""),
        "overall_score": overall if (overall is not None and math.isfinite(overall)) else None,
        "score_lo": score_lo if (score_lo is not None and math.isfinite(score_lo)) else None,
        "score_hi": score_hi if (score_hi is not None and math.isfinite(score_hi)) else None,
        "rankable": rankable,
        "provisional": not rankable,
        "dimension_scores": dim_scores,
        "dimension_details": details,
        "dimension_coverage_pct": round(100.0 * coverage, 1),
        "effective_weights": effective,
        "total_data_freshness_ms": _num(metrics["total_data_freshness_ms"]),
        "metrics": metrics,
    }


def assign_competition_ranks(rows: list[dict[str, Any]], score_key: str = "overall_score",
                             rankable_key: str = "rankable") -> None:
    """In place: competition ranks (1, 1, 3) over rankable rows already sorted by score desc."""
    rank, prev, n = 0, None, 0
    for row in rows:
        score = row.get(score_key)
        if score is None or not row.get(rankable_key, True):
            row["rank"] = None
            continue
        n += 1
        if score != prev:
            rank, prev = n, score
        row["rank"] = rank


def rank_sort_key(row: dict[str, Any]) -> tuple[bool, float]:
    """Rankable first, then score desc. Callers append a display-only tiebreak; it never affects rank."""
    score = row.get("overall_score")
    return (score is None or not row.get("rankable", True), -(score or 0.0))


def compute_six_dim_scores(
    providers_metrics: list[dict[str, Any]], weights: dict[str, float] | None = None,
    admitted: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Score every provider; rankable rows get competition ranks by ``overall_score`` desc.

    Provisional rows (coverage below ``MIN_RANK_COVERAGE``) and rows with no measurement at all get
    ``rank = None`` and are listed last, so they are disclosed rather than silently dropped. Equal
    scores share a rank; ``provider`` only orders the display within a tie.
    With ``admitted`` given, any other provider is scored but provisional, and leaves no gap in the ranks.
    """
    rows = [score_provider(m, weights) for m in providers_metrics or [] if isinstance(m, dict)]
    for row in rows:
        if admitted is not None and row["provider"] not in admitted:
            row.update(rankable=False, provisional=True)
    rows.sort(key=lambda r: (*rank_sort_key(r), r["provider"]))
    assign_competition_ranks(rows)
    return rows


def compute_pareto_frontier(
    points: list[dict[str, Any]],
    x_key: str = "latency_ms",
    y_key: str = "cost_usd",
    id_key: str = "provider",
) -> list[str]:
    """IDs of all non-dominated points (both axes lower-is-better), ordered by ``x`` then ``y`` then ID.

    ``q`` dominates ``p`` iff ``q.x <= p.x`` and ``q.y <= p.y`` with at least one strict inequality,
    so exact duplicates never dominate each other and are all kept. Points with a missing ID or a
    missing / non-numeric / negative / non-finite coordinate are ignored; duplicate IDs keep the first.
    """
    clean: list[tuple[float, float, str]] = []
    seen_ids: set[str] = set()
    for p in points or []:
        if not isinstance(p, dict) or p.get(id_key) in (None, ""):
            continue
        pid, x, y = str(p[id_key]), _num(p.get(x_key)), _num(p.get(y_key))
        if x is None or y is None or pid in seen_ids:
            continue
        seen_ids.add(pid)
        clean.append((x, y, pid))
    clean.sort()
    frontier: list[str] = []
    best_y_before = math.inf  # min y over strictly smaller x
    i = 0
    while i < len(clean):
        j = i
        while j < len(clean) and clean[j][0] == clean[i][0]:
            j += 1
        group_min_y = clean[i][1]  # sorted: first of the equal-x group has the smallest y
        if group_min_y < best_y_before:
            frontier.extend(pid for _x, y, pid in clean[i:j] if y == group_min_y)
        best_y_before = min(best_y_before, group_min_y)
        i = j
    return frontier
