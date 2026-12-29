#!/usr/bin/env python3
"""Offline tests for post-deploy 6-API readback verification and Parquet batch timestamp consistency."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _d in (ROOT / "scripts", ROOT / "site"):
    if str(_d) not in sys.path:
        sys.path.append(str(_d))

import build_site  # noqa: E402
import export_parquet_dataset as epd  # noqa: E402
import verify_live_deploy as vld  # noqa: E402


class _MockSiteServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, routes: dict[str, bytes]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.routes = routes
        self.hits = 0
        self.flip_after: int | None = None
        self.alt_routes: dict[str, bytes] = {}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        srv: _MockSiteServer = self.server  # type: ignore[assignment]
        srv.hits += 1
        table = srv.alt_routes if (srv.flip_after is not None and srv.hits > srv.flip_after) else srv.routes
        body = table.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _sample_routes(ts: str) -> dict[str, bytes]:
    return {
        "/api/v1/leaderboard.json": json.dumps({"snapshot_timestamp_utc": ts, "providers": [{"provider": "A"}]}).encode(),
        "/api/v1/pricing.json": json.dumps({"snapshot_timestamp_utc": ts, "providers": [{"provider": "A"}]}).encode(),
        "/api/v1/workloads.json": json.dumps({"snapshot_timestamp_utc": ts, "real_workload": {"deep_archive": {}}}).encode(),
        "/api/v1/probes.json": json.dumps({"snapshot_timestamp_utc": ts, "probes": [{"city": "Frankfurt"}]}).encode(),
        "/api/citable.json": json.dumps({"snapshot_timestamp_utc": ts, "asOf": ts, "stats": [{"slug": "s1"}]}).encode(),
        "/api/v1/evidence/latest.jsonl": (json.dumps({"kind": "latency", "provider": "A"}) + "\n").encode(),
    }


class TestVerifyLiveDeployAndParquetBatch(unittest.TestCase):
    def test_verify_live_deploy_all_six_apis_consistent(self) -> None:
        ts = "2026-12-28T12:00:00Z"
        srv = _MockSiteServer(_sample_routes(ts))
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            res = vld.verify_live_deploy(base, expected_ts=ts, retries=2, interval=0.01)
            self.assertEqual(res["public_readback"], "success")
            self.assertEqual(res["snapshot_timestamp_utc"], ts)
            self.assertEqual(res["endpoints_verified"], 6)
            self.assertEqual(res["counts"]["evidence_lines"], 1)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_verify_live_deploy_rejects_mismatched_timestamp(self) -> None:
        routes = _sample_routes("2026-12-28T12:00:00Z")
        routes["/api/v1/pricing.json"] = json.dumps(
            {"snapshot_timestamp_utc": "2026-12-27T00:00:00Z", "providers": [{"provider": "A"}]}
        ).encode()
        srv = _MockSiteServer(routes)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            with self.assertRaises(RuntimeError) as ctx:
                vld.verify_live_deploy(base, retries=1, interval=0.01)
            self.assertIn("snapshot_timestamp_mismatch", str(ctx.exception))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_verify_live_deploy_retries_until_cdn_converges(self) -> None:
        old_ts, new_ts = "2026-12-28T10:00:00Z", "2026-12-28T12:00:00Z"
        srv = _MockSiteServer(_sample_routes(old_ts))
        srv.alt_routes = _sample_routes(new_ts)
        srv.flip_after = 6  # First full pass serves old_ts; second pass serves new_ts.
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            res = vld.verify_live_deploy(base, expected_ts=new_ts, retries=3, interval=0.01)
            self.assertEqual(res["snapshot_timestamp_utc"], new_ts)
            self.assertGreaterEqual(res["attempts"], 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_parquet_exporter_rejects_mismatched_pricing_timestamp_and_missing_date(self) -> None:
        baseline = ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cfg = ROOT / "config" / "providers.example.json"
        with tempfile.TemporaryDirectory() as td:
            dist = pathlib.Path(td) / "dist"
            out_pq = pathlib.Path(td) / "pq"
            build_site.build_site(baseline, dist, cfg, generated_at_utc="2026-12-28T00:00:00Z")
            # Consistent batch succeeds and writes input_sha256 into croissant.json.
            summary = epd.export_dataset(dist / "api" / "v1", out_pq, metadata_only=True)
            self.assertEqual(len(summary["input_sha256"]), 4)
            croissant = json.loads((out_pq / "croissant.json").read_text(encoding="utf-8"))
            self.assertEqual(len(croissant.get("sourceChecksums") or {}), 4)

            # Mutating pricing.json snapshot_timestamp_utc MUST fail closed.
            pr_path = dist / "api" / "v1" / "pricing.json"
            pr = json.loads(pr_path.read_text(encoding="utf-8"))
            pr["snapshot_timestamp_utc"] = "2026-12-20T00:00:00Z"
            pr_path.write_text(json.dumps(pr), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                epd.extract_tables(dist / "api" / "v1")
            self.assertIn("snapshot_timestamp_mismatch", str(ctx.exception))

            # Missing timestamp in _partition_date MUST fail closed instead of defaulting to today.
            with self.assertRaises(ValueError):
                epd._partition_date("")


if __name__ == "__main__":
    unittest.main()
