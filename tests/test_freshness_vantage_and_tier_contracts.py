#!/usr/bin/env python3
"""Regression tests for freshness vantage labeling, UI credibility, workload/ASN/trend, and paid-tier isolation."""

from __future__ import annotations

import argparse
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "collector"))
sys.path.insert(0, str(REPO_ROOT / "aggregator"))

import assets  # noqa: E402
import charts  # noqa: E402
import leaderboard  # noqa: E402
import probe_daemon as daemon  # noqa: E402
import probe_lib as lib  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import render_seo_pages as seo  # noqa: E402
import run_aggregator as agg  # noqa: E402


def _sample_lb(tier: str = "public", region_id: str | None = "na-ewr") -> dict:
    cfg = leaderboard.load_config()
    doc = {
        "schema_version": 1,
        "kind": "aggregate_snapshot",
        "tier": tier,
        "timestamp_utc": "2026-12-20T00:58:36Z",
        "window_hours": 24.0,
        "competitor_8hub_post_p50_ms": {"N. Virginia": {"BlockVectra": 42.0, "dRPC": 21.0}},
        "post_p50_ms": {"na_vantage": {"BlockVectra": {"eth_blockNumber": 42.0}, "dRPC": {"eth_blockNumber": 21.0}}},
        "freshness_race_eu": {
            "eth_mainnet_samples": [{
                "block": 26665854,
                "leader": "dRPC",
                "deltas_ms": {"BlockVectra": 120.0, "dRPC": 0.0},
                **({"region_id": region_id} if region_id else {}),
            }]
        },
        "real_workload": {
            "BlockVectra": {
                "deep_archive": {"samples": 3, "success_rate": 1.0, "p50_ms": 80.0},
                "getlogs_1000": {"samples": 3, "success_rate": 1.0, "p50_ms": 95.0, "block_span": 500, "est_1m_backfill_secs": 190.0},
            },
            "dRPC": {
                "deep_archive": {"samples": 3, "success_rate": 0.0, "p50_ms": None},
                "getlogs_1000": {"samples": 3, "success_rate": 0.0, "p50_ms": None},
            },
        },
        "multichain_matrix": {"eth": {"BlockVectra": 42.0, "dRPC": 21.0}, "base": {"BlockVectra": 35.0, "dRPC": 25.0}},
        "reliability_24h": {
            "BlockVectra": {"samples": 20, "success_rate": 1.0, "error_rate": 0.0, "jitter_p99_p50": 1.4},
            "dRPC": {"samples": 20, "success_rate": 1.0, "error_rate": 0.0, "jitter_p99_p50": 1.3},
        },
        "probes_status": [
            {"region_id": "na-ewr", "city": "N. Virginia", "country": "US", "cloud_provider": "GitHub-Actions-Azure", "asn": None, "status": "online"},
        ],
        "trend_7d": {"chain": "eth", "days": ["2026-12-19", "2026-12-20"], "p50_ms": {"BlockVectra": [45.0, 42.0], "dRPC": [23.0, 21.0]}},
    }
    return leaderboard.compute_leaderboard(doc, cfg=cfg)


class TestIssue21Fixes(unittest.TestCase):
    def test_vantage_label_uses_real_region_and_falls_back_for_legacy(self) -> None:
        lb = _sample_lb(region_id="na-ewr")
        self.assertEqual(ai.freshness_vantage_label(lb), "N. Virginia (na-ewr) Vantage")
        idx = rh.render_index_html(lb)
        self.assertIn("N. Virginia (na-ewr) Vantage", idx)
        self.assertNotIn("Live Head Freshness Race (EU Vantage", idx)
        md = ai.render_leaderboard_md(lb)
        self.assertIn("N. Virginia (na-ewr) Vantage", md)

        legacy = _sample_lb(region_id=None)
        self.assertEqual(ai.freshness_vantage_label(legacy), "EU Vantage")

    def test_public_efficiency_ten_pct_weight_consistent_across_surfaces(self) -> None:
        lb = _sample_lb(tier="public")
        idx = rh.render_index_html(lb)
        self.assertIn("Efficiency &amp; Value (10%)", idx)
        self.assertNotIn("Efficiency &amp; Value (0%)", idx)

        prov_html = seo.render_provider_detail_html(lb, "blockvectra")
        self.assertIn("Efficiency &amp; Value", prov_html)

        cmp_html = rh.render_compare_html(lb, lb["providers"][0], lb["providers"][1])
        self.assertIn("Efficiency &amp; Value (10%)", cmp_html)

        llms = ai.render_llms_txt(lb)
        self.assertIn("Efficiency & Value 10%", llms)

    def test_llms_and_markdown_format_window_without_python_dict_repr(self) -> None:
        lb = _sample_lb()
        self.assertEqual(lb["measurement_window"], {"window_hours": 24.0})
        llms = ai.render_llms_txt(lb)
        md = ai.render_leaderboard_md(lb)
        self.assertIn("24h rolling", llms)
        self.assertIn("24h rolling", md)
        self.assertNotIn("{'window_hours'", llms)
        self.assertNotIn("{'window_hours'", md)

    def test_sample_n_scope_and_indefinite_article_in_chain_faq(self) -> None:
        lb = _sample_lb()
        self.assertIn("sample_n_definition", lb["methodology"])
        idx = rh.render_index_html(lb)
        self.assertIn(f"<dt>Sample N</dt><dd>1 / {len(leaderboard.load_config()['probe_regions'])} hubs</dd>", idx)

        eth_html = seo.render_chain_detail_html(lb, "eth")
        self.assertIn("How can I test an Ethereum endpoint myself?", eth_html)
        self.assertNotIn("How can I test a Ethereum endpoint myself?", eth_html)

        base_html = seo.render_chain_detail_html(lb, "base")
        self.assertIn("How can I test a Base endpoint myself?", base_html)

    def test_dual_viewport_ux_clear_button_mask_meta_and_mobile_svg_min_width(self) -> None:
        lb = _sample_lb()
        idx = rh.render_index_html(lb)
        self.assertIn('class="cb-clear"', idx)
        self.assertIn("above-footer", assets.SITE_CSS)
        self.assertIn("mask-image:linear-gradient", assets.SITE_CSS)
        self.assertIn(".primary-nav.at-end", assets.SITE_CSS)
        self.assertIn("min-width:620px", assets.SITE_CSS)

        cmp_html = rh.render_compare_html(lb, lb["providers"][0], lb["providers"][1])
        self.assertIn('class="meta-item"', cmp_html)
        self.assertNotIn("Tier: public &middot;", cmp_html)

        status_html = rh.render_status_html(lb)
        self.assertIn('class="meta-item"', status_html)

    def test_stewardship_disclosure_and_equal_weight_provider_links(self) -> None:
        cfg = leaderboard.load_config()
        self.assertEqual(len(cfg["providers"]), 8)
        for p in cfg["providers"]:
            self.assertTrue(str(p.get("docs_url") or "").startswith("https://"), p["name"])
            self.assertTrue(str(p.get("pricing_url") or "").startswith("https://"), p["name"])

        lb = _sample_lb()
        idx = rh.render_index_html(lb)
        meth = seo.render_methodology_html(lb)
        provs = rh.render_providers_index_html(lb)
        llms = ai.render_llms_txt(lb)

        for out in (idx, meth, provs, llms):
            self.assertNotIn("sponsorship", out.lower())
        for out in (idx, meth, llms):
            self.assertIn("BlockVectra team", out)
        self.assertIn("pricing-link", idx)
        self.assertIn("pricing-link", provs)


class TestIssue22Fixes(unittest.TestCase):
    def test_getlogs_ladder_fallback_and_honest_aggregator_span(self) -> None:
        cfg = lib.load_provider_config(REPO_ROOT / "config" / "providers.example.json")
        args = argparse.Namespace(
            region_id="na-ewr", cloud_provider="test", asn=0, env="rpcvitals-prod",
            workloads=str(REPO_ROOT / "config" / "workloads.json"),
        )
        ctx = daemon.ProbeContext(cfg, args)

        def fake_rpc(_url: str, method: str, params: list) -> tuple[bool, object, str | None, float]:
            if method == "eth_getLogs":
                f = params[0]
                span = int(f["toBlock"], 16) - int(f["fromBlock"], 16) + 1
                if span > 100:
                    return False, None, "range_too_large", 20.0
                return True, [{}] * ctx.getlogs_expected_counts.get(span, 0), None, 50.0
            return True, ctx.archive_probe["expected"], None, 40.0

        recs = daemon.probe_workload(ctx, "public", [("Alpha", "https://alpha.example.com")], 1700000000.0, fake_rpc)
        by_wl = {r["workload"]: r for r in recs}
        self.assertTrue(by_wl["deep_archive"]["ok"])
        self.assertIsInstance(by_wl["deep_archive"]["oldest_block"], int)
        self.assertTrue(by_wl["getlogs_1000"]["ok"])
        self.assertEqual(by_wl["getlogs_1000"]["block_span"], 100)
        self.assertGreater(by_wl["getlogs_1000"]["est_1m_backfill_secs"], 0)

        # Aggregator must not report block_span when all samples fail
        failed_rows = [{
            "provider": "Beta", "workload": "getlogs_1000", "ok": 0, "latency_ms": 100.0,
            "block_span": 1000, "est_1m_backfill_secs": None, "oldest_block": None,
        }]
        out = agg.aggregate_workload(failed_rows)
        self.assertNotIn("block_span", out["Beta"]["getlogs_1000"])

    def test_trend_7d_svg_and_oldest_block_populated(self) -> None:
        lb = _sample_lb()
        self.assertIsInstance(lb["real_workload"]["deep_archive"]["BlockVectra"]["oldest_block"], int)
        self.assertIsNone(lb["real_workload"]["deep_archive"]["dRPC"].get("oldest_block"))

        svg_multi = charts.render_trend_7d_svg(lb["trend_7d"])
        self.assertIn("<svg", svg_multi)
        self.assertIn("polyline", svg_multi)
        self.assertNotIn("style=", svg_multi)

        svg_single = charts.render_trend_7d_svg({"chain": "eth", "days": ["2026-12-20"], "p50_ms": {"dRPC": [21.0]}})
        self.assertIn("day 1/7", svg_single)

    @unittest.skipUnless((REPO_ROOT / ".github" / "workflows" / "live-refresh.yml").is_file(),
                         "workflow not present in workflow-less export")
    def test_live_refresh_workflow_has_conditional_paid_probe_step(self) -> None:
        wf = (REPO_ROOT / ".github" / "workflows" / "live-refresh.yml").read_text(encoding="utf-8")
        self.assertIn("RPCVITALS_PAID_ALCHEMY_ETH", wf)
        self.assertIn("--tier paid", wf)
        self.assertNotIn("upload-artifact", wf)


if __name__ == "__main__":
    unittest.main()
