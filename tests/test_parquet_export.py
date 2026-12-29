#!/usr/bin/env python3
"""Offline unit tests for scripts/export_parquet_dataset.py (Hive partitions + Croissant 1.0)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site"))
sys.path.insert(0, str(ROOT / "scripts"))

import build_site
import export_parquet_dataset as epd

BASELINE = ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
CONFIG = ROOT / "config" / "providers.example.json"


class ParquetExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="rpcvitals-parquet-test-")
        cls.root = pathlib.Path(cls._tmp.name)
        cls.dist = cls.root / "dist"
        build_site.build_site(BASELINE, cls.dist, CONFIG)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_metadata_only_export_and_croissant_contract(self) -> None:
        out = self.root / "hf-meta"
        summary = epd.export_dataset(self.dist / "api" / "v1", out, metadata_only=True)
        self.assertEqual(summary["partition"], "year=2026/month=12/day=18")
        self.assertGreater(summary["row_counts"]["leaderboard"], 0)
        self.assertGreater(summary["row_counts"]["pricing"], 0)
        self.assertGreater(summary["row_counts"]["probes"], 0)
        croissant = json.loads((out / "croissant.json").read_text(encoding="utf-8"))
        self.assertEqual(croissant["conformsTo"], "http://mlcommons.org/croissant/1.0")
        self.assertEqual(croissant["license"], "https://creativecommons.org/licenses/by/4.0/")
        self.assertEqual({rs["name"] for rs in croissant["recordSet"]}, {"leaderboard", "pricing", "workloads", "probes"})
        readme = (out / "README.md").read_text(encoding="utf-8")
        self.assertIn("license: cc-by-4.0", readme)
        self.assertIn("observability", readme)

    def test_parquet_mode_either_writes_valid_parquet_or_fails_closed(self) -> None:
        out = self.root / "hf-pq"
        has_pyarrow = importlib.util.find_spec("pyarrow") is not None
        if has_pyarrow:
            summary = epd.export_dataset(self.dist / "api" / "v1", out, metadata_only=False)
            self.assertGreaterEqual(len(summary["parquet_files"]), 3)
            for rel in summary["parquet_files"]:
                p = out / rel
                self.assertTrue(p.is_file(), rel)
                self.assertEqual(p.read_bytes()[:4], b"PAR1")
        else:
            with self.assertRaises(RuntimeError):
                epd.export_dataset(self.dist / "api" / "v1", out, metadata_only=False)

    def test_base_url_remote_fetch_and_empty_snapshot_fail_closed(self) -> None:
        import io
        from unittest import mock

        api_v1 = self.dist / "api" / "v1"

        class _FakeResp(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        def fake_urlopen(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            name = url.rsplit("/", 1)[-1]
            return _FakeResp((api_v1 / name).read_bytes())

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            out = self.root / "hf-remote"
            summary = epd.export_dataset(None, out, metadata_only=True, base_url="https://rpcvitals.com")
            self.assertGreater(summary["row_counts"]["leaderboard"], 0)
            self.assertGreater(summary["row_counts"]["probes"], 0)
            self.assertTrue((out / "croissant.json").is_file())

        empty_dir = self.root / "empty-api"
        empty_dir.mkdir(exist_ok=True)
        with self.assertRaises((RuntimeError, ValueError)):
            epd.export_dataset(empty_dir, self.root / "hf-empty", metadata_only=True)


if __name__ == "__main__":
    unittest.main()
