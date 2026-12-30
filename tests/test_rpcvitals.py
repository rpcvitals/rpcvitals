"""Offline unit tests for rpcvitals collector and static AI-first site generator."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "collector"))
sys.path.insert(0, str(REPO_ROOT / "site"))

import build_site as site_gen  # noqa: E402
import leaderboard  # noqa: E402
import probe_lib as lib  # noqa: E402


class TestRpcVitals(unittest.TestCase):
    def test_probe_stats_detour_and_origin_pool(self) -> None:
        st = lib.summarize_samples([10.0, 20.0, 30.0, 40.0, 100.0])
        self.assertEqual(st["p50"], 30.0)
        self.assertEqual(st["p95"], 100.0)
        self.assertTrue(lib.detect_anycast_detour("Seoul", "SEA"))
        self.assertTrue(lib.detect_anycast_detour("Dubai", "MRS"))
        self.assertFalse(lib.detect_anycast_detour("Frankfurt", "FRA"))
        self.assertTrue(lib.detect_origin_pool_suspect(104.0, 328.0))
        self.assertFalse(lib.detect_origin_pool_suspect(186.0, 213.0))

    def test_validate_jsonrpc_payload_rejects_http200_errors(self) -> None:
        ok, err = lib.validate_jsonrpc_payload('{"jsonrpc":"2.0","id":1,"result":"0x1234"}')
        self.assertTrue(ok)
        self.assertIsNone(err)

        ok2, err2 = lib.validate_jsonrpc_payload(
            '{"jsonrpc":"2.0","id":1,"error":{"code":-32005,"message":"rate limited"}}'
        )
        self.assertFalse(ok2)
        self.assertEqual(err2, "jsonrpc_error:-32005")

        ok3, err3 = lib.validate_jsonrpc_payload("not-json")
        self.assertFalse(ok3)
        self.assertEqual(err3, "invalid_json")

    def test_config_driven_provider_loading(self) -> None:
        cfg = lib.load_provider_config(REPO_ROOT / "config" / "providers.example.json")
        locs = lib.get_probe_locations(cfg)
        self.assertEqual(len(locs), len(cfg["probe_regions"]))
        self.assertIn("Seoul", {x["city"] for x in locs})
        pub_eth = lib.get_providers_for_chain(cfg, chain="eth", tier="public")
        names = {n for n, _ in pub_eth}
        self.assertNotIn("Infura", names)
        self.assertIn("QuickNode", names)

    def test_freshness_rankings_and_diff(self) -> None:
        seen = {
            50: {"QuickNode": (100.0, 5.0)},
            51: {"QuickNode": (112.0, 5.0), "BlockVectra": (114.5, 17.0)},
        }
        ranked = lib.compute_freshness_rankings(seen, init_max_block=50, slot_timestamps={51: 108})
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["rankings"][1]["delta_ms"], 2500.0)

        base = {"cities": [{"continent": "AS", "city": "Singapore", "opt_fb_p50_ms": 193.0}]}
        cur = {"cities": [{"continent": "AS", "city": "Singapore", "opt_fb_p50_ms": 8.0}]}
        d = lib.diff_snapshots(base, cur, regression_pct=15.0)
        self.assertFalse(d["has_regression"])
        self.assertEqual(d["cities"][0]["speedup_x"], 24.12)

    def test_build_site_emits_all_ai_first_artifacts_and_safe_verify(self) -> None:
        baseline = REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cfg = REPO_ROOT / "config" / "providers.example.json"
        self.assertTrue(baseline.exists())
        with tempfile.TemporaryDirectory() as td:
            out_dir = pathlib.Path(td)
            lb = site_gen.build_site(baseline, out_dir, cfg)
            # Public ranking admits exactly the config's keyless production endpoints (endpoint_kind=product).
            products = {p["name"] for p in json.loads(cfg.read_text(encoding="utf-8"))["providers"]
                        if leaderboard.endpoint_kind(p) == "product"}
            self.assertTrue(products)
            self.assertEqual({r["provider"] for r in lb["providers"]}, products)
            # The hand-curated baseline has no live probe behind it, so it may never publish a global rank.
            self.assertEqual(lb["global_ranking"]["status"], "paused")
            self.assertEqual({(r["rank"], r["overall_score"]) for r in lb["providers"]}, {(None, None)})
            self.assertEqual(lb["tier"], "public")
            self.assertIn("Seoul", lb["methodology"]["hubs"])

            index_html = (out_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("application/ld+json", index_html)
            self.assertIn("data-cmd=", index_html)
            self.assertNotIn("onclick=\"copyCmd('", index_html)
            self.assertIn("Transparency Disclosure", index_html)

            llms = (out_dir / "llms.txt").read_text(encoding="utf-8")
            self.assertIn("/api/v1/leaderboard.json", llms)
            self.assertIn("/api/v1/leaderboard.md", llms)
            self.assertIn("Neutrality & Disclosure", llms)

            llms_full = (out_dir / "llms-full.txt").read_text(encoding="utf-8")
            self.assertIn("Reproducible Local Verification Commands", llms_full)

            api_json = json.loads((out_dir / "api" / "v1" / "leaderboard.json").read_text(encoding="utf-8"))
            self.assertEqual(api_json["schema_version"], 1)
            self.assertEqual(api_json["tier"], "public")

            api_md = (out_dir / "api" / "v1" / "leaderboard.md").read_text(encoding="utf-8")
            self.assertIn("| Rank | Provider |", api_md)
            self.assertIn("Seoul", api_md)

    def test_collector_cli_smoke(self) -> None:
        cli = str(REPO_ROOT / "collector" / "rpcvitals_probe.py")
        baseline = str(REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json")
        p1 = subprocess.run([sys.executable, cli, "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(p1.returncode, 0)
        self.assertIn("freshness-race", p1.stdout)

        p2 = subprocess.run([sys.executable, cli, "diff", baseline, baseline], capture_output=True, text=True, check=False)
        self.assertEqual(p2.returncode, 0)
        self.assertIn("PASS (No Regression)", p2.stdout)


if __name__ == "__main__":
    unittest.main()
