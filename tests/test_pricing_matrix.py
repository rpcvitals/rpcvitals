#!/usr/bin/env python3
"""Tests for the 15-method vertical RPC pricing matrix, neutral math boundaries, and gzip budget."""

from __future__ import annotations

import gzip
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site"))

import build_site  # noqa: E402
import leaderboard  # noqa: E402
import pricing_model  # noqa: E402


class PricingMatrixTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = leaderboard.load_config()
        cls.wl = leaderboard.load_workloads()
        cls.pricing = pricing_model.compute_pricing_catalog({"snapshot_timestamp_utc": "2026-12-21T00:00:00Z"}, cls.cfg, cls.wl)
        cls.mm = cls.pricing["method_matrix"]

    def test_15_methods_and_5_groups_from_ssot(self) -> None:
        self.assertEqual(len(self.mm["groups"]), 5)
        self.assertEqual(len(self.mm["methods"]), 15)
        ids = {m["id"] for m in self.mm["methods"]}
        for expected in (
            "eth_blockNumber", "eth_getBalance", "eth_getTransactionReceipt",
            "eth_getBlockByNumber", "eth_getLogs", "eth_getBlockReceipts",
            "eth_call", "eth_estimateGas", "eth_sendRawTransaction",
            "eth_call_archive", "eth_getLogs_archive",
            "debug_traceTransaction", "trace_block", "eth_simulateV1", "eth_subscribe",
        ):
            self.assertIn(expected, ids)

    def test_spread_and_lowest_paid_math_accuracy(self) -> None:
        by_id = {m["id"]: m for m in self.mm["methods"]}
        # eth_getBlockReceipts: BlockVectra $1.00 vs Infura $110.00 -> 110x spread
        br = by_id["eth_getBlockReceipts"]
        self.assertAlmostEqual(br["lowest_paid_usd"], 1.0, places=4)
        self.assertAlmostEqual(br["highest_paid_usd"], 110.0, places=4)
        self.assertAlmostEqual(br["spread_x"], 110.0, places=1)
        lo_br = [c["key"] for c in br["cells"] if c["is_lowest_paid"]]
        self.assertEqual(lo_br, ["blockvectra"])

        # debug_traceTransaction: dRPC $6.00 lowest paid vs Infura $110.00
        dt = by_id["debug_traceTransaction"]
        self.assertAlmostEqual(dt["lowest_paid_usd"], 6.0, places=4)
        self.assertAlmostEqual(dt["highest_paid_usd"], 110.0, places=4)
        lo_dt = [c["key"] for c in dt["cells"] if c["is_lowest_paid"]]
        self.assertEqual(lo_dt, ["drpc"])

        # trace_block: Alchemy is verified at 20 CU ($9.00/1M), dRPC lowest paid ($6.00/1M)
        tb = by_id["trace_block"]
        al_tb = next(c for c in tb["cells"] if c["key"] == "alchemy")
        self.assertEqual(al_tb["units"], 20.0)
        self.assertAlmostEqual(al_tb["usd_per_1m"], 9.0, places=4)
        self.assertEqual([c["key"] for c in tb["cells"] if c["is_lowest_paid"]], ["drpc"])

        # Infura eth_subscribe is per-event, not compared as per-1M fixed request USD
        ws_inf = next(c for c in by_id["eth_subscribe"]["cells"] if c["key"] == "infura")
        self.assertIsNone(ws_inf["usd_per_1m"])
        self.assertEqual(ws_inf["status_note"], "50 cr/evt")
        self.assertFalse(ws_inf["is_high_mult"])

        # Lowest paid cells are never flagged as high-cost (.hi)
        for m in self.mm["methods"]:
            for c in m["cells"]:
                if c["is_lowest_paid"]:
                    self.assertFalse(c["is_high_mult"], f"{m['id']}/{c['key']} flagged both lowest and high")

    def test_single_paid_price_boundary_has_no_lowest_contradiction(self) -> None:
        rows = [
            {"provider": "Alpha", "slug": "alpha", "pricing_key": "alpha", "has_paid_tier": True,
             "usd_per_1m_cu": 0.1, "billing_unit": "CU", "verified": True, "method_units": {"m1": 10, "eth_blockNumber": 1}},
            {"provider": "Beta", "slug": "beta", "pricing_key": "beta", "has_paid_tier": True,
             "usd_per_1m_cu": None, "billing_unit": "TU", "verified": False, "method_units": {"m1": 20, "eth_blockNumber": 1}},
        ]
        pc = {"method_groups": [{"id": "g", "label": "G"}], "method_catalog": [{"id": "m1", "label": "m1", "group": "g"}]}
        mm = pricing_model.compute_method_matrix(rows, pc)
        m1 = mm["methods"][0]
        self.assertIsNone(m1["lowest_paid_usd"])
        self.assertIsNone(m1["spread_x"])
        self.assertEqual([c for c in m1["cells"] if c["is_lowest_paid"]], [])
        self.assertEqual([c for c in m1["cells"] if c["is_high_mult"]], [])

    def test_quote_only_and_public_only_isolation(self) -> None:
        by_id = {m["id"]: m for m in self.mm["methods"]}
        for m in self.mm["methods"]:
            by_k = {c["key"]: c for c in m["cells"]}
            t = by_k["tenderly"]
            self.assertIsNone(t["usd_per_1m"], "Quote-only provider must never have fabricated USD rate")
            self.assertFalse(t["is_lowest_paid"])
            p = by_k["publicnode"]
            self.assertFalse(p["has_paid_tier"])
            self.assertIsNone(p["mult_vs_base"])
            self.assertFalse(p["is_lowest_paid"])
            self.assertFalse(p["is_high_mult"])
        # Tenderly preserves published TU weights without fabricating USD; eth_simulateV1 is marked as provider-specific
        sim_t = next(c for c in by_id["eth_simulateV1"]["cells"] if c["key"] == "tenderly")
        self.assertIsNone(sim_t["units"])
        self.assertEqual(sim_t["status_note"], "400 TU*")
        self.assertFalse(sim_t["is_high_mult"])
        # max_multiplier only comes from verified=True commercial providers
        self.assertEqual(self.mm["max_multiplier"]["provider"], "BlockVectra")
        self.assertEqual(self.mm["max_multiplier"]["mult_vs_base"], 100.0)

    def test_rendered_html_gzip_budget_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td)
            build_site.build_site(ROOT / "data/baselines/2026-12-18-baseline-v1.json", out, build_site.DEFAULT_CONFIG_PATH)
            p_html = (out / "pricing/index.html").read_bytes()
            h_html = (out / "index.html").read_bytes()
            p_gz = len(gzip.compress(p_html, 9))
            h_gz = len(gzip.compress(h_html, 9))
            self.assertLessEqual(p_gz, 28 * 1024, f"/pricing/index.html gzip {p_gz} > 28672")
            self.assertLessEqual(h_gz, 28 * 1024, f"/index.html gzip {h_gz} > 28672")
            txt = p_html.decode("utf-8")
            self.assertIn("id='method-matrix'", txt)
            self.assertIn("tbl-wrap pm-scroll", txt)
            self.assertIn("<colgroup>", txt)
            self.assertIn("table-layout:fixed", txt)
            self.assertIn("data-mode='units'", txt)
            for mid in ("eth_getBlockReceipts", "debug_traceTransaction", "eth_simulateV1", "eth_sendRawTransaction"):
                self.assertIn(mid, txt)
            p_json = json.loads((out / "api/v1/pricing.json").read_text(encoding="utf-8"))
            self.assertEqual(len(p_json["method_matrix"]["methods"]), 15)
            p_md = (out / "api/v1/pricing.md").read_text(encoding="utf-8")
            self.assertIn("## 2. Per-Method Pricing Matrix", p_md)
            self.assertIn("debug_traceTransaction", p_md)

    def test_node_mcp_pricing_method_filter(self) -> None:
        script = (
            "import { buildPricingResult } from './packages/cli-mcp/bin/rpcvitals-pricing.mjs';"
            "import fs from 'node:fs';"
            "const doc = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));"
            "const r1 = buildPricingResult(doc, 'https://rpcvitals.com/api/v1/pricing.json', { method: 'debug_traceTransaction' });"
            "if (!r1.selected_method || r1.selected_method.id !== 'debug_traceTransaction') process.exit(2);"
            "if (r1.selected_method.lowest_paid_providers[0] !== 'dRPC') process.exit(3);"
            "const r2 = buildPricingResult(doc, 'https://rpcvitals.com/api/v1/pricing.json', { group: 'block_logs' });"
            "if (!r2.method_matrix_summary || r2.method_matrix_summary.length !== 3) process.exit(4);"
            "console.log('OK');"
        )
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "pricing.json"
            p.write_text(json.dumps(self.pricing), encoding="utf-8")
            res = subprocess.run(["node", "--input-type=module", "-e", script, str(p)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            self.assertIn("OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
