#!/usr/bin/env python3
"""Offline unit tests for packages/python-sdk (pure stdlib RPCVitalsClient + CLI)."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import pathlib
import sys
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packages" / "python-sdk" / "src"))

from rpcvitals import RPCVitalsClient, RPCVitalsError, canonical_compare_slug
from rpcvitals.cli import main as cli_main

FIXTURES: dict[str, dict] = {
    "/api/v1/leaderboard.json": {
        "schema_version": 1, "tier": "public",
        "providers": [
            {"rank": 1, "provider": "Alpha RPC", "slug": "alpha-rpc", "overall_score": 91.5,
             "global_hub_p50_ms": 18.2, "total_data_freshness_ms": 120.0},
            {"rank": 2, "provider": "Beta Node", "slug": "beta-node", "overall_score": 84.0,
             "global_hub_p50_ms": 29.4, "total_data_freshness_ms": 95.0},
        ],
    },
    "/api/v1/pricing.json": {
        "schema_version": 1, "verified_at": "2026-12-21",
        "providers": [
            {"provider": "Alpha RPC", "slug": "alpha-rpc", "has_paid_tier": True,
             "effective_usd_per_1m_mix": 2.0, "usd_per_1m_getlogs": 4.0},
            {"provider": "Beta Node", "slug": "beta-node", "has_paid_tier": True,
             "effective_usd_per_1m_mix": 12.0, "usd_per_1m_getlogs": 25.0},
            {"provider": "Community Free", "slug": "community-free", "has_paid_tier": False,
             "effective_usd_per_1m_mix": 0.0, "usd_per_1m_getlogs": 0.0},
        ],
    },
    "/api/v1/workloads.json": {"schema_version": 1, "real_workload": {}},
    "/api/v1/probes.json": {"schema_version": 1, "kind": "probes", "healthy": 1, "probes": []},
    "/api/citable.json": {
        "schema_version": 1, "kind": "citable", "count": 1,
        "stats": [{"slug": "rpc-standard-mix-cost", "headline": "Sample headline."}],
    },
    "/api/stat/rpc-standard-mix-cost.json": {
        "schema_version": 1, "slug": "rpc-standard-mix-cost",
        "headline": "Sample headline.", "cite": {"text": "RPCVitals (2026). Sample."},
    },
    "/api/v1/compare/alpha-rpc-vs-beta-node.json": {
        "schema_version": 1, "kind": "compare", "slug": "alpha-rpc-vs-beta-node",
        "answer_summary": "Alpha RPC costs $2/1M vs Beta Node $12/1M.",
    },
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = FIXTURES.get(self.path)
        if payload is None:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


class PythonSdkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_client_endpoints_and_recommend(self) -> None:
        self.assertEqual(canonical_compare_slug("Beta Node", "Alpha RPC"), "alpha-rpc-vs-beta-node")
        c = RPCVitalsClient(base_url=self.base_url)
        self.assertEqual(len(c.get_leaderboard()["providers"]), 2)
        self.assertEqual(c.get_probes()["healthy"], 1)
        self.assertEqual(c.get_citable()["count"], 1)
        self.assertEqual(c.get_stat("rpc-standard-mix-cost")["slug"], "rpc-standard-mix-cost")
        self.assertEqual(c.compare("Beta Node", "Alpha RPC")["slug"], "alpha-rpc-vs-beta-node")
        by_cost = c.recommend(goal="cost", paid_only=True)
        self.assertEqual([r["provider"] for r in by_cost], ["Alpha RPC", "Beta Node"])
        by_fresh = c.recommend(goal="freshness", paid_only=True)
        self.assertEqual(by_fresh[0]["provider"], "Beta Node")
        capped = c.recommend(goal="cost", paid_only=True, max_usd_per_1m=5.0)
        self.assertEqual([r["provider"] for r in capped], ["Alpha RPC"])
        with self.assertRaises(RPCVitalsError):
            c.get_stat("does-not-exist")

    def test_cli_commands(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--base-url", self.base_url, "stat", "rpc-standard-mix-cost"])
        self.assertEqual(rc, 0)
        self.assertIn("Sample headline.", buf.getvalue())
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli_main(["--base-url", self.base_url, "--json", "compare", "Beta Node", "Alpha RPC"])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["slug"], "alpha-rpc-vs-beta-node")


if __name__ == "__main__":
    unittest.main()
