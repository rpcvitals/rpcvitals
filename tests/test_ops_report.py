#!/usr/bin/env python3
"""Offline unit tests for scripts/ops_report.py."""

from __future__ import annotations

import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ops_report  # noqa: E402


class TestOpsReport(unittest.TestCase):
    def test_summarize_separates_noise_and_flags_alerts(self) -> None:
        rows = [
            {"day": "2026-12-25", "event": "pageview", "path": "/", "source_type": "direct", "source_host": "", "target": "", "country": "SG", "device": "desktop", "cnt": 20},
            {"day": "2026-12-25", "event": "agent_fetch", "path": "/llms.txt", "source_type": "direct", "source_host": "", "target": "bot_ai", "country": "US", "device": "bot", "cnt": 15},
            {"day": "2026-12-25", "event": "mcp_call", "path": "/mcp", "source_type": "direct", "source_host": "", "target": "get_rpc_pricing", "country": "US", "device": "agent", "cnt": 5},
            {"day": "2026-12-25", "event": "mcp_call", "path": "/mcp", "source_type": "referral", "source_host": "", "target": "nonexistent/method", "country": "SG", "device": "other", "cnt": 3},
        ]
        probes = {
            "probes": [
                {"city": "Frankfurt", "cloud": "EU-Cloud-Probe", "status": "online", "last_heartbeat_utc": "2026-12-25T07:00:04Z"},
                {"city": "Newark", "cloud": "GitHub-Actions-Azure", "status": "stale", "last_heartbeat_utc": "2026-12-20T00:57:51Z"},
            ]
        }
        lb = {"snapshot_timestamp_utc": "2026-12-25T07:00:04Z", "providers": [{"provider": "Alpha", "rank_status": "ranked"}]}
        pricing = {"providers": [{"provider": "Alpha", "has_paid_tier": True, "effective_usd_per_1m_mix": 1.38}]}

        out = ops_report.summarize_ops(rows, probes_doc=probes, leaderboard_doc=lb, pricing_doc=pricing)
        self.assertEqual(out["total_events"], 43)
        self.assertEqual(out["ai_bot_fetches"], 15)
        self.assertEqual(out["mcp"], {"valid": 5, "noise": 3})
        self.assertEqual(out["empty_host_referrals"], 3)
        self.assertEqual(out["product"]["online_hubs"], ["Frankfurt"])
        self.assertTrue(any("probe_coverage_low" in a for a in out["alerts"]))
        self.assertTrue(any("zero_organic_search" in a for a in out["alerts"]))
        self.assertTrue(any("empty_host_referrals" in a for a in out["alerts"]))
        md = ops_report.render_markdown(out)
        self.assertIn("Online Probes: `1/2`", md)
        self.assertIn("5` valid / `3` noise", md)


if __name__ == "__main__":
    unittest.main()
