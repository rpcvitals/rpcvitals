#!/usr/bin/env python3
"""Package the pure-stdlib AWS Lambda probe bundle for RPCVitals."""

from __future__ import annotations

import pathlib
import sys
import zipfile

LAMBDA_BUNDLE_FILES: tuple[tuple[str, str], ...] = (
    ("collector/lambda_probe.py", "lambda_probe.py"),
    ("collector/probe_daemon.py", "collector/probe_daemon.py"),
    ("collector/probe_lib.py", "collector/probe_lib.py"),
    ("collector/http_pool.py", "collector/http_pool.py"),
    ("collector/freshness_engine.py", "collector/freshness_engine.py"),
    ("collector/sanitizer.py", "collector/sanitizer.py"),
    ("collector/workload_cost.py", "collector/workload_cost.py"),
    ("collector/workload_probe.py", "collector/workload_probe.py"),
    ("config/providers.example.json", "config/providers.example.json"),
    ("config/workloads.json", "config/workloads.json"),
)


def package_lambda_zip(repo_root: pathlib.Path, out_zip: pathlib.Path) -> int:
    """Create the Lambda deployment ZIP at ``out_zip`` and return its size in bytes."""
    root = pathlib.Path(repo_root)
    out = pathlib.Path(out_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src, arc in LAMBDA_BUNDLE_FILES:
            zf.write(root / src, arc)
    return out.stat().st_size


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: package_lambda.py <repo_root> <out_zip>", file=sys.stderr)
        return 2
    out = pathlib.Path(args[1])
    size = package_lambda_zip(pathlib.Path(args[0]), out)
    print(f"[pack] {out.name}: {size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
