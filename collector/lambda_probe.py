#!/usr/bin/env python3
"""Zero-dependency AWS Lambda handler for RPCVitals multi-region public RPC probing (Python 3.12 stdlib).

Runs one paced round of ``probe_daemon.run_round`` from the Lambda's AWS region using pure-stdlib TLS 1.3
Keep-Alive HTTP POST (no ``curl`` binary required). Invocations require a constant-time Bearer token check
against ``RPCVITALS_LAMBDA_TOKEN`` (fail-closed 403). All returned records pass NR-06 redaction.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent if (HERE.parent / "config").is_dir() else HERE
for p in (HERE, ROOT / "collector"):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

import probe_daemon as daemon  # noqa: E402
import probe_lib as lib  # noqa: E402


def _stdlib_bench(url: str, body: str, count: int, rpc_fn: daemon.RpcFn | None = None) -> dict[str, Any]:
    """Pure-stdlib Keep-Alive TLS 1.3 warm POST benchmark (1 warmup + ``count`` paced samples).

    Uses the exact same quantile helper (``lib.summarize_samples``) and strict all-warm-succeed
    semantics as ``lib.run_curl_h2_bench`` so local curl and Lambda measurements are directly comparable."""
    fn = rpc_fn or daemon._rpc_post
    try:
        req = json.loads(body)
        method, params = str(req["method"]), list(req.get("params") or [])
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "error": "invalid_request_body", "polluted": True}

    # Warmup request establishes TLS 1.3 + Keep-Alive socket (excluded from warm_ttfb).
    w_ok, _w_res, w_err, _w_ms = fn(url, method, params)
    times: list[float] = []
    http_codes: dict[str, int] = {}
    errors: dict[str, int] = {}
    total = max(2, int(count))
    for i in range(total):
        if i > 0:
            time.sleep(0.35)
        ok, _res, err, rtt_ms = fn(url, method, params)
        if ok:
            times.append(round(rtt_ms, 1))
            http_codes["200"] = http_codes.get("200", 0) + 1
        else:
            kind = str(err or "rpc_failed").split(":")[0][:40]
            errors[kind] = errors.get(kind, 0) + 1
            code = "429" if "429" in kind else "err"
            http_codes[code] = http_codes.get(code, 0) + 1
    success = len(times)
    polluted = success < total
    top_err = max(errors.items(), key=lambda kv: (kv[1], kv[0]))[0] if errors else (None if w_ok else w_err)
    return {
        "ok": (not polluted) and success > 0,
        "polluted": polluted,
        "jsonrpc_error": top_err if polluted else None,
        "error": top_err if polluted else None,
        "error_breakdown": dict(sorted(errors.items())),
        "http_codes": http_codes,
        "attempted_count": total,
        "success_count": success,
        "failure_count": total - success,
        "total_count": total,
        "success_rate": round(success / total, 4),
        "warmup_ok": bool(w_ok),
        "transport": "http_pool",
        "warm_ttfb": lib.summarize_samples(times),
    }


def _header(event: dict[str, Any], name: str) -> str:
    headers = event.get("headers") or {}
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v or "")
    return ""


def _authorized(event: dict[str, Any]) -> bool:
    expected = os.environ.get("RPCVITALS_LAMBDA_TOKEN", "").strip()
    if not expected:
        return False
    auth = _header(event, "authorization").strip()
    if not auth.lower().startswith("bearer "):
        return False
    provided = auth[7:].strip()
    return hmac.compare_digest(provided, expected)


def _response(status: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def handler(event: dict[str, Any], _context: Any = None, *,
            bench_fn: Any = None, race_fn: Any = None, rpc_fn: daemon.RpcFn | None = None) -> dict[str, Any]:
    if not _authorized(event or {}):
        return _response(403, {"ok": False, "error": "forbidden"})

    region_id = os.environ.get("REGION_ID", "").strip()
    if not region_id:
        return _response(500, {"ok": False, "error": "missing_region_id"})

    cfg_path = ROOT / "config" / "providers.example.json"
    wl_path = ROOT / "config" / "workloads.json"
    args = argparse.Namespace(
        region_id=region_id,
        cloud_provider=os.environ.get("CLOUD_PROVIDER", "AWS-Lambda"),
        asn=int(os.environ.get("PROBE_ASN", "16509") or "16509"),
        env=os.environ.get("RPCVITALS_ENV", daemon.DEFAULT_ENV),
        workloads=str(wl_path),
    )
    ctx = daemon.ProbeContext(lib.load_provider_config(cfg_path), args)
    samples = max(2, min(10, int(os.environ.get("SAMPLES", "3") or "3")))
    freshness = max(0.0, min(40.0, float(os.environ.get("FRESHNESS_SECS", "0") or "0")))
    all_chains = os.environ.get("ALL_CHAINS", "0").strip().lower() in ("1", "true", "yes")
    workload_every = 1 if os.environ.get("RUN_WORKLOAD", "0").strip().lower() in ("1", "true", "yes") else 0

    records = daemon.run_round(
        ctx, ["public"], 0, workload_every,
        samples=samples, freshness_secs=freshness, all_chains=all_chains,
        bench_fn=bench_fn or _stdlib_bench, race_fn=race_fn, rpc_fn=rpc_fn,
        ntp_fn=lambda: None,
    )
    return _response(200, {"ok": True, "region_id": region_id, "count": len(records), "records": records})
