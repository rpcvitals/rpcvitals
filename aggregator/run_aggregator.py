#!/usr/bin/env python3
"""RPCVitals aggregator: probe ``.jsonl`` -> SQLite (WAL) -> per-tier snapshots -> neutrality-gated static site.

Pipeline (single instance per DB, ``flock``; a concurrent run exits 75): disk guard (80% warn / >=95% hard prune,
ingest skipped while critical) -> incremental ingest of ``--ingest-dir`` ``*.jsonl`` (``--env`` records only) ->
re-rollup recent + late-data days -> aggregate strictly per env and tier over the config-declared provider set
(all-failed providers stay listed) -> ``snapshot_<tier>.json`` + ``evidence_<tier>.jsonl`` (paid only with paid data)
and ``disk_guard.json``. ``--build-out`` materializes ``site/build_site.py`` per tier into disjoint trees (each tier's
published evidence verified) and runs ``scripts/check_neutrality.py``; any failure yields a non-zero exit code.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from typing import Any, Callable, Iterator

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

from aggregator import store  # noqa: E402
from probe_daemon import _redact_obj, contains_secret  # noqa: E402  (collector/ is on sys.path via store)
from probe_lib import MIN_P95_SAMPLES, MIN_P99_SAMPLES, exact_quantiles, median_sorted  # noqa: E402

DEFAULT_CONFIG = REPO_ROOT / "config" / "providers.example.json"
SCHEMA_VERSION = 1
# Every continent maps to exactly one published vantage; an unlisted one only appears in the hub matrix.
VANTAGE_BY_CONTINENT = {"EU": "eu_vantage", "AS": "apac_vantage", "APAC": "apac_vantage", "OC": "apac_vantage",
                        "NA": "na_vantage", "SA": "sa_vantage"}
FRESHNESS_SAMPLES_MAX = 20
TREND_DAYS = 7
EXIT_BUSY = 75  # EX_TEMPFAIL: another aggregator instance holds the DB lock
GATE_TIMEOUT_SECS = 300.0
TAIL_SOURCE = "exact_pooled_samples"
# Window queries project only the aggregated values (never the bulky ``raw`` evidence column as a whole).
_LAT_COLS = (
    "provider, chain, ok, error, city, continent, method, region_id, "
    "json_extract(raw, '$.attempted_count') AS attempted_count, "
    "json_extract(raw, '$.success_count') AS success_count, "
    "json_extract(raw, '$.raw_samples_ms') AS raw_samples_json"
)
_FRESH_COLS = "continent, chain, block, leader, deltas_json, region_id, slot_timestamp"
# ``oldest_block`` has no column of its own: one scalar is extracted from ``raw`` in SQL (the blob never leaves SQLite).
_WL_COLS = ("provider, workload, block_span, ok, latency_ms, est_1m_backfill_secs, "
            "json_extract(raw, '$.oldest_block') AS oldest_block")


class AggregatorBusy(RuntimeError):
    """Raised when another aggregator run already holds the per-DB lock."""


def _round(val: float | None, nd: int = 1) -> float | None:
    return None if val is None else round(float(val), nd)


def _median(vals: list[float]) -> float | None:
    vals.sort()  # in place: callers pass owned accumulators, so no ``sorted`` copy
    return _round(median_sorted(vals))


def write_text_atomic(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".rpcvitals-{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


def _fsync_dir(directory: pathlib.Path) -> None:
    """Persist the rename itself (POSIX); best effort where directories cannot be opened."""
    with contextlib.suppress(OSError):
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_json(path: pathlib.Path, obj: Any) -> None:
    write_text_atomic(path, json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=False, allow_nan=False) + "\n")


@contextlib.contextmanager
def run_lock(db_path: pathlib.Path) -> Iterator[None]:
    """Non-blocking exclusive ``flock`` on ``<db>.lock``; released when the fd closes (also on crash)."""
    lock_path = db_path.with_name(db_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o640)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AggregatorBusy(f"another aggregator run holds {lock_path.name}") from exc
        yield
    finally:
        os.close(fd)


def ingest_dir(conn: sqlite3.Connection, ingest_root: pathlib.Path, *, now: float, min_ts: float | None = None,
               env: str | None = None, late_days: set[str] | None = None) -> dict[str, Any]:
    """Incrementally ingest new bytes of every ``*.jsonl``; unchanged files cost one ``stat``. Days of late rows
    (older than the rollup refresh horizon) are added to ``late_days`` for a targeted rollup recompute.
    ``sqlite3.OperationalError`` (e.g. SQLITE_FULL) stops the scan and is reported in ``error``; the failed file's
    offset is not advanced, so nothing is lost once space is back.
    """
    totals: dict[str, Any] = {"files": 0, "files_unchanged": 0, "file_errors": 0}
    if not ingest_root.is_dir():
        return totals
    seen: set[str] = set()
    for path in sorted(ingest_root.rglob("*.jsonl")):
        if path.name.startswith(".") or not path.is_file():
            continue
        try:
            seen.add(str(path.resolve()))
            stats = store.ingest_file_incremental(conn, path, now=now, min_ts=min_ts, env=env, late_days=late_days)
        except sqlite3.OperationalError as exc:
            totals["error"] = store.error_tag("ingest", exc)
            break
        except OSError:
            totals["file_errors"] += 1
            continue
        totals["files_unchanged" if stats is None else "files"] += 1
        for key, val in (stats or {}).items():
            totals[key] = totals.get(key, 0) + val
    else:
        store.forget_missing_files(conn, seen)
    return totals


def configured_providers(cfg: dict[str, Any], tier: str) -> list[str] | None:
    """Config-SSOT (NR-03) provider names of ``tier`` in config order (``None``: config lists none). Public = a
    keyless public URL and ``endpoint_kind`` other than ``none`` (``demo`` is measured as a reference; ranking
    admission is the leaderboard's job); paid = a declared ``paid_env_var``, whatever the keyless entry point."""
    provs = [p for p in cfg.get("providers") or [] if isinstance(p, dict) and p.get("name")]
    if not provs:
        return None
    if tier == "paid":
        return [str(p["name"]) for p in provs if p.get("paid_env_var")]
    return [str(p["name"]) for p in provs if str(p.get("endpoint_kind") or "").strip().lower() != "none"
            and (p.get("public_eth_url") or p.get("public_chains"))]


def product_providers(cfg: dict[str, Any], tier: str) -> set[str] | None:
    """The configured providers whose measurements may date a snapshot or admit a region: on the public tier only
    ``endpoint_kind`` product (declared, or undeclared with a public Ethereum URL), never a ``demo`` reference. A paid
    endpoint is always the vendor's product (``None``: config lists no provider)."""
    names = configured_providers(cfg, tier)
    if names is None or tier == "paid":
        return None if names is None else set(names)
    kinds = {str(p.get("name")): (str(p.get("endpoint_kind") or "").strip().lower(), p.get("public_eth_url"))
             for p in cfg["providers"] if isinstance(p, dict)}
    return {n for n in names if kinds[n][0] == "product" or (kinds[n][0] != "demo" and kinds[n][1])}


def _rget(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return row[key] if key in row.keys() else default


def _request_counts(row: Any) -> tuple[int, int]:
    """``(attempted, successful)`` requests of one batch, ``(0, 0)`` when the row reports none (validated at ingest)."""
    att, succ = _rget(row, "attempted_count"), _rget(row, "success_count")
    return (att, succ) if att and succ is not None else (0, 0)


def _coverage_status(attempted: int, succeeded: int, warm_samples: int) -> str:
    """Verdict from real request counts only: nothing sent is ``no_data``, and a provider that answered without one
    reusable warm connection is ``no_warm_samples`` (its latency is unmeasured), never ``all_failed``."""
    if warm_samples:
        return "measured"
    if not attempted:
        return "no_data"
    return "no_warm_samples" if succeeded else "all_failed"


def region_index(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``probe_regions`` by id: the only source of a region's canonical city and continent."""
    return {str(r["id"]): r for r in cfg.get("probe_regions") or [] if isinstance(r, dict) and r.get("id")}


def aggregate_latency(rows: list[sqlite3.Row], hubs: list[str], configured: list[str] | None = None,
                      regions: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Per-hub P50 matrix, per-vantage method POST P50, 24h reliability, multichain matrix, coverage (one tier).

    City and continent come from ``regions`` (see ``region_index``) by ``region_id``; the labels a probe reports are only
    used for a region the config does not know, so a probe running an older config still lands on its canonical hub.
    One population per figure: every latency quantile is exact over the pooled individual request samples
    (``raw_samples_ms``), so batch quantiles are never aggregated again. Everything except ``multichain_matrix`` is
    ``eth`` only. Survivor-bias free: a partially failed batch keeps its valid samples, all of its attempts stay in the
    reliability denominator, and an all-failed hub/method is published as ``null``. A ``null`` hub alone does not say why:
    ``hub_requests`` carries the real request counts that tell a failure from nothing sent or no warm sample."""
    tree = lambda: defaultdict(lambda: defaultdict(list))  # noqa: E731 - no per-row default allocations
    hub_vals: dict[str, dict[str, list[float]]] = tree()
    hub_counts: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    vantage_vals: dict[str, dict[str, dict[str, list[float]]]] = {v: tree() for v in VANTAGE_BY_CONTINENT.values()}
    chain_vals: dict[str, dict[str, list[float]]] = tree()
    region_vals: dict[str, dict[str, list[float]]] = tree()
    method_counts: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    rel: dict[str, dict[str, Any]] = {}
    empty: dict[str, Any] = {"total": 0, "ok": 0, "attempted": 0, "succeeded": 0, "samples": []}
    allowed = set(configured) if configured is not None else None
    for r in rows:
        prov, chain = r["provider"], r["chain"]
        if allowed is not None and prov not in allowed:
            continue
        samples = store.request_samples(_rget(r, "raw_samples_json"))
        if samples:
            chain_vals[chain][prov] += samples
        if chain != "eth":
            continue  # other chains never enter the main ranking population
        bucket = rel.setdefault(prov, {"total": 0, "ok": 0, "attempted": 0, "succeeded": 0, "samples": [], "errors": {}})
        ok, method, (att, succ) = bool(r["ok"]), r["method"], _request_counts(r)
        bucket["total"] += 1
        bucket["ok"] += ok
        bucket["attempted"] += att
        bucket["succeeded"] += succ
        bucket["samples"] += samples
        method_counts[prov][method][0] += att
        method_counts[prov][method][1] += succ
        if not ok or not samples:
            err = str(r["error"] or ("no_warm_samples" if ok else "unknown")).split(":")[0][:40]
            bucket["errors"][err] = bucket["errors"].get(err, 0) + 1
        rid = _rget(r, "region_id")
        if rid:
            region_vals[prov][str(rid)] += samples
        region = (regions or {}).get(str(rid)) or r
        if city := _rget(region, "city"):  # extending with nothing still registers the attempt: all-failed publishes null
            hub_vals[str(city)][prov] += samples
            hub_counts[str(city)][prov][0] += att
            hub_counts[str(city)][prov][1] += succ
            if vantage := VANTAGE_BY_CONTINENT.get(str(_rget(region, "continent"))):
                vantage_vals[vantage][prov][method] += samples

    ordered = hubs + sorted(c for c in hub_vals if c not in hubs)
    hub_matrix = {c: {p: _median(v) for p, v in sorted(hub_vals[c].items())} for c in ordered if c in hub_vals}
    hub_requests = {c: {p: {"request_attempts": a, "request_successes": s} for p, (a, s) in sorted(hub_counts[c].items())}
                    for c in hub_matrix}
    post = {vk: {p: {m: _median(v) for m, v in sorted(ms.items())} for p, ms in sorted(vv.items())}
            for vk, vv in vantage_vals.items() if vk in ("eu_vantage", "apac_vantage") or vv}
    method_rel = {
        p: {m: _round(ok_c / tot_c, 4) for m, (tot_c, ok_c) in sorted(ms.items()) if tot_c > 0}
        for p, ms in sorted(method_counts.items())
    }
    reliability: dict[str, Any] = {}
    for prov, b in sorted(rel.items()):
        p50, p95, p99 = exact_quantiles(b["samples"])
        region_p95 = {rid: exact_quantiles(vs)[1] for rid, vs in sorted(region_vals[prov].items())}
        denom, numer = b["attempted"], b["succeeded"]
        reliability[prov] = {
            "samples": b["total"],
            "pooled_samples": len(b["samples"]),
            "request_attempts": denom,
            "request_successes": numer,
            "success_rate": _round(numer / denom, 4) if denom else None,
            "error_rate": _round(1 - numer / denom, 4) if denom else None,
            "p50_ms": p50, "p95_ms": p95, "p99_ms": p99,
            "region_p95_ms": {rid: v for rid, v in region_p95.items() if v is not None},
            "tail_source": TAIL_SOURCE if p95 is not None else None,
            "jitter_p99_p50": _round(p99 / p50, 2) if (p50 and p99 is not None) else None,
            "error_breakdown": dict(sorted(b["errors"].items())),
        }
    multichain = {ch: {p: _median(v) for p, v in sorted(pv.items())} for ch, pv in sorted(chain_vals.items())}
    # Every configured provider with its true denominator: ``measured`` / ``no_warm_samples`` / ``all_failed`` / ``no_data``.
    coverage = {p: {"records": b["total"], "ok_records": b["ok"],
                    "status": _coverage_status(b["attempted"], b["succeeded"], len(b["samples"]))}
                for p in (configured if configured is not None else sorted(rel)) for b in (rel.get(p) or empty,)}
    return {"competitor_8hub_post_p50_ms": hub_matrix, "hub_requests": hub_requests, "post_p50_ms": post,
            "method_reliability": method_rel, "reliability_24h": reliability, "multichain_matrix": multichain,
            "providers_coverage": coverage}


def aggregate_freshness(rows: list[sqlite3.Row]) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    for r in rows:
        if r["chain"] != "eth":
            continue
        raw_deltas = json.loads(r["deltas_json"])
        if not isinstance(raw_deltas, dict):
            continue
        clean = {str(k): float(v) for k, v in raw_deltas.items()
                 if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) >= 0}
        if len(clean) < 2:
            continue  # require >=2 independent providers to form a valid relative freshness race
        slot = {} if r["slot_timestamp"] is None else {"slot_timestamp": r["slot_timestamp"]}
        samples.append({"block": r["block"], "leader": r["leader"], "deltas_ms": clean,
                        "region_id": r["region_id"], **slot})
    samples.sort(key=lambda s: (s["block"], s["region_id"]))
    return {"eth_mainnet_samples": samples[-FRESHNESS_SAMPLES_MAX:]}


def aggregate_workload(rows: list[sqlite3.Row]) -> dict[str, Any]:
    acc: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        b = acc.setdefault(r["provider"], {}).setdefault(
            r["workload"], {"total": 0, "ok": 0, "lat": [], "est": [], "span": None, "oldest": None})
        b["total"] += 1
        if not r["ok"]:
            continue  # a failed sample never claims a block span / archive depth it did not serve
        if r["block_span"] is not None:
            b["span"] = max(b["span"] or 0, int(r["block_span"]))
        oldest = r["oldest_block"] if "oldest_block" in r.keys() else None
        if isinstance(oldest, int) and not isinstance(oldest, bool) and oldest >= 0:
            b["oldest"] = oldest if b["oldest"] is None else min(b["oldest"], oldest)
        if r["latency_ms"] is not None:
            b["ok"] += 1
            b["lat"].append(float(r["latency_ms"]))
            if r["est_1m_backfill_secs"] is not None:
                b["est"].append(float(r["est_1m_backfill_secs"]))
    out: dict[str, Any] = {}
    for prov, wls in sorted(acc.items()):
        out[prov] = {}
        for wl, b in sorted(wls.items()):
            entry = out[prov][wl] = {"samples": b["total"], "success_rate": _round(b["ok"] / b["total"], 4),
                                     "p50_ms": _median(b["lat"])}
            if b["span"]:
                entry.update(block_span=b["span"], est_1m_backfill_secs=_median(b["est"]))
            if b["oldest"] is not None:
                entry["oldest_block"] = b["oldest"]
    return out


def build_trend_7d(conn: sqlite3.Connection, tier: str, now: float, env: str = store.DEFAULT_ENV,
                   configured: list[str] | None = None) -> dict[str, Any]:
    days = [store.utc_day(now - (TREND_DAYS - 1 - i) * 86400) for i in range(TREND_DAYS)]
    series: dict[str, list[float | None]] = {}
    for r in conn.execute(
        "SELECT day, provider, p50_ms FROM daily_rollups WHERE env = ? AND tier = ? AND chain = 'eth' "
        "AND day >= ? AND day <= ?", (env, tier, days[0], days[-1]),
    ):
        if configured is not None and r["provider"] not in configured:
            continue
        series.setdefault(r["provider"], [None] * TREND_DAYS)[days.index(r["day"])] = r["p50_ms"]
    return {"chain": "eth", "days": days, "p50_ms": dict(sorted(series.items()))}


def last_valid_eth(conn: sqlite3.Connection, cfg: dict[str, Any], tier: str, since: float, now: float,
                   env: str = store.DEFAULT_ENV) -> dict[str, dict[str, float]]:
    """``{region_id: {provider: epoch}}`` of the newest successful Ethereum measurement per region and product endpoint of
    one tier within [since, now]. The single source for regional admission, provider admission and snapshot age: a failed
    batch, another chain, another tier or a demo endpoint is no evidence for any of them."""
    products = product_providers(cfg, tier)
    out: dict[str, dict[str, float]] = {}
    for r in conn.execute(
        "SELECT region_id, provider, MAX(ts_epoch) AS m FROM latency_samples WHERE tier = ? AND env = ? AND chain = 'eth' "
        "AND ts_epoch >= ? AND ts_epoch <= ? AND json_extract(raw, '$.raw_samples_ms[0]') IS NOT NULL "
        "GROUP BY region_id, provider ORDER BY region_id, provider", (tier, env, since, now),
    ):
        if products is None or r["provider"] in products:
            out.setdefault(r["region_id"], {})[r["provider"]] = float(r["m"])
    return out


def build_probes_status(conn: sqlite3.Connection, cfg: dict[str, Any], tier: str, now: float, stale_secs: float,
                        env: str, valid_eth: dict[str, dict[str, float]]) -> list[dict[str, Any]]:
    """Fleet status as seen by one ``tier``: only heartbeats and Ethereum samples of that tier count.
    ``eth_sample_utc_by_provider`` dates the newest valid Ethereum sample of every product endpoint (see
    ``last_valid_eth``) and ``last_eth_sample_utc`` is the newest of those, so a probe that merely heartbeats is
    distinguishable from one that measures."""
    latest: dict[str, sqlite3.Row] = {}
    for r in conn.execute(
        "SELECT h.* FROM probe_heartbeats h JOIN (SELECT region_id, MAX(ts_epoch) AS m FROM probe_heartbeats "
        "WHERE tier = ? AND env = ? GROUP BY region_id) x ON h.region_id = x.region_id AND h.ts_epoch = x.m "
        "WHERE h.tier = ? AND h.env = ?", (tier, env, tier, env),
    ):
        latest[r["region_id"]] = r
    out: list[dict[str, Any]] = []
    regions = list(cfg.get("probe_regions") or [])
    known = {str(r.get("id")) for r in regions}
    regions += [{"id": rid, "city": row["city"], "country": row["country"], "continent": row["continent"]}
                for rid, row in sorted(latest.items()) if rid not in known]
    for reg in regions:
        hb = latest.get(str(reg.get("id")))
        age = (now - float(hb["ts_epoch"])) if hb else None
        eth = valid_eth.get(str(reg.get("id"))) or {}
        out.append({
            "region_id": reg.get("id"), "city": reg.get("city"), "country": reg.get("country"),
            "continent": reg.get("continent"), "cloud_provider": hb["cloud_provider"] if hb else reg.get("cloud_hint"),
            "asn": (hb["asn"] if (hb and hb["asn"]) else None), "last_heartbeat_utc": hb["ts_utc"] if hb else None,
            "heartbeat_age_secs": _round(age, 0) if age is not None else None,
            "last_eth_sample_utc": store.utc_iso(max(eth.values())) if eth else None,
            "eth_sample_utc_by_provider": {p: store.utc_iso(ts) for p, ts in eth.items()},
            "ntp_offset_ms": hb["ntp_offset_ms"] if hb else None,
            "status": "online" if (age is not None and -store.MAX_FUTURE_SKEW_SECS <= age <= stale_secs) else "stale",
        })
    return out


def _latest_observed_epoch(conn: sqlite3.Connection, tier: str, since: float, now: float,
                           env: str) -> float | None:
    """Latest record of ``tier`` within [since, now], heartbeats excluded. It only dates a snapshot without any valid
    Ethereum measurement, which the publish guard refuses (``latest_valid_eth_utc`` is null then)."""
    rows = [conn.execute(
        f"SELECT MAX(ts_epoch) FROM {table} WHERE tier = ? AND ts_epoch >= ? AND ts_epoch <= ? AND env = ?",
        (tier, since, now, env),
    ).fetchone() for table in ("latency_samples", "freshness_samples", "workload_samples")]
    return max((float(r[0]) for r in rows if r[0] is not None), default=None)


def build_tier_snapshot(conn: sqlite3.Connection, cfg: dict[str, Any], tier: str, *, now: float, window_hours: float,
                        env: str, probes: list[dict[str, Any]] | None = None, stale_secs: float = 300.0) -> dict[str, Any]:
    """Snapshot of one tier; ``probes`` defaults to the fleet status of that same tier."""
    since = now - window_hours * 3600.0
    q = "SELECT {} FROM {} WHERE tier = ? AND ts_epoch >= ? AND ts_epoch <= ? AND env = ?"  # order-independent agg
    qo = q + " ORDER BY ts_epoch, record_id"  # freshness tie-break depends on order; deterministic workload order
    lat = conn.execute(q.format(_LAT_COLS, "latency_samples"), (tier, since, now, env)).fetchall()
    fresh = conn.execute(qo.format(_FRESH_COLS, "freshness_samples"), (tier, since, now, env)).fetchall()
    configured = configured_providers(cfg, tier)
    wl = [r for r in conn.execute(qo.format(_WL_COLS, "workload_samples"), (tier, since, now, env))
          if configured is None or r["provider"] in configured]
    valid_eth = last_valid_eth(conn, cfg, tier, since, now, env)
    # The ranked population dates the snapshot: a newer record of another chain, a failure or a demo endpoint never does.
    eth_obs = max((ts for seen in valid_eth.values() for ts in seen.values()), default=None)
    obs = eth_obs if eth_obs is not None else _latest_observed_epoch(conn, tier, since, now, env)
    snap: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "kind": "aggregate_snapshot", "tier": tier, "env": env,
        "timestamp_utc": store.utc_iso(obs if obs is not None else now),
        "observed_at": store.utc_iso(obs) if obs is not None else None,
        "latest_valid_eth_utc": store.utc_iso(eth_obs) if eth_obs is not None else None,
        "build_timestamp_utc": store.utc_iso(now),
        "probe_stale_secs": stale_secs,
        "window_hours": window_hours,
        "methodology": {
            "latency": "Full-response time of real JSON-RPC POSTs on a warm keep-alive connection (HTTP 200, result present, "
                       "no error; never OPTIONS). Every P50 is the exact median of the pooled individual request samples "
                       "(raw_samples_ms) of that hub, method or chain, never a median of batch medians.",
            "tier_policy": "strict_public_paid_separation",
            "tail_latency": f"p95_ms / p99_ms are exact nearest-rank quantiles of all pooled Ethereum request samples in the "
                            f"window: P95 needs n>={MIN_P95_SAMPLES} and P99 n>={MIN_P99_SAMPLES} samples, otherwise null; "
                            "region_p95_ms applies the same P95 rule per probe region. Never derived from hub P50s.",
            "reliability": "Successful / attempted requests on Ethereum; each batch attempts 1 warmup + N measured requests and "
                           "every one of them, a failed warmup included, stays in the denominator.",
            "chain_scope": "The ranking population is Ethereum only; other chains appear only in multichain_matrix.",
            "evidence": "evidence/latest.jsonl carries raw_samples_ms, attempted_count, success_count, warmup_ok and "
                        "reused_count per batch, so every latency quantile and reliability figure can be recomputed from it.",
            "coverage": "Every configured provider is listed with its true Ethereum record denominator, including all-failed.",
            "probe_policy": "Independent third-party multi-cloud vantage points; zero provider-colocated probes.",
        },
        "sample_counts": {"latency": len(lat), "freshness": len(fresh), "workload": len(wl)},
    }
    hubs = [str(r["city"]) for r in cfg.get("probe_regions") or [] if r.get("city")]
    snap.update(aggregate_latency(lat, hubs, configured, region_index(cfg)))
    snap["freshness_race_eu"] = aggregate_freshness(fresh)
    snap["real_workload"] = aggregate_workload(wl)
    snap["trend_7d"] = build_trend_7d(conn, tier, now, env, configured)
    snap["probes_status"] = build_probes_status(conn, cfg, tier, now, stale_secs, env, valid_eth) if probes is None else probes
    return _redact_obj(snap)


def _belongs(obj: Any, tier: str) -> bool:
    """Evidence of ``tier``: a record, heartbeats included, that names exactly that tier."""
    return isinstance(obj, dict) and obj.get("tier") == tier


def export_evidence(conn: sqlite3.Connection, since: float, now: float, tier: str,
                    env: str = store.DEFAULT_ENV) -> tuple[str, int]:
    """Redacted raw evidence of exactly one env + tier."""
    if tier not in store.TIERS:
        raise ValueError(f"unknown tier {tier!r}")
    lines: list[tuple[float, str, str]] = []
    for table in store.RAW_TABLES:
        for r in conn.execute(f"SELECT ts_epoch, record_id, raw FROM {table} WHERE tier = ? AND ts_epoch >= ? "
                              "AND ts_epoch <= ? AND env = ?", (tier, since, now, env)):
            try:
                obj = _redact_obj(json.loads(r["raw"]))
                line = json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)
            except (ValueError, RecursionError):
                continue
            if contains_secret(line) or not _belongs(obj, tier):
                continue
            lines.append((float(r["ts_epoch"]), r["record_id"], line))
    lines.sort()
    return "".join(f"{ln}\n" for _, _, ln in lines), len(lines)


def _tiers_with_data(conn: sqlite3.Connection, since: float, now: float, env: str = store.DEFAULT_ENV) -> set[str]:
    return {r[0] for table in ("latency_samples", "freshness_samples", "workload_samples") for r in conn.execute(
        f"SELECT DISTINCT tier FROM {table} WHERE ts_epoch >= ? AND ts_epoch <= ? AND env = ?", (since, now, env))}


def _foreign_evidence(path: pathlib.Path, tier: str) -> int:
    """Published evidence lines that do not belong to ``tier`` (an unparseable file counts as foreign)."""
    try:
        objs = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []
    except ValueError:
        return 1
    return sum(not _belongs(obj, tier) for obj in objs)


def _merge_tree(src: pathlib.Path, dst: pathlib.Path) -> list[str]:
    """Move ``src`` into ``dst`` without overwriting anything; returns the colliding paths (nothing moved then)."""
    files = [f.relative_to(src) for f in src.rglob("*") if f.is_file()]
    clashes = sorted(str(rel) for rel in files if (dst / rel).exists())
    if not clashes:
        shutil.copytree(src, dst, dirs_exist_ok=True)
    shutil.rmtree(src, ignore_errors=True)
    return clashes


def _run_step(runner: Callable[..., subprocess.CompletedProcess[str]], cmd: list[str],
              timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return runner(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def run_gate(build_out: pathlib.Path, out_dir: pathlib.Path, config: pathlib.Path,
             runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
             timeout: float = GATE_TIMEOUT_SECS) -> dict[str, Any]:
    """Materialize the static site per tier, publish redacted evidence, then run the neutrality gate.

    The public build only ever receives ``evidence_public.jsonl`` and the paid build only ``evidence_paid.jsonl``;
    ``--paid-input`` hands the public build the aggregated paid snapshot for its strictly separate Paid view.
    ``<build_out>/paid`` is rebuilt from scratch (removed without paid data): the paid tree is built in a sibling
    staging dir and merged next to the public build's own ``/paid/compare/`` pages (never overwriting them);
    ``build_out`` must be disjoint from
    ``out_dir`` (raw paid files never land in the public tree) and each published evidence file is tier-verified.
    """
    steps: list[dict[str, Any]] = []
    b_res, o_res = build_out.resolve(), out_dir.resolve()
    if b_res == o_res or b_res in o_res.parents or o_res in b_res.parents:
        sys.stderr.write("--build-out must not overlap --out-dir (paid artifacts would leak into public)\n")
        return {"ok": False, "steps": [{"step": "layout", "returncode": "build_out_overlaps_out_dir"}]}
    paid_snap, paid_dest = out_dir / "snapshot_paid.json", build_out / "paid"
    pub_ev, paid_ev = out_dir / "evidence_public.jsonl", out_dir / "evidence_paid.jsonl"
    build_extra = (
        (["--paid-input", str(paid_snap)] if paid_snap.is_file() else [])
        + (["--paid-evidence", str(paid_ev)] if (paid_snap.is_file() and paid_ev.is_file()) else [])
        + (["--evidence", str(pub_ev)] if pub_ev.is_file() else [])
    )
    proc = _run_step(runner, [sys.executable, str(REPO_ROOT / "site" / "build_site.py"),
                              "--input", str(out_dir / "snapshot_public.json"),
                              "--config", str(config), "--out", str(build_out), *build_extra], timeout)
    steps.append({"step": "build_site", "returncode": proc.returncode if proc else "timeout"})
    if proc is None or proc.returncode != 0:
        sys.stderr.write(proc.stderr[-2000:] if proc else f"build_site timed out after {timeout}s\n")
        return {"ok": False, "steps": steps}
    leaks = {"public": _foreign_evidence(build_out / "api" / "v1" / "evidence" / "latest.jsonl", "public")}
    if paid_snap.is_file():
        leaks["paid"] = (
            _foreign_evidence(build_out / "api" / "v1" / "paid" / "evidence" / "latest.jsonl", "paid")
            + _foreign_evidence(paid_dest / "api" / "v1" / "evidence" / "latest.jsonl", "paid")
        )
    steps.append({"step": "evidence_isolation", "returncode": 1 if any(leaks.values()) else 0, "foreign": leaks})
    if any(leaks.values()):
        return {"ok": False, "steps": steps}
    proc = _run_step(runner, [sys.executable, str(REPO_ROOT / "scripts" / "check_neutrality.py"), "--root",
                              str(REPO_ROOT), "--dist", str(build_out)], timeout)
    steps.append({"step": "check_neutrality", "returncode": proc.returncode if proc else "timeout"})
    if proc is None or proc.returncode != 0:
        sys.stderr.write(proc.stderr[-4000:] if proc else f"check_neutrality timed out after {timeout}s\n")
    return {"ok": proc is not None and proc.returncode == 0, "steps": steps}


def validate_args(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    max_window = store.HARD_PRUNE_RETENTION_DAYS * 24
    if not isinstance(args.retention_days, int) or args.retention_days < 1:
        problems.append("--retention-days must be an integer >= 1")
    wh = float(args.window_hours)
    if not (math.isfinite(wh) and 0 < wh <= max_window):
        problems.append(f"--window-hours must be in (0, {max_window}] (hard prune keeps {max_window}h)")
    elif isinstance(args.retention_days, int) and wh > args.retention_days * 24:
        problems.append("--window-hours must not exceed --retention-days * 24")
    if not (0 < float(args.warn_pct) < float(args.stop_pct) <= 100):
        problems.append("require 0 < --warn-pct < --stop-pct <= 100")
    if not (math.isfinite(float(args.stale_secs)) and float(args.stale_secs) > 0):
        problems.append("--stale-secs must be > 0")
    return problems


def run(args: argparse.Namespace, *, now: float | None = None,
        disk_usage_fn: Callable[[Any], Any] | None = None) -> dict[str, Any]:
    if problems := validate_args(args):
        raise ValueError("; ".join(problems))
    db_path = pathlib.Path(args.db)
    with run_lock(db_path):
        return _run_locked(args, db_path, time.time() if now is None else now, disk_usage_fn)


def _run_locked(args: argparse.Namespace, db_path: pathlib.Path, now: float,
                disk_usage_fn: Callable[[Any], Any] | None) -> dict[str, Any]:
    out_dir, config = pathlib.Path(args.out_dir), pathlib.Path(args.config)
    cfg = json.loads(config.read_text(encoding="utf-8"))

    # Guard before any write: a full disk must be pruned first, never crash the ingest.
    guard = store.enforce_disk_guard(db_path, warn_pct=args.warn_pct, stop_pct=args.stop_pct,
                                     retention_days=args.retention_days, disk_usage_fn=disk_usage_fn,
                                     env=args.env, now=now)
    write_json(out_dir / "disk_guard.json", guard)
    problems: list[str] = list(guard.get("errors") or [])

    conn = store.connect(db_path)
    try:
        ingest: dict[str, Any] = {}
        late_days: set[str] = set()
        if args.ingest_dir:
            if guard["status"] == "hard_prune" and guard["used_pct_after"] >= args.stop_pct:
                ingest = {"skipped": "disk_critical"}
                problems.append("ingest_skipped:disk_critical")
            else:
                ingest = ingest_dir(conn, pathlib.Path(args.ingest_dir), now=now, env=args.env, late_days=late_days,
                                    min_ts=store.ingest_min_ts(conn, now, args.retention_days))
                if "error" in ingest:
                    problems.append(ingest["error"])
                ingest["late_days"] = sorted(late_days)
        try:
            store.refresh_daily_rollups(conn, now=now, env=args.env, affected_days=late_days)
        except sqlite3.OperationalError as exc:
            problems.append(store.error_tag("rollups", exc))

        since = now - args.window_hours * 3600.0
        written, n_evidence = [], {}
        probes_online = 0
        tiers = _tiers_with_data(conn, since, now, args.env)
        for tier in store.TIERS:
            snap_path, ev_path = out_dir / f"snapshot_{tier}.json", out_dir / f"evidence_{tier}.jsonl"
            if tier == "paid" and tier not in tiers:
                for stale in (snap_path, ev_path):
                    stale.unlink(missing_ok=True)
                continue
            snap = build_tier_snapshot(conn, cfg, tier, now=now, window_hours=args.window_hours, env=args.env,
                                       stale_secs=args.stale_secs)
            write_json(snap_path, snap)
            if tier == "public":
                probes_online = sum(p["status"] == "online" for p in snap["probes_status"])
            evidence, n_evidence[tier] = export_evidence(conn, since, now, tier, args.env)
            write_text_atomic(ev_path, evidence)
            written += [snap_path.name, ev_path.name]
        written.append("disk_guard.json")
    finally:
        conn.close()

    result: dict[str, Any] = {"ok": not problems, "ingest": ingest, "disk_guard": guard["status"], "written": written,
                              "evidence_records": n_evidence, "probes_online": probes_online}
    if problems:
        result["errors"] = problems
    if args.build_out:
        gate = result["gate"] = run_gate(pathlib.Path(args.build_out), out_dir, config)
        result["ok"] = result["ok"] and bool(gate["ok"])
    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="RPCVitals SQLite aggregator & tier-isolated snapshot materializer.")
    p.add_argument("--db", required=True, help="SQLite database path (WAL mode)")
    p.add_argument("--ingest-dir", default=None, help="Directory scanned recursively for probe *.jsonl files")
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--out-dir", required=True)
    p.add_argument("--window-hours", type=float, default=24.0,
                   help=f"Aggregation window, (0, {store.HARD_PRUNE_RETENTION_DAYS * 24}]")
    p.add_argument("--build-out", default=None, help="Optional static site output dir (+ neutrality gate)")
    p.add_argument("--env", default=store.DEFAULT_ENV,
                   help="Data identity: only records carrying exactly this env label are ingested and aggregated")
    p.add_argument("--retention-days", type=int, default=30)
    p.add_argument("--warn-pct", type=float, default=80.0)
    p.add_argument("--stop-pct", type=float, default=95.0)
    p.add_argument("--stale-secs", type=float, default=300.0, help="Heartbeat age beyond which a probe is stale")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    problems = validate_args(args)
    if problems:
        parser.error("; ".join(problems))
    try:
        result = run(args)
    except AggregatorBusy as exc:
        print(json.dumps({"ok": False, "skipped": "locked"}, sort_keys=True))
        print(f"[SKIP] {exc}", file=sys.stderr)
        return EXIT_BUSY
    print(json.dumps({k: v for k, v in result.items() if k != "written"}, ensure_ascii=False, sort_keys=True))
    if not result["ok"]:
        print("[FAIL] aggregator run or gate failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
