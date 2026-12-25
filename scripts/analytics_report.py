#!/usr/bin/env python3
"""Zero-dependency L1 first-party analytics report over analytics/schema.sql (daily_rollup + funnel_events).

Backends: --sqlite <path> (local file) or --d1 <db_name> [--remote] (wrangler d1 execute --json --command).
Every SQL bound is a parameter (SQLite) or a strictly validated int / YYYY-MM-DD literal (D1 inlining); event
names are code constants. Provider tables are neutral (NR-03): all targets listed, one metric, total desc.
Never prints credentials: wrangler inherits its own auth from the environment, stderr is not echoed.
Human metrics exclude device bot/agent (reported separately); Hosted /mcp telemetry reads event 'mcp_call'.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import pathlib
import re
import shlex
import sqlite3
import ssl
import subprocess
import sys
import time

DEFAULT_WRANGLER = "npx -y wrangler@4.176.0"
PRUNE_DAYS = 30
HIGH_INTENT = ("verify_open", "verify_copy", "compare_go")
DOCS = "provider_docs_click"
FUNNEL_STEPS = (("pageview", ("pageview",)), ("filter/preset", ("filter_chain", "preset_change", "tier_switch")),
                ("verify_open", ("verify_open",)), ("verify_copy", ("verify_copy",)),
                ("compare_go", ("compare_go",)), (DOCS, (DOCS,)))
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ID_RE = re.compile(r"^[a-f0-9-]{32,36}$")
OAUTH_RE = re.compile(r'oauth_token\s*=\s*"([^"]+)"')
TOP_REFERRERS, TOP_PAGES, TOP_COUNTRIES = 15, 20, 10
HUMAN = "device NOT IN ('bot', 'agent')"
SID = "NULLIF(sid, '')"


def sql_in(events: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{e}'" for e in events) + ")"  # code constants only, never user input


def sql_literal(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(int(value))
    if isinstance(value, str) and DAY_RE.fullmatch(value):
        return f"'{value}'"
    raise ValueError("refusing to inline non-integer / non-date SQL parameter")


def inline_params(sql: str, params: tuple) -> str:
    parts = sql.split("?")
    if len(parts) - 1 != len(params):
        raise ValueError("placeholder / parameter count mismatch")
    return parts[0] + "".join(sql_literal(p) + tail for p, tail in zip(params, parts[1:]))


class SqliteBackend:
    def __init__(self, path: str):
        if not pathlib.Path(path).is_file():
            raise SystemExit(f"error: sqlite file not found: {path}")
        self.conn = sqlite3.connect(path)

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        cur = self.conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def execute(self, sql: str, params: tuple = ()) -> int:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return max(cur.rowcount, 0)


class D1Backend:
    def __init__(self, db_name: str, remote: bool, wrangler_bin: str):
        if not DB_NAME_RE.fullmatch(db_name):
            raise SystemExit("error: invalid --d1 database name")
        self.db_name, self.remote, self.bin = db_name, remote, shlex.split(wrangler_bin)
        if not self.bin:
            raise SystemExit("error: empty --wrangler-bin")

    def _run(self, sql: str, params: tuple) -> list[dict]:
        cmd = [*self.bin, "d1", "execute", self.db_name, "--json", "--command", inline_params(sql, params)]
        if self.remote:
            cmd.insert(len(self.bin) + 3, "--remote")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SystemExit(f"error: wrangler d1 execute failed to run ({type(exc).__name__})") from None
        if proc.returncode != 0:
            raise SystemExit(f"error: wrangler d1 execute exited {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise SystemExit("error: wrangler d1 execute returned non-JSON output") from None
        return data if isinstance(data, list) else [data]

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return [row for block in self._run(sql, params) for row in (block.get("results") or [])]

    def execute(self, sql: str, params: tuple = ()) -> int:
        return sum(int((block.get("meta") or {}).get("changes") or 0) for block in self._run(sql, params))


def _load_cf_token() -> str:
    if tok := os.environ.get("CLOUDFLARE_API_TOKEN", "").strip():
        return tok
    xdg = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or (pathlib.Path.home() / ".config"))
    for p in sorted(xdg.rglob("default.toml"))[:4] if xdg.is_dir() else ():
        try:
            m = OAUTH_RE.search(p.read_text(encoding="utf-8"))
            if m:
                return m.group(1)
        except OSError:
            continue
    return ""


class D1RestBackend:
    """Fast TLS 1.3 keep-alive Cloudflare D1 REST backend; falls back to wrangler D1Backend on 401/auth error."""

    def __init__(self, account_id: str, db_id: str, token: str, fallback: D1Backend):
        if not ID_RE.fullmatch(account_id) or not ID_RE.fullmatch(db_id):
            raise SystemExit("error: invalid --account-id or --db-id")
        self.path = f"/client/v4/accounts/{account_id}/d1/database/{db_id}/query"
        self.token, self.fallback, self._use_fb = token, fallback, False
        self._ctx = ssl.create_default_context()
        self._ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self._conn: http.client.HTTPSConnection | None = None

    def _run(self, sql: str, params: tuple) -> list[dict]:
        if self._use_fb:
            return self.fallback._run(sql, params)
        payload = json.dumps({"sql": sql, "params": list(params)}).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        for attempt in range(2):
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection("api.cloudflare.com", 443, timeout=15, context=self._ctx)
                self._conn.request("POST", self.path, body=payload, headers=headers)
                resp = self._conn.getresponse()
                body = resp.read()
                if resp.status == 401:
                    self._use_fb = True
                    return self.fallback._run(sql, params)
                if resp.status != 200:
                    raise SystemExit(f"error: D1 REST API returned HTTP {resp.status}")
                data = json.loads(body.decode("utf-8"))
                if not data.get("success"):
                    raise SystemExit("error: D1 REST API query failed")
                return data.get("result") or []
            except (http.client.HTTPException, OSError):
                self._conn = None
                if attempt == 1:
                    self._use_fb = True
                    return self.fallback._run(sql, params)
        return []

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return [row for block in self._run(sql, params) for row in (block.get("results") or [])]

    def execute(self, sql: str, params: tuple = ()) -> int:
        return sum(int((block.get("meta") or {}).get("changes") or 0) for block in self._run(sql, params))


def num(value: object) -> int:
    return int(value or 0)


def pct(part: int, whole: int) -> float:
    return round(part * 100.0 / whole, 2) if whole else 0.0


def label(column: str, fallback: str = "(none)") -> str:
    return f"COALESCE(NULLIF({column}, ''), '{fallback}')"


def build_report(db, days: int, now: float) -> dict:
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    start = today - dt.timedelta(days=days - 1)
    start_day = start.isoformat()
    rollup = "FROM daily_rollup WHERE event = '{ev}' AND day >= ?"
    bot_where = rollup.format(ev="pageview") + f" AND NOT ({HUMAN})"
    pv_where, mcp_where = rollup.format(ev="pageview") + f" AND {HUMAN}", rollup.format(ev="mcp_call")
    fe_where = f"FROM funnel_events WHERE day >= ? AND {HUMAN}"
    hi, conv = sql_in(HIGH_INTENT), sql_in(HIGH_INTENT + (DOCS,))

    total_pv = num(db.query(f'SELECT SUM(count) AS n {pv_where}', (start_day,))[0]["n"])
    total_mcp = num(db.query(f'SELECT SUM(count) AS n {mcp_where}', (start_day,))[0]["n"])
    bot_pv = num(db.query(f'SELECT SUM(count) AS n {bot_where}', (start_day,))[0]["n"])
    fe = db.query(
        f"SELECT COUNT(DISTINCT {SID}) AS sessions, SUM(CASE WHEN event IN {hi} THEN 1 ELSE 0 END) AS hi_events, "
        f"SUM(CASE WHEN event = '{DOCS}' THEN 1 ELSE 0 END) AS docs_events, "
        f"COUNT(DISTINCT CASE WHEN event IN {hi} THEN {SID} END) AS hi_sessions, "
        f"COUNT(DISTINCT CASE WHEN event = '{DOCS}' THEN {SID} END) AS docs_sessions {fe_where}", (start_day,))[0]
    sessions = num(fe["sessions"])
    overview = {"pageviews": total_pv, "bot_agent_pageviews": bot_pv, "active_sessions": sessions,
                "high_intent_actions": num(fe["hi_events"]),
                "provider_docs_clicks": num(fe["docs_events"]), "mcp_calls": total_mcp,
                "high_intent_conversion_pct": pct(num(fe["hi_sessions"]), sessions),
                "docs_outbound_conversion_pct": pct(num(fe["docs_sessions"]), sessions)}

    sources = [{"source_type": r["k"], "pageviews": num(r["pv"]), "share_pct": pct(num(r["pv"]), total_pv)}
               for r in db.query(f"SELECT {label('source_type')} AS k, SUM(count) AS pv {pv_where} "
                                 "GROUP BY k ORDER BY pv DESC, k", (start_day,))]
    referrers = [{"source_host": r["h"], "campaign": r["c"], "pageviews": num(r["pv"])}
                 for r in db.query(f"SELECT {label('source_host', '(direct)')} AS h, {label('campaign')} AS c, "
                                   f"SUM(count) AS pv {pv_where} GROUP BY h, c ORDER BY pv DESC, h, c "
                                   f"LIMIT {TOP_REFERRERS}", (start_day,))]

    pages: dict[str, dict] = {}
    for r in db.query(f"SELECT {label('path', '/')} AS p, SUM(count) AS pv {pv_where} GROUP BY p", (start_day,)):
        pages[r["p"]] = {"path": r["p"], "pageviews": num(r["pv"]), "verify": 0, "compare": 0, "docs": 0}
    for r in db.query(
            f"SELECT {label('path', '/')} AS p, SUM(CASE WHEN event IN ('verify_open', 'verify_copy') "
            "THEN 1 ELSE 0 END) AS v, SUM(CASE WHEN event = 'compare_go' THEN 1 ELSE 0 END) AS c, "
            f"SUM(CASE WHEN event = '{DOCS}' THEN 1 ELSE 0 END) AS d {fe_where} AND event IN {conv} GROUP BY p",
            (start_day,)):
        row = pages.setdefault(r["p"], {"path": r["p"], "pageviews": 0, "verify": 0, "compare": 0, "docs": 0})
        row.update(verify=num(r["v"]), compare=num(r["c"]), docs=num(r["d"]))
    for row in pages.values():
        row["conversions"] = row["verify"] + row["compare"] + row["docs"]
        row["conversion_pct"] = pct(row["conversions"], row["pageviews"])
    landing = sorted(pages.values(), key=lambda x: (-x["pageviews"], -x["conversions"], x["path"]))[:TOP_PAGES]

    step_case = " ".join(f"WHEN event IN {sql_in(evs)} THEN '{name}'" for name, evs in FUNNEL_STEPS)
    all_steps = sql_in(tuple(e for _, evs in FUNNEL_STEPS for e in evs))
    got = {r["step"]: r for r in db.query(
        f"SELECT CASE {step_case} END AS step, COUNT(*) AS n, COUNT(DISTINCT {SID}) AS s {fe_where} "
        f"AND event IN {all_steps} GROUP BY step", (start_day,))}
    funnel = [{"step": name, "events": num(got.get(name, {}).get("n")), "sessions": num(got.get(name, {}).get("s")),
               "session_conversion_pct": pct(num(got.get(name, {}).get("s")), sessions)} for name, _ in FUNNEL_STEPS]

    providers = [{"target": r["t"], "provider_docs_click": num(r["d"]), "verify_copy": num(r["v"]),
                  "total": num(r["n"])}
                 for r in db.query(
                     f"SELECT {label('target', '(unknown)')} AS t, SUM(CASE WHEN event = '{DOCS}' THEN 1 ELSE 0 END)"
                     " AS d, SUM(CASE WHEN event = 'verify_copy' THEN 1 ELSE 0 END) AS v, COUNT(*) AS n "
                     f"{fe_where} AND event IN ('{DOCS}', 'verify_copy') GROUP BY t ORDER BY n DESC, t",
                     (start_day,))]
    mcp_tools = [{"tool": r["k"], "calls": num(r["n"]), "share_pct": pct(num(r["n"]), total_mcp)}
                 for r in db.query(f"SELECT {label('target', '(unknown)')} AS k, SUM(count) AS n {mcp_where} "
                                   "GROUP BY k ORDER BY n DESC, k", (start_day,))]
    mcp_clients = [{"device": r["k"], "calls": num(r["n"]), "share_pct": pct(num(r["n"]), total_mcp)}
                   for r in db.query(f"SELECT {label('device', '(unknown)')} AS k, SUM(count) AS n {mcp_where} "
                                     "GROUP BY k ORDER BY n DESC, k", (start_day,))]
    countries = [{"country": r["k"], "pageviews": num(r["n"]), "share_pct": pct(num(r["n"]), total_pv)}
                 for r in db.query(f"SELECT {label('country', '(unknown)')} AS k, SUM(count) AS n {pv_where} "
                                   f"GROUP BY k ORDER BY n DESC, k LIMIT {TOP_COUNTRIES}", (start_day,))]
    return {"window": {"days": days, "start_day": start_day, "end_day": today.isoformat()}, "overview": overview,
            "traffic_sources": sources, "top_referrers": referrers, "landing_pages": landing, "funnel": funnel,
            "provider_outbound": providers, "mcp_tools": mcp_tools, "mcp_clients": mcp_clients,
            "top_countries": countries}


def md_table(headers: list[str], keys: list[str], rows: list[dict]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    if not rows:
        return out + ["| " + " | ".join(["—"] * len(headers)) + " |"]
    return out + ["| " + " | ".join(str(r[k]).replace("|", "\\|") for k in keys) + " |" for r in rows]


def render_md(rep: dict) -> str:
    w, ov = rep["window"], rep["overview"]
    lines = [f"# RPCVitals Analytics Report ({w['start_day']} .. {w['end_day']}, {w['days']}d UTC)", "",
             "## Overview", ""]
    lines += md_table(["Metric", "Value"], ["k", "v"], [
        {"k": "Pageviews", "v": ov["pageviews"]}, {"k": "Bot / agent pageviews", "v": ov["bot_agent_pageviews"]},
        {"k": "Active tab sessions (non-UV)", "v": ov["active_sessions"]},
        {"k": "High-intent actions (verify_open+verify_copy+compare_go)", "v": ov["high_intent_actions"]},
        {"k": "Provider docs outbound clicks", "v": ov["provider_docs_clicks"]},
        {"k": "High-intent conversion (% sessions)", "v": f"{ov['high_intent_conversion_pct']:.2f}%"},
        {"k": "Docs outbound conversion (% sessions)", "v": f"{ov['docs_outbound_conversion_pct']:.2f}%"},
        {"k": "Hosted /mcp calls", "v": ov["mcp_calls"]}])
    sections = [
        ("Traffic Sources", ["Source type", "Pageviews", "Share %"], ["source_type", "pageviews", "share_pct"],
         "traffic_sources"),
        ("Top Referrers & Campaigns", ["Source host", "Campaign", "Pageviews"],
         ["source_host", "campaign", "pageviews"], "top_referrers"),
        ("Top Landing Pages & Conversion", ["Path", "Pageviews", "Verify", "Compare", "Docs", "Conversions", "Conv %"],
         ["path", "pageviews", "verify", "compare", "docs", "conversions", "conversion_pct"], "landing_pages"),
        ("Human Funnel", ["Step", "Events", "Sessions", "Session conv %"],
         ["step", "events", "sessions", "session_conversion_pct"], "funnel"),
        ("Neutral Provider Outbound & Verify", ["Target", "provider_docs_click", "verify_copy", "Total"],
         ["target", "provider_docs_click", "verify_copy", "total"], "provider_outbound"),
        ("Hosted /mcp Agent Telemetry — Tools", ["Tool", "Calls", "Share %"], ["tool", "calls", "share_pct"],
         "mcp_tools"),
        ("Hosted /mcp Agent Telemetry — Clients", ["Device / UA class", "Calls", "Share %"],
         ["device", "calls", "share_pct"], "mcp_clients"),
        ("Top Countries", ["Country", "Pageviews", "Share %"], ["country", "pageviews", "share_pct"], "top_countries"),
    ]
    for title, headers, keys, key in sections:
        lines += ["", f"## {title}", ""] + md_table(headers, keys, rep[key])
    if "pruned_funnel_events" in rep:
        lines += ["", f"Pruned funnel_events older than {PRUNE_DAYS} days: {rep['pruned_funnel_events']}"]
    return "\n".join(lines) + "\n"


def days_arg(raw: str) -> int:
    if not re.fullmatch(r"\d{1,3}", raw) or not 1 <= int(raw) <= 365:
        raise argparse.ArgumentTypeError("--days must be an integer in 1..365")
    return int(raw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sqlite", metavar="PATH", help="local SQLite file loaded from analytics/schema.sql")
    src.add_argument("--d1", metavar="DB_NAME", help="Cloudflare D1 database name (via wrangler)")
    ap.add_argument("--remote", action="store_true", help="with --d1: query the remote (production) D1")
    ap.add_argument("--days", type=days_arg, default=7, help="report window in UTC days, 1..365 (default 7)")
    ap.add_argument("--format", choices=("md", "json"), default="md")
    ap.add_argument("--prune", action="store_true", help=f"delete funnel_events older than {PRUNE_DAYS} days")
    ap.add_argument("--wrangler-bin", default=DEFAULT_WRANGLER, help=f"default: {DEFAULT_WRANGLER}")
    ap.add_argument("--account-id", default=os.environ.get("CLOUDFLARE_ACCOUNT_ID", ""), help="Cloudflare account ID for fast D1 REST")
    ap.add_argument("--db-id", default=os.environ.get("RPCVITALS_D1_DB_ID", ""), help="Cloudflare D1 database UUID for fast D1 REST")
    args = ap.parse_args(argv)
    if args.remote and not args.d1:
        ap.error("--remote requires --d1")
    if args.sqlite:
        db = SqliteBackend(args.sqlite)
    else:
        fb = D1Backend(args.d1, args.remote, args.wrangler_bin)
        tok = _load_cf_token() if (args.remote and args.account_id and args.db_id) else ""
        db = D1RestBackend(args.account_id, args.db_id, tok, fb) if tok else fb
    now = time.time()
    pruned = None
    if args.prune:
        cutoff = dt.datetime.fromtimestamp(now, dt.timezone.utc).date() - dt.timedelta(days=PRUNE_DAYS)
        pruned = db.execute("DELETE FROM funnel_events WHERE day < ?", (cutoff.isoformat(),))
    report = build_report(db, args.days, now)
    if pruned is not None:
        report["pruned_funnel_events"] = pruned
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n" if args.format == "json"
                     else render_md(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
