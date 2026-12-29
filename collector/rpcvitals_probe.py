#!/usr/bin/env python3
"""RPCVitals deterministic zero-dependency global RPC latency, competitor, and freshness CLI.

Subcommands:
  probe           Run Globalping 24-city / 9-hub latency & detour diagnostics
  rpc-post        Run paced HTTP/2 Keep-Alive JSON-RPC POST layer breakdown
  competitors     Run global 7-hub and/or local/SSH multi-method competitor PK
  freshness-race  Capture real-time new block arrival rankings across providers (http / ws / dual)
  real-workload   Run Deep Archive, eth_getLogs 1M-block backfill and multichain coverage probes
  diff            Compare baseline vs current JSON snapshots with regression gate
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import sys
import tempfile
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.append(str(SCRIPT_DIR))

import freshness_engine  # noqa: E402
import probe_lib as lib  # noqa: E402
import sanitizer  # noqa: E402  - hard dependency (NR-06): nothing leaves the process unsanitized
import workload_probe  # noqa: E402


def _atomic_write_private(path: pathlib.Path, text: str) -> None:
    """Write ``text`` atomically with mode 0600 (tmp in the same dir + fsync + rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rpcvitals-" + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _write_outputs(doc: dict[str, Any], md: str, json_out: str | None, md_out: str | None) -> None:
    """NR-06 gate: JSON and Markdown are sanitized before they are written (fail-closed on sanitizer errors)."""
    if json_out:
        clean = sanitizer.sanitize_record(doc)
        _atomic_write_private(pathlib.Path(json_out), json.dumps(clean, indent=2, ensure_ascii=False) + "\n")
    if md_out:
        _atomic_write_private(pathlib.Path(md_out), sanitizer.sanitize_text(md))


def _emit(doc: dict[str, Any], md: str, args: argparse.Namespace) -> None:
    print(sanitizer.sanitize_text(md))
    _write_outputs(doc, md, args.json_out, args.md_out)


def cmd_probe(args: argparse.Namespace) -> int:
    locations = lib.DEFAULT_LOCATIONS_24 if args.profile == "full" else lib.HUB_LOCATIONS_9
    limits = lib.globalping_limits()
    rem = (((limits.get("rateLimit") or {}).get("measurements") or {}).get("create") or {}).get(
        "remaining"
    )
    planned_jobs = 1 + args.rounds + (0 if args.skip_payloads else 2) + (0 if args.skip_console else 1)
    planned_probes = len(locations) * planned_jobs
    print(
        f"[quota] Globalping remaining={rem}, planned_probes={planned_probes} "
        f"(profile={args.profile}, cities={len(locations)}, rounds={args.rounds})"
    )
    if args.dry_run:
        return 0
    if isinstance(rem, int) and rem < planned_probes:
        print(
            f"[ERROR] Insufficient Globalping quota ({rem} < {planned_probes}). "
            "Use --profile hubs, --skip-payloads, or set GLOBALPING_TOKEN.",
            file=sys.stderr,
        )
        return 1

    mids: dict[str, str] = {}

    def _launch(name: str, payload: dict[str, Any]) -> None:
        code, resp = lib.globalping_create(payload)
        if code == 202 and isinstance(resp, dict) and resp.get("id"):
            mids[name] = resp["id"]
            print(f"[launched] {name}: id={resp['id']} probes={resp.get('probesCount')}", flush=True)
        else:
            print(sanitizer.sanitize_text(f"[warn] {name} failed: HTTP {code} {str(resp)[:300]}"), file=sys.stderr)

    _launch(
        "ping",
        {
            "type": "ping",
            "target": args.target,
            "locations": locations,
            "measurementOptions": {"packets": 5},
        },
    )
    for i in range(1, args.rounds + 1):
        _launch(
            f"opt{i}",
            {
                "type": "http",
                "target": args.target,
                "locations": locations,
                "measurementOptions": {
                    "protocol": "HTTPS",
                    "request": {"path": args.path, "method": "OPTIONS"},
                },
            },
        )
        time.sleep(1.5)

    if not args.skip_payloads:
        _launch(
            "status",
            {
                "type": "http",
                "target": args.target,
                "locations": locations,
                "measurementOptions": {
                    "protocol": "HTTPS",
                    "request": {"path": "/v1/status", "method": "GET"},
                },
            },
        )
        _launch(
            "chains",
            {
                "type": "http",
                "target": args.target,
                "locations": locations,
                "measurementOptions": {
                    "protocol": "HTTPS",
                    "request": {"path": "/v1/chains", "method": "GET"},
                },
            },
        )
    if not args.skip_console:
        _launch(
            "console",
            {
                "type": "http",
                "target": args.console_target,
                "locations": lib.HUB_LOCATIONS_9,
                "measurementOptions": {
                    "protocol": "HTTPS",
                    "request": {"path": "/v1/plans", "method": "GET"},
                },
            },
        )

    raw_results = {k: lib.globalping_wait(mid) for k, mid in mids.items()}
    cities = lib.aggregate_probe_results(raw_results)
    doc = {
        "schema_version": lib.SCHEMA_VERSION,
        "kind": "probe",
        "timestamp_utc": lib.utc_now_iso(),
        "target": args.target,
        "path": args.path,
        "profile": args.profile,
        "rounds": args.rounds,
        "cities": cities,
    }
    md = lib.render_probe_markdown(doc)
    _emit(doc, md, args)
    return 0


def cmd_rpc_post(args: argparse.Namespace) -> int:
    cfg = lib.load_provider_config(args.config)
    methods = lib.get_post_methods(cfg)
    rows: list[dict[str, Any]] = []
    endpoint = args.url
    for name, body in methods:
        res = lib.run_curl_h2_bench(
            url=endpoint,
            method="POST",
            body=body,
            count=args.count,
            rate=args.rate,
            ssh_host=args.ssh_host,
        )
        rows.append({"scenario": name, "method": "POST", **res})
        time.sleep(0.5)

    doc = {
        "schema_version": lib.SCHEMA_VERSION,
        "kind": "rpc_post",
        "timestamp_utc": lib.utc_now_iso(),
        "url": endpoint,
        "vantage": args.ssh_host or "local",
        "count": args.count,
        "rate": args.rate,
        "scenarios": rows,
    }
    lines = [
        f"## HTTP/2 Keep-Alive RPC Breakdown (`{endpoint}`, vantage=`{doc['vantage']}`, rate=`{args.rate}`)",
        "",
        "| Scenario | Codes | Polluted | Bytes | ColdTLS | Warm Min | Warm P50 | Warm P95 | Warm Max |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        wt = r.get("warm_ttfb") or {}
        lines.append(
            f"| {r['scenario']} | `{r.get('http_codes', {})}` | {r.get('polluted')} "
            f"| {r.get('bytes_p50', 0)} | {r.get('cold_tls_ms', '-')} "
            f"| {wt.get('min', '-')} | **{wt.get('p50', '-')}** | {wt.get('p95', '-')} | {wt.get('max', '-')} |"
        )
    md = "\n".join(lines) + "\n"
    _emit(doc, md, args)
    return 0


def cmd_competitors(args: argparse.Namespace) -> int:
    cfg = lib.load_provider_config(args.config)
    providers = lib.get_providers_for_chain(cfg, chain=args.chain, tier=args.tier)
    methods = lib.get_post_methods(cfg)
    if not providers:
        print(f"[ERROR] No providers configured for chain={args.chain} tier={args.tier}", file=sys.stderr)
        return 1

    doc: dict[str, Any] = {
        "schema_version": lib.SCHEMA_VERSION,
        "kind": "competitors",
        "tier": args.tier,
        "chain": args.chain,
        "timestamp_utc": lib.utc_now_iso(),
        "vantage": args.ssh_host or "local",
    }

    def _bench_one(name: str, url: str) -> tuple[str, dict[str, Any]]:
        mres: dict[str, Any] = {}
        for mname, body in methods:
            mres[mname] = lib.run_curl_h2_bench(
                url=url,
                method="POST",
                body=body,
                count=args.count,
                rate=args.rate,
                ssh_host=args.ssh_host,
            )
        return name, mres

    post_rows: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
        for name, mres in pool.map(lambda p: _bench_one(*p), providers):
            post_rows[name] = mres
    doc["post_matrix"] = post_rows

    mnames = [m[0] for m in methods]
    lines = [
        f"## Real HTTP/2 Warm POST Competitor Matrix (tier=`{args.tier}`, chain=`{args.chain}`, vantage=`{doc['vantage']}`)",
        "",
        "| Provider | " + " | ".join(mnames) + " |",
        "|---|" + "|".join(["---:"] * len(mnames)) + "|",
    ]
    for name, _ in providers:
        cells = []
        for m in mnames:
            r = (post_rows.get(name) or {}).get(m) or {}
            p50 = (r.get("warm_ttfb") or {}).get("p50")
            if r.get("ok") and p50 is not None:
                cells.append(f"{p50:.1f} ms")
            else:
                err_tag = r.get("jsonrpc_error") or r.get("http_codes", {})
                cells.append(f"ERR `{err_tag}`")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    md = "\n".join(lines) + "\n"
    _emit(doc, md, args)
    return 0


def cmd_freshness_race(args: argparse.Namespace) -> int:
    cfg = lib.load_provider_config(args.config)
    providers = lib.get_providers_for_chain(cfg, chain=args.chain, tier=args.tier)
    if not providers:
        print(f"[ERROR] No providers configured for chain={args.chain} tier={args.tier}", file=sys.stderr)
        return 1
    ref_url = providers[1][1] if len(providers) > 1 else providers[0][1]
    ws_providers = None
    if args.mode != "http" and args.tier == "public":
        names = {n for n, _ in providers}
        ws_key = "ws_eth_url" if args.chain == "eth" else f"ws_{args.chain}_url"
        configured = [(str(p["name"]), str(p[ws_key])) for p in cfg.get("providers") or []
                      if p.get("name") in names and p.get(ws_key)]
        ws_providers = configured or None  # None -> derive wss:// from each HTTP endpoint
    res = freshness_engine.run_async_freshness_race(
        providers=providers,
        duration_secs=args.duration,
        interval_secs=args.interval,
        ssh_host=args.ssh_host,
        ref_url=ref_url,
        mode=args.mode,
        ws_providers=ws_providers,
    )
    doc = {
        "schema_version": lib.SCHEMA_VERSION,
        "kind": "freshness_race",
        "timestamp_utc": lib.utc_now_iso(),
        "chain": args.chain,
        "mode": args.mode,
        "vantage": args.ssh_host or "local",
        "duration_secs": args.duration,
        "interval_secs": args.interval,
        **res,
    }
    md = lib.render_freshness_markdown(doc)
    _emit(doc, md, args)
    return 0


def cmd_real_workload(args: argparse.Namespace) -> int:
    providers_cfg = lib.load_provider_config(args.config)
    workloads_cfg = json.loads(pathlib.Path(args.workloads).read_text(encoding="utf-8"))
    doc = workload_probe.run_real_workload_suite(
        providers_cfg, workloads_cfg, chain=args.chain, tier=args.tier,
        include_multichain=not args.skip_multichain, timeout=args.timeout,
    )
    if not doc.get("providers"):
        print(f"[ERROR] No providers configured for chain={args.chain} tier={args.tier}", file=sys.stderr)
        return 1
    md = workload_probe.render_workload_markdown(doc)
    _emit(doc, md, args)
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    base_doc = json.loads(pathlib.Path(args.baseline).read_text(encoding="utf-8"))
    cur_doc = json.loads(pathlib.Path(args.current).read_text(encoding="utf-8"))
    diff_doc = lib.diff_snapshots(base_doc, cur_doc, regression_pct=args.fail_on_regression_pct)
    md = lib.render_diff_markdown(diff_doc)
    _emit(diff_doc, md, args)
    if args.fail_on_regression_pct is not None and diff_doc["has_regression"]:
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rpcvitals-probe",
        description="Deterministic zero-dependency global RPC latency, competitor, and freshness baseline CLI.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("probe", help="Run Globalping 24-city / 9-hub latency & detour diagnostics.")
    sp.add_argument("--target", required=True, help="Target RPC hostname to diagnose.")
    sp.add_argument("--path", default="/")
    sp.add_argument("--profile", choices=["full", "hubs"], default="full")
    sp.add_argument("--rounds", type=int, default=3)
    sp.add_argument("--console-target", default=None)
    sp.add_argument("--skip-console", action="store_true")
    sp.add_argument("--skip-payloads", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--json-out")
    sp.add_argument("--md-out")
    sp.set_defaults(func=cmd_probe)

    sr = sub.add_parser("rpc-post", help="Run paced HTTP/2 Keep-Alive JSON-RPC POST layer breakdown.")
    sr.add_argument("--url", required=True, help="Full JSON-RPC endpoint URL.")
    sr.add_argument("--config", default=str(lib.DEFAULT_CONFIG_PATH))
    sr.add_argument("--ssh-host")
    sr.add_argument("--count", type=int, default=6)
    sr.add_argument("--rate", default="2/s")
    sr.add_argument("--json-out")
    sr.add_argument("--md-out")
    sr.set_defaults(func=cmd_rpc_post)

    sc = sub.add_parser("competitors", help="Run real HTTP/2 POST competitor comparison from SSOT config.")
    sc.add_argument("--config", default=str(lib.DEFAULT_CONFIG_PATH))
    sc.add_argument("--chain", choices=["eth", "base"], default="eth")
    sc.add_argument("--tier", choices=["public", "paid"], default="public")
    sc.add_argument("--ssh-host")
    sc.add_argument("--count", type=int, default=6)
    sc.add_argument("--rate", default="3/s")
    sc.add_argument("--json-out")
    sc.add_argument("--md-out")
    sc.set_defaults(func=cmd_competitors)

    sf = sub.add_parser("freshness-race", help="Measure real-time new block arrival rankings.")
    sf.add_argument("--config", default=str(lib.DEFAULT_CONFIG_PATH))
    sf.add_argument("--chain", choices=["eth", "base"], default="eth")
    sf.add_argument("--tier", choices=["public", "paid"], default="public")
    sf.add_argument("--duration", type=float, default=16.0)
    sf.add_argument("--interval", type=float, default=0.35)
    sf.add_argument("--mode", choices=["http", "ws", "dual"], default="http")
    sf.add_argument("--ssh-host")
    sf.add_argument("--json-out")
    sf.add_argument("--md-out")
    sf.set_defaults(func=cmd_freshness_race)

    sw = sub.add_parser("real-workload", help="Run Deep Archive, eth_getLogs backfill and multichain probes.")
    sw.add_argument("--config", default=str(lib.DEFAULT_CONFIG_PATH))
    sw.add_argument("--workloads", default=str(workload_probe.DEFAULT_WORKLOADS_PATH))
    sw.add_argument("--chain", default="eth")
    sw.add_argument("--tier", choices=["public", "paid"], default="public")
    sw.add_argument("--skip-multichain", action="store_true")
    sw.add_argument("--timeout", type=float, default=10.0)
    sw.add_argument("--json-out")
    sw.add_argument("--md-out")
    sw.set_defaults(func=cmd_real_workload)

    sd = sub.add_parser("diff", help="Compare baseline and current JSON snapshots.")
    sd.add_argument("baseline", help="Path to baseline JSON snapshot.")
    sd.add_argument("current", help="Path to current JSON snapshot.")
    sd.add_argument("--fail-on-regression-pct", type=float, default=15.0)
    sd.add_argument("--json-out")
    sd.add_argument("--md-out")
    sd.set_defaults(func=cmd_diff)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
