#!/usr/bin/env python3
"""Contract tests for the zero-cost Cloudflare Worker Cron Trigger."""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CRON_DIR = REPO_ROOT / "deploy" / "cron-worker"


class TestCronWorkerContract(unittest.TestCase):
    def test_wrangler_toml_contract_and_neutrality(self) -> None:
        cfg = (CRON_DIR / "wrangler.toml").read_text(encoding="utf-8")
        for required in (
            'name = "rpcvitals-cron-trigger"',
            "workers_dev = false",
            "preview_urls = false",
            'crons = ["17 */2 * * *"]',
            'GH_OWNER = "CHANGE_ME"',
            'GH_WORKFLOW_FILE = "live-refresh.yml"',
        ):
            self.assertIn(required, cfg)
        self.assertNotIn("GH_DISPATCH_TOKEN", cfg)

    def test_worker_source_exists_and_stays_concise(self) -> None:
        src = (CRON_DIR / "worker.mjs").read_text(encoding="utf-8")
        self.assertLessEqual(len(src.splitlines()), 150)
        self.assertIn("dispatchLiveRefresh", src)
        self.assertIn("scheduled(", src)

    @unittest.skipUnless(shutil.which("node"), "node is required to execute JS worker tests")
    def test_node_unit_tests_pass(self) -> None:
        res = subprocess.run(
            ["node", "--test", str(REPO_ROOT / "tests" / "cron_worker.test.mjs")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, msg=output)
        self.assertRegex(output, r"pass\s+[1-9]\d*", msg=output)
        self.assertRegex(output, r"fail\s+0\b", msg=output)


if __name__ == "__main__":
    unittest.main()
