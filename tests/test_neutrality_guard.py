"""Offline unit tests for scripts/check_neutrality.py (NR-01 .. NR-08)."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import random
import re
import shutil
import sys
import tempfile
import unittest
from dataclasses import astuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
# Fake secrets / PII are assembled at runtime so this file itself stays clean under the zero-exemption NR-06 scan.
FAKE_KEY = "k" + "_" + "secretkey1234567890"
FAKE_EMAIL = "ops.team" + "@" + "corp.io"
FAKE_BEARER = "Bearer" + " " + "abcdefghijklmnopqr"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "site"))

import build_site as site_gen  # noqa: E402
import check_neutrality as guard  # noqa: E402


def _clone_minimal_clean_repo(dst: pathlib.Path) -> pathlib.Path:
    for rel in (
        "docs/neutrality-policy.md",
        "docs/architecture.md",
        "config/providers.example.json",
        "collector/probe_lib.py",
        "collector/probe_daemon.py",
        "site/build_site.py",
    ):
        src = REPO_ROOT / rel
        if not src.is_file():
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    return dst


def _write(root: pathlib.Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestNeutralityGuard(unittest.TestCase):
    def test_current_repo_and_dist_pass_zero_violations(self) -> None:
        baseline = REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cfg = REPO_ROOT / "config" / "providers.example.json"
        with tempfile.TemporaryDirectory() as td:
            dist_dir = pathlib.Path(td) / "dist"
            site_gen.build_site(baseline, dist_dir, cfg)
            violations = guard.run_audit(REPO_ROOT, dist_dir)
            self.assertEqual(violations, [], f"Unexpected violations: {violations}")

    def test_nr01_catches_private_rfc1918_and_optional_redactions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            (root / "docs" / "architecture.md").write_text("Internal host " + "10." + "24.0.8 or " + "192." + "168.1.5\n", encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-01", rules)

    def test_nr02_catches_topology_terms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            (root / "docs" / "architecture.md").write_text("We offer Self-Hosted nodes and Proxied chains.\n", encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-02", rules)

    def test_nr03_catches_hardcoded_provider_url_in_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            _write(root, "collector/bad_probe.py", 'URL = "https://api.blockvectra.com/v1/eth_mainnet/public"\n')
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-03", rules)

    def test_nr04_catches_selective_publication_phrasing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            (root / "docs" / "architecture.md").write_text("Plan: delay until #1 and hide weakness.\n", encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-04", rules)

    def test_nr05_and_nr06_catch_bad_probe_cloud_and_broken_placeholder_url(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            cfg_path = root / "config" / "providers.example.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["probe_regions"][0]["cloud_hint"] = "self-colocated-node"
            cfg["providers"][0]["public_eth_url"] = "https://mainnet.infura.io/v3/"
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-05", rules)
            self.assertIn("NR-06", rules)

    def test_nr06_catches_unsafe_onclick_and_secrets_in_dist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            dist = root / "dist"
            dist.mkdir()
            (dist / "index.html").write_text(
                "<html><body><button class='verify-btn' onclick=\"copyCmd('curl -H '\''a'\''')\">Verify</button>"
                f"<p>{FAKE_KEY}</p></body></html>",
                encoding="utf-8",
            )
            (dist / "llms.txt").write_text("# Incomplete digest\n", encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root, dist)}
            self.assertIn("NR-06", rules)
            self.assertIn("NR-08", rules)

    def test_nr06_verify_btn_checked_per_element_not_per_selector(self) -> None:
        style = "<style>.verify-btn { color:#fff; }</style><script>q('.verify-btn');</script>"
        disclosure = "<p>Transparency Disclosure: zero provider-colocated probes.</p>"
        ok_btn = '<button class="verify-btn" type="button" data-cmd="curl -sS x" onclick="copyCmd(this)">Verify</button>'
        cases = {"status/index.html": (style + disclosure, False),
                 "index.html": (style + disclosure + ok_btn + ok_btn.replace(' data-cmd="curl -sS x"', ""), True)}
        for page, (body, bad) in cases.items():
            with self.subTest(page=page), tempfile.TemporaryDirectory() as td:
                root = _clone_minimal_clean_repo(pathlib.Path(td))
                _write(root, f"dist/{page}", f"<html><body>{body}</body></html>")
                hits = [v for v in guard.run_audit(root, root / "dist") if v.rule_id == "NR-06" and "verify-btn" in v.detail]
                self.assertEqual(bool(hits), bad, hits)

    def test_nr06_catches_placeholder_url_in_public_chains(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            cfg_path = root / "config" / "providers.example.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["providers"][0]["public_chains"] = {"arbitrum": "https://arbitrum-mainnet.example.org/v3/"}
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            details = [v.detail for v in guard.run_audit(root) if v.rule_id == "NR-06"]
            self.assertTrue(any("placeholder" in d for d in details), details)

    def test_tf_mjs_systemd_and_aggregator_violations_are_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            _write(root, "deploy/terraform/main.tf", 'resource "x" "probe" { ip = "' + "10." + '0.0.9" }\n')
            _write(root, "deploy/terraform/terraform.tfvars.example", 'region = "Self-Hosted"\n')
            _write(root, "packages/cli-mcp/bin/sample.mjs", 'const URL = "https://api.blockvectra.com/v1/eth_mainnet/public";\n')
            _write(root, "deploy/systemd/probe.service", "Description=probe on " + "192." + "168.10.2\n")
            _write(root, "aggregator/bad.py", 'URL = "https://api.blockvectra.com/v1/eth_mainnet/public"\n')
            hits = {(v.rule_id, v.path) for v in guard.run_audit(root)}
            self.assertIn(("NR-01", "deploy/terraform/main.tf"), hits)
            self.assertIn(("NR-02", "deploy/terraform/terraform.tfvars.example"), hits)
            self.assertIn(("NR-03", "packages/cli-mcp/bin/sample.mjs"), hits)
            self.assertIn(("NR-01", "deploy/systemd/probe.service"), hits)
            self.assertIn(("NR-03", "aggregator/bad.py"), hits)

    def test_nr07_catches_missing_jsonrpc_error_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            (root / "collector" / "probe_lib.py").write_text("GLOBAL_COMPETITORS = []\n", encoding="utf-8")
            rules = {v.rule_id for v in guard.run_audit(root)}
            self.assertIn("NR-07", rules)


class TestProbeRegionAndValidatorBehaviour(unittest.TestCase):
    """NR-05 / NR-07 must judge real content and real behaviour, never counts or matching strings."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = _clone_minimal_clean_repo(pathlib.Path(tmp.name))
        self.lib_src = (self.root / "collector" / "probe_lib.py").read_text(encoding="utf-8")
        self.daemon_src = (self.root / "collector" / "probe_daemon.py").read_text(encoding="utf-8")
        self.assertEqual(guard.run_audit(self.root), [])

    def _nr05(self, mutate) -> list[str]:
        cfg = json.loads((REPO_ROOT / "config" / "providers.example.json").read_text(encoding="utf-8"))
        mutate(cfg)
        out: list[guard.Violation] = []
        guard._check_probe_regions(cfg, "config/providers.example.json", out)
        self.assertLessEqual({v.rule_id for v in out}, {"NR-05"})
        return [v.detail for v in out]

    def _nr07(self, lib: str | None = None, daemon: str | None = None) -> list[str]:
        _write(self.root, "collector/probe_lib.py", self.lib_src if lib is None else lib)
        _write(self.root, "collector/probe_daemon.py", self.daemon_src if daemon is None else daemon)
        out: list[guard.Violation] = []
        guard._check_collector_contract(self.root, out)
        self.assertLessEqual({v.rule_id for v in out}, {"NR-07"})
        return [v.detail for v in out]

    def test_nr05_eight_copies_of_seoul_are_rejected_end_to_end(self) -> None:
        cfg_path = self.root / "config" / "providers.example.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        seoul = next(r for r in cfg["probe_regions"] if r["city"] == "Seoul")
        cfg["probe_regions"] = [dict(seoul) for _ in range(8)]
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        details = " | ".join(v.detail for v in guard.run_audit(self.root) if v.rule_id == "NR-05")
        for needle in ("id must be unique", "city must be unique", "(got 1)"):
            self.assertIn(needle, details)

    def test_nr05_region_cloud_and_tier_fields(self) -> None:
        def region(**kw):
            return lambda cfg: cfg["probe_regions"][0].update(kw)

        def top(**kw):
            return lambda cfg: cfg.update(kw)

        self.assertEqual(self._nr05(lambda cfg: None), [])
        self.assertEqual(self._nr05(lambda cfg: cfg.update(probe_regions=cfg["probe_regions"][-8:])), [], "8 cities stay the minimum")
        policy = {"isolation": "strict_public_paid_separation", "public": "p", "paid": "k"}
        cases = [
            (region(id=""), "id must be non-empty"), (region(id="ap-sel"), "id must be unique"),
            (region(city=" "), "city must be non-empty"), (region(city="seoul"), "city must be unique"),
            (region(continent="XX"), "continent"), (region(continent=None), "continent"), (region(continent=["EU"]), "continent"),
            (region(cloud_hint=""), "cloud_hint"), (region(cloud_hint="Provider Colocated DC"), "cloud_hint"),
            (region(cloud_hint="BlockVectra-dc1"), "cloud_hint"), (region(cloud_hint="quick_node metal"), "cloud_hint"),
            (lambda cfg: cfg.update(probe_regions=cfg["probe_regions"][-7:]), "(got 7)"),
            (lambda cfg: cfg.update(probe_regions=[r for r in cfg["probe_regions"] if r["city"] != "Seoul"]), "including Seoul"),
            (lambda cfg: cfg["probe_regions"].append("x"), "JSON objects"),
            (top(probe_regions=None), "(got 0)"), (top(forbidden_clouds=[]), "forbidden_clouds"),
            (top(forbidden_clouds="provider-colocated"), "forbidden_clouds"), (top(forbidden_clouds=["", "x"]), "forbidden_clouds"),
            (top(tier_policy="strict_public_paid_separation"), "tier_policy"), (top(tier_policy={}), "tier_policy"),
            (top(tier_policy={"note": "x"}), "tier_policy"), (top(tier_policy={**policy, "paid": " "}), "tier_policy"),
            (top(tier_policy={**policy, "isolation": "none"}), "tier_policy"),
        ]
        for i, (mutate, needle) in enumerate(cases):
            with self.subTest(case=i, needle=needle):
                details = self._nr05(mutate)
                self.assertTrue(any(needle in d for d in details), details)

    def test_nr05_region_fields_must_be_real_strings(self) -> None:
        bad = (["Frankfurt"], 123, 1.5, True, False, None, {"v": "x"}, "", " ")
        for field in ("id", "city", "continent", "cloud_hint"):
            for value in bad:
                with self.subTest(field=field, value=value):
                    details = self._nr05(lambda cfg, f=field, v=value: cfg["probe_regions"][0].update({f: v}))
                    self.assertIn(f"probe_regions[0] {field} must be non-empty str (got {type(value).__name__})", details)
            with self.subTest(field=field, value="absent"):
                details = self._nr05(lambda cfg, f=field: cfg["probe_regions"][0].pop(f))
                self.assertIn(f"probe_regions[0] {field} must be non-empty str (got NoneType)", details)

    def test_nr05_region_id_format_is_strict(self) -> None:
        want = "probe_regions[0] id must match ^[a-z]{2,4}-[a-z0-9]{2,6}$"
        for value in ("EU-FRA", "eu-FRA", "eu_fra", "eufra", "e-fra", "europ-fra", "eu-f", "eu-frankfu", "eu-fra-1",
                      "eu-fra\n", " eu-fra", "\u0435u-fra"):
            with self.subTest(value=value):
                self.assertEqual(self._nr05(lambda cfg, v=value: cfg["probe_regions"][0].update(id=v)), [want])
        for value in ("eu-fr", "ap-sg1", "apac-tokyo1"):
            with self.subTest(value=value):
                self.assertEqual(self._nr05(lambda cfg, v=value: cfg["probe_regions"][0].update(id=v)), [])
        cfg_path = self.root / "config" / "providers.example.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["probe_regions"][0].update(id="EU-FRA", cloud_hint=True)
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual([(v.rule_id, v.detail) for v in guard.run_audit(self.root)], [
            ("NR-05", "probe_regions[0] cloud_hint must be non-empty str (got bool)"), ("NR-05", want)])

    def test_nr07_always_true_or_missing_validators_fail_the_truth_table(self) -> None:
        self.assertEqual(len(guard.NR07_TRUTH_TABLE), 8)
        self.assertEqual(self._nr07(), [])
        always_true = ('\n\ndef parse_and_validate_jsonrpc(raw_body):\n    return True, "0x10", None\n'
                       '\n\ndef validate_jsonrpc_payload(raw_body):\n    return True, None\n')
        details = self._nr07(lib=self.lib_src + always_true)
        # 7 invalid bodies x 3 functions: ``_bench_sample_error`` delegates its body check to the wrapper.
        self.assertEqual(len([d for d in details if "truth table" in d]), 21, details)
        only_wrapper = self._nr07(lib=self.lib_src + always_true.split("\n\n\n")[1])
        self.assertEqual(len(only_wrapper), 14, only_wrapper)
        commented = "# def parse_and_validate_jsonrpc(raw_body): ...\n# def validate_jsonrpc_payload(raw_body): ...\n"
        self.assertEqual(len(self._nr07(lib=commented)), 24 + len(guard.NR07_BAD_HTTP_CODES))
        for broken in ("def broken(:\n", "raise SystemExit(0)\n", "import module_that_does_not_exist_rv\n"):
            with self.subTest(broken=broken):
                self.assertTrue(any("cannot be loaded" in d for d in self._nr07(lib=broken)))

    def test_nr07_each_semantic_regression_is_named(self) -> None:
        for old, new, case in (
            ('if "error" in obj and obj["error"] is not None:', "if False:", "JSON-RPC error beside a result"),
            ('if obj["result"] is None:', "if False:", "null result"),
            (", parse_constant=_reject_json_constant", "", "NaN constant"),
        ):
            with self.subTest(case=case):
                self.assertEqual(self.lib_src.count(old), 1)
                details = self._nr07(lib=self.lib_src.replace(old, new))
                self.assertEqual(len(details), 3, details)
                self.assertTrue(all(case in d for d in details), details)

    def test_nr07_degraded_bench_sample_error_is_reported(self) -> None:
        prefix = "JSON-RPC validator fails truth table (_bench_sample_error: "
        cases = [case for case, _raw, _want in guard.NR07_TRUTH_TABLE]
        valid, bodies = cases[:1], cases[1:]
        http = [f"HTTP {code} with a valid result" for code in guard.NR07_BAD_HTTP_CODES]
        self.assertTrue({"000", "204", "429", "500"} <= set(guard.NR07_BAD_HTTP_CODES))
        substring = ["JSON-RPC error beside a result", "null result", "malformed JSON", "NaN constant"]
        for body, want in (
            ("return None", bodies + http),
            ("return validate_jsonrpc_payload(body.decode())[1]", http),
            ("return None if code == '200' else 'http'", bodies),
            ("return None if code == '200' and b'\"result\"' in body else 'bad'", substring),
            ("return 'bad'", valid), ("return ''", cases + http), ("return False", cases + http),
            ("raise ValueError", cases + http), ("raise SystemExit(0)", cases + http),
        ):
            with self.subTest(body=body):
                lib = f"{self.lib_src}\n\ndef _bench_sample_error(method, code, body):\n    {body}\n"
                self.assertEqual(self._nr07(lib=lib), [f"{prefix}{case})" for case in want])
                self.assertEqual({v.rule_id for v in guard.run_audit(self.root)}, {"NR-07"})
        missing = self.lib_src.replace("def _bench_sample_error(", "def _bench_sample_error_gone(")
        self.assertNotEqual(missing, self.lib_src)
        self.assertEqual(len(self._nr07(lib=missing)), len(cases + http))

    def test_nr07_daemon_must_call_the_validator_outside_comments_and_strings(self) -> None:
        call = "ok, result, err = lib.parse_and_validate_jsonrpc(raw)"
        self.assertIn(call, self.daemon_src)
        fakes = (self.daemon_src.replace(call, f"ok, result, err = True, raw, None  # {call}"),
                 f'"""{call}"""\n', "def parse_and_validate_jsonrpc(raw):\n    return True, raw, None\n", "def broken(:\n")
        for i, source in enumerate(fakes):
            with self.subTest(fake=i):
                self.assertEqual(self._nr07(daemon=source),
                                 ["Probe daemon never calls parse_and_validate_jsonrpc in executable code"])
        (self.root / "collector" / "probe_daemon.py").unlink()
        self.assertIn("Missing collector/probe_daemon.py", [v.detail for v in guard.run_audit(self.root)])

    def test_nr07_isolated_loading_leaves_no_global_state_or_bytecode(self) -> None:
        modules, path = dict(sys.modules), list(sys.path)
        self.assertEqual(self._nr07(lib="import sys\nsys.path.insert(0, '/nonexistent')\n" + self.lib_src.replace(
            "from __future__ import annotations\n", "", 1)), [])
        self.assertEqual(sys.path, path)
        self.assertEqual({k: v for k, v in sys.modules.items() if k in modules}, modules)
        self.assertFalse([m for m in set(sys.modules) - set(modules) if "probe_lib" in m])
        self.assertFalse(list(self.root.rglob("__pycache__")))


_FAST_PATH_FRAGMENTS = [
    "10." + "0.0.1", "192." + "168.1.10", "self-hosted", "\u017felf_hosted",
    "Prox\u0130ed", "prox\u0131ed", "(PROXY)", '"node (self)"', "'(Self)'", "hide weakness", "delay until #1",
    "k" + "_abcdefghijklmnop", "\u212a_ABCDEFGHIJKLMNOP", "ghp_" + "a" * 22, "SK-" + "b" * 21,
    FAKE_BEARER, FAKE_EMAIL, "a" + "@" + "example.com", "x" + "@" + "rpcvitals.com", "ops@rpcvitals.com", 'onclick="copyCmd(\'x\')"',
    "https://API.BLOCKVECTRA.com/v1", "docs-demo.quiknode.pro", "eth.drpc.org",
    "g.alchemy.com", "rpc.ankr.com", "mainnet.infura.io", "ethereum-rpc.publicnode.com", "mainnet.gateway.tenderly.co",
    "privileged-provider Δ", "Infrastructure Sponsorship is  transparently disclosed", "sponsorship",
    "@decorator", "risk-free", "check_value", "def f(self):", "plain text", "é",
]
_LINE_SEPS = ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029", " ", ""]


def _exhaustive_scan(path: pathlib.Path, rel: str, *, is_dist: bool) -> list[tuple]:
    if not is_dist and rel == f"config/{guard._PRIVATE_REDACTIONS_FILE}":
        return []
    out: list = []
    rule_def = not is_dist and rel in guard.RULE_DEF_FILES
    is_code = (not is_dist) and any(rel.startswith(pre) and path.suffix == suf for pre, suf in guard.CODE_SCOPES)
    onclick = is_dist and path.name == "index.html"
    for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        guard._check_line(line, lineno, rel, is_code=is_code, onclick_scope=onclick, violations=out,
                          is_dist=is_dist, rule_def=rule_def)
    return [astuple(v) for v in out]


class TestNeutralityFastPath(unittest.TestCase):
    def test_fold_is_ignorecase_equivalent_and_offset_preserving(self) -> None:
        everything = "".join(chr(c) for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF)
        self.assertEqual(len(guard._fold(everything)), len(everything))
        letters = {ch for anchor in guard._FAST_CODE_ANCHORS for ch in anchor if ch.isascii() and ch.isalpha()}
        for letter in sorted(letters):
            for m in re.finditer(f"(?i){letter}", everything):
                self.assertEqual(guard._fold(m.group()), letter, f"U+{ord(m.group()):04X} ~ {letter}")

    def test_fast_path_matches_exhaustive_line_scan(self) -> None:
        rnd = random.Random(20261218)
        targets = ["collector/a.py", "site/b.py", "aggregator/c.py", "packages/cli-mcp/bin/d.mjs", "docs/e.md",
                   "deploy/f.tfvars.example", "dist/index.html", "dist/g.json",
                   "docs/neutrality-policy.md", "dist/api/v1/leaderboard.md", "dist/_headers"]
        seen_rules: set[str] = set()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            for i in range(400):
                rel = targets[i % len(targets)]
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                body = "".join(rnd.choice(_FAST_PATH_FRAGMENTS) + rnd.choice(["", " ", "x", "_", "é"]) + rnd.choice(_LINE_SEPS)
                               for _ in range(rnd.randint(0, 20)))
                path.write_text(body, encoding="utf-8", newline="")
                is_dist = rel.startswith("dist/")
                got: list = []
                guard._scan_text_file(path, rel, is_dist=is_dist, violations=got)
                want = _exhaustive_scan(path, rel, is_dist=is_dist)
                self.assertEqual([astuple(v) for v in got], want, rel)
                seen_rules.update(v[0] for v in want)
        self.assertTrue({"NR-01", "NR-02", "NR-03", "NR-04", "NR-06", "NR-08"} <= seen_rules, seen_rules)

    def test_iter_files_prunes_vcs_and_tool_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            for skipped in (".git/x", ".venv/lib", "__pycache__", ".terraform/modules"):
                (root / skipped).mkdir(parents=True)
                (root / skipped / "leak.md").write_text("Internal " + "10." + "0.0.1\n", encoding="utf-8")
            _write(root, "docs/zz/nested.md", "ok\n")
            files = list(guard._iter_files(root))
            self.assertEqual(files, sorted(files))
            self.assertIn(root / "docs" / "zz" / "nested.md", files)
            self.assertFalse([p for p in files if p.name == "leak.md"], files)
            self.assertEqual(guard.run_audit(root), [])


class TestNeutralityGapClosure(unittest.TestCase):
    def test_text_suffixes_and_exact_edge_filenames_are_scanned(self) -> None:
        for suffix in (".py", ".sh", ".md", ".json", ".yml", ".yaml", ".html", ".txt", ".toml", ".mjs", ".js",
                       ".css", ".svg", ".jsonl", ".tf", ".tfvars", ".service", ".timer", ".example"):
            self.assertIn(suffix, guard.TEXT_SUFFIXES)
            self.assertTrue(guard._is_scanned("x" + suffix.upper()), suffix)
        self.assertEqual(guard.EXACT_FILENAMES, {"_headers", "_redirects"})

    def test_edge_files_are_audited_in_repo_and_dist(self) -> None:
        rels = ("site/static/_headers", "site/static/_redirects", "site/static/app.js", "site/static/app.css",
                "site/static/logo.svg", "data/evidence/latest.jsonl")
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            for rel in rels:
                _write(root, rel, "x-origin: " + "10." + "1.2.3\n")
            dist = root / "dist"
            for rel in ("_headers", "_redirects", "api/v1/evidence/latest.jsonl", "assets/app.js", "logo.svg"):
                _write(dist, rel, '{"note": "Self-Hosted"}\n')
            hits = {(v.rule_id, v.path) for v in guard.run_audit(root, dist)}
            for rel in rels:
                self.assertIn(("NR-01", rel), hits)
            for rel in ("_headers", "_redirects", "api/v1/evidence/latest.jsonl", "assets/app.js", "logo.svg"):
                self.assertIn(("NR-02", f"dist/{rel}"), hits)

    def test_rule_def_files_cannot_bypass_nr06_secret_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            for i, rel in enumerate(sorted(guard.RULE_DEF_FILES)):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                body = path.read_text(encoding="utf-8") if path.is_file() else ""
                path.write_text(body + ("\n" + (FAKE_KEY, FAKE_EMAIL, FAKE_BEARER)[i % 3] + "\n"), encoding="utf-8")
            hits = {(v.rule_id, v.path) for v in guard.run_audit(root)}
            for rel in guard.RULE_DEF_FILES:
                self.assertIn(("NR-06", rel), hits)

    def test_violation_reports_never_echo_matched_text(self) -> None:
        sensitive = [FAKE_KEY, FAKE_EMAIL, FAKE_BEARER, "10." + "9.8.7", "Self-Hosted", "hide weakness", "privileged-provider Δ"]
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            _write(root, "docs/architecture.md", "\n".join(sensitive) + "\n")
            _write(root, "collector/bad.py", 'H = "privileged-provider Δ"; URL = "https://g.alchemy.com/v2/x"\n')
            _write(root, "dist/api/v1/leaderboard.md", "| privileged-provider Δ |\n" + FAKE_KEY + "\n")
            violations = guard.run_audit(root, root / "dist")
            self.assertGreaterEqual(len(violations), 7)
            for v in violations:
                for needle in sensitive + ["g.alchemy.com"]:
                    self.assertNotIn(needle, v.detail, v)
            for argv in (["--root", str(root), "--dist", str(root / "dist")],
                         ["--root", str(root), "--dist", str(root / "dist"), "--json"]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(guard.main(argv), 1)
                report = out.getvalue() + err.getvalue()
                self.assertIn("NR-06", report)
                for needle in sensitive:
                    self.assertNotIn(needle, report)

    def test_dist_privileged_headers_and_hollow_sponsor_claim_blocked(self) -> None:
        hollow = "Infrastructure sponsorship is " + "transparently disclosed."
        good = "Transparency Disclosure: zero provider-colocated probes; Neutrality & Disclosure"
        with tempfile.TemporaryDirectory() as td:
            root = _clone_minimal_clean_repo(pathlib.Path(td))
            dist = root / "dist"
            _write(dist, "index.html", f"<footer>{good}</footer>\n")
            _write(dist, "llms.txt", f"## Neutrality & Disclosure\n- {good}\n")
            self.assertEqual(guard.run_audit(root, dist), [])
            _write(dist, "api/v1/leaderboard.md", "| Block | privileged-provider Δ |\n")
            _write(dist, "index.html", f"<footer>{good}; {hollow}</footer>\n")
            _write(dist, "llms.txt", "## Neutrality & Disclosure\n")
            hits = {(v.rule_id, v.path, v.line) for v in guard.run_audit(root, dist)}
            self.assertIn(("NR-03", "dist/api/v1/leaderboard.md", 1), hits)
            self.assertIn(("NR-08", "dist/index.html", 1), hits)
            self.assertIn(("NR-08", "dist/llms.txt", 0), hits)


if __name__ == "__main__":
    unittest.main()
