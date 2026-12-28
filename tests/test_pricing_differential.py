#!/usr/bin/env python3
"""Cross-language TCO differential tests across Python, browser PRICING_JS, and Node CLI (zero drift)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "site"), str(ROOT / "collector")]

import assets  # noqa: E402
import leaderboard  # noqa: E402
import pricing_model  # noqa: E402
import render_pricing_page  # noqa: E402


class TestPricingDifferential(unittest.TestCase):
    def test_20000_catalog_cells_zero_diff_across_python_browser_js_and_node_cli(self) -> None:
        cfg = leaderboard.load_config(ROOT / "config" / "providers.example.json")
        wl = leaderboard.load_workloads(ROOT / "config" / "workloads.json")
        pdoc = pricing_model.compute_pricing_catalog({}, cfg=cfg, workloads=wl)
        rows = pdoc["providers"]
        mixes = {k: p["mix"] for k, p in pdoc["workload_presets"].items()}
        mixes["standard"] = pdoc["standard_mix_weights"]
        wire = [
            {k: r[k] if k == "has_paid_tier" else render_pricing_page._jnum(r.get(k))
             for k in render_pricing_page.PRICING_KEYS}
            for r in rows
        ]

        js = (
            "import {computeScenarioBill as bill} from './packages/cli-mcp/bin/rpcvitals-pricing.mjs';\n"
            "import fs from 'node:fs';\n"
            "const [rs, wire, ms] = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const vol = {value: 0};\n"
            "const out = [];\n"
            "const mkCell = () => { const c = {textContent: '', green: false, setAttribute(k, v) { if (k === 'data-v') this.v = v === '' ? null : Number(v); }}; c.classList = {toggle(cls, on) { if (cls === 'cell-green') c.green = Boolean(on); }}; return c; };\n"
            "const domRows = wire.map(d => ({getAttribute: () => JSON.stringify(d), _cells: {'.tco-bill': mkCell(), '.tco-eff': mkCell()}, "
            "querySelector(sel) { return this._cells[sel]; }}));\n"
            "const document = {addEventListener(){}, querySelector(){return null;}, getElementById: id => id === 'tco-vol' ? vol : {tBodies: [{rows: domRows}]}};\n"
            + assets.PRICING_JS + "\n"
            "for (const [k, m] of Object.entries(ms)) {\n"
            "  for (let v = 1; v <= 500; v++) {\n"
            "    tcoMix = m; vol.value = v; tcoCalc();\n"
            "    rs.forEach((r, i) => out.push([k, v, i, domRows[i]._bc.v, bill(r, v, m), domRows[i]._bc.green]));\n"
            "  }\n"
            "}\n"
            "console.log(JSON.stringify(out));\n"
        )
        raw = subprocess.check_output(
            ["node", "--input-type=module", "-e", js],
            input=json.dumps([rows, wire, mixes]).encode("utf-8"),
            cwd=str(ROOT),
        )
        data = json.loads(raw)
        self.assertEqual(len(data), len(rows) * len(mixes) * 500)
        diffs: list[tuple] = []
        wallet_10m_greens: list[str] = []
        for k, v, i, ui_v, cli_v, is_green in data:
            r = rows[i]
            if r["has_paid_tier"]:
                upr = pricing_model._units_per_request_dec(r, mixes[k])
                py_v = pricing_model.monthly_usd(
                    r.get("usd_per_1m_cu"), upr, v, r.get("free_included_units"), r.get("entry_base_usd_mo")
                )
            else:
                py_v = None
            if not (py_v == ui_v == cli_v):
                diffs.append((r["provider"], k, v, py_v, ui_v, cli_v))
            if k == "wallet_app" and v == 10 and is_green:
                wallet_10m_greens.append(r["provider"])
        self.assertEqual(diffs, [], f"Found {len(diffs)} TCO diffs; first 5: {diffs[:5]}")
        # $0 verified commercial bill (dRPC at 10M wallet_app) must be highlighted as lowest cost.
        self.assertEqual(wallet_10m_greens, ["dRPC"])

        # Preset monthly_usd must equal explicit volume calculation.
        for r in rows:
            for pkey, preset in pdoc["workload_presets"].items():
                if not r["has_paid_tier"]:
                    self.assertIsNone(r["preset_monthly_usd"][pkey])
                    continue
                upr = pricing_model._units_per_request_dec(r, preset["mix"])
                expected = pricing_model.monthly_usd(
                    r.get("usd_per_1m_cu"), upr, preset["monthly_reqs_m"],
                    r.get("free_included_units"), r.get("entry_base_usd_mo"),
                )
                self.assertEqual(r["preset_monthly_usd"][pkey], expected)

    def test_synthetic_edge_cases_agree_across_all_three_engines(self) -> None:
        cases = [
            ("missing_unit", {"has_paid_tier": True, "usd_per_1m_cu": 0.5, "eth_call_cu": None, "block_number_cu": 10, "getlogs_cu_per_call": 20, "archive_cu_multiplier": 1.0}, 50, {"eth_call": 0.6, "eth_blockNumber": 0.4}, None),
            ("zero_archive_mult", {"has_paid_tier": True, "usd_per_1m_cu": 1.0, "eth_call_cu": 50, "block_number_cu": 1, "getlogs_cu_per_call": 1, "archive_cu_multiplier": 0.0, "archive_cu": 0.0}, 1, {"archive_read": 1.0}, 0.0),
            ("zero_rate_with_base_fee", {"has_paid_tier": True, "usd_per_1m_cu": 0.0, "eth_call_cu": 10, "block_number_cu": 10, "getlogs_cu_per_call": 10, "archive_cu_multiplier": 1.0, "entry_base_usd_mo": 19.0}, 10, {"eth_call": 1.0}, 19.0),
            ("exact_half_cent_0_125", {"has_paid_tier": True, "usd_per_1m_cu": 0.125, "eth_call_cu": 1, "block_number_cu": 1, "getlogs_cu_per_call": 1, "archive_cu_multiplier": 1.0}, 1, {"eth_call": 1.0}, 0.13),
            ("high_precision_unit", {"has_paid_tier": True, "usd_per_1m_cu": 1.0, "eth_call_cu": 1.000049, "block_number_cu": 1, "getlogs_cu_per_call": 1, "archive_cu_multiplier": 1.0}, 500, {"eth_call": 1.0}, 500.02),
            ("unknown_method_nonzero", {"has_paid_tier": True, "usd_per_1m_cu": 1.0, "eth_call_cu": 10}, 10, {"eth_unknown": 1.0}, None),
            ("negative_weight", {"has_paid_tier": True, "usd_per_1m_cu": 1.0, "eth_call_cu": 10}, 10, {"eth_call": -1.0}, None),
            ("public_only_no_paid", {"has_paid_tier": False, "usd_per_1m_cu": 0.0, "eth_call_cu": 1}, 10, {"eth_call": 1.0}, None),
        ]
        js = (
            "import {computeScenarioBill as bill} from './packages/cli-mcp/bin/rpcvitals-pricing.mjs';\n"
            "import fs from 'node:fs';\n"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const vol = {value: 0};\n"
            "const mkCell = () => ({textContent: '', classList: {toggle(){}}, setAttribute(k, v) { if (k === 'data-v') this.v = v === '' ? null : Number(v); }});\n"
            "const out = [];\n"
            "for (const [name, row, v, mix] of cases) {\n"
            "  const domRow = {getAttribute: () => JSON.stringify(row), _cells: {'.tco-bill': mkCell(), '.tco-eff': mkCell()}, querySelector(sel) { return this._cells[sel]; }};\n"
            "  globalThis.document = {addEventListener(){}, querySelector(){return null;}, getElementById: id => id === 'tco-vol' ? vol : {tBodies: [{rows: [domRow]}]}};\n"
            + assets.PRICING_JS + "\n"
            "  tcoMix = mix; vol.value = v; tcoCalc();\n"
            "  out.push([name, domRow._bc.v, bill(row, v, mix)]);\n"
            "}\n"
            "console.log(JSON.stringify(out));\n"
        )
        js_out = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", js],
            input=json.dumps([[n, r, v, m] for n, r, v, m, _ in cases]).encode("utf-8"),
            cwd=str(ROOT),
        ))
        for (name, row, v, mix, expected), (_, ui_v, cli_v) in zip(cases, js_out):
            if row.get("has_paid_tier") is False:
                py_v = None
            else:
                upr = pricing_model._units_per_request_dec(row, mix)
                py_v = pricing_model.monthly_usd(
                    row.get("usd_per_1m_cu"), upr, v, row.get("free_included_units"), row.get("entry_base_usd_mo")
                )
            self.assertEqual((py_v, ui_v, cli_v), (expected, expected, expected), f"edge case {name} diverged")

    def test_conflicting_method_units_raises(self) -> None:
        bad_wl = {"pricing_catalog": {"providers": {
            "bad": {"has_paid_tier": True, "usd_per_1m_cu": 0.1, "getlogs_cu_per_call": 4, "method_units": {"eth_getLogs": 1}}
        }}}
        with self.assertRaises(ValueError):
            pricing_model.compute_pricing_catalog({}, cfg={"providers": []}, workloads=bad_wl)


if __name__ == "__main__":
    unittest.main()
