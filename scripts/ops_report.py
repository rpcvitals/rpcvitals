#!/usr/bin/env python3
"""Zero-token L1 operational and data-quality health audit for RPCVitals.

Reads first-party D1 analytics rollups (via ``wrangler d1 execute`` or a local JSON export) and live public
telemetry endpoints (``/api/v1/probes.json``, ``/api/v1/leaderboard.json``, ``/api/v1/pricing.json``) to emit
a factual Markdown or JSON health report separating human traffic, AI crawlers, MCP calls, and test noise.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import urllib.request
from typing import Any

DEFAULT_ORIGIN = "https://rpcvitals.com"
DEFAULT_D1_DB = "rpcvitals-analytics"
DEFAULT_REQUIRED_REGIONS = 5  # only until the live snapshot publishes its own global_ranking.required_regions
NOISE_MCP_TARGETS = frozenset({"invalid_method", "nonexistent/method", "foo/bar"})


def _fetch_json(url: str, timeout: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "rpcvitals-ops-report/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _query_d1(db_name: str, sql: str, *, days: int = 14) -> list[dict[str, Any]]:
    cmd = ["npx", "-y", "wrangler@4.176.0", "d1", "execute", db_name, "--remote", "--json", "--command", sql]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"wrangler d1 execute failed (rc={proc.returncode}): {proc.stderr.strip()[:240]}")
    payload = json.loads(proc.stdout)
    return list(payload[0].get("results") or []) if payload else []


def load_live_d1_rows(db_name: str = DEFAULT_D1_DB, *, days: int = 14) -> list[dict[str, Any]]:
    sql = (
        "SELECT day, event, path, source_type, source_host, target, country, device, SUM(count) AS cnt "
        "FROM daily_rollup "
        f"WHERE day >= date('now', '-{int(days)} days') "
        "GROUP BY day, event, path, source_type, source_host, target, country, device;"
    )
    return _query_d1(db_name, sql, days=days)


def summarize_ops(
    rollup_rows: list[dict[str, Any]],
    *,
    probes_doc: dict[str, Any] | None = None,
    leaderboard_doc: dict[str, Any] | None = None,
    pricing_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute deterministic product-data and operational metrics from raw D1 rollup rows and live API docs."""
    by_day: dict[str, dict[str, int]] = {}
    by_source: dict[str, int] = {}
    by_event: dict[str, int] = {}
    outbound: dict[str, int] = {}
    mcp_valid = 0
    mcp_noise = 0
    ai_bot_fetches = 0
    empty_host_referrals = 0
    total_events = 0

    for row in rollup_rows:
        cnt = int(row.get("cnt", row.get("count", 0)) or 0)
        if cnt <= 0:
            continue
        total_events += cnt
        day = str(row.get("day") or "")
        ev = str(row.get("event") or "")
        src = str(row.get("source_type") or "direct")
        host = str(row.get("source_host") or "")
        target = str(row.get("target") or "")
        dev = str(row.get("device") or "other")

        d_bucket = by_day.setdefault(day, {"total": 0, "human": 0, "bot": 0, "agent": 0})
        d_bucket["total"] += cnt
        if dev == "bot":
            d_bucket["bot"] += cnt
        elif dev == "agent":
            d_bucket["agent"] += cnt
        else:
            d_bucket["human"] += cnt

        by_source[src] = by_source.get(src, 0) + cnt
        by_event[ev] = by_event.get(ev, 0) + cnt
        if src == "referral" and not host:
            empty_host_referrals += cnt
        if ev == "agent_fetch" and target == "bot_ai":
            ai_bot_fetches += cnt
        if ev == "mcp_call":
            if target in NOISE_MCP_TARGETS:
                mcp_noise += cnt
            else:
                mcp_valid += cnt
        if ev in ("provider_docs_click", "repo_click", "api_link_click"):
            outbound[ev] = outbound.get(ev, 0) + cnt

    probes = list((probes_doc or {}).get("probes") or [])
    online_hubs = [str(p.get("city")) for p in probes if str(p.get("status") or "").lower() == "online"]
    stale_with_hb = [
        f"{p.get('city')} ({p.get('cloud')}, {p.get('last_heartbeat_utc')})"
        for p in probes
        if str(p.get("status") or "").lower() != "online" and p.get("last_heartbeat_utc")
    ]
    lb_provs = list((leaderboard_doc or {}).get("providers") or [])
    ranked_provs = [p.get("provider") for p in lb_provs if p.get("rank_status") == "ranked"]
    ranking = dict((leaderboard_doc or {}).get("global_ranking") or {})
    pricing_provs = list((pricing_doc or {}).get("providers") or [])
    priced_commercial = [
        p.get("provider") for p in pricing_provs if p.get("has_paid_tier", True) and p.get("effective_usd_per_1m_mix") is not None
    ]

    alerts: list[str] = []
    if ranking.get("status") == "paused":
        alerts.append(
            f"global_ranking_paused: {ranking.get('verified_regions')}/{ranking.get('required_regions')} regions, "
            f"{ranking.get('distinct_continents')}/{ranking.get('required_continents')} continents verified"
        )
    elif ranking.get("status") == "active" and not ranked_provs:
        alerts.append("global_ranking_empty: quorum met but no provider is ranked")
    if probes and len(online_hubs) < int(ranking.get("required_regions") or DEFAULT_REQUIRED_REGIONS):
        alerts.append(f"probe_coverage_low: {len(online_hubs)}/{len(probes)} hubs online ({', '.join(online_hubs) or 'none'})")
    if stale_with_hb:
        alerts.append(f"stale_heartbeat_residual: {len(stale_with_hb)} hub(s) with stale historical heartbeat")
    if by_source.get("organic_search", 0) == 0 and total_events > 0:
        alerts.append("zero_organic_search: organic_search=0 across queried window")
    if outbound.get("provider_docs_click", 0) == 0 and total_events > 0:
        alerts.append("zero_provider_outbound: provider_docs_click=0 across queried window")
    if empty_host_referrals > 0:
        alerts.append(f"empty_host_referrals: {empty_host_referrals} referral event(s) with empty source_host")

    return {
        "total_events": total_events,
        "days": dict(sorted(by_day.items(), reverse=True)),
        "sources": dict(sorted(by_source.items(), key=lambda kv: -kv[1])),
        "events": dict(sorted(by_event.items(), key=lambda kv: -kv[1])),
        "outbound": outbound,
        "mcp": {"valid": mcp_valid, "noise": mcp_noise},
        "ai_bot_fetches": ai_bot_fetches,
        "empty_host_referrals": empty_host_referrals,
        "product": {
            "snapshot_timestamp_utc": (leaderboard_doc or {}).get("snapshot_timestamp_utc"),
            "online_hubs": online_hubs,
            "total_hubs": len(probes),
            "stale_with_heartbeat": stale_with_hb,
            "public_providers_total": len(lb_provs),
            "public_providers_ranked": ranked_provs,
            "global_ranking": ranking,
            "priced_commercial_providers": priced_commercial,
        },
        "alerts": alerts,
    }


def render_markdown(summary: dict[str, Any]) -> str:
    prod = summary["product"]
    ranking = prod["global_ranking"]
    lines = [
        "# RPCVitals Operational & Data-Quality Report",
        "",
        f"- Snapshot UTC: `{prod.get('snapshot_timestamp_utc') or 'n/a'}`",
        f"- Online Probes: `{len(prod['online_hubs'])}/{prod['total_hubs']}` ({', '.join(prod['online_hubs']) or 'none'})",
        f"- Global Ranking: `{ranking.get('status') or 'n/a'}` ({ranking.get('verified_regions', '-')}/{ranking.get('required_regions', '-')} "
        f"regions, {ranking.get('distinct_continents', '-')}/{ranking.get('required_continents', '-')} continents verified)",
        f"- Public Tier Providers: `{prod['public_providers_total']}` total, `{len(prod['public_providers_ranked'])}` ranked",
        f"- Priced Commercial Providers: `{len(prod['priced_commercial_providers'])}`",
        f"- Total Analytics Events: `{summary['total_events']}` | AI Bot Fetches: `{summary['ai_bot_fetches']}` "
        f"| MCP Calls: `{summary['mcp']['valid']}` valid / `{summary['mcp']['noise']}` noise",
        f"- Sources: `{json.dumps(summary['sources'], sort_keys=True)}`",
        f"- Outbound & High-Intent: `{json.dumps(summary['outbound'], sort_keys=True)}`",
        "",
        "## Alerts",
    ]
    if summary["alerts"]:
        lines.extend(f"- {a}" for a in summary["alerts"])
    else:
        lines.append("- None")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RPCVitals zero-token operational and data-quality health report.")
    ap.add_argument("--origin", default=DEFAULT_ORIGIN, help="Live site origin (default: https://rpcvitals.com)")
    ap.add_argument("--d1-db", default=DEFAULT_D1_DB, help="Cloudflare D1 database name")
    ap.add_argument("--days", type=int, default=14, help="Lookback window in UTC days")
    ap.add_argument("--d1-json", type=pathlib.Path, help="Offline D1 rollup JSON array (skips wrangler)")
    ap.add_argument("--skip-live-api", action="store_true", help="Skip fetching live site JSON endpoints")
    ap.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    args = ap.parse_args(argv)

    rows = json.loads(args.d1_json.read_text(encoding="utf-8")) if args.d1_json else load_live_d1_rows(args.d1_db, days=args.days)
    probes_doc = lb_doc = pricing_doc = None
    if not args.skip_live_api:
        base = args.origin.rstrip("/")
        probes_doc = _fetch_json(f"{base}/api/v1/probes.json")
        lb_doc = _fetch_json(f"{base}/api/v1/leaderboard.json")
        pricing_doc = _fetch_json(f"{base}/api/v1/pricing.json")

    summary = summarize_ops(rows, probes_doc=probes_doc, leaderboard_doc=lb_doc, pricing_doc=pricing_doc)
    if args.format == "json":
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(render_markdown(summary), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
