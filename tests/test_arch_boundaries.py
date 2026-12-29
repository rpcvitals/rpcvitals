#!/usr/bin/env python3
"""Architecture boundary, import-DAG acyclicity, zero sys.path.insert, and scoring overflow guards."""

from __future__ import annotations

import ast
import json
import math
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _d in (ROOT / "collector", ROOT / "site"):
    if str(_d) not in sys.path:
        sys.path.append(str(_d))

import build_site  # noqa: E402
import scoring  # noqa: E402

PROD_DIRS = ("site", "collector", "aggregator", "scripts")


def _module_graph() -> tuple[dict[str, set[str]], dict[str, pathlib.Path]]:
    """Build full static + lazy AST import graph across production Python modules."""
    mod_to_path: dict[str, pathlib.Path] = {}
    short_to_full: dict[str, str] = {}
    for d in PROD_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*.py")):
            if p.name == "__init__.py":
                continue
            full = f"{d}.{p.stem}"
            mod_to_path[full] = p
            short_to_full[p.stem] = full

    graph: dict[str, set[str]] = {m: set() for m in mod_to_path}
    for full, path in mod_to_path.items():
        pkg = full.split(".", 1)[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in mod_to_path:
                        graph[full].add(name)
                    elif name.split(".")[0] in short_to_full:
                        target = short_to_full[name.split(".")[0]]
                        if target != full:
                            graph[full].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.module:
                        cand = f"{pkg}.{node.module}"
                        if cand in mod_to_path and cand != full:
                            graph[full].add(cand)
                    else:
                        for alias in node.names:
                            cand = f"{pkg}.{alias.name}"
                            if cand in mod_to_path and cand != full:
                                graph[full].add(cand)
                elif node.module:
                    if node.module in mod_to_path and node.module != full:
                        graph[full].add(node.module)
                    elif node.module in PROD_DIRS:
                        for alias in node.names:
                            cand = f"{node.module}.{alias.name}"
                            if cand in mod_to_path and cand != full:
                                graph[full].add(cand)
                    elif node.module.split(".")[0] in short_to_full:
                        target = short_to_full[node.module.split(".")[0]]
                        if target != full:
                            graph[full].add(target)
    return graph, mod_to_path


def _find_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan SCC: any strongly connected component with size > 1 is a cycle."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            scc: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                scc.append(w)
                if w == v:
                    break
            if len(scc) > 1:
                cycles.append(sorted(scc))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return cycles


class TestArchitectureBoundaries(unittest.TestCase):
    def test_zero_import_cycles_including_lazy_imports(self) -> None:
        graph, _ = _module_graph()
        cycles = _find_cycles(graph)
        self.assertEqual(cycles, [], f"Found cyclic import SCCs: {cycles}")

    def test_zero_sys_path_insert_in_production_modules(self) -> None:
        hits: list[str] = []
        for d in PROD_DIRS:
            for p in sorted((ROOT / d).glob("*.py")):
                for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                    if "sys.path.insert" in line:
                        hits.append(f"{p.relative_to(ROOT)}:{lineno}: {line.strip()}")
        self.assertEqual(hits, [], f"sys.path.insert forbidden in production code: {hits}")

    def test_scoring_extreme_finite_weights_never_overflow(self) -> None:
        sample = {
            "provider": "Alpha",
            "latency_p50_ms": 25.0,
            "latency_p95_ms": 40.0,
            "freshness_delta_ms": 100.0,
            "uptime_pct": 99.9,
            "error_rate": 0.001,
            "effective_usd_per_1m_mix": 2.0,
        }
        extreme_weights = {
            "global_latency": 1e308,
            "block_freshness": 1e308,
            "total_data_freshness": 0.2,
            "method_consistency": 0.15,
            "reliability_ws": 0.1,
            "efficiency_value": 0.1,
        }
        res = scoring.score_provider(sample, weights=extreme_weights)
        for k in ("overall_score", "score_lo", "score_hi"):
            val = res[k]
            self.assertIsNotNone(val, k)
            self.assertTrue(math.isfinite(val), f"{k} was non-finite: {val}")
            self.assertGreaterEqual(val, 0.0)
            self.assertLessEqual(val, 100.0)
        # Serializing with allow_nan=False must succeed.
        json.dumps(res, allow_nan=False)

    def test_build_site_write_rejects_nan_with_allow_nan_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                build_site._write(pathlib.Path(td) / "bad.json", {"score": float("nan")})
            with self.assertRaises(ValueError):
                build_site._write(pathlib.Path(td) / "inf.json", {"score": float("inf")})

    def test_fixed_generated_at_utc_reproducible_byte_identical_build(self) -> None:
        baseline = ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cfg = ROOT / "config" / "providers.example.json"
        fixed_ts = "2026-12-28T00:00:00Z"
        with tempfile.TemporaryDirectory() as td:
            d1 = pathlib.Path(td) / "build1"
            d2 = pathlib.Path(td) / "build2"
            build_site.build_site(baseline, d1, cfg, generated_at_utc=fixed_ts)
            build_site.build_site(baseline, d2, cfg, generated_at_utc=fixed_ts)
            f1 = sorted(p.relative_to(d1).as_posix() for p in d1.rglob("*") if p.is_file())
            f2 = sorted(p.relative_to(d2).as_posix() for p in d2.rglob("*") if p.is_file())
            self.assertEqual(f1, f2)
            self.assertGreater(len(f1), 100)
            diffs = [rel for rel in f1 if (d1 / rel).read_bytes() != (d2 / rel).read_bytes()]
            self.assertEqual(diffs, [], f"Non-deterministic files across identical fixed-time builds: {diffs[:10]}")


if __name__ == "__main__":
    unittest.main()
