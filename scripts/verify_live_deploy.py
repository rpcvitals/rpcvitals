#!/usr/bin/env python3
"""Two-layer post-deploy verifier for RPCVitals Cloudflare Pages deployments (pure stdlib).

Layer 1 (atomic deploy) targets the immutable ``--deploy-url`` when given, else ``--base-url``. All 6 core endpoints must
answer HTTP 200 with well-formed, non-hollow content from one snapshot and, with ``--dist``, match the local build
byte for byte (full SHA-256); any difference is reported as ``deploy_mismatch``.

Layer 2 (domain liveness) runs only when ``--deploy-url`` differs from ``--base-url``. The public domain must serve one
complete, unmixed batch on the same 6 endpoints: the new one (``converged``) or, briefly, the unexpired previous one
(``propagation_pending``). Only the final round may yield ``propagation_pending``; an earlier one never excuses a failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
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
ROW_KEYS = {"leaderboard": "providers", "pricing": "providers", "probes": "probes", "citable": "stats"}
MAX_BODY_BYTES = 25 * 1024 * 1024  # Cloudflare Pages' own per-file ceiling
# Slowest scheduled refresh (6h fallback cron) plus 1h slack: an older batch on the domain is an outage, not a cache.
MAX_PENDING_AGE_SECS = 7 * 3600.0
TRANSPORT_ERRORS = (http.client.IncompleteRead, http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError)


class DeployMismatch(ValueError):
    """Served bytes differ from the local build output."""


def _origin(url: str) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        if _origin(newurl) != _origin(req.full_url):
            raise urllib.error.URLError(f"cross-origin redirect refused (HTTP {code})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameOriginRedirect())


def _fetch(url: str, timeout: float = 15.0) -> bytes:
    """Bounded GET; every transport failure becomes a retryable RuntimeError naming the URL."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}, method="GET")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} for {url}")
            body = resp.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                raise RuntimeError(f"response exceeds {MAX_BODY_BYTES} bytes for {url}")
            if resp.length:  # a sized read() returns short data silently instead of raising IncompleteRead
                raise http.client.IncompleteRead(body, resp.length)
            return body
    except TRANSPORT_ERRORS as exc:
        raise RuntimeError(f"fetch failed for {url}: {type(exc).__name__}: {exc}") from exc


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _parse_object(raw: bytes, where: str) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except ValueError as exc:  # JSONDecodeError, UnicodeDecodeError, NaN / Infinity
        raise ValueError(f"invalid JSON at {where}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"expected JSON object at {where}")
    return doc


def _parse_utc(value: Any, where: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid UTC timestamp at {where}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _count_rows(key: str, doc: dict[str, Any], rel: str) -> int:
    if key in ROW_KEYS:
        rows = doc.get(ROW_KEYS[key])
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"{rel} has 0 {ROW_KEYS[key]}")
        return len(rows)
    workload, chains = doc.get("real_workload"), doc.get("multichain_matrix")
    sections = [s for part in (workload, chains) if isinstance(part, dict) for s in part.values() if isinstance(s, dict) and s]
    if not isinstance(workload, dict) or not sections:
        raise ValueError(f"{rel} is a hollow shell without measured workload or chain sections")
    return len(sections)


def _check_evidence(raw: bytes) -> tuple[int, dt.datetime]:
    """Validate every NDJSON record: (record count, newest record timestamp)."""
    lines = [ln for ln in raw.decode("utf-8").split("\n") if ln.strip()]
    if not lines:
        raise ValueError(f"empty NDJSON at {EVIDENCE_PATH}")
    stamps: list[dt.datetime] = []
    for i, line in enumerate(lines, 1):
        where = f"{EVIDENCE_PATH} line {i}"
        rec = _parse_object(line.encode("utf-8"), where)
        version, kind = rec.get("schema_version"), rec.get("kind")
        if type(version) is not int or version < 1 or not isinstance(kind, str) or not kind.strip() or not rec.get("ts_utc"):
            raise ValueError(f"evidence record without schema_version/kind/ts_utc at {where}")
        stamps.append(_parse_utc(rec["ts_utc"], where))
    return len(lines), max(stamps)


def _read_core(origin: str, timeout: float) -> tuple[str, dict[str, str], dict[str, int], dt.datetime]:
    """Fetch all 6 endpoints: (shared snapshot timestamp, full SHA-256 per path, row counts, newest evidence)."""
    stamps: dict[str, str] = {}
    checksums: dict[str, str] = {}
    counts: dict[str, int] = {}
    for key, rel in JSON_ENDPOINTS:
        raw = _fetch(origin + rel, timeout=timeout)
        doc = _parse_object(raw, rel)
        stamps[key] = str(doc.get("snapshot_timestamp_utc") or doc.get("asOf") or "").strip()
        if not stamps[key]:
            raise ValueError(f"missing snapshot_timestamp_utc at {rel}")
        counts[key] = _count_rows(key, doc, rel)
        checksums[rel] = hashlib.sha256(raw).hexdigest()
    if len(set(stamps.values())) != 1:
        raise ValueError(f"snapshot_timestamp_mismatch across live APIs: {stamps}")
    raw = _fetch(origin + EVIDENCE_PATH, timeout=timeout)
    checksums[EVIDENCE_PATH] = hashlib.sha256(raw).hexdigest()
    counts["evidence_lines"], newest = _check_evidence(raw)
    return stamps["leaderboard"], checksums, counts, newest


def dist_checksums(dist: str | pathlib.Path) -> dict[str, str]:
    paths = [rel for _, rel in JSON_ENDPOINTS] + [EVIDENCE_PATH]
    return {rel: hashlib.sha256((pathlib.Path(dist) / rel.lstrip("/")).read_bytes()).hexdigest() for rel in paths}


def verify_once(base_url: str, *, expected_ts: str | None = None, timeout: float = 15.0,
                expected_sha256: dict[str, str] | None = None) -> dict[str, Any]:
    """Layer 1: one full pass over the 6 endpoints of a single origin."""
    origin = base_url.rstrip("/")
    live_ts, checksums, counts, _ = _read_core(origin, timeout)
    if expected_ts and live_ts != expected_ts:
        raise ValueError(f"live snapshot {live_ts!r} != expected {expected_ts!r}")
    if diff := [rel for rel, digest in (expected_sha256 or {}).items() if checksums.get(rel) != digest]:
        raise DeployMismatch(f"deploy_mismatch: SHA-256 differs from dist for {', '.join(diff)}")
    return {"public_readback": "success", "target": origin, "snapshot_timestamp_utc": live_ts,
            "endpoints_verified": len(checksums), "dist_verified": bool(expected_sha256),
            "counts": counts, "checksums": checksums}


def verify_domain_once(base_url: str, deployed: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    """Layer 2: one pass over the public domain; raises unless it serves the new or the previous complete batch."""
    ts, checksums, _, newest = _read_core(base_url.rstrip("/"), timeout)
    state = {"domain_status": "converged", "domain_snapshot_timestamp_utc": ts}
    if checksums == deployed["checksums"]:  # all 6 paths, evidence included
        return state
    served, new = _parse_utc(ts, "domain"), _parse_utc(deployed["snapshot_timestamp_utc"], "deploy")
    if served >= new:
        raise ValueError(f"domain snapshot {ts} is not older than the deploy but its content differs")
    if newest > served:  # a snapshot is stamped with its newest observation, so later evidence is another batch
        raise ValueError(f"mixed batch: domain evidence is newer than its snapshot {ts}")
    if (age := (dt.datetime.now(dt.timezone.utc) - min(served, newest)).total_seconds()) > MAX_PENDING_AGE_SECS:
        raise ValueError(f"domain still serves an expired snapshot {ts} (oldest data age {age:.0f}s)")
    return {**state, "domain_status": "propagation_pending", "public_readback": "pending"}


def verify_live_deploy(base_url: str, *, expected_ts: str | None = None, retries: int = 3, interval: float = 5.0,
                       timeout: float = 15.0, dist: str | pathlib.Path | None = None,
                       deploy_url: str | None = None) -> dict[str, Any]:
    attempts, pause = max(1, int(retries)), max(0.0, float(interval))
    two_layers = bool(deploy_url) and _origin(str(deploy_url)) != _origin(base_url)
    expected = dist_checksums(dist) if dist else None
    result: dict[str, Any] = {}
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            result = {**verify_once(deploy_url or base_url, expected_ts=expected_ts, timeout=timeout,
                                    expected_sha256=expected), "attempts": i + 1}
            break
        except (*TRANSPORT_ERRORS, RuntimeError, ValueError) as exc:
            last_err = exc
            if two_layers and isinstance(exc, DeployMismatch):
                break  # an immutable deployment never changes: retrying cannot help
            if i + 1 < attempts:
                time.sleep(pause)
    if not result:
        raise RuntimeError(f"post-deploy readback failed after {i + 1} attempts: {last_err}") from last_err
    if not two_layers:
        return result

    for i in range(attempts):
        try:
            state = {**verify_domain_once(base_url, result, timeout=timeout), "domain_attempts": i + 1}
            last_err = None
            if state["domain_status"] == "converged":
                break
        except (*TRANSPORT_ERRORS, RuntimeError, ValueError) as exc:
            last_err = exc
        if i + 1 < attempts:
            time.sleep(pause)
    if last_err is not None:  # the final round decides: an earlier pending round never masks its failure
        raise RuntimeError(f"domain readback failed after {attempts} attempts: {last_err}") from last_err
    return {**result, **state}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify a Pages deploy (6 core APIs) and public domain convergence.")
    ap.add_argument("--base-url", default="https://rpcvitals.com")
    ap.add_argument("--deploy-url", default="", help="Immutable per-deployment URL; enables the domain layer.")
    ap.add_argument("--dist", default="", help="Local build output that was deployed; compared by full SHA-256.")
    ap.add_argument("--expected-ts", default="")
    ap.add_argument("--retries", type=int, default=6)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args(argv)
    try:
        out = verify_live_deploy(
            args.base_url, expected_ts=args.expected_ts.strip() or None, retries=args.retries, interval=args.interval,
            timeout=args.timeout, dist=args.dist.strip() or None, deploy_url=args.deploy_url.strip() or None)
    except (RuntimeError, OSError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
