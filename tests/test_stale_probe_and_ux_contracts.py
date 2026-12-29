#!/usr/bin/env python3
"""Regression tests for stale probe status, snapshot vs build timestamps, live hub count,
freshness race re-zeroing, real-workload grammar, SWR <= 300s, mutually exclusive 6-dim
popovers, and 404 topbar probe count."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT / "site", REPO_ROOT / "aggregator", REPO_ROOT / "collector"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import assets  # noqa: E402
import build_site  # noqa: E402
import leaderboard  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import render_seo_pages as seo  # noqa: E402

HUBS = ["Newark", "Frankfurt", "London", "Amsterdam", "Singapore", "Tokyo", "Sydney", "Sao Paulo"]


def _cfg() -> dict:
    return {
        "probe_regions": [{"id": f"r{i}", "city": c, "country": "US", "continent": "NA"} for i, c in enumerate(HUBS)],
        "providers": [
            {"name": "Alpha RPC", "slug": "alpha", "public_eth_url": "https://alpha.example.invalid/rpc"},
            {"name": "Bravo RPC", "slug": "bravo", "public_eth_url": "https://bravo.example.invalid/rpc"},
            {"name": "Demo Node", "slug": "demo", "endpoint_kind": "demo", "public_eth_url": "https://demo.example.invalid/rpc"},
        ],
    }


def _snap(*, hb_utc: str = "2026-12-20T00:57:51Z", build_utc: str = "2026-12-20T07:48:28Z",
          obs_utc: str = "2026-12-20T00:57:51Z", stale_secs: float = 43200.0) -> dict:
    return {
        "kind": "aggregate_snapshot",
        "tier": "public",
        "timestamp_utc": obs_utc,
        "observed_at": obs_utc,
        "build_timestamp_utc": build_utc,
        "probe_stale_secs": stale_secs,
        "window_hours": 24,
        "competitor_8hub_post_p50_ms": {"Newark": {"Alpha RPC": 22.0, "Bravo RPC": 35.0, "Demo Node": 12.0}},
        "freshness_race_eu": {
            "eth_mainnet_samples": [
                {"block": 26665841, "leader": "Demo Node", "deltas_ms": {"Demo Node": 0.0, "Alpha RPC": 10.4, "Bravo RPC": 35.9}},
                {"block": 26665842, "leader": "Demo Node", "deltas_ms": {"Demo Node": 0.0}},
            ]
        },
        "real_workload": {
            "Alpha RPC": {"deep_archive": {"samples": 2, "success_rate": 1.0, "p50_ms": 40.0},
                          "getlogs_1000": {"samples": 2, "success_rate": 0.0, "p50_ms": None}},
            "Bravo RPC": {"deep_archive": {"samples": 2, "success_rate": 0.0, "p50_ms": None}},
        },
        "probes_status": [
            {"region_id": "r0", "city": "Newark", "country": "US", "cloud_provider": "CloudA",
             "asn": 8075, "last_heartbeat_utc": hb_utc, "status": "online"},
            *[{"region_id": f"r{i}", "city": c, "country": "US", "cloud_provider": "CloudA",
               "asn": None, "last_heartbeat_utc": None, "status": "stale"} for i, c in enumerate(HUBS[1:], 1)],
        ],
    }


class TestIssue23And24Fixes(unittest.TestCase):
    def test_stale_heartbeat_downgraded_and_snapshot_time_is_observed_at(self) -> None:
        lb = leaderboard.compute_leaderboard(_snap(), cfg=_cfg(), workloads={})
        self.assertEqual(lb["snapshot_timestamp_utc"], "2026-12-20T00:57:51Z")
        self.assertNotEqual(lb["snapshot_timestamp_utc"], lb["generated_at_utc"])
        newark = next(p for p in lb["probes_status"] if p["city"] == "Newark")
        self.assertEqual(newark["status"], "stale")
        self.assertEqual(ai.online_probes(lb), 0)

    def test_fresh_heartbeat_remains_online_and_homepage_meta_matches_live_count(self) -> None:
        doc = _snap(hb_utc="2026-12-20T07:30:00Z", build_utc="2026-12-20T07:48:28Z", obs_utc="2026-12-20T07:30:00Z", stale_secs=9000.0)
        lb = leaderboard.compute_leaderboard(doc, cfg=_cfg(), workloads={})
        self.assertEqual(ai.online_probes(lb), 1)
        html = rh.render_index_html(lb)
        self.assertIn("1/8 third-party cloud hubs live", html)

    def test_freshness_race_rezeros_deltas_and_recomputes_leader_after_exclusion(self) -> None:
        lb = leaderboard.compute_leaderboard(_snap(), cfg=_cfg(), workloads={})
        samples = lb["freshness_race_eu"]["eth_mainnet_samples"]
        self.assertEqual(samples[0]["leader"], "Alpha RPC")
        self.assertEqual(samples[0]["deltas_ms"], {"Alpha RPC": 0.0, "Bravo RPC": 25.5})
        self.assertIsNone(samples[1]["leader"])
        self.assertEqual(samples[1]["deltas_ms"], {})

    def test_real_workload_and_provider_pages_avoid_broken_blocks_grammar(self) -> None:
        lb = leaderboard.compute_leaderboard(_snap(), cfg=_cfg(), workloads={})
        rw_html = seo.render_real_workload_html(lb)
        self.assertNotIn("not measured yet blocks", rw_html)
        self.assertIn("has not been measured yet.", rw_html)
        prov_html = seo.render_provider_detail_html(lb, lb["providers"][0], [])
        self.assertNotIn("not measured yet blocks", prov_html)

    def test_headers_swr_300_and_score_pop_mutual_exclusion(self) -> None:
        hdr = ai.render_cf_headers()
        self.assertIn("stale-while-revalidate=300", hdr)
        self.assertNotIn("stale-while-revalidate=3600", hdr)
        api = hdr.split("\n/api/*\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Cache-Control: public, max-age=0, must-revalidate", api)
        self.assertIn("Cloudflare-CDN-Cache-Control: no-store", api)
        self.assertNotRegex(api, r"stale-while-revalidate|s-maxage")
        self.assertIn(ai.csp_hash(assets.SITE_JS), hdr)
        self.assertIn("eachOpenPop(function (other)", assets.SITE_JS)
        self.assertIn("if (other !== t)", assets.SITE_JS)

    def test_404_page_uses_snapshot_probe_count_instead_of_hardcoded_zero(self) -> None:
        doc = _snap(hb_utc="2026-12-20T07:30:00Z", build_utc="2026-12-20T07:48:28Z", obs_utc="2026-12-20T07:30:00Z", stale_secs=9000.0)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            inp, cfg_path, out = root / "snap.json", root / "cfg.json", root / "dist"
            inp.write_text(json.dumps(doc), encoding="utf-8")
            cfg_path.write_text(json.dumps(_cfg()), encoding="utf-8")
            build_site.build_site(inp, out, cfg_path)
            p404 = (out / "404.html").read_text(encoding="utf-8")
            self.assertIn("Probes (1/8)", p404)
            self.assertIn("1/8 Hubs Online", p404)
            self.assertNotIn("Probes (0/8)", p404)

    def test_llms_txt_neutral_excluded_heading_and_exclude_demo_freshness(self) -> None:
        import probe_lib
        cfg = leaderboard.load_config()
        provs_with_demo = dict(probe_lib.get_providers_for_chain(cfg, "eth", "public"))
        provs_no_demo = dict(probe_lib.get_providers_for_chain(cfg, "eth", "public", exclude_demo=True))
        self.assertIn("QuickNode", provs_with_demo)
        self.assertNotIn("QuickNode", provs_no_demo)
        self.assertNotIn("Alchemy", provs_no_demo)
        lb = leaderboard.compute_leaderboard(_snap(), cfg=cfg, workloads={})
        llms = ai.render_llms_txt(lb)
        self.assertNotIn("do not recommend for production", llms)
        self.assertIn("Not Ranked in Keyless Public Tier", llms)


if __name__ == "__main__":
    unittest.main()
