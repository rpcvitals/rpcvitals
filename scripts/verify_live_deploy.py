#!/usr/bin/env python3
"""Post-deploy live readback verifier for RPCVitals Cloudflare Pages deployments (pure stdlib).

Fetches the 6 core machine-readable endpoints and verifies:
  1. HTTP 200 and valid JSON / NDJSON syntax on every endpoint
  2. Non-empty payload content
  3. Exact batch consistency of ``snapshot_timestamp_utc`` across all JSON endpoints (and ``--expected-ts`` if given)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

USER_AGENT = "rpcvitals-deploy-verifier/1.0"
JSON_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("leaderboard", "/api/v1/leaderboard.json"),
    ("pricing", "/api/v1/pricing.json"),
    ("workloads", "/api/v1/workloads.json"),
    ("probes", "/api/v1/probes.json"),
    ("citable", "/api/citable.json"),
)
EVIDENCE_PATH = "/api/v1/evidence/latest.jsonl"


def _fetch(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"HTTP {status} for {url}")
            return resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"fetch failed for {url}: {exc}") from exc


def verify_once(base_url: str, *, expected_ts: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
    origin = base_url.rstrip("/")
    timestamps: dict[str, str] = {}
    checksums: dict[str, str] = {}
    counts: dict[str, int] = {}

    for key, rel in JSON_ENDPOINTS:
        raw = _fetch(origin + rel, timeout=timeout)
        checksums[rel] = hashlib.sha256(raw).hexdigest()[:16]
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON at {rel}: {exc}") from exc
        if not isinstance(doc, dict):
            raise ValueError(f"expected JSON object at {rel}")
        ts = str(doc.get("snapshot_timestamp_utc") or doc.get("asOf") or "").strip()
        if not ts:
            raise ValueError(f"missing snapshot_timestamp_utc at {rel}")
        timestamps[key] = ts
        if key == "leaderboard":
            rows = doc.get("providers") or []
            if not rows:
                raise ValueError("leaderboard.json has 0 providers")
            counts[key] = len(rows)
        elif key == "pricing":
            rows = doc.get("providers") or []
            if not rows:
                raise ValueError("pricing.json has 0 providers")
            counts[key] = len(rows)
        elif key == "probes":
            rows = doc.get("probes") or []
            if not rows:
                raise ValueError("probes.json has 0 probes")
            counts[key] = len(rows)
        elif key == "citable":
            stats = doc.get("stats") or []
            if not stats:
                raise ValueError("citable.json has 0 stats")
            counts[key] = len(stats)
        else:
            counts[key] = len(doc.get("real_workload") or {})

    ev_raw = _fetch(origin + EVIDENCE_PATH, timeout=timeout)
    checksums[EVIDENCE_PATH] = hashlib.sha256(ev_raw).hexdigest()[:16]
    lines = [ln for ln in ev_raw.decode("utf-8").splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f"empty NDJSON at {EVIDENCE_PATH}")
    for i, ln in enumerate(lines, 1):
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid NDJSON line {i} at {EVIDENCE_PATH}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"non-object NDJSON line {i} at {EVIDENCE_PATH}")
    counts["evidence_lines"] = len(lines)

    unique_ts = set(timestamps.values())
    if len(unique_ts) != 1:
        raise ValueError(f"snapshot_timestamp_mismatch across live APIs: {timestamps}")
    live_ts = next(iter(unique_ts))
    if expected_ts and live_ts != expected_ts:
        raise ValueError(f"live snapshot {live_ts!r} != expected {expected_ts!r}")

    return {
        "public_readback": "success",
        "snapshot_timestamp_utc": live_ts,
        "endpoints_verified": len(JSON_ENDPOINTS) + 1,
        "counts": counts,
        "checksums": checksums,
    }


def verify_live_deploy(
    base_url: str,
    *,
    expected_ts: str | None = None,
    retries: int = 3,
    interval: float = 5.0,
    timeout: float = 15.0,
) -> dict[str, Any]:
    last_err: Exception | None = None
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            res = verify_once(base_url, expected_ts=expected_ts, timeout=timeout)
            res["attempts"] = i + 1
            return res
        except (RuntimeError, ValueError) as exc:
            last_err = exc
            if i + 1 < attempts:
                time.sleep(max(0.0, float(interval)))
    raise RuntimeError(f"post-deploy readback failed after {attempts} attempts: {last_err}") from last_err


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify 6 core RPCVitals APIs share the same snapshot after Pages deploy.")
    ap.add_argument("--base-url", default="https://rpcvitals.com")
    ap.add_argument("--expected-ts", default="")
    ap.add_argument("--retries", type=int, default=6)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args(argv)
    try:
        out = verify_live_deploy(
            args.base_url,
            expected_ts=args.expected_ts.strip() or None,
            retries=args.retries,
            interval=args.interval,
            timeout=args.timeout,
        )
    except RuntimeError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
