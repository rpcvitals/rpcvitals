"""Offline tests: scripts/analytics_report.py exact aggregates (md + json), empty DB, --prune, SQL inlining guard."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "analytics_report.py"
SCHEMA = REPO_ROOT / "analytics" / "schema.sql"
FALLBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_rollup (day TEXT NOT NULL, event TEXT NOT NULL, path TEXT NOT NULL,
  source_type TEXT NOT NULL, source_host TEXT NOT NULL, campaign TEXT NOT NULL, target TEXT NOT NULL,
  country TEXT NOT NULL, device TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, event, path, source_type, source_host, campaign, target, country, device));
CREATE TABLE IF NOT EXISTS funnel_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT NOT NULL,
  day TEXT NOT NULL, sid TEXT NOT NULL, event TEXT NOT NULL, path TEXT NOT NULL, source_type TEXT NOT NULL,
  source_host TEXT NOT NULL, campaign TEXT NOT NULL, target TEXT NOT NULL, country TEXT NOT NULL,
  device TEXT NOT NULL);
"""
TODAY = dt.datetime.now(dt.timezone.utc).date()
DAY, OLD40, OLD45 = (TODAY - dt.timedelta(days=n) for n in (0, 40, 45))
# (day, event, path, source_type, source_host, campaign, target, country, device, count)
ROLLUP = [
    (DAY, "pageview", "/", "organic_search", "google.com", "", "", "US", "desktop", 60),
    (DAY, "pageview", "/", "social", "x.com", "launch", "", "DE", "mobile", 25),
    (DAY, "pageview", "/compare/", "direct", "", "", "", "US", "desktop", 15),
    (DAY, "pageview", "/", "ai_search", "chatgpt.com", "", "", "US", "bot", 40),
    (OLD40, "pageview", "/", "organic_search", "google.com", "", "", "US", "desktop", 999),
    (DAY, "mcp_call", "/mcp", "direct", "", "", "rank_providers", "XX", "agent", 7),
    (DAY, "mcp_call", "/mcp", "direct", "", "", "get_provider", "XX", "other", 3),
    (DAY, "mcp_call", "/mcp", "direct", "", "", "rank_providers", "XX", "other", 2),
]
# (day, sid, event, path, target, device)
EVENTS = [(DAY, "s1", e, p, t, "desktop") for e, p, t in (
    ("pageview", "/", ""), ("filter_chain", "/", ""), ("verify_open", "/", ""), ("verify_copy", "/", "alpha"),
    ("compare_go", "/compare/", ""), ("provider_docs_click", "/", "alpha"))] + [
    (DAY, "s2", e, p, t, "mobile") for e, p, t in (
        ("pageview", "/", ""), ("preset_change", "/", ""), ("verify_open", "/", ""), ("verify_copy", "/", "beta"),
        ("provider_docs_click", "/compare/", "beta"), ("provider_docs_click", "/compare/", "alpha"))] + [
    (DAY, "s3", "pageview", "/compare/", "", "desktop"), (DAY, "s4", "pageview", "/", "", "desktop"),
    (DAY, "", "pageview", "/", "", "desktop"), (DAY, "a1", "verify_copy", "/", "alpha", "agent"),
    (OLD45, "s9", "pageview", "/", "", "desktop"), (OLD45, "s9", "verify_copy", "/", "alpha", "desktop")]


def make_db(path: pathlib.Path, seed: bool) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA.read_text(encoding="utf-8") if SCHEMA.is_file() else FALLBACK_SCHEMA)
    if seed:
        conn.executemany("INSERT INTO daily_rollup (day, event, path, source_type, source_host, campaign, target, "
                         "country, device, count) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         [(r[0].isoformat(), *r[1:]) for r in ROLLUP])
        conn.executemany("INSERT INTO funnel_events (ts_utc, day, sid, event, path, source_type, source_host, "
                         "campaign, target, country, device) VALUES (?, ?, ?, ?, ?, 'direct', '', '', ?, 'US', ?)",
                         [(f"{d.isoformat()}T12:00:00Z", d.isoformat(), *rest) for d, *rest in EVENTS])
    conn.commit()
    conn.close()


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False)


class AnalyticsReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "analytics.sqlite"
        make_db(self.db, seed=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def report(self, *extra: str) -> dict:
        proc = run("--sqlite", str(self.db), "--format", "json", *extra)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_json_aggregates_exact(self) -> None:
        rep = self.report("--days", "7")
        self.assertEqual(rep["overview"], {
            "pageviews": 100, "bot_agent_pageviews": 40, "active_sessions": 4, "high_intent_actions": 5, "provider_docs_clicks": 3,
            "high_intent_conversion_pct": 50.0, "docs_outbound_conversion_pct": 50.0, "mcp_calls": 12})
        self.assertEqual([(r["source_type"], r["pageviews"], r["share_pct"]) for r in rep["traffic_sources"]],
                         [("organic_search", 60, 60.0), ("social", 25, 25.0), ("direct", 15, 15.0)])
        self.assertEqual([(r["source_host"], r["campaign"], r["pageviews"]) for r in rep["top_referrers"]],
                         [("google.com", "(none)", 60), ("x.com", "launch", 25), ("(direct)", "(none)", 15)])
        self.assertEqual(rep["landing_pages"], [
            {"path": "/", "pageviews": 85, "verify": 4, "compare": 0, "docs": 1, "conversions": 5,
             "conversion_pct": 5.88},
            {"path": "/compare/", "pageviews": 15, "verify": 0, "compare": 1, "docs": 2, "conversions": 3,
             "conversion_pct": 20.0}])
        self.assertEqual([(r["step"], r["events"], r["sessions"], r["session_conversion_pct"]) for r in rep["funnel"]],
                         [("pageview", 5, 4, 100.0), ("filter/preset", 2, 2, 50.0), ("verify_open", 2, 2, 50.0),
                          ("verify_copy", 2, 2, 50.0), ("compare_go", 1, 1, 25.0),
                          ("provider_docs_click", 3, 2, 50.0)])
        self.assertEqual(rep["provider_outbound"], [
            {"target": "alpha", "provider_docs_click": 2, "verify_copy": 1, "total": 3},
            {"target": "beta", "provider_docs_click": 1, "verify_copy": 1, "total": 2}])
        self.assertEqual([(r["tool"], r["calls"]) for r in rep["mcp_tools"]], [("rank_providers", 9), ("get_provider", 3)])
        self.assertEqual([(r["device"], r["calls"]) for r in rep["mcp_clients"]], [("agent", 7), ("other", 5)])
        self.assertEqual([(r["country"], r["pageviews"]) for r in rep["top_countries"]], [("US", 75), ("DE", 25)])
        self.assertNotIn("pruned_funnel_events", rep)

    def test_markdown_report(self) -> None:
        proc = run("--sqlite", str(self.db))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for needle in ("## Overview", "| Pageviews | 100 |", "| Bot / agent pageviews | 40 |",
                       "| Active tab sessions (non-UV) | 4 |", "| Hosted /mcp calls | 12 |",
                       "| High-intent conversion (% sessions) | 50.00% |", "| organic_search | 60 | 60.0 |",
                       "| x.com | launch | 25 |", "| / | 85 | 4 | 0 | 1 | 5 | 5.88 |", "| compare_go | 1 | 1 | 25.0 |",
                       "| alpha | 2 | 1 | 3 |", "| rank_providers | 9 | 75.0 |", "| US | 75 | 75.0 |"):
            self.assertIn(needle, proc.stdout)

    def test_empty_db_does_not_crash(self) -> None:
        make_db(empty := pathlib.Path(self.tmp.name) / "empty.sqlite", seed=False)
        for fmt in ("md", "json"):
            proc = run("--sqlite", str(empty), "--format", fmt, "--prune")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertTrue(all(v == 0 for v in rep["overview"].values()))
        self.assertEqual([r["sessions"] for r in rep["funnel"]], [0] * 6)
        self.assertEqual(rep["pruned_funnel_events"], 0)

    def test_prune_deletes_only_old_rows(self) -> None:
        self.assertEqual(self.report("--days", "365", "--prune")["pruned_funnel_events"], 2)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM funnel_events").fetchone()[0], 16)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM funnel_events WHERE sid = 's9'").fetchone()[0], 0)
        conn.close()
        self.assertEqual(self.report("--prune")["pruned_funnel_events"], 0)

    def test_args_and_d1_inline_guard(self) -> None:
        for bad in ("0", "366", "7.5", "-1", "abc"):
            self.assertEqual(run("--sqlite", str(self.db), "--days", bad).returncode, 2)
        spec = importlib.util.spec_from_file_location("analytics_report", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.inline_params("SELECT 1 WHERE day >= ? AND ts >= ?", ("2026-01-02", 5)),
                         "SELECT 1 WHERE day >= '2026-01-02' AND ts >= 5")
        for evil in ("2026-01-02' OR 1=1 --", True, 1.5):
            with self.assertRaises(ValueError):
                mod.inline_params("SELECT ?", (evil,))


if __name__ == "__main__":
    unittest.main()
