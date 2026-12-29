#!/usr/bin/env python3
"""Export RPCVitals daily snapshots as Hive-partitioned Parquet + MLCommons Croissant 1.0 metadata.

Reads the built static API JSON files (``dist/api/v1/{leaderboard,pricing,workloads,probes}.json``)
and writes:
  - ``data/<table>/year=YYYY/month=MM/day=DD/part-0000.parquet`` (requires ``pyarrow``; fail-closed if absent)
  - ``croissant.json`` (MLCommons Croissant 1.0 JSON-LD with CC-BY-4.0 license and recordSets)
  - ``README.md`` (Hugging Face Dataset Card YAML frontmatter)

Use ``--metadata-only`` in pure-stdlib offline tests to verify row extraction, Croissant JSON-LD,
and Dataset Card generation without requiring ``pyarrow``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

TAGS = ("crypto", "blockchain", "rpc", "benchmarks", "latency", "observability")
LICENSE_ID = "CC-BY-4.0"
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
API_V1_FILES = ("leaderboard", "pricing", "workloads", "probes")
USER_AGENT = "rpcvitals-dataset-exporter/1.0"


def fetch_api_v1_dir(base_url: str, dest: pathlib.Path, timeout: float = 20.0) -> pathlib.Path:
    """Fetch live /api/v1/{leaderboard,pricing,workloads,probes}.json from ``base_url`` into ``dest``."""
    origin = base_url.rstrip("/")
    dest.mkdir(parents=True, exist_ok=True)
    for name in API_V1_FILES:
        url = f"{origin}/api/v1/{name}.json"
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    raise RuntimeError(f"HTTP {resp.status} fetching {url}")
                raw = resp.read().decode("utf-8")
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"failed fetching {url}: {exc}") from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from {url}: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"expected JSON object from {url}")
        (dest / f"{name}.json").write_text(raw, encoding="utf-8")
    return dest


def _read_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _snapshot_ts(doc: dict[str, Any]) -> str:
    return str(doc.get("snapshot_timestamp_utc") or doc.get("generated_at_utc") or "").strip()


def _partition_date(snapshot_ts: str | None) -> tuple[str, str, str]:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(snapshot_ts or ""))
    if m:
        return m.group(1), m.group(2), m.group(3)
    raise ValueError(f"missing or invalid snapshot_timestamp_utc for partition date: {snapshot_ts!r}")


def extract_tables(api_v1_dir: pathlib.Path) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """Flatten published API snapshots into tabular records for Hive-partitioned Parquet.

    Enforces strict batch consistency: leaderboard, pricing, workloads, and probes MUST carry
    an identical non-empty snapshot timestamp (fail-closed ValueError on mismatch or missing).
    """
    lb = _read_json(api_v1_dir / "leaderboard.json")
    pr = _read_json(api_v1_dir / "pricing.json")
    wl = _read_json(api_v1_dir / "workloads.json")
    pb = _read_json(api_v1_dir / "probes.json")
    ts_by_file = {
        "leaderboard": _snapshot_ts(lb),
        "pricing": _snapshot_ts(pr),
        "workloads": _snapshot_ts(wl),
        "probes": _snapshot_ts(pb),
    }
    missing = [k for k, v in ts_by_file.items() if not v]
    if missing:
        raise ValueError(f"snapshot_timestamp_missing: {missing}")
    unique_ts = set(ts_by_file.values())
    if len(unique_ts) != 1:
        raise ValueError(f"snapshot_timestamp_mismatch: {ts_by_file}")
    snap = next(iter(unique_ts))

    lb_rows = []
    for r in lb.get("providers") or []:
        if not isinstance(r, dict):
            continue
        sc = r.get("scores") or {}
        lb_rows.append({
            "snapshot_timestamp_utc": snap,
            "tier": str(lb.get("tier") or "public"),
            "collection_mode": str(lb.get("collection_mode") or ""),
            "provider": str(r.get("provider") or ""),
            "slug": str(r.get("slug") or ""),
            "rank": r.get("rank"),
            "overall_score": r.get("overall_score"),
            "global_hub_avg_ms": r.get("global_hub_avg_ms"),
            "global_hub_p50_ms": r.get("global_hub_p50_ms"),
            "total_data_freshness_ms": r.get("total_data_freshness_ms"),
            "reliability_pct": r.get("reliability_pct"),
            "dimension_coverage_pct": r.get("dimension_coverage_pct"),
            "score_latency": sc.get("latency"),
            "score_freshness": sc.get("freshness"),
            "score_total_freshness": sc.get("total_freshness"),
            "score_consistency": sc.get("consistency"),
            "score_reliability": sc.get("reliability"),
            "score_efficiency": sc.get("efficiency"),
        })

    pr_rows = []
    for r in pr.get("providers") or []:
        if not isinstance(r, dict):
            continue
        bills = r.get("preset_monthly_usd") or {}
        pr_rows.append({
            "snapshot_timestamp_utc": snap,
            "verified_at": str(r.get("verified_at") or pr.get("verified_at") or ""),
            "provider": str(r.get("provider") or ""),
            "slug": str(r.get("slug") or ""),
            "has_paid_tier": bool(r.get("has_paid_tier", True)),
            "verified": bool(r.get("verified", False)),
            "billing_unit": str(r.get("billing_unit") or ""),
            "usd_per_1m_cu": r.get("usd_per_1m_cu"),
            "effective_usd_per_1m_mix": r.get("effective_usd_per_1m_mix"),
            "usd_per_1m_eth_call": r.get("usd_per_1m_eth_call"),
            "usd_per_1m_getlogs": r.get("usd_per_1m_getlogs"),
            "usd_per_1m_block_number": r.get("usd_per_1m_block_number"),
            "defi_bot_50m_usd_mo": bills.get("defi_bot"),
            "indexer_20m_usd_mo": bills.get("indexer"),
            "free_allowance": str(r.get("free_allowance") or ""),
            "paid_rate_limit": str(r.get("paid_rate_limit") or ""),
        })

    rw = wl.get("real_workload") or {}
    da = rw.get("deep_archive") or {}
    gl = rw.get("get_logs") or {}
    cov = rw.get("chain_coverage") or {}
    wl_provs = sorted(set(da) | set(gl) | set(cov))
    wl_rows = []
    for name in wl_provs:
        d, g, c = da.get(name) or {}, gl.get(name) or {}, cov.get(name) or {}
        wl_rows.append({
            "snapshot_timestamp_utc": snap,
            "provider": name,
            "deep_archive_success_pct": d.get("success_pct"),
            "deep_archive_samples": d.get("samples"),
            "getlogs_max_block_span": g.get("max_block_span"),
            "getlogs_est_requests_1m": g.get("requests_1m"),
            "getlogs_est_backfill_1m_s": g.get("backfill_1m_seconds"),
            "chains_covered": sum(1 for v in c.values() if v),
        })

    pb_rows = []
    for p in pb.get("probes") or []:
        if not isinstance(p, dict):
            continue
        pb_rows.append({
            "snapshot_timestamp_utc": snap,
            "city": str(p.get("city") or ""),
            "country": str(p.get("country") or ""),
            "cloud": str(p.get("cloud") or ""),
            "region": str(p.get("region") or ""),
            "asn": str(p.get("asn") or ""),
            "status": str(p.get("status") or ""),
            "last_heartbeat_utc": str(p.get("last_heartbeat_utc") or ""),
            "ntp_drift_ms": p.get("ntp_drift_ms"),
        })

    return snap, {"leaderboard": lb_rows, "pricing": pr_rows, "workloads": wl_rows, "probes": pb_rows}


def build_croissant(
    repo_id: str,
    snapshot_ts: str,
    tables: dict[str, list[dict[str, Any]]],
    input_sha256: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build MLCommons Croissant 1.0 JSON-LD metadata for the Hive-partitioned Parquet dataset."""
    distribution = []
    record_sets = []
    for tname, rows in tables.items():
        fid = f"{tname}_parquet"
        distribution.append({
            "@type": "cr:FileSet",
            "@id": fid,
            "name": f"{tname} Hive-partitioned Parquet files",
            "encodingFormat": "application/x-parquet",
            "includes": f"data/{tname}/year=*/month=*/day=*/*.parquet",
        })
        sample = rows[0] if rows else {"snapshot_timestamp_utc": ""}
        fields = [
            {
                "@type": "cr:Field",
                "@id": f"{tname}/{col}",
                "name": col,
                "dataType": ("sc:Boolean" if isinstance(val, bool)
                             else ("sc:Float" if isinstance(val, (int, float)) else "sc:Text")),
                "source": {"fileSet": {"@id": fid}, "extract": {"column": col}},
            }
            for col, val in sample.items()
        ]
        record_sets.append({
            "@type": "cr:RecordSet",
            "@id": tname,
            "name": tname,
            "description": f"Normalized daily {tname} snapshots from RPCVitals.",
            "field": fields,
        })
    return {
        "@context": {
            "@language": "en",
            "@vocab": "https://schema.org/",
            "sc": "https://schema.org/",
            "cr": "http://mlcommons.org/croissant/",
            "conformsTo": "http://purl.org/dc/terms/conformsTo",
            "recordSet": "cr:recordSet",
            "field": "cr:field",
            "dataType": {"@id": "cr:dataType", "@type": "@vocab"},
            "source": "cr:source",
            "fileSet": "cr:fileSet",
            "extract": "cr:extract",
            "column": "cr:column",
            "includes": "cr:includes",
        },
        "@type": "sc:Dataset",
        "conformsTo": "http://mlcommons.org/croissant/1.0",
        "name": repo_id,
        "description": ("Daily Hive-partitioned Parquet snapshots of independent Web3 RPC latency, head-freshness, "
                        "real-workload (Deep Archive & eth_getLogs backfill), and normalized pricing benchmarks."),
        "url": "https://rpcvitals.com",
        "license": LICENSE_URL,
        "dateModified": snapshot_ts,
        "keywords": list(TAGS),
        "creator": {"@type": "sc:Organization", "name": "RPCVitals", "url": "https://rpcvitals.com"},
        "distribution": distribution,
        "recordSet": record_sets,
        **({"sourceChecksums": input_sha256} if input_sha256 else {}),
    }


def build_readme(repo_id: str, snapshot_ts: str, tables: dict[str, list[dict[str, Any]]]) -> str:
    tag_yaml = "\n".join(f"  - {t}" for t in TAGS)
    configs_yaml = "\n".join(
        f"  - config_name: {t}\n    data_files:\n      - split: train\n        path: data/{t}/year=*/month=*/day=*/*.parquet"
        for t in tables
    )
    return (
        f"---\nlicense: cc-by-4.0\npretty_name: RPCVitals Daily Web3 RPC Benchmarks\ntags:\n{tag_yaml}\n"
        f"configs:\n{configs_yaml}\n---\n\n"
        f"# {repo_id}\n\n"
        "Daily Hive-partitioned Parquet snapshots exported from [RPCVitals](https://rpcvitals.com) under **CC-BY-4.0**.\n\n"
        f"- Latest snapshot UTC: `{snapshot_ts}`\n"
        "- Methodology & neutrality constitution (`NR-01..NR-08`): https://rpcvitals.com/methodology/\n"
        "- Atomic citation API: https://rpcvitals.com/api/citable.json\n"
        "- Croissant metadata: `croissant.json`\n"
    )


def _input_checksums(api_v1_dir: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in API_V1_FILES:
        p = api_v1_dir / f"{name}.json"
        if p.is_file():
            out[f"{name}.json"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def export_dataset(api_v1_dir: pathlib.Path | None, out_dir: pathlib.Path, repo_id: str = "rpcvitals/benchmarks",
                   metadata_only: bool = False, *, base_url: str | None = None, timeout: float = 20.0,
                   retries: int = 3, retry_interval: float = 5.0) -> dict[str, Any]:
    if base_url:
        last_err: Exception | None = None
        for attempt in range(max(1, int(retries))):
            with tempfile.TemporaryDirectory(prefix="rpcvitals-api-fetch-") as td:
                fetched = fetch_api_v1_dir(base_url, pathlib.Path(td), timeout=timeout)
                try:
                    return export_dataset(fetched, out_dir, repo_id=repo_id, metadata_only=metadata_only)
                except ValueError as exc:
                    last_err = exc
                    if attempt + 1 < max(1, int(retries)):
                        time.sleep(max(0.0, float(retry_interval)))
        raise RuntimeError(f"batch consistency check failed after {retries} attempts: {last_err}") from last_err
    if api_v1_dir is None:
        raise RuntimeError("either api_v1_dir or base_url must be provided")
    snap, tables = extract_tables(api_v1_dir)
    if not tables.get("leaderboard") or not tables.get("probes"):
        raise RuntimeError(f"refusing to export empty snapshot (leaderboard={len(tables.get('leaderboard') or [])}, probes={len(tables.get('probes') or [])})")
    year, month, day = _partition_date(snap)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    if not metadata_only:
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError("pyarrow is required to write Parquet files (pip install pyarrow)") from exc
        for tname, rows in tables.items():
            if not rows:
                continue
            part_dir = out_dir / "data" / tname / f"year={year}" / f"month={month}" / f"day={day}"
            part_dir.mkdir(parents=True, exist_ok=True)
            dst = part_dir / "part-0000.parquet"
            pq.write_table(pa.Table.from_pylist(rows), dst, compression="zstd")
            written.append(dst.relative_to(out_dir).as_posix())

    checksums = _input_checksums(api_v1_dir)
    croissant = build_croissant(repo_id, snap, tables, input_sha256=checksums)
    (out_dir / "croissant.json").write_text(
        json.dumps(croissant, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
    )
    (out_dir / "README.md").write_text(build_readme(repo_id, snap, tables), encoding="utf-8")
    return {"snapshot_timestamp_utc": snap, "partition": f"year={year}/month={month}/day={day}",
            "row_counts": {k: len(v) for k, v in tables.items()}, "parquet_files": written,
            "input_sha256": checksums}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export RPCVitals snapshots to Hive-partitioned Parquet + Croissant 1.0.")
    ap.add_argument("--api-dir", default="dist/api/v1", help="Directory containing leaderboard/pricing/workloads/probes JSON.")
    ap.add_argument("--base-url", default="", help="Optional live site origin (e.g. https://rpcvitals.com) to fetch /api/v1/*.json.")
    ap.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout in seconds when using --base-url.")
    ap.add_argument("--out", required=True, help="Output directory for dataset tree.")
    ap.add_argument("--repo-id", default="rpcvitals/benchmarks", help="Public Hugging Face dataset repository ID.")
    ap.add_argument("--metadata-only", action="store_true", help="Write croissant.json and README.md without Parquet.")
    args = ap.parse_args(argv)
    try:
        summary = export_dataset(pathlib.Path(args.api_dir), pathlib.Path(args.out),
                                 repo_id=args.repo_id, metadata_only=args.metadata_only,
                                 base_url=args.base_url.strip() or None, timeout=args.timeout)
    except (RuntimeError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
