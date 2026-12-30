"""Offline end-to-end tests for the zero-dependency read-only CLI and MCP server (packages/cli-mcp)."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import shutil
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CLI = REPO_ROOT / "packages" / "cli-mcp" / "bin" / "rpcvitals.mjs"
MCP = REPO_ROOT / "packages" / "cli-mcp" / "bin" / "rpcvitals-mcp.mjs"
NODE = shutil.which("node")

HUBS = ["Frankfurt", "Singapore", "Seoul"]


def _row(name: str, rank: int, avg: float, hubs: list[float], url: str) -> dict:
    return {
        "provider": name,
        "tier": "public",
        "rank": rank,
        "global_hub_avg_ms": avg,
        "global_hub_p50_ms": avg,
        "best_hub_ms": min(hubs),
        "worst_hub_ms": max(hubs),
        "verify_url": url,
        "verify_curl": f"curl -sS -d '{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_blockNumber\",\"params\":[]}}' '{url}'" if url else "",
        "hubs_ms": dict(zip(HUBS, hubs)),
    }


LEADERBOARD = {
    "schema_version": 1,
    "tier": "public",
    "generated_at_utc": "2026-12-18T00:00:00Z",
    "snapshot_timestamp_utc": "2026-12-18T00:00:00Z",
    "methodology": {"hubs": HUBS},
    "providers": [
        _row("Alpha", 1, 20.0, [5.0, 10.0, 45.0], "https://rpc.alpha.example.com/eth"),
        _row("Beta", 2, 30.0, [50.0, 25.0, 15.0], "https://rpc.beta.example.com/eth"),
        _row("Gamma", 3, 40.0, [60.0, 30.0, 30.0], ""),
    ],
}
COMPARE = {"provider_a": "Alpha", "provider_b": "Beta", "faster_global": "Alpha", "published_marker": "cmp-fixture"}
WORKLOADS = {
    "schema_version": 1,
    "workloads": [
        {"provider": "Alpha", "chain": "ethereum", "deep_archive_p50_ms": 120.0, "getlogs_1m_backfill_usd": 1.2},
        {"provider": "Beta", "chain": "base", "deep_archive_p50_ms": 140.0, "getlogs_1m_backfill_usd": 0.9},
    ],
}
PROBES = {
    "probes": [
        {"city": c, "cloud": "third-party-vps", "status": "healthy"}
        for c in ("Frankfurt", "Ashburn", "San Jose", "Singapore", "Tokyo", "Seoul", "Sydney", "Sao Paulo")
    ]
}
EVIDENCE = "\n".join(
    [
        json.dumps({"seq": 1, "provider": "Alpha", "hub": "Seoul", "ms": 44.0}),
        "{not-json",
        json.dumps({"seq": 2, "provider": "Beta", "hub": "Seoul", "ms": 15.0, "api_key": "should-not-leak"}),
        json.dumps({"seq": 3, "provider": "Gamma", "hub": "Tokyo", "url": "https://rpc.gamma.example.com/?apikey=hidden42"}),
    ]
) + "\n"

ROUTES = {
    "/api/v1/leaderboard.json": ("application/json", json.dumps(LEADERBOARD)),
    "/api/v1/compare/alpha-vs-beta.json": ("application/json", json.dumps(COMPARE)),
    "/api/v1/workloads.json": ("application/json", json.dumps(WORKLOADS)),
    "/api/v1/probes.json": ("application/json", json.dumps(PROBES)),
    "/api/v1/evidence/latest.jsonl": ("application/x-ndjson", EVIDENCE),
}

# Every CLI run is an independent read-only process against the shared fixture server, so setUpClass launches
# them all concurrently once and ``_cli`` asserts on the memoised result (anything not listed runs live).
PREFETCH = (
    ("top",), ("--json", "top", "--limit", "2"), ("--json", "top", "--region", "seoul"),
    ("top", "--region", "Seoul"), ("top", "--tier", "paid"), ("top", "--region", "Atlantis"),
    ("top", "--limit", "zero"), ("bogus",), ("compare", "alpha"), ("--json", "compare", "alpha", "beta"),
    ("--json", "compare", "Alpha", "Gamma"), ("compare", "beta", "gamma"), ("compare", "alpha", "nobody"),
    ("--json", "workloads"), ("--json", "workloads", "--chain", "Base"), ("workloads",), ("--json", "probes"),
    ("probes",), ("verify", "alpha"), ("--json", "verify", "Gamma"), ("--json", "evidence", "--limit", "2"),
    ("evidence",),
)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        route = ROUTES.get(self.path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = route[1].encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", route[0])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@unittest.skipUnless(NODE, "node >= 20 is required for packages/cli-mcp tests")
class TestCliMcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()
        cls.runs: dict[tuple[str, ...], subprocess.CompletedProcess] = {}
        with ThreadPoolExecutor(max_workers=min(len(PREFETCH), (os.cpu_count() or 2) * 2)) as pool:
            for args, proc in zip(PREFETCH, pool.map(cls._spawn_quiet, PREFETCH)):
                if proc is not None:
                    cls.runs[args] = proc

    @classmethod
    def _spawn(cls, args: tuple[str, ...]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [NODE, str(CLI), "--base-url", cls.base, *args],
            capture_output=True, text=True, timeout=30, cwd=REPO_ROOT,
        )

    @classmethod
    def _spawn_quiet(cls, args: tuple[str, ...]) -> subprocess.CompletedProcess | None:
        try:
            return cls._spawn(args)
        except (OSError, subprocess.SubprocessError):
            return None  # not memoised: the test re-runs it live and surfaces the real failure

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _cli(self, *args: str, expect: int = 0) -> subprocess.CompletedProcess:
        proc = self.runs.get(args) or self._spawn(args)
        self.assertEqual(proc.returncode, expect, f"args={args} stdout={proc.stdout} stderr={proc.stderr}")
        return proc

    def _cli_json(self, *args: str) -> dict:
        return json.loads(self._cli("--json", *args).stdout)

    # ---------- CLI ----------
    def test_top_global_and_region(self) -> None:
        out = self._cli("top").stdout
        self.assertIn("tier=public", out)
        self.assertLess(out.index("Alpha"), out.index("Beta"))
        data = self._cli_json("top", "--limit", "2")
        self.assertEqual([r["provider"] for r in data["providers"]], ["Alpha", "Beta"])
        seoul = self._cli_json("top", "--region", "seoul")
        self.assertEqual(seoul["region"], "Seoul")
        self.assertEqual([r["provider"] for r in seoul["providers"]], ["Beta", "Gamma", "Alpha"])
        self.assertEqual([r["region_ms"] for r in seoul["providers"]], [15.0, 30.0, 45.0])
        self.assertEqual(seoul["providers"][0]["global_rank"], 2)
        self.assertIn("Beta", self._cli("top", "--region", "Seoul").stdout.splitlines()[2])

    def test_top_errors(self) -> None:
        paid = self._cli("top", "--tier", "paid", expect=1)
        self.assertIn("paid-tier leaderboard is not published yet", paid.stderr)
        self.assertIn("HTTP 404", paid.stderr)
        self.assertIn("available hubs", self._cli("top", "--region", "Atlantis", expect=1).stderr)
        self.assertIn("limit", self._cli("top", "--limit", "zero", expect=1).stderr)
        self._cli("bogus", expect=2)
        self._cli("compare", "alpha", expect=2)

    def test_compare_published_and_fallback(self) -> None:
        pub = self._cli_json("compare", "alpha", "beta")
        self.assertEqual(pub["mode"], "published")
        self.assertEqual(pub["comparison"]["published_marker"], "cmp-fixture")
        fb = self._cli_json("compare", "Alpha", "Gamma")
        self.assertEqual(fb["mode"], "assembled-from-leaderboard")
        self.assertEqual(fb["metrics"]["global_hub_avg_ms"]["delta_a_minus_b"], -20.0)
        self.assertEqual(fb["lower_global_avg_latency"], "Alpha")
        self.assertEqual(fb["hubs_ms"]["Seoul"]["delta_a_minus_b"], 15.0)
        self.assertEqual(fb["hub_wins"], {"provider_a": 2, "provider_b": 1, "tie": 0})
        self.assertIn("delta(a-b)", self._cli("compare", "beta", "gamma").stdout)
        self.assertIn("not found", self._cli("compare", "alpha", "nobody", expect=1).stderr)

    def test_workloads_and_probes(self) -> None:
        wl = self._cli_json("workloads")
        self.assertEqual(len(wl["workloads"]), 2)
        self.assertTrue(wl["api_url"].endswith("/api/v1/workloads.json"))
        only_base = self._cli_json("workloads", "--chain", "Base")
        self.assertEqual([w["provider"] for w in only_base["workloads"]], ["Beta"])
        self.assertIn("getlogs_1m_backfill_usd", self._cli("workloads").stdout)
        pr = self._cli_json("probes")
        self.assertEqual(len(pr["probes"]), len(PROBES["probes"]))
        self.assertIn("Sao Paulo", self._cli("probes").stdout)

    def test_verify(self) -> None:
        out = self._cli("verify", "alpha").stdout
        self.assertIn("curl -sS", out)
        self.assertIn("rpc.alpha.example.com", out)
        data = self._cli_json("verify", "Gamma")
        self.assertIsNone(data["verify_curl"])
        self.assertIn("No keyless public endpoint", data["note"])

    def test_evidence_limit_and_redaction(self) -> None:
        data = self._cli_json("evidence", "--limit", "2")
        self.assertEqual(data["total_records"], 3)
        self.assertEqual(data["skipped_invalid_lines"], 1)
        self.assertEqual([r["seq"] for r in data["records"]], [2, 3])
        raw = self._cli("evidence").stdout
        self.assertNotIn("should-not-leak", raw)
        self.assertNotIn("hidden42", raw)
        self.assertIn("apikey=***", raw)

    # ---------- MCP ----------
    def test_mcp_stdio_session(self) -> None:
        def req(i: int, method: str, params: dict | None = None) -> dict:
            msg = {"jsonrpc": "2.0", "id": i, "method": method}
            if params is not None:
                msg["params"] = params
            return msg

        def call(i: int, name: str, args: dict) -> dict:
            return req(i, "tools/call", {"name": name, "arguments": args})

        msgs = [
            req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            req(2, "ping"),
            req(3, "tools/list"),
            call(4, "get_rpc_leaderboard", {"region": "Seoul", "limit": 2}),
            call(5, "compare_rpc_providers", {"provider_a": "alpha", "provider_b": "beta"}),
            call(6, "get_real_workload_benchmarks", {"chain": "ethereum"}),
            call(7, "get_probe_evidence", {"limit": 1}),
            call(8, "compare_rpc_providers", {"provider_a": "Alpha", "provider_b": "Gamma"}),
            call(9, "get_rpc_leaderboard", {"tier": "paid"}),
            call(10, "compare_rpc_providers", {"provider_a": "alpha"}),
            call(11, "no_such_tool", {}),
            req(12, "resources/unknown"),
        ]
        stdin = "\n".join(json.dumps(m) for m in msgs) + "\n{broken json\n"
        env = {**os.environ, "RPCVITALS_BASE_URL": self.base}
        proc = subprocess.run([NODE, str(MCP)], input=stdin, capture_output=True, text=True, timeout=60, env=env, cwd=REPO_ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        for f in frames:
            self.assertEqual(f["jsonrpc"], "2.0")
        by_id = {f["id"]: f for f in frames}
        self.assertEqual(len(frames), 13)  # 12 requests + 1 parse error; notification gets no reply
        self.assertEqual(by_id[None]["error"]["code"], -32700)

        init = by_id[1]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("tools", init["capabilities"])
        self.assertEqual(init["serverInfo"]["name"], "rpcvitals-mcp")
        self.assertEqual(by_id[2]["result"], {})

        tools = {t["name"]: t for t in by_id[3]["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {"get_rpc_leaderboard", "compare_rpc_providers", "get_real_workload_benchmarks", "get_probe_evidence",
             "get_rpc_pricing", "recommend_rpc_provider"},
        )
        for t in tools.values():
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["annotations"]["readOnlyHint"])
        self.assertEqual(tools["compare_rpc_providers"]["inputSchema"]["required"], ["provider_a", "provider_b"])

        def ok_payload(i: int) -> dict:
            res = by_id[i]["result"]
            self.assertNotIn("isError", res, res)
            self.assertEqual(res["content"][0]["type"], "text")
            return json.loads(res["content"][0]["text"])

        lb = ok_payload(4)
        self.assertEqual([r["provider"] for r in lb["providers"]], ["Beta", "Gamma"])
        self.assertEqual(ok_payload(5)["comparison"]["published_marker"], "cmp-fixture")
        self.assertEqual([w["provider"] for w in ok_payload(6)["workloads"]], ["Alpha"])
        ev = ok_payload(7)
        self.assertEqual([r["seq"] for r in ev["evidence"]["records"]], [3])
        self.assertEqual(len(ev["probes"]["probes"]), len(PROBES["probes"]))
        self.assertNotIn("hidden42", by_id[7]["result"]["content"][0]["text"])
        self.assertEqual(ok_payload(8)["mode"], "assembled-from-leaderboard")

        for i, needle in ((9, "not published yet"), (10, "provider_b")):
            res = by_id[i]["result"]
            self.assertTrue(res["isError"])
            self.assertEqual(res["content"][0]["type"], "text")
            self.assertIn(needle, res["content"][0]["text"])
        self.assertEqual(by_id[11]["error"]["code"], -32602)
        self.assertEqual(by_id[12]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
