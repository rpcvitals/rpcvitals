"""Minimal stdlib CLI for the rpcvitals Python package."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .client import DEFAULT_BASE_URL, RPCVitalsClient, RPCVitalsError


def _dump(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rpcvitals", description="Read-only RPCVitals CLI (pure stdlib).")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"API origin (default: {DEFAULT_BASE_URL})")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Emit raw JSON payload")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("leaderboard", help="Show current 6-dim leaderboard")
    sub.add_parser("pricing", help="Show normalized $/1M pricing catalog")
    sub.add_parser("citable", help="List all CC-BY-4.0 atomic citation stats")
    p_stat = sub.add_parser("stat", help="Fetch one atomic citation stat by slug")
    p_stat.add_argument("slug")
    p_cmp = sub.add_parser("compare", help="Compare two providers head to head")
    p_cmp.add_argument("provider_a")
    p_cmp.add_argument("provider_b")
    args = ap.parse_args(argv)
    client = RPCVitalsClient(base_url=args.base_url)
    try:
        if args.cmd == "leaderboard":
            data = client.get_leaderboard()
            if args.as_json:
                _dump(data)
            else:
                for r in data.get("providers") or []:
                    print(f"#{r.get('rank') or '-'} {r.get('provider')}: score={r.get('overall_score')} p50={r.get('global_hub_p50_ms')}ms")
        elif args.cmd == "pricing":
            data = client.get_pricing()
            if args.as_json:
                _dump(data)
            else:
                for r in data.get("providers") or []:
                    print(f"{r.get('provider')}: mix=${r.get('effective_usd_per_1m_mix')} getLogs=${r.get('usd_per_1m_getlogs')}")
        elif args.cmd == "citable":
            data = client.get_citable()
            if args.as_json:
                _dump(data)
            else:
                for s in data.get("stats") or []:
                    print(f"[{s.get('slug')}] {s.get('headline')}")
        elif args.cmd == "stat":
            data = client.get_stat(args.slug)
            if args.as_json:
                _dump(data)
            else:
                print(data.get("headline", ""))
                print((data.get("cite") or {}).get("text", ""))
        elif args.cmd == "compare":
            data = client.compare(args.provider_a, args.provider_b)
            if args.as_json:
                _dump(data)
            else:
                print(data.get("answer_summary", ""))
    except (RPCVitalsError, ValueError) as exc:
        print(f"rpcvitals: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
