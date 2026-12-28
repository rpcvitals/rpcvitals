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
