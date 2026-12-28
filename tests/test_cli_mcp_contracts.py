"""Offline contract regression tests for packages/cli-mcp (CLI & MCP contract alignment).

Covers: alphabetical compare slugs, identical published/fallback compare shapes, real dict-shaped workloads
chain filtering, top-level score/coverage/rank_status fields, GitHub npx entrypoints, strict JSON-RPC validation
(-32600 / -32602) and the structured MCP pagination contract that always emits complete, valid JSON.
"""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = REPO_ROOT / "packages" / "cli-mcp"
CLI = PKG / "bin" / "rpcvitals.mjs"
MCP = PKG / "bin" / "rpcvitals-mcp.mjs"
README = PKG / "README.md"
NODE = shutil.which("node")

HUBS = ["Frankfurt", "Singapore", "Seoul"]
DIMS = ["global_latency", "block_freshness", "total_data_freshness", "method_consistency", "reliability_ws",
        "efficiency_value"]
MAX_RESULT_BYTES = 512 * 1024


def _row(name: str, slug: str, rank: int | None, score: float, hubs: list[float], extra: dict | None = None) -> dict:
    return {
        "provider": name, "slug": slug, "tier": "public", "rank": rank, "provisional": rank is None,
        "overall_score": score, "score_6d": round(score, 1),
        "dimension_scores": {d: round(score - i, 2) for i, d in enumerate(DIMS)},
        "dimension_coverage_pct": 95.5 if rank is not None else 40.0,
        "total_data_freshness_ms": 120.0 + (rank or 9), "reliability_pct": 99.5,
        "global_hub_avg_ms": round(sum(hubs) / len(hubs), 1), "global_hub_p50_ms": sorted(hubs)[1],
        "best_hub_ms": min(hubs), "worst_hub_ms": max(hubs), "hubs_ms": dict(zip(HUBS, hubs)),
        **(extra or {}),
    }


LEADERBOARD = {
    "schema_version": 1, "tier": "public", "generated_at_utc": "2026-12-18T00:00:00Z",
    "snapshot_timestamp_utc": "2026-12-18T00:00:00Z", "methodology": {"hubs": HUBS},
    "providers": [
        _row("Alpha", "alpha", 1, 90.0, [5.0, 10.0, 45.0]),
        _row("Beta", "beta", 2, 80.0, [50.0, 25.0, 15.0]),
        _row("Gamma", "gamma", 3, 70.0, [60.0, 30.0, 30.0]),
        _row("Délta", "delta", None, 95.0, [40.0, 40.0, 40.0]),
    ],
}
# Site-shaped published comparison (render_ai.render_compare_json) for the alphabetical alpha-vs-beta pair only.
PUBLISHED = {
    "schema_version": 1, "kind": "compare", "tier": "public", "slug": "alpha-vs-beta", "html_url": "/compare/alpha-vs-beta/",
    "providers": [{"name": "Alpha", "slug": "alpha", "rank": 1}, {"name": "Beta", "slug": "beta", "rank": 2}],
    "hubs": [{"city": "Seoul", "a_ms": 45.0, "b_ms": 15.0, "delta_ms": 30.0, "faster": "Beta"}],
    "published_marker": "site-compare",
}
CHAINS = ["eth", "base", "bsc", "polygon"]
WORKLOADS_DICT = {
    "schema_version": 1, "kind": "real_workload", "tier": "public",
    "real_workload": {
        "deep_archive": {"Alpha": {"success_pct": 100.0}, "Beta": {"success_pct": 50.0}},
        "chain_coverage": {"Alpha": {c: True for c in CHAINS}, "Beta": {"eth": True, "base": False}},
    },
    "multichain_matrix": {c: {"Alpha": 80.0 + i, "Beta": 90.0 + i} for i, c in enumerate(CHAINS)},
    "pricing_usd_per_1m_cu": {"Alpha": 0.4, "Beta": 0.5},
}
WORKLOADS_PROVIDERS = {
    "schema_version": 1,
    "multichain_matrix": {
        "chains": CHAINS,
        "providers": {"Alpha": {c: 70.0 for c in CHAINS}, "Beta": {c: 75.0 for c in CHAINS[:2]}},
    },
}
WORKLOADS_CELLS = {
    "schema_version": 1,
    "multichain_matrix": {"cells": {f"{p}|{c}": {"provider": p, "chain": c, "p50_ms": 60.0} for p in ("Alpha", "Beta")
                                    for c in CHAINS}},
}
EVIDENCE = "".join(json.dumps({"seq": i, "provider": "Alpha", "hub": "Seoul", "ms": float(i)}) + "\n" for i in range(1, 8))
BIG_LEADERBOARD = {
    **LEADERBOARD,
    "providers": [_row(f"Bulk {i:03d}", f"bulk-{i:03d}", i, 99.0 - i / 10, [10.0, 20.0, 30.0],
                       {"freshness": {"note": "x" * 4096}}) for i in range(1, 301)],
}


def _routes() -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for prefix, wl in (("", WORKLOADS_DICT), ("/v-providers", WORKLOADS_PROVIDERS), ("/v-cells", WORKLOADS_CELLS)):
        out[f"{prefix}/api/v1/leaderboard.json"] = ("application/json", json.dumps(LEADERBOARD))
        out[f"{prefix}/api/v1/compare/alpha-vs-beta.json"] = ("application/json", json.dumps(PUBLISHED))
        out[f"{prefix}/api/v1/workloads.json"] = ("application/json", json.dumps(wl))
        out[f"{prefix}/api/v1/probes.json"] = ("application/json", json.dumps({"probes": []}))
        out[f"{prefix}/api/v1/evidence/latest.jsonl"] = ("application/x-ndjson", EVIDENCE)
    out["/big/api/v1/leaderboard.json"] = ("application/json", json.dumps(BIG_LEADERBOARD))
    return out


ROUTES = _routes()
REQUESTED: list[str] = []


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        REQUESTED.append(self.path)
        route = ROUTES.get(self.path)
        body = route[1].encode("utf-8") if route else b""
        self.send_response(200 if route else 404)
        self.send_header("Content-Type", route[0] if route else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


def _key_shape(v: object) -> object:
    """Structural signature: dict keys (recursively), list/scalar markers; values are ignored."""
    if isinstance(v, dict):
        return {k: _key_shape(x) for k, x in v.items()}
    return "list" if isinstance(v, list) else "scalar"


class TestCliDistribution(unittest.TestCase):
    def test_package_size_and_zero_dependencies(self) -> None:
        for path in (CLI, MCP):
            src = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(src.splitlines()), 450, path.name)
            for spec in re.findall(r'from\s+"([^"]+)"', src):
                self.assertTrue(spec.startswith("node:") or spec.startswith("./"), f"{path.name}: {spec}")
        self.assertEqual(json.loads((PKG / "package.json").read_text(encoding="utf-8"))["dependencies"], {})

    def test_github_package_exposes_both_cli_bins(self) -> None:
        package = json.loads((PKG / "package.json").read_text(encoding="utf-8"))
        root = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["name"], "@rpcvitals/cli")
        self.assertIs(root["private"], True)
        self.assertIn("packages/cli-mcp/bin/", root["files"])
        for name, path in (("rpcvitals", CLI), ("rpcvitals-mcp", MCP)):
            self.assertEqual(PKG / package["bin"][name], path)
            self.assertEqual(REPO_ROOT / root["bin"][name], path)
            self.assertTrue(path.is_file())

    def test_readme_uses_github_npx_for_cli_and_stdio(self) -> None:
        spec = "github:rpcvitals/rpcvitals"
        prefix = f"npx -y -p {spec}"
        site = json.loads((REPO_ROOT / "config" / "site.json").read_text(encoding="utf-8"))
        self.assertEqual(site["cli_npx_spec"], spec)
        root_readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"{prefix} rpcvitals top", root_readme)
        self.assertIn(f"{prefix} rpcvitals-mcp", root_readme)
        text = README.read_text(encoding="utf-8")
        for cmd in ("top", "pricing", "recommend", "compare", "workloads", "probes", "verify", "evidence"):
            self.assertRegex(text, rf"(?m)^{re.escape(prefix)} rpcvitals {cmd}\b")
        self.assertIn(f"claude mcp add rpcvitals -- {prefix} rpcvitals-mcp", text)
        blocks = re.findall(r"```json\n(.*?)\n```", text, re.S)
        servers = [json.loads(block).get("mcpServers", {}).get("rpcvitals", {}) for block in blocks]
        local = [server for server in servers if "command" in server]
        self.assertEqual(local, [{"command": "npx", "args": ["-y", "-p", spec, "rpcvitals-mcp"]}])
        for path in (README, REPO_ROOT / "README.md", *(REPO_ROOT / "docs").rglob("*.md")):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"\bnpx\b[^\n`]*@rpcvitals/cli\b", str(path))


@unittest.skipUnless(NODE, "node >= 20 is required for packages/cli-mcp tests")
class TestCliMcpContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _cli(self, *args: str, prefix: str = "", expect: int = 0) -> subprocess.CompletedProcess:
        proc = subprocess.run([NODE, str(CLI), "--base-url", self.base + prefix, *args],
                              capture_output=True, text=True, timeout=30, cwd=REPO_ROOT)
        self.assertEqual(proc.returncode, expect, f"args={args} stdout={proc.stdout} stderr={proc.stderr}")
        return proc

    def _json(self, *args: str, prefix: str = "") -> dict:
        return json.loads(self._cli("--json", *args, prefix=prefix).stdout)

    def _mcp(self, lines: list[str], prefix: str = "") -> dict[object, dict]:
        init = {"jsonrpc": "2.0", "id": "init", "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        stdin = "\n".join([json.dumps(init), *lines]) + "\n"
        env = {**os.environ, "RPCVITALS_BASE_URL": self.base + prefix}
        proc = subprocess.run([NODE, str(MCP)], input=stdin, capture_output=True, text=True, timeout=60, env=env, cwd=REPO_ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        out: dict[object, object] = {None: []}  # id-less error frames are collected in order under None
        for f in frames:
            if f["id"] is None:
                out[None].append(f)  # type: ignore[union-attr]
            else:
                out[f["id"]] = f
        return out  # type: ignore[return-value]

    @staticmethod
    def _call(i: object, name: str, args: object = None, **extra: object) -> str:
        params: dict = {"name": name, **extra}
        if args is not None:
            params["arguments"] = args
        return json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params})

    def _page(self, frames: dict, i: object) -> tuple[dict, str]:
        res = frames[i]["result"]
        self.assertNotIn("isError", res, res)
        text = res["content"][0]["text"]
        return json.loads(text), text

    # ---------- 1. compare: alphabetical slug + one shape for published and fallback ----------
    def test_compare_alphabetical_slug_and_stable_order(self) -> None:
        REQUESTED.clear()
        rev = self._json("compare", "beta", "alpha")
        self.assertIn("/api/v1/compare/alpha-vs-beta.json", REQUESTED)
        self.assertNotIn("/api/v1/compare/beta-vs-alpha.json", REQUESTED)
        fwd = self._json("compare", "alpha", "beta")
        self.assertEqual(rev["mode"], "published")
        self.assertEqual(rev["pair"]["slug"], "alpha-vs-beta")
        self.assertEqual((rev["pair"]["a"], rev["pair"]["b"]), ("Alpha", "Beta"))
        self.assertEqual(rev["pair"]["requested"], ["beta", "alpha"])
        self.assertEqual([p["provider"] for p in rev["providers"]], ["Alpha", "Beta"])
        for k in ("metrics", "hubs_ms", "hub_wins", "score_comparison", "hub_comparison", "providers"):
            self.assertEqual(rev[k], fwd[k], k)
        self.assertEqual(rev["comparison"]["published_marker"], "site-compare")
        text = self._cli("compare", "beta", "alpha").stdout
        self.assertTrue(text.startswith("Alpha vs Beta | alpha-vs-beta | mode=published"), text)
        REQUESTED.clear()
        uni = self._json("compare", "Délta", "alpha")  # NFKD slug rule: "Délta" -> "delta"
        self.assertIn("/api/v1/compare/alpha-vs-delta.json", REQUESTED)
        self.assertEqual(uni["pair"]["slug"], "alpha-vs-delta")
        self.assertEqual(uni["mode"], "assembled-from-leaderboard")

    def test_compare_published_and_fallback_share_one_structure(self) -> None:
        pub = self._json("compare", "beta", "alpha")
        REQUESTED.clear()
        fb = self._json("compare", "gamma", "beta")
        self.assertIn("/api/v1/compare/beta-vs-gamma.json", REQUESTED)
        self.assertEqual(fb["mode"], "assembled-from-leaderboard")
        self.assertIsNone(fb["comparison"])
        self.assertIn("HTTP 404", fb["source"]["fallback_reason"])
        self.assertIsNone(pub["source"]["fallback_reason"])
        required = {"schema_version", "tier", "providers", "pair", "hub_comparison", "score_comparison", "source"}
        self.assertTrue(required <= set(pub), set(pub))
        self.assertEqual(set(pub), set(fb))
        for k in set(pub) - {"comparison"}:
            self.assertEqual(_key_shape(pub[k]), _key_shape(fb[k]), k)
        self.assertEqual((fb["pair"]["a"], fb["pair"]["b"]), ("Beta", "Gamma"))
        sc = fb["score_comparison"]
        self.assertEqual(sc["overall_score"], {"a": 80.0, "b": 70.0, "delta_a_minus_b": 10.0, "winner": "Beta"})
        self.assertEqual(set(sc["dimension_scores"]), set(DIMS))
        self.assertEqual(sc["coverage"]["winner"], "tie")
        self.assertEqual(fb["hub_comparison"]["hubs"], HUBS)
        self.assertEqual(fb["hubs_ms"]["Frankfurt"]["winner"], "Beta")
        self.assertEqual((fb["hub_wins"], fb["hub_comparison"]["winner"]), ({"provider_a": 3, "provider_b": 0, "tie": 0}, "Beta"))
        self.assertIn("delta(a-b)", self._cli("compare", "gamma", "beta").stdout)

    # ---------- 2. workloads: --chain filters the real dict structures ----------
    def test_workloads_chain_filter_dict_matrix(self) -> None:
        full = self._json("workloads")
        self.assertEqual(list(full["multichain_matrix"]), CHAINS)
        self.assertIsNone(full["chain_filter"])
        only = self._json("workloads", "--chain", "BASE")
        self.assertEqual(only["chain_filter"], "base")
        self.assertEqual(only["selected_chains"], ["base"])
        self.assertEqual(only["available_chains"], CHAINS)
        self.assertEqual(list(only["multichain_matrix"]), ["base"])
        self.assertEqual(only["multichain_matrix"]["base"], {"Alpha": 81.0, "Beta": 91.0})
        cov = only["real_workload"]["chain_coverage"]
        self.assertEqual(cov, {"Alpha": {"base": True}, "Beta": {"base": False}})
        self.assertEqual(only["real_workload"]["deep_archive"], WORKLOADS_DICT["real_workload"]["deep_archive"])
        self.assertEqual(only["pricing_usd_per_1m_cu"], WORKLOADS_DICT["pricing_usd_per_1m_cu"])
        err = self._cli("workloads", "--chain", "atlantis", expect=1).stderr
        self.assertIn('chain "atlantis" not found', err)
        self.assertIn("eth, base, bsc, polygon", err)

    def test_workloads_chain_filter_providers_and_cells_shapes(self) -> None:
        prov = self._json("workloads", "--chain", "base", prefix="/v-providers")
        self.assertEqual(prov["multichain_matrix"]["chains"], ["base"])
        self.assertEqual(prov["multichain_matrix"]["providers"], {"Alpha": {"base": 70.0}, "Beta": {"base": 75.0}})
        cells = self._json("workloads", "--chain", "base", prefix="/v-cells")
        self.assertEqual(sorted(cells["multichain_matrix"]["cells"]), ["Alpha|base", "Beta|base"])
        self.assertEqual({c["chain"] for c in cells["multichain_matrix"]["cells"].values()}, {"base"})

    # ---------- 3. top: sorted_by and preserved score fields ----------
    def test_top_sorted_by_and_score_fields(self) -> None:
        data = self._json("top", "--limit", "10")
        self.assertEqual(data["sorted_by"], "overall_score")
        self.assertEqual([r["provider"] for r in data["providers"]], ["Alpha", "Beta", "Gamma", "Délta"])
        last = data["providers"][-1]
        self.assertEqual((last["rank_status"], last["provisional"], last["global_rank"]), ("provisional", True, None))
        for r in data["providers"]:
            for k in ("overall_score", "dimension_scores", "coverage", "rank_status", "provisional", "freshness", "reliability"):
                self.assertIn(k, r)
            self.assertEqual(set(r["dimension_scores"]), set(DIMS))
        first = data["providers"][0]
        self.assertEqual(first["overall_score"], 90.0)
        self.assertEqual(first["coverage"], 95.5)
        self.assertEqual(first["freshness"], {"total_data_freshness_ms": 121.0})
        self.assertEqual(first["reliability"], {"reliability_pct": 99.5})
        region = self._json("top", "--region", "seoul")
        self.assertEqual(region["sorted_by"], "region:Seoul")
        self.assertEqual(region["providers"][0]["provider"], "Beta")
        lines = self._cli("top").stdout.splitlines()
        self.assertIn("sorted by overall_score", lines[0])
        header = lines[1].split()
        for col in ("overall_score", "rank_status", "provisional", "coverage", "freshness", "reliability",
                    *(f"dim:{d}" for d in DIMS)):
            self.assertIn(col, header)
        self.assertIn("provisional", lines[5])
        self.assertIn("sorted by region:Seoul", self._cli("top", "--region", "Seoul").stdout)

    # ---------- 4. MCP: strict JSON-RPC validation ----------
    def test_mcp_invalid_messages_and_scalar_params(self) -> None:
        lines = [
            '[]', '5', '"ping"', json.dumps({"jsonrpc": "2.0", "id": "nomethod"}),
            json.dumps({"jsonrpc": "1.0", "id": "badver", "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": "nummethod", "method": 7}),
        ]
        for i, bad in enumerate(("str", 5, [1, 2], True, None)):
            lines.append(json.dumps({"jsonrpc": "2.0", "id": f"p{i}", "method": "tools/call", "params": bad}))
            lines.append(json.dumps({"jsonrpc": "2.0", "id": f"ping{i}", "method": "ping", "params": bad}))
            lines.append(self._call(f"a{i}", "get_rpc_leaderboard", None, arguments=bad))
        lines.append(json.dumps({"jsonrpc": "2.0", "id": "noparams", "method": "tools/call"}))
        lines.append(json.dumps({"jsonrpc": "2.0", "id": "okping", "method": "ping", "params": {}}))
        frames = self._mcp(lines)
        nulls = frames[None]
        self.assertEqual(len(nulls), 3)
        self.assertTrue(all(f["error"]["code"] == -32600 for f in nulls))
        for i in ("nomethod", "badver", "nummethod"):
            self.assertEqual(frames[i]["error"]["code"], -32600, frames[i])
        for i in range(5):
            for prefix in ("p", "ping", "a"):
                self.assertEqual(frames[f"{prefix}{i}"]["error"]["code"], -32602, frames[f"{prefix}{i}"])
        self.assertEqual(frames["noparams"]["error"]["code"], -32602)
        self.assertEqual(frames["okping"]["result"], {})

    # ---------- 5. MCP: structured pagination, always valid JSON ----------
    def test_mcp_pagination_contract(self) -> None:
        frames = self._mcp([
            self._call(1, "get_rpc_leaderboard", {"limit": 2}),
            self._call(2, "get_rpc_leaderboard", {"limit": 2, "offset": 2}),
            self._call(3, "get_rpc_leaderboard", {"offset": 50}),
            self._call(4, "get_real_workload_benchmarks", {"limit": 1, "offset": 1}),
            self._call(5, "get_real_workload_benchmarks", {"chain": "base"}),
            self._call(6, "get_probe_evidence", {"limit": 3}),
            self._call(7, "get_probe_evidence", {"limit": 3, "offset": 3}),
            self._call(8, "compare_rpc_providers", {"provider_a": "beta", "provider_b": "alpha"}),
            self._call(9, "get_rpc_leaderboard", {"offset": -1}),
        ])
        p1, _ = self._page(frames, 1)
        self.assertEqual((p1["total_count"], p1["limit"], p1["offset"], p1["truncated"], p1["next_offset"]), (4, 2, 0, True, 2))
        self.assertEqual([r["provider"] for r in p1["items"]], ["Alpha", "Beta"])
        self.assertEqual(p1["items"], p1["providers"])
        p2, _ = self._page(frames, 2)
        self.assertEqual([r["provider"] for r in p2["items"]], ["Gamma", "Délta"])
        self.assertEqual((p2["truncated"], p2["next_offset"]), (False, None))
        p3, _ = self._page(frames, 3)
        self.assertEqual((p3["items"], p3["truncated"], p3["total_count"]), ([], False, 4))
        w4, _ = self._page(frames, 4)
        self.assertEqual((w4["items"], w4["total_count"], w4["truncated"], w4["next_offset"]), (["base"], 4, True, 2))
        self.assertEqual(list(w4["multichain_matrix"]), ["base"])
        self.assertEqual(w4["available_chains"], CHAINS)
        w5, _ = self._page(frames, 5)
        self.assertEqual((w5["items"], w5["total_count"], list(w5["multichain_matrix"])), (["base"], 1, ["base"]))
        e6, _ = self._page(frames, 6)
        self.assertEqual([r["seq"] for r in e6["items"]], [5, 6, 7])
        self.assertEqual(e6["evidence"]["records"], e6["items"])
        self.assertEqual((e6["total_count"], e6["truncated"], e6["next_offset"]), (7, True, 3))
        e7, _ = self._page(frames, 7)
        self.assertEqual([r["seq"] for r in e7["items"]], [2, 3, 4])
        c8, _ = self._page(frames, 8)
        self.assertEqual((c8["pair"]["slug"], c8["total_count"], c8["truncated"]), ("alpha-vs-beta", 2, False))
        self.assertTrue(frames[9]["result"]["isError"])

    def test_mcp_large_result_pages_instead_of_cutting_json(self) -> None:
        frames = self._mcp([self._call(1, "get_rpc_leaderboard", {"limit": 1000}),
                            self._call(2, "get_rpc_leaderboard", {"limit": 1000, "offset": 120})], prefix="/big")
        for i in (1, 2):
            res = frames[i]["result"]
            self.assertEqual(len(res["content"]), 1)
            page, text = self._page(frames, i)  # json.loads succeeding is the core guarantee
            self.assertLessEqual(len(text.encode("utf-8")), MAX_RESULT_BYTES)
            self.assertEqual(page["total_count"], 300)
            self.assertTrue(page["truncated"])
            self.assertGreater(len(page["items"]), 0)
            self.assertEqual(page["next_offset"], page["offset"] + len(page["items"]))
        self.assertEqual(self._page(frames, 2)[0]["items"][0]["provider"], "Bulk 121")


if __name__ == "__main__":
    unittest.main()
