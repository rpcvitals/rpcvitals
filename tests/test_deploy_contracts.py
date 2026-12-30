"""Deploy contracts: one deterministic probe -> R2 -> aggregator -> publish pipeline, Node/wrangler, Access, ewr.

Offline only: the RPC layer, R2 (curl) and wrangler are faked; the real deploy scripts, probe daemon,
run_aggregator, build_site and neutrality gate run end to end.
"""

from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = REPO_ROOT / "deploy"
SCRIPTS = DEPLOY / "scripts"
TF = DEPLOY / "terraform"
SYSTEMD = DEPLOY / "systemd"
CONFIG = json.loads((REPO_ROOT / "config" / "providers.example.json").read_text(encoding="utf-8"))
REGION_IDS = {r["id"] for r in CONFIG["probe_regions"]}
PROBE_REGION = "eu-fra"
INGEST_BUCKET, EVIDENCE_BUCKET = "rpcvitals-ingest", "rpcvitals-evidence"
# Runtime-concatenated fake credentials (never a static literal in source).
FAKE_AK = "AKtest" + "0123456789"
FAKE_SK = "SKtest" + "abcdef0123456789"
FAKE_PAID_SECRET = "paidsecret" + "0123456789abcdef"
FAKE_CF_TOKEN = "cftoken" + "0123456789"
FAKE_ACCOUNT = "ab" * 16
PAID_ENV = next(p["paid_env_var"] for p in CONFIG["providers"] if p.get("paid_env_var"))

PY_SHIM = """#!{exe}
# python3 shim: probe_daemon.py runs for real with the network layer stubbed; everything else is passed through.
import json, os, sys
argv = sys.argv[1:]
if argv and argv[0].endswith("/collector/probe_daemon.py"):
    with open(os.environ["FAKE_DAEMON_LOG"], "a") as fh:
        fh.write(json.dumps(argv[1:]) + "\\n")
    sys.path.insert(0, os.path.dirname(argv[0]))
    import probe_daemon as d
    d._default_bench = lambda url, body, n: {{
        "ok": True, "raw_samples_ms": [9.0] * n, "attempted_count": 1 + n, "success_count": 1 + n, "warmup_ok": True,
        "reused_count": n, "transport": "http_pool", "http_codes": {{"200": 1 + n}}}}
    d._rpc_post = lambda url, method, params, timeout=20.0: (
        (True, "0x10", None, 5.0) if method == "eth_blockNumber" else (True, "0x0", None, 7.0))
    d.read_ntp_offset_ms = lambda runner=None: 0.25
    d.freshness_engine.run_async_freshness_race = lambda provs, duration_secs=0: {{"blocks": [{{"block": 16, "rankings": [
        {{"provider": p, "delta_ms": 0.0}} for p, _u in provs]}}]}}
    sys.exit(d.main(argv[1:]))
os.execv(sys.executable, [sys.executable] + argv)
"""

FAKE_CURL = """#!{exe}
# Minimal S3/R2 emulation over a local directory; logs argv and whether credentials arrived on stdin.
import json, os, pathlib, sys, urllib.parse
args = sys.argv[1:]
stdin = sys.stdin.read() if "-K" in args and args[args.index("-K") + 1] == "-" else ""
opt = lambda f: args[args.index(f) + 1] if f in args else None
method = opt("-X") or ("PUT" if "-T" in args else "GET")
with open(os.environ["FAKE_CURL_LOG"], "a") as fh:
    fh.write(json.dumps({{"argv": args, "method": method, "creds_on_stdin": stdin.startswith('user = "')}}) + "\\n")
url = urllib.parse.urlsplit(args[-1])
bucket, _, key = url.path.lstrip("/").partition("/")
base = pathlib.Path(os.environ["FAKE_R2_ROOT"]) / bucket
body = b""
if method == "PUT":
    (base / key).parent.mkdir(parents=True, exist_ok=True)
    (base / key).write_bytes(pathlib.Path(opt("-T")).read_bytes())
elif method == "GET" and not key:
    keys = sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()) if base.is_dir() else []
    body = ('<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            + "".join("<Contents><Key>%s</Key></Contents>" % k for k in keys) + "</ListBucketResult>").encode()
elif method == "GET":
    if not (base / key).is_file():
        sys.exit(22)
    body = (base / key).read_bytes()
elif method == "DELETE":
    (base / key).unlink(missing_ok=True)
else:
    sys.exit(2)
out = opt("-o")
if out is None:
    sys.stdout.buffer.write(body)
elif out != "/dev/null":
    pathlib.Path(out).write_bytes(body)
"""

FAKE_TOOL = """#!{exe}
# Fake node / wrangler: logs argv; --version / -v print the version from the environment.
import json, os, sys
with open(os.environ.get("FAKE_TOOL_LOG", os.devnull), "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] in (["-v"], ["--version"]):
    print(os.environ["{var}"])
"""


def _exe(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _jsonl(path: pathlib.Path) -> list:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run(argv: list, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=180, check=False)


@unittest.skipIf(os.geteuid() == 0, "service scripts refuse a writable collector/ only for non-root callers")
class PipelineEndToEndTest(unittest.TestCase):
    """bootstrap-probe.sh run -> fake R2 -> bootstrap-aggregator.sh run -> publish-pages.sh -> fake wrangler."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = cls.tmp = pathlib.Path(cls._tmp.name)
        exe = sys.executable
        cls.logs = {k: tmp / f"{k}.log" for k in ("daemon", "curl", "wrangler")}
        cls.r2 = tmp / "r2"
        tools = tmp / "tools-bin"
        _exe(tools / "curl", FAKE_CURL.format(exe=exe))
        cls.wrangler = _exe(tmp / "wrangler-bin" / "wrangler", FAKE_TOOL.format(exe=exe, var="FAKE_WRANGLER_VERSION"))
        shim = tmp / "shim-bin"
        _exe(shim / "python3", PY_SHIM.format(exe=exe))
        base_env = {
            "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}", "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "FAKE_R2_ROOT": str(cls.r2), "FAKE_CURL_LOG": str(cls.logs["curl"]),
            "FAKE_DAEMON_LOG": str(cls.logs["daemon"]), "FAKE_TOOL_LOG": str(cls.logs["wrangler"]),
            "FAKE_WRANGLER_VERSION": "4.176.0", "R2_ACCOUNT_ID": FAKE_ACCOUNT, "R2_INGEST_BUCKET": INGEST_BUCKET,
            "R2_ACCESS_KEY_ID": FAKE_AK, "R2_SECRET_ACCESS_KEY": FAKE_SK,
        }
        # Probe host: a root-like read-only checkout (collector/ not writable by the service user).
        home = tmp / "probe-home"
        for sub in ("collector", "config"):
            shutil.copytree(REPO_ROOT / sub, home / sub, ignore=shutil.ignore_patterns("__pycache__"))
        (home / "collector").chmod(0o555)
        probe_env = dict(base_env, PATH=f"{shim}{os.pathsep}{base_env['PATH']}", RPCVITALS_HOME=str(home),
                         RPCVITALS_STATE=str(tmp / "probe-state"), PROBE_REGION_ID=PROBE_REGION,
                         CONFIG_PATH=str(home / "config" / "providers.example.json"), PROBE_TIER="both",
                         PROBE_WORKLOAD_EVERY="1", PROBE_CLOUD_PROVIDER="Vultr", PROBE_ASN="64500",
                         **{PAID_ENV: f"https://paid.invalid/v2/{FAKE_PAID_SECRET}"})
        try:
            cls.probe = _run([str(SCRIPTS / "bootstrap-probe.sh"), "run"], probe_env)
        finally:
            (home / "collector").chmod(0o755)
        cls.probe_outbox = tmp / "probe-state" / "outbox"
        cls.r2_after_probe = sorted(p.relative_to(cls.r2).as_posix() for p in cls.r2.rglob("*.jsonl"))
        # Aggregator host: real repository checkout, isolated state dir, fake Cloudflare tooling.
        # Isolate offline E2E tests from host disk occupancy (without weakening the production 80%/95% guard).
        py_stub = tmp / "py-stub"
        py_stub.mkdir(parents=True, exist_ok=True)
        (py_stub / "sitecustomize.py").write_text(
            "import shutil\n"
            "shutil.disk_usage = lambda _p: shutil._ntuple_diskusage(10**12, 5 * 10**11, 5 * 10**11)\n",
            encoding="utf-8",
        )
        cls.state = tmp / "agg-state"
        cls.agg_env = dict(base_env, PYTHONPATH=str(py_stub), RPCVITALS_HOME=str(REPO_ROOT), RPCVITALS_STATE=str(cls.state),
                           RPCVITALS_NODE_PREFIX=str(tmp / "node"), WRANGLER=str(cls.wrangler),
                           CLOUDFLARE_API_TOKEN=FAKE_CF_TOKEN, CLOUDFLARE_ACCOUNT_ID=FAKE_ACCOUNT,
                           CF_PAGES_PROJECT="rpcvitals", CF_PAGES_BRANCH="preview", R2_EVIDENCE_BUCKET=EVIDENCE_BUCKET)
        cls.agg = _run([str(SCRIPTS / "bootstrap-aggregator.sh"), "run"], cls.agg_env)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_probe_runs_canonical_daemon_command(self) -> None:
        self.assertEqual(self.probe.returncode, 0, self.probe.stderr)
        calls = _jsonl(self.logs["daemon"])
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        pairs = dict(zip(argv, argv[1:]))
        self.assertEqual(pairs["--region-id"], PROBE_REGION)
        self.assertTrue(pairs["--config"].endswith("config/providers.example.json"))
        self.assertTrue(pairs["--sink-dir"].endswith("/outbox"))
        self.assertEqual(pairs["--env"], "rpcvitals-prod")
        self.assertIn("--once", argv)
        self.assertEqual((pairs["--tier"], pairs["--workload-every"]), ("both", "1"))
        self.assertNotIn("--sink-url", argv)

    def test_probe_uploads_region_keyed_jsonl_with_tls13_and_stdin_credentials(self) -> None:
        self.assertEqual(len(self.r2_after_probe), 1, self.probe.stderr)
        key = self.r2_after_probe[0]
        self.assertRegex(key, rf"^{INGEST_BUCKET}/{PROBE_REGION}/{PROBE_REGION}-\d{{8}}T\d{{6}}Z-r\d{{6}}\.jsonl$")
        self.assertEqual(list(self.probe_outbox.glob("*.jsonl")), [], "uploaded files must leave the outbox")
        calls = _jsonl(self.logs["curl"])
        self.assertTrue(calls)
        for call in calls:
            joined = " ".join(call["argv"])
            self.assertIn("--tlsv1.3", call["argv"])
            self.assertIn("--proto", call["argv"])
            self.assertTrue(call["creds_on_stdin"])
            for secret in (FAKE_AK, FAKE_SK, FAKE_PAID_SECRET):
                self.assertNotIn(secret, joined)

    def test_aggregator_pulls_consumes_and_aggregates(self) -> None:
        self.assertEqual(self.agg.returncode, 0, self.agg.stderr)
        ingested = list((self.state / "ingest" / PROBE_REGION).glob("*.jsonl"))
        self.assertEqual(len(ingested), 1)
        self.assertEqual(list(self.r2.glob(f"{INGEST_BUCKET}/**/*.jsonl")), [], "consumed objects must be deleted")
        methods = [c["method"] for c in _jsonl(self.logs["curl"])]
        self.assertIn("DELETE", methods)
        snaps = self.state / "snapshots"
        for name in ("snapshot_public.json", "evidence_public.jsonl", "snapshot_paid.json", "evidence_paid.jsonl"):
            self.assertTrue((snaps / name).is_file(), name)
        self.assertTrue((self.state / "dist" / "index.html").is_file())
        self.assertTrue((self.state / "rpcvitals-v3.sqlite3").is_file())
        text = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in self.state.rglob("*.json*"))
        self.assertNotIn(FAKE_PAID_SECRET, text)
        self.assertNotIn("paid.invalid", text)

    def test_publish_deploys_pages_and_only_public_evidence(self) -> None:
        self.assertEqual(self.agg.returncode, 0, self.agg.stderr)
        calls = _jsonl(self.logs["wrangler"])
        deploys = [c for c in calls if c[:2] == ["pages", "deploy"]]
        self.assertEqual(deploys, [["pages", "deploy", str(self.state / "dist"), "--project-name", "rpcvitals",
                                    "--branch", "preview"]])
        puts = [c for c in calls if c[:3] == ["r2", "object", "put"]]
        self.assertEqual(len(puts), 1, calls)
        put = puts[0]
        self.assertEqual(put[3], f"{EVIDENCE_BUCKET}/evidence_public.jsonl")
        self.assertEqual(put[put.index("--file") + 1], str(self.state / "snapshots" / "evidence_public.jsonl"))
        self.assertIn("--remote", put)
        self.assertNotIn("paid", " ".join(put))
        self.assertLess(calls.index(deploys[0]), calls.index(put))
        records = _jsonl(self.state / "snapshots" / "evidence_public.jsonl")
        self.assertTrue(records)
        self.assertTrue(all(r.get("tier") == "public" for r in records))
        self.assertNotIn(FAKE_CF_TOKEN, self.agg.stdout + self.agg.stderr)

    def test_paid_record_in_public_evidence_blocks_publish_before_wrangler(self) -> None:
        self.assertEqual(self.agg.returncode, 0, self.agg.stderr)
        snaps = self.tmp / "tampered-snapshots"
        shutil.copytree(self.state / "snapshots", snaps)
        public = (snaps / "evidence_public.jsonl").read_text(encoding="utf-8")
        paid = {r["kind"]: r for r in _jsonl(snaps / "evidence_paid.jsonl") if r.get("tier") == "paid"}
        log = self.tmp / "tampered-wrangler.log"
        env = dict(self.agg_env, SNAPSHOT_DIR=str(snaps), DIST_DIR=str(self.state / "dist"), FAKE_TOOL_LOG=str(log))
        for kind in ("heartbeat", "latency"):
            with self.subTest(kind=kind):
                (snaps / "evidence_public.jsonl").write_text(public + json.dumps(paid[kind]) + "\n", encoding="utf-8")
                res = _run([str(SCRIPTS / "publish-pages.sh")], env)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("not tier=public", res.stderr)
                self.assertFalse(log.exists() and log.read_text(encoding="utf-8").strip(), "wrangler must never run")


class NodeRuntimeContractTest(unittest.TestCase):
    """Aggregator needs official Node >= 22.24.0 and wrangler@4.176.0; `verify` is the acceptance check."""

    agg = (SCRIPTS / "bootstrap-aggregator.sh").read_text(encoding="utf-8")

    def test_script_pins_official_node_tarball_not_apt(self) -> None:
        self.assertIn('NODE_MIN_VERSION="22.24.0"', self.agg)
        self.assertIn("https://nodejs.org/dist/v${NODE_VERSION}/", self.agg)
        self.assertIn("sha256sum -c", self.agg)
        for var in ("NODE_SHA256_X64", "NODE_SHA256_ARM64"):
            self.assertRegex(self.agg, rf'{var}="[0-9a-f]{{64}}"')
        self.assertNotRegex(self.agg, r"apt-get install[^\n]*\bnodejs\b")
        self.assertNotIn("setup_18", self.agg)
        self.assertIn("node\" -v", self.agg)
        self.assertIn('"$WRANGLER_BIN" --version', self.agg)
        self.assertIn('"wrangler@${WRANGLER_VERSION}"', self.agg)

    def test_terraform_defaults_match_script(self) -> None:
        tfv = (TF / "variables.tf").read_text(encoding="utf-8")
        self.assertRegex(tfv, r'variable "aggregator_node_version"[^}]*default\s*=\s*"22\.24\.0"')
        self.assertRegex(tfv, r'variable "wrangler_version"[^}]*default\s*=\s*"4\.176\.0"')
        self.assertIn('NODE_PINNED_VERSION="22.24.0"', self.agg)
        self.assertIn("pin WRANGLER_VERSION 4.176.0", self.agg)
        main = (TF / "main.tf").read_text(encoding="utf-8")
        self.assertIn("NODE_VERSION=${var.aggregator_node_version}", main)
        self.assertIn("WRANGLER_VERSION=${var.wrangler_version}", main)

    def test_unit_puts_official_node_first_on_path(self) -> None:
        unit = (SYSTEMD / "rpcvitals-aggregator.service").read_text(encoding="utf-8")
        self.assertIn("Environment=PATH=/usr/local/lib/rpcvitals-node/bin:", unit)

    def _verify(self, node: str, wrangler: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            _exe(tmp / "node" / "bin" / "node", FAKE_TOOL.format(exe=sys.executable, var="FAKE_NODE_VERSION"))
            _exe(tmp / "state" / "tools" / "node_modules" / ".bin" / "wrangler",
                 FAKE_TOOL.format(exe=sys.executable, var="FAKE_WRANGLER_VERSION"))
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RPCVITALS_NODE_PREFIX": str(tmp / "node"),
                   "RPCVITALS_STATE": str(tmp / "state"), "FAKE_NODE_VERSION": node,
                   "FAKE_WRANGLER_VERSION": f" ⛅️ wrangler {wrangler}"}
            return _run([str(SCRIPTS / "bootstrap-aggregator.sh"), "verify"], env)

    @unittest.skipIf(os.geteuid() == 0, "verify runs wrangler via runuser when root")
    def test_verify_enforces_node_floor_and_exact_wrangler(self) -> None:
        for node, wrangler, ok in (("v22.24.0", "4.176.0", True), ("v24.1.0", "4.176.0", True),
                                   ("v22.23.9", "4.176.0", False), ("v18.20.4", "4.176.0", False),
                                   ("v22.24.0", "4.175.0", False)):
            res = self._verify(node, wrangler)
            self.assertEqual(res.returncode == 0, ok, (node, wrangler, res.stderr))


class PipelineStaticContractTest(unittest.TestCase):
    def _deploy_texts(self):
        for path in sorted(DEPLOY.rglob("*")):
            if path.is_file() and path.suffix in {".sh", ".tf", ".service", ".timer", ".md", ".example"}:
                yield path, path.read_text(encoding="utf-8")

    def test_no_stale_artifact_names(self) -> None:
        for path, text in self._deploy_texts():
            for stale in ("competitors.json", "latest.json", "snapshot/", "RPCVITALS_SNAPSHOT", "--skip-build"):
                self.assertNotIn(stale, text, f"{path.relative_to(REPO_ROOT)} still references {stale}")

    def test_aggregator_runs_canonical_command_then_publish(self) -> None:
        agg = (SCRIPTS / "bootstrap-aggregator.sh").read_text(encoding="utf-8")
        canonical = ('python3 "$VITALS_HOME/aggregator/run_aggregator.py" --db "$DB_PATH" --ingest-dir "$INGEST_DIR" \\\n'
                     '    --out-dir "$SNAPSHOT_DIR" --build-out "$DIST_DIR" --env rpcvitals-prod')
        self.assertIn(canonical, agg)
        for decl in ('DB_PATH="$VITALS_STATE/rpcvitals-v3.sqlite3"', 'INGEST_DIR="$VITALS_STATE/ingest"',
                     'SNAPSHOT_DIR="$VITALS_STATE/snapshots"', 'DIST_DIR="$VITALS_STATE/dist"',
                     'VITALS_STATE="${RPCVITALS_STATE:-/var/lib/rpcvitals}"'):
            self.assertIn(decl, agg)
        self.assertLess(agg.index("run_aggregator.py\" --db"), agg.index("deploy/scripts/publish-pages.sh"))
        unit = (SYSTEMD / "rpcvitals-aggregator.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/opt/rpcvitals/deploy/scripts/bootstrap-aggregator.sh run", unit)

    def test_probe_runs_canonical_daemon(self) -> None:
        probe = (SCRIPTS / "bootstrap-probe.sh").read_text(encoding="utf-8")
        self.assertIn('OUTBOX="$VITALS_STATE/outbox"', probe)
        self.assertIn('--region-id "$PROBE_REGION_ID"', probe)
        self.assertIn('--config "$CONFIG_PATH" --sink-dir "$OUTBOX" --env rpcvitals-prod --once', probe)
        unit = (SYSTEMD / "rpcvitals-probe.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/opt/rpcvitals/deploy/scripts/bootstrap-probe.sh run", unit)

    def test_publish_gate_first_and_public_evidence_only(self) -> None:
        pub = (SCRIPTS / "publish-pages.sh").read_text(encoding="utf-8")
        gate = pub.index('python3 scripts/check_neutrality.py --root . --dist "$DIST_DIR"')
        self.assertLess(gate, pub.index('"$WRANGLER" pages deploy'))
        self.assertEqual(pub.count('"$WRANGLER" r2 object put'), 1)
        self.assertIn('EVIDENCE_FILE="$SNAPSHOT_DIR/evidence_public.jsonl"', pub)
        self.assertIn('r2 object put "$EVIDENCE_BUCKET/evidence_public.jsonl" --file "$EVIDENCE_FILE"', pub)
        self.assertNotIn("find ", pub)
        self.assertNotIn("build_site.py", pub)

    def test_env_label_everywhere(self) -> None:
        for path in list(SCRIPTS.glob("*.sh")) + list(SYSTEMD.glob("*.service")):
            self.assertIn("env=rpcvitals-prod", path.read_text(encoding="utf-8"), path.name)
        self.assertIn("RPCVITALS_ENV=${var.env_tag}", (TF / "main.tf").read_text(encoding="utf-8"))

    def test_line_budget(self) -> None:
        for path in list(SCRIPTS.glob("*.sh")) + list(TF.glob("*.tf")):
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 250, path.name)


class PreviewAccessContractTest(unittest.TestCase):
    main = (TF / "main.tf").read_text(encoding="utf-8")

    def test_access_application_and_policy_protect_pages_dev(self) -> None:
        self.assertIn('resource "cloudflare_zero_trust_access_policy" "preview_operators"', self.main)
        self.assertIn('resource "cloudflare_zero_trust_access_application" "pages_preview"', self.main)
        self.assertIn('domain                     = "*.${cloudflare_pages_project.site.subdomain}"', self.main)
        self.assertIn("email = var.preview_access_emails", self.main)
        self.assertIn("policies                   = [cloudflare_zero_trust_access_policy.preview_operators.id]",
                      self.main)

    def test_preview_emails_variable_and_example(self) -> None:
        tfv = (TF / "variables.tf").read_text(encoding="utf-8")
        self.assertRegex(tfv, r'variable "preview_access_emails"\s*{[^}]*?\n\s*type\s*=\s*list\(string\)')
        example = (TF / "terraform.tfvars.example").read_text(encoding="utf-8")
        self.assertRegex(example, r'preview_access_emails\s*=\s*\["ops@rpcvitals\.com"\]')

    def test_outputs_and_readme_name_tls13_custom_domain_as_production(self) -> None:
        out = (TF / "outputs.tf").read_text(encoding="utf-8")
        self.assertIn('output "production_entry"', out)
        self.assertIn('"https://${var.public_domain}"', out)
        self.assertIn('output "preview_access"', out)
        self.assertNotRegex(out, r"value\s*=\s*var\.preview_access_emails")
        readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
        for needle in ("production cutover", "TLS 1.3", "preview_access_emails", "Access"):
            self.assertIn(needle, readme)


class EwrMappingContractTest(unittest.TestCase):
    tfv = (TF / "variables.tf").read_text(encoding="utf-8")

    def test_ewr_is_newark_not_ashburn(self) -> None:
        self.assertRegex(self.tfv, r'\n\s+ewr\s*=\s*{\s*probe_id\s*=\s*"na-ewr",\s*label\s*=\s*"Newark \(US-East\)"\s*}')
        for _path, text in PipelineStaticContractTest._deploy_texts(self):  # type: ignore[arg-type]
            self.assertNotIn("Ashburn", text)
            self.assertNotIn("na-iad", text)

    def test_other_probe_ids_exist_in_config_ssot(self) -> None:
        ids = set(re.findall(r'probe_id\s*=\s*"([a-z0-9-]+)"', self.tfv))
        self.assertEqual(len(ids), 8, "the Terraform VM fleet is its own 8-node subset of the configured regions")
        self.assertEqual(ids - {"na-ewr"} - REGION_IDS, set())

    @unittest.skipUnless("na-ewr" in REGION_IDS, "pending config/providers*.json probe_regions na-ewr (config SSOT owner)")
    def test_ewr_probe_id_declared_in_config_ssot(self) -> None:
        region = next(r for r in CONFIG["probe_regions"] if r["id"] == "na-ewr")
        self.assertEqual(region["city"], "N. Virginia")


class LambdaFleetContractTest(unittest.TestCase):
    """Only cloud regions in the global fleet are deployed by the AWS script."""

    @property
    def script(self) -> str:
        path = REPO_ROOT / "scripts" / "deploy_aws_lambda_probes.sh"
        if not path.is_file() and not (REPO_ROOT / ".github/workflows/live-refresh.yml").is_file():
            self.skipTest("The public snapshot omits the Lambda deployment script and live workflow")
        return path.read_text(encoding="utf-8")

    @property
    def pairs(self) -> list[tuple[str, str, str]]:
        return re.findall(r'^  "([a-z0-9-]+):([a-z0-9-]+):(\d+)"$', self.script, re.M)

    def test_region_pairs_mirror_config_order_ids_and_aws_regions(self) -> None:
        regions = [r for r in CONFIG["probe_regions"] if r["cloud_hint"] == "third-party-cloud"]
        self.assertEqual([(rid, aws) for rid, aws, _ in self.pairs], [(r["id"], r["region"]) for r in regions])
        self.assertEqual(len(regions), 17)
        self.assertEqual(len({aws for _, aws, _ in self.pairs}), 17)

    def test_global_fleet_includes_two_independent_european_regions(self) -> None:
        regions = CONFIG["probe_regions"]
        self.assertEqual(len(regions), 19)
        self.assertEqual(collections.Counter(r["cloud_hint"] for r in regions), {"third-party-cloud": 17, "third-party-vps": 2})
        self.assertEqual(collections.Counter(r["continent"] for r in regions),
                         {"EU": 7, "NA": 5, "AS": 5, "OC": 1, "SA": 1})
        self.assertEqual([(r["id"], r["city"], r["region"], r["country"]) for r in regions if r["cloud_hint"] == "third-party-vps"],
                         [("eu-fsn", "Falkenstein", "de-fsn", "DE"), ("eu-hel", "Helsinki", "fi-hel", "FI")])

    def test_only_frankfurt_and_virginia_race_heads(self) -> None:
        self.assertEqual({rid: secs for rid, _, secs in self.pairs if secs != "0"}, {"eu-fra": "25", "na-ewr": "25"})

    def test_operator_messages_state_the_real_fleet_size(self) -> None:
        self.assertEqual(set(re.findall(r"(\d+) (?:AWS Lambda|AWS regions)", self.script)), {str(len(self.pairs))})


if __name__ == "__main__":
    unittest.main()
