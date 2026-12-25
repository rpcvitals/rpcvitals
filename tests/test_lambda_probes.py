#!/usr/bin/env python3
"""Offline unit tests for AWS Lambda probe handler, TLS 1.3 orchestrator, and honest hub-count labels."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for sub in ("collector", "site"):
    p = str(REPO_ROOT / sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import invoke_lambda_probes as invoker  # noqa: E402
import lambda_probe as lp  # noqa: E402
import leaderboard  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402


class TestLambdaProbeAndHonestLabels(unittest.TestCase):
    def test_lambda_handler_enforces_constant_time_bearer_auth(self) -> None:
        tok = "-".join(("test", "probe", "auth", "0001"))
        with mock.patch.dict(os.environ, {"RPCVITALS_LAMBDA_TOKEN": tok, "REGION_ID": "eu-fra"}, clear=False):
            r_missing = lp.handler({"headers": {}})
            self.assertEqual(r_missing["statusCode"], 403)
            r_wrong = lp.handler({"headers": {"Authorization": "Bearer " + "bad"}})
            self.assertEqual(r_wrong["statusCode"], 403)

            def fake_bench(_u: str, _b: str, count: int) -> dict:
                return {"ok": True, "warm_ttfb": {"p50": 18.5, "p95": 24.0, "max": 28.0, "count": count}, "http_codes": {"200": count}}

            r_ok = lp.handler(
                {"headers": {"authorization": "Bearer " + tok}},
                bench_fn=fake_bench,
            )
            self.assertEqual(r_ok["statusCode"], 200)
            body = json.loads(r_ok["body"])
            self.assertTrue(body["ok"])
            self.assertEqual(body["region_id"], "eu-fra")
            kinds = {rec["kind"] for rec in body["records"]}
            self.assertTrue({"heartbeat", "latency"} <= kinds)
            self.assertNotIn(tok, r_ok["body"])

    def test_invoker_skips_when_unconfigured_and_isolates_region_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sink = pathlib.Path(td)
            ok, fail = invoker.run_all({}, "tok", sink)
            self.assertEqual((ok, fail), (0, 0))

            def fake_invoke(rid: str, _url: str, _tok: str, _to: float):
                if rid == "sa-gru":
                    return rid, None, "http_504"
                return rid, [{"kind": "heartbeat", "region_id": rid, "ts_utc": "2026-12-19T17:00:00Z"}], None

            ok2, fail2 = invoker.run_all(
                {"eu-fra": "https://a.example/", "sa-gru": "https://b.example/"},
                "tok", sink, invoker=fake_invoke,
            )
            self.assertEqual((ok2, fail2), (1, 1))
            files = list(sink.glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertIn("eu-fra", files[0].name)

    def test_honest_hub_count_headers_for_1_4_and_8_hubs(self) -> None:
        cfg = leaderboard.load_config()
        base_doc = json.loads((REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json").read_text(encoding="utf-8"))
        full_lb = leaderboard.compute_leaderboard(base_doc, cfg=cfg)
        self.assertIn("8-Hub Avg / P50", rh.render_index_html(full_lb))
        self.assertIn("8-Hub Avg | 8-Hub P50", ai.render_leaderboard_md(full_lb))

        # 1 measured hub -> honest 1/8-Hub (Newark) P50, no fake "8-Hub" and no duplicated "19.7 / 19.7 ms"
        one_hub_doc = dict(base_doc, kind="aggregate_snapshot", collection_mode="probe_fleet_aggregate",
                           competitor_8hub_post_p50_ms={"Newark": {"dRPC": 19.7, "PublicNode": 39.5}})
        one_hub_doc["probes_status"] = [
            {"city": "Newark", "status": "online"},
            *[{"city": c, "status": "stale"} for c in ("Frankfurt", "San Jose", "Singapore", "Tokyo", "Seoul", "Sydney", "Sao Paulo")],
        ]
        one_lb = leaderboard.compute_leaderboard(one_hub_doc, cfg=cfg)
        one_html = rh.render_index_html(one_lb)
        self.assertIn("1/8-Hub (Newark) P50", one_html)
        self.assertIn("SINGLE-HUB", one_html)
        self.assertNotIn("19.7 / 19.7 ms", one_html)
        self.assertIn("1/8-Hub Avg | 1/8-Hub P50", ai.render_leaderboard_md(one_lb))

        # 4 measured hubs -> honest 4/8-Hub Avg / P50
        four_hub_doc = dict(one_hub_doc, competitor_8hub_post_p50_ms={
            c: {"dRPC": 20.0 + i, "PublicNode": 35.0 + i} for i, c in enumerate(("Frankfurt", "Newark", "Singapore", "Tokyo"))
        })
        four_lb = leaderboard.compute_leaderboard(four_hub_doc, cfg=cfg)
        self.assertIn("4/8-Hub Avg / P50", rh.render_index_html(four_lb))
        self.assertIn("4/8-Hub Avg | 4/8-Hub P50", ai.render_leaderboard_md(four_lb))

        # 0 measured hubs -> never mislabel as "8-Hub Avg / P50"
        zero_hub_doc = dict(one_hub_doc, competitor_8hub_post_p50_ms={})
        zero_lb = leaderboard.compute_leaderboard(zero_hub_doc, cfg=cfg)
        zero_html = rh.render_index_html(zero_lb)
        self.assertNotIn("8-Hub Avg / P50", zero_html)
        self.assertIn("Latency P50", zero_html)
        self.assertNotIn("8-Hub Avg | 8-Hub P50", ai.render_leaderboard_md(zero_lb))


if __name__ == "__main__":
    unittest.main()
