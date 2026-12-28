#!/usr/bin/env python3
"""Zero-dependency Neutrality & Independence Gate for RPCVitals (NR-01 .. NR-08).

Enforces docs/neutrality-policy.md across source code, config, docs, baselines, and generated static
artifacts (dist/). Zero exemptions for business code or dist/; rule-definition files are exempt from
NR-01..NR-04 phrase rules only, never from the NR-06 secret/PII scan. Reports carry rule id, path, line
and a fixed description only -- matched text is never echoed, so a leaked secret cannot resurface in logs.
"""

from __future__ import annotations

import argparse
import bisect
import itertools
import json
import os
import pathlib
import re
import sys
from dataclasses import asdict, dataclass
from typing import Iterable

RULE_DEF_FILES = {
    "docs/neutrality-policy.md",
    "scripts/check_neutrality.py",
    "tests/test_neutrality_guard.py",
}

TEXT_SUFFIXES = frozenset({
    ".py", ".sh", ".md", ".json", ".yml", ".yaml", ".html", ".txt", ".toml", ".mjs", ".js", ".css", ".svg",
    ".jsonl", ".tf", ".tfvars", ".service", ".timer", ".example", ".ts",
})
# Suffix-less edge config files (Cloudflare Pages) that are published verbatim.
EXACT_FILENAMES = frozenset({"_headers", "_redirects"})
# (path prefix, suffix) pairs treated as executable code for NR-03 (no hardcoded provider domains / headers).
CODE_SCOPES = (
    ("collector/", ".py"), ("site/", ".py"), ("aggregator/", ".py"), ("packages/cli-mcp/bin/", ".mjs"),
    ("functions/", ".js"), ("functions/", ".mjs"), ("functions/", ".ts"),  # Cloudflare Pages Functions (e.g. /mcp)
)

NR01_INTERNAL_INFRA = re.compile(r"(?i)\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b")
_PRIVATE_REDACTIONS_FILE = "private-" + "redactions.json"


def load_private_redactions(root: pathlib.Path | None = None) -> list[re.Pattern[str]]:
    """Load optional private redaction regexes when present in the workspace."""
    return _load_private_config(root)[0]


def _load_private_config(root: pathlib.Path | None = None) -> tuple[list[re.Pattern[str]], set[str]]:
    candidates = [root / "config" / _PRIVATE_REDACTIONS_FILE] if root is not None else []
    candidates.append(pathlib.Path(__file__).resolve().parent.parent / "config" / _PRIVATE_REDACTIONS_FILE)
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            pats = [re.compile(p) for p in (data.get("patterns") or []) if isinstance(p, str) and p.strip()]
            priv_files = {str(x) for x in (data.get("private_only_files") or []) if str(x).strip()}
            return pats, priv_files
    return [], set()


def scan_private_redactions(root: pathlib.Path, patterns: list[re.Pattern[str]]) -> list[Violation]:
    """Zero-exemption scan of every text file under ``root`` against supplied redaction patterns."""
    if not patterns:
        return []
    out: list[Violation] = []
    for p in _iter_files(root):
        rel = _rel(p, root)
        if rel == f"config/{_PRIVATE_REDACTIONS_FILE}":
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            if any(rx.search(line) for rx in patterns):
                out.append(Violation("NR-01", rel, n, "Private internal identifier forbidden in public artifact"))
    return out

NR02_TOPOLOGY_TERMS = re.compile(
    r"(?i)\b(self[-_]hosted|proxied)\b|\(proxy\)|[\"'][^\"']*?\(self\)[\"']"
)

NR03_HARDCODED_PROVIDER_URLS = re.compile(
    r"(?i)(api\.blockvectra\.com|docs-demo\.quiknode\.pro"
    r"|eth\.drpc\.org|g\.alchemy\.com|rpc\.ankr\.com|mainnet\.infura\.io"
    r"|ethereum-rpc\.publicnode\.com|mainnet\.gateway\.tenderly\.co)"
)

NR03_PRIVILEGED_HEADERS = re.compile(r"(?i)\bprivileged[- ]provider\s*Δ")

NR04_SELECTIVE_PUBLISH = re.compile(r"(?i)\b(?:hide\s+weakness|delay\s+until\s+#1|selective\s+publish)\b")

# Sponsorship claim without any concrete disclosure behind it (dist/ artifacts only).
NR08_HOLLOW_SPONSOR_CLAIM = re.compile(r"(?i)infrastructure\s+sponsorship\s+is\s+transparently\s+disclosed")
NR08_LEGACY_BRAND = re.compile(r"(?!)")

NR06_SECRET_OR_PII = re.compile(
    r"(?i)\b(k_[a-z0-9_-]{12,}|ghp_[a-z0-9]{20,}|sk-[a-z0-9]{20,})\b"
    r"|bearer\s+[a-z0-9._-]{16,}"
    r"|(?<![a-z0-9._%+-])(?!(?:ops|submit)@rpcvitals\.com(?![a-z0-9-]|\.[a-z0-9]))[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}"
)

NR06_BAD_UNSAFE_ONCLICK = re.compile(r"""onclick\s*=\s*"copyCmd\('""")
NR06_BROKEN_PLACEHOLDER_URL = re.compile(r"/v[23]/\s*$")
# Every verify-btn element (not CSS/JS selectors naming the class) must carry its own data-cmd attribute.
NR06_VERIFY_BTN_TAG = re.compile(r"<[a-z][a-z0-9-]*\s[^<>]*\bverify-btn\b[^<>]*>", re.I)

# Anchor-literal prefilter: every match of the NR-01..NR-08 line rules above necessarily contains one of these
# literals in ``_fold(text)`` (re.IGNORECASE-equivalent for ASCII letters, offset preserving). Clean files cost a
# few C-level substring scans; otherwise only anchored lines run the exact per-line rules -> identical violations.
_NR06_ANCHORS = ("k_", "ghp_", "sk-", "bearer", "@", "copycmd('")  # secrets / email PII / unsafe onclick
_FAST_TEXT_ANCHORS = (
    "10.", "192.168.",  # NR-01 private RFC1918 addresses
    "self-hosted", "self_hosted", "proxied", "(proxy)", '(self)"', "(self)'",  # NR-02
    "hide weakness", "delay until #1", "selective publish",  # NR-04
) + _NR06_ANCHORS
_FAST_DIST_ANCHORS = _FAST_TEXT_ANCHORS + ("δ", "sponsorship")  # NR-03 privileged "Δ" headers, NR-08 hollow claim
_FAST_CODE_ANCHORS = _FAST_TEXT_ANCHORS + (  # NR-03 hardcoded provider domains / privileged "Δ" headers
    "api.blockvectra.com", "docs-demo.quiknode.pro", "eth.drpc.org",
    "g.alchemy.com", "rpc.ankr.com", "mainnet.infura.io", "ethereum-rpc.publicnode.com",
    "mainnet.gateway.tenderly.co", "δ",
)
# Non-ASCII chars that re.IGNORECASE treats as ASCII letters but str.lower() does not map 1:1 to them.
_FOLD_EXTRA = {"\u0130": "i", "\u0131": "i", "\u017f": "s"}
_FOLD_TABLE = str.maketrans(_FOLD_EXTRA)
_PRUNE_DIRS = frozenset({".git", "__pycache__", ".venv", ".terraform", "node_modules", ".wrangler"})
# Static status page: directory route (status/index.html) and/or the legacy flat file when still emitted.
STATUS_PAGES = ("status/index.html", "status.html")


@dataclass
class Violation:
    rule_id: str
    path: str
    line: int
    detail: str


def _is_scanned(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in TEXT_SUFFIXES or name in EXACT_FILENAMES


def _iter_files(base: pathlib.Path) -> Iterable[pathlib.Path]:
    found: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_DIRS]  # prune before descending
        for name in filenames:
            if _is_scanned(name) and os.path.isfile(full := os.path.join(dirpath, name)):
                found.append(pathlib.Path(full))
    return sorted(found)  # same deterministic order as the former sorted(rglob("*"))


def _rel(path: pathlib.Path, root: pathlib.Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _fold(text: str) -> str:
    if not text.isascii() and any(ch in text for ch in _FOLD_EXTRA):
        text = text.translate(_FOLD_TABLE)
    return text.lower()


def _check_line(line: str, lineno: int, rel_path: str, *, is_code: bool, onclick_scope: bool,
                violations: list[Violation], is_dist: bool = False, rule_def: bool = False,
                private_patterns: list[re.Pattern[str]] | None = None) -> None:
    """Apply the per-line rules. Details are fixed strings: the matched text is never echoed."""
    def add(rule_id: str, detail: str) -> None:
        violations.append(Violation(rule_id, rel_path, lineno, detail))

    if not rule_def:  # rule-definition files only quote NR-01..NR-04 examples; NR-06 below still applies
        is_priv_wf = (not is_dist) and rel_path.startswith(".github/workflows/")
        priv_hit = bool(private_patterns) and any(rx.search(line) for rx in private_patterns)
        if (NR01_INTERNAL_INFRA.search(line) or priv_hit) and not is_priv_wf:
            add("NR-01", "Internal infra/private repo trace forbidden")
        if NR02_TOPOLOGY_TERMS.search(line):
            add("NR-02", "Internal topology term forbidden")
        if is_code and NR03_HARDCODED_PROVIDER_URLS.search(line):
            add("NR-03", "Hardcoded provider domain in code")
        if (is_code or is_dist) and NR03_PRIVILEGED_HEADERS.search(line):
            add("NR-03", "Privileged single-provider column header")
        if NR04_SELECTIVE_PUBLISH.search(line):
            add("NR-04", "Selective-publication anti-neutral phrasing")
        if is_dist and NR08_HOLLOW_SPONSOR_CLAIM.search(line):
            add("NR-08", "Hollow sponsorship claim without concrete disclosure")
        if NR08_LEGACY_BRAND.search(line):
            add("NR-08", "Retired legacy brand literal forbidden")
    if NR06_SECRET_OR_PII.search(line):
        add("NR-06", "Potential secret token or personal email PII detected")
    if onclick_scope and NR06_BAD_UNSAFE_ONCLICK.search(line):
        add("NR-06", "Unsafe onclick=\"copyCmd('...')\" breaks on single quotes; use data-cmd")


def _scan_text_file(path: pathlib.Path, rel_path: str, *, is_dist: bool, violations: list[Violation],
                    private_patterns: list[re.Pattern[str]] | None = None,
                    private_only_files: set[str] | None = None) -> None:
    if not is_dist and rel_path == f"config/{_PRIVATE_REDACTIONS_FILE}":
        return
    if not is_dist and private_only_files and rel_path in private_only_files:
        private_patterns = None
    rule_def = (not is_dist) and rel_path in RULE_DEF_FILES
    text = path.read_text(encoding="utf-8", errors="replace")
    is_code = (not is_dist) and any(rel_path.startswith(pre) and path.suffix == suf for pre, suf in CODE_SCOPES)
    folded = _fold(text)
    pool = (_NR06_ANCHORS if rule_def else _FAST_CODE_ANCHORS if is_code
            else _FAST_DIST_ANCHORS if is_dist else _FAST_TEXT_ANCHORS)
    anchors = [a for a in pool if a in folded]
    has_priv = bool(private_patterns) and (not rule_def) and not ((not is_dist) and rel_path.startswith(".github/workflows/"))
    if not anchors and not has_priv:
        return  # fast path: no rule can match anywhere in this file
    lines = text.splitlines()
    if not has_priv and len(folded) == len(text):
        ends = list(itertools.accumulate(len(x) for x in text.splitlines(keepends=True)))
        hit: set[int] = set()
        for a in anchors:
            pos = folded.find(a)
            while pos >= 0:
                hit.add(bisect.bisect_right(ends, pos))
                pos = folded.find(a, pos + 1)
        candidates: Iterable[int] = sorted(hit)
    else:  # full scan when private patterns are active or offsets are not 1:1
        candidates = range(len(lines))
    onclick_scope = is_dist and path.suffix == ".html"
    for idx in candidates:
        _check_line(lines[idx], idx + 1, rel_path, is_code=is_code, onclick_scope=onclick_scope,
                    violations=violations, is_dist=is_dist, rule_def=rule_def, private_patterns=private_patterns)


def _scan_path(path: pathlib.Path, rel_path: str, *, is_dist: bool, violations: list[Violation],
               private_patterns: list[re.Pattern[str]] | None = None,
               private_only_files: set[str] | None = None) -> None:
    """Content scan plus the NR-08 legacy-brand check on the path itself (renamed files must not regress)."""
    if (is_dist or rel_path not in RULE_DEF_FILES) and NR08_LEGACY_BRAND.search(rel_path):
        violations.append(Violation("NR-08", rel_path, 0, "Retired legacy brand in file path"))
    _scan_text_file(path, rel_path, is_dist=is_dist, violations=violations,
                    private_patterns=private_patterns, private_only_files=private_only_files)


def _check_provider_configs(root: pathlib.Path, violations: list[Violation]) -> None:
    cfg_dir = root / "config"
    if not cfg_dir.is_dir():
        violations.append(Violation("NR-05", "config/", 0, "Missing config/ directory"))
        return

    cfg_files = sorted(cfg_dir.glob("providers*.json"))
    if not cfg_files:
        violations.append(Violation("NR-05", "config/", 0, "No config/providers*.json SSOT found"))
        return

    for cfg_path in cfg_files:
        rel = _rel(cfg_path, root)
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            violations.append(Violation("NR-05", rel, 0, f"Invalid JSON ({type(exc).__name__})"))
            continue

        regions = data.get("probe_regions") or []
        cities = {str(r.get("city") or "") for r in regions if isinstance(r, dict)}
        if len(regions) < 8 or "Seoul" not in cities:
            violations.append(
                Violation("NR-05", rel, 0, f"probe_regions must cover >=8 cities including Seoul (got {len(regions)})")
            )
        forbidden = [str(x).lower() for x in (data.get("forbidden_clouds") or []) if str(x).strip()]
        for r in regions:
            hint = str((r or {}).get("cloud_hint") or "").lower()
            if not hint or "self" in hint or any(f in hint for f in forbidden):
                violations.append(
                    Violation("NR-05", rel, 0, f"Invalid probe cloud_hint for {r.get('city')}")
                )

        if not data.get("tier_policy"):
            violations.append(Violation("NR-05", rel, 0, "Missing explicit tier_policy in provider config"))

        for p in data.get("providers") or []:
            urls = [p.get(k) for k in ("public_eth_url", "public_base_url", "ws_eth_url")]
            urls += list((p.get("public_chains") or {}).values())
            for url in urls:
                if isinstance(url, str) and url.strip():
                    if NR06_BROKEN_PLACEHOLDER_URL.search(url):
                        violations.append(
                            Violation("NR-06", rel, 0, f"Broken keyless placeholder URL for {p.get('name')}")
                        )


def _check_collector_contract(root: pathlib.Path, violations: list[Violation]) -> None:
    probe_lib = root / "collector" / "probe_lib.py"
    if not probe_lib.is_file():
        violations.append(Violation("NR-07", "collector/probe_lib.py", 0, "Missing collector/probe_lib.py"))
        return
    txt = probe_lib.read_text(encoding="utf-8", errors="replace")
    if "def validate_jsonrpc_payload" not in txt:
        violations.append(
            Violation("NR-07", "collector/probe_lib.py", 0, "Missing validate_jsonrpc_payload JSON-RPC error check")
        )
    if "GLOBAL_COMPETITORS" in txt:
        violations.append(
            Violation("NR-07", "collector/probe_lib.py", 0, "Hardcoded OPTIONS GLOBAL_COMPETITORS is forbidden")
        )


def _check_policy_and_dist_disclosure(
    root: pathlib.Path,
    dist_dir: pathlib.Path | None,
    violations: list[Violation],
    private_patterns: list[re.Pattern[str]] | None = None,
) -> None:
    policy = root / "docs" / "neutrality-policy.md"
    if not policy.is_file():
        violations.append(Violation("NR-08", "docs/neutrality-policy.md", 0, "Missing neutrality policy"))
    else:
        ptxt = policy.read_text(encoding="utf-8", errors="replace")
        for req in ("NR-01", "NR-08", "Zero-History"):
            if req not in ptxt:
                violations.append(Violation("NR-08", "docs/neutrality-policy.md", 0, f"Policy missing required marker: {req}"))

    if dist_dir is not None:
        if not dist_dir.is_dir():
            violations.append(Violation("NR-08", str(dist_dir), 0, "Specified --dist directory does not exist"))
            return
        for p in _iter_files(dist_dir):
            _scan_path(p, f"dist/{_rel(p, dist_dir)}", is_dist=True, violations=violations,
                       private_patterns=private_patterns)

        for page in ("index.html",) + STATUS_PAGES:
            if not (html := dist_dir / page).is_file():
                continue
            itxt, rel = html.read_text(encoding="utf-8", errors="replace"), f"dist/{page}"
            if "Transparency Disclosure" not in itxt or "zero provider-colocated probes" not in itxt.lower():
                violations.append(Violation("NR-08", rel, 0, "Missing neutrality & transparency disclosure"))
            if any("data-cmd=" not in tag for tag in NR06_VERIFY_BTN_TAG.findall(itxt)):
                violations.append(Violation("NR-06", rel, 0, "verify-btn must pass curl command via data-cmd"))

        llms = dist_dir / "llms.txt"
        if llms.is_file():
            ltxt = llms.read_text(encoding="utf-8", errors="replace")
            if "Neutrality & Disclosure" not in ltxt or "zero provider-colocated probes" not in ltxt.lower():
                violations.append(Violation("NR-08", "dist/llms.txt", 0, "llms.txt missing Neutrality & Disclosure summary"))


def run_audit(root: pathlib.Path, dist_dir: pathlib.Path | None = None) -> list[Violation]:
    violations: list[Violation] = []
    private_patterns, private_only_files = _load_private_config(root)
    for p in _iter_files(root):
        rel = _rel(p, root)
        if dist_dir is not None:
            try:
                p.relative_to(dist_dir)
                continue
            except ValueError:
                pass
        _scan_path(p, rel, is_dist=False, violations=violations,
                   private_patterns=private_patterns, private_only_files=private_only_files)

    _check_provider_configs(root, violations)
    _check_collector_contract(root, violations)
    _check_policy_and_dist_disclosure(root, dist_dir, violations, private_patterns=private_patterns)
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce RPCVitals Neutrality & Independence Rules (NR-01..NR-08).")
    parser.add_argument("--root", default=".", help="Repository root directory to audit.")
    parser.add_argument("--dist", default=None, help="Optional materialized static site directory (dist/).")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    root = pathlib.Path(args.root).resolve()
    dist_dir = pathlib.Path(args.dist).resolve() if args.dist else None
    violations = run_audit(root, dist_dir)

    if args.json:
        print(json.dumps({"ok": not violations, "count": len(violations), "violations": [asdict(v) for v in violations]}, indent=2, ensure_ascii=False))
    else:
        if violations:
            print(f"[FAIL] neutrality gate found {len(violations)} violation(s):", file=sys.stderr)
            for v in violations:
                loc = f"{v.path}:{v.line}" if v.line else v.path
                print(f"  - [{v.rule_id}] {loc} — {v.detail}", file=sys.stderr)
        else:
            print("[PASS] neutrality gate (NR-01..NR-08): 0 violations")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
