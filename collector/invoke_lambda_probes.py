#!/usr/bin/env python3
"""Concurrently invoke deployed AWS Lambda probe Function URLs over TLS 1.3 and write JSONL into --sink-dir.

Reads ``RPCVITALS_LAMBDA_URLS`` (JSON object ``{"eu-fra": "https://...", ...}``) and ``RPCVITALS_LAMBDA_TOKEN``
from the environment. Exits 0 cleanly when unconfigured so forks and single-vantage fallback runs keep working.
Never prints tokens or raw URLs containing credentials (NR-06).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import pathlib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.append(str(SCRIPT_DIR))

import probe_daemon as daemon  # noqa: E402


MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _tls13_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def region_violation(region_id: str, records: list[Any]) -> str | None:
    """Why ``records`` cannot be published as ``region_id``, or ``None``. One foreign record rejects the whole response:
    a function that answers for another region would otherwise count as an extra independent vantage point."""
    if any(not isinstance(rec, dict) for rec in records):
        return "malformed_record"
    return None if all(rec.get("region_id") == region_id for rec in records) else "region_mismatch"


def invoke_one(region_id: str, url: str, token: str, timeout: float = 65.0,
               ctx: ssl.SSLContext | None = None) -> tuple[str, list[dict[str, Any]] | None, str | None]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return region_id, None, "non_https_url_rejected"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "rpcvitals-orchestrator/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx or _tls13_ctx()) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return region_id, None, "response_too_large"
            payload = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return region_id, None, f"http_{exc.code}"
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        return region_id, None, f"{type(exc).__name__}"
    if not isinstance(payload, dict) or not payload.get("ok") or not isinstance(payload.get("records"), list):
        return region_id, None, "invalid_payload"
    if payload.get("region_id") != region_id:
        return region_id, None, "region_mismatch"
    if violation := region_violation(region_id, payload["records"]):
        return region_id, None, violation
    return region_id, payload["records"], None


def run_all(urls: dict[str, str], token: str, sink_dir: pathlib.Path, *, timeout: float = 65.0,
            invoker: Any = None) -> tuple[int, int]:
    if not urls:
        print("[skip] RPCVITALS_LAMBDA_URLS not configured; continuing with local probe only")
        return 0, 0
    if not token:
        print("[warn] RPCVITALS_LAMBDA_TOKEN missing; skipping remote Lambda probes", file=sys.stderr)
        return 0, len(urls)

    fn = invoker or invoke_one
    ts = time.time()
    ok_count = fail_count = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(urls))) as pool:
        fut_to_rid = {pool.submit(fn, rid, url, token, timeout): rid for rid, url in sorted(urls.items())}
        for fut in concurrent.futures.as_completed(fut_to_rid):
            rid = fut_to_rid[fut]  # the configured target, never a region name echoed by the response
            try:
                _echoed, records, err = fut.result()
            except Exception as exc:  # noqa: BLE001 — isolate any single-region failure
                records, err = None, type(exc).__name__
            err = err or region_violation(rid, records or [])
            if err or not records:
                fail_count += 1
                print(f"[warn] lambda region={rid} failed: {err or 'empty_records'}", file=sys.stderr)
                continue
            out = daemon.write_jsonl_atomic(sink_dir / daemon.sink_file_name(rid, ts, 0), records)
            ok_count += 1
            print(f"[ok] lambda region={rid} records={len(records)} file={out.name}")
    return ok_count, fail_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Invoke remote AWS Lambda RPCVitals probes over TLS 1.3.")
    parser.add_argument("--sink-dir", required=True, help="Directory to write redacted probe .jsonl files.")
    parser.add_argument("--timeout", type=float, default=65.0)
    parser.add_argument("--allow-all-failed", action="store_true",
                        help="Return exit code 0 even when all configured remote probes fail.")
    args = parser.parse_args(argv)

    raw_urls = os.environ.get("RPCVITALS_LAMBDA_URLS", "").strip()
    if not raw_urls:
        print("[skip] RPCVITALS_LAMBDA_URLS not configured; continuing with local probe only")
        return 0
    try:
        parsed = json.loads(raw_urls)
        if not isinstance(parsed, dict):
            raise ValueError("expected JSON object")
        urls = {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip() and str(v).strip()}
    except ValueError as exc:
        print(f"[warn] invalid RPCVITALS_LAMBDA_URLS JSON ({type(exc).__name__}); skipping", file=sys.stderr)
        return 0

    token = os.environ.get("RPCVITALS_LAMBDA_TOKEN", "").strip()
    ok_count, fail_count = run_all(urls, token, pathlib.Path(args.sink_dir), timeout=args.timeout)
    print(f"[summary] remote lambda probes: ok={ok_count} failed={fail_count}")
    if urls and ok_count == 0 and fail_count > 0:
        print("[error] all remote lambda probes failed", file=sys.stderr)
        return 0 if args.allow_all_failed else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
