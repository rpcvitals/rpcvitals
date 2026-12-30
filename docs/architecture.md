# RPCVitals Architecture & Data Contracts

This document describes the architecture, 6-dimension scoring model, machine-readable endpoints, and deployment pipeline for **RPCVitals** (<https://rpcvitals.com>). All neutrality invariants are governed by [docs/neutrality-policy.md](neutrality-policy.md) (`NR-01` .. `NR-08`) and verified automatically by `scripts/check_neutrality.py`.

## 1. Core Independence Principles

1. **Physical & Brand Independence**: Operated on the standalone domain `https://rpcvitals.com` (with `www.rpcvitals.com`, `rpcvitals.org`, and `rpcvitals.io` 301-redirecting to apex) and an independent Cloudflare account/nameservers.
2. **Third-Party Multi-Region Cloud Vantage Points**: 19 global probe hubs on third-party infrastructure. The `/status/` page reports region, heartbeat and NTP drift.
   - **Europe (7)**  `Frankfurt`, `Stockholm`, `London`, `Dublin`, `Paris`, `Falkenstein`, `Helsinki`
   - **North America (5)**  `N. Virginia`, `Ohio`, `San Jose`, `Oregon`, `Montreal`
   - **Asia (5)**  `Singapore`, `Tokyo`, `Seoul`, `Osaka`, `Mumbai`
   - **Oceania (1)**  `Sydney`
   - **South America (1)**  `Sao Paulo`
3. **100% Open-Source & Reproducible**: Collector, aggregator, scoring engine, pricing model, and static site generator are pure Python 3 stdlib (plus zero-dependency Node.js ESM for CLI/MCP). Every leaderboard row ships a reproducible `Verify` `curl` command and redacted `.jsonl` evidence.
4. **Strict Tier Isolation**: `Paid / Production` and `Public / Free` tiers are never cross-ranked. Every probe uses real JSON-RPC `POST` with semantic `result`/`error` validation (`NR-07`).

## 2. 6-Dimension Composite Scoring & Real-Workload Track

| Dimension | Weight | Measurement Basis | What It Catches |
|---|---:|---|---|
| 1. **Global E2E Latency** | 25% | 19-hub real JSON-RPC `POST` P50 / P95 / P99 (`NR-07`) | Real developer & trading latency across all continents |
| 2. **Block Freshness** | 20% | Head arrival lag (`Delta ms` vs first-seen block) | Stale TTL-cached heads masking real sync lag |
| 3. **Total Data Freshness** | 20% | Head lag + RPC P95 | True time from on-chain state change to usable response |
| 4. **Method Consistency** | 15% | Balance across head, state, `eth_call`, `eth_getLogs`, Deep Archive | Head-only fast paths that break on state/log queries |
| 5. **Reliability & WS** | 10% | Availability, HTTP/JSON-RPC error rate, P99/P50 jitter, WS `newHeads` | Production SLA stability |
| 6. **Efficiency & Value** | 10% | Verified effective USD/1M Standard Mix, `eth_getLogs` cost, chain breadth | Effective TCO & multi-chain coverage |

## 3. Machine-Readable & AI-First Contracts

RPCVitals compiles deterministically to static HTML, JSON, GFM Markdown, OpenAPI, and discovery manifests served directly from the edge (zero heavy SPA or stateful backend):

- **Core Telemetry APIs**: `/api/v1/leaderboard.{json,md}`, `/api/v1/workloads.{json,md}`, `/api/v1/pricing.{json,md}`, `/api/v1/probes.json`, `/api/v1/compare/{a}-vs-{b}.{json,md}`, `/api/v1/benchmarks/{slug}.md`, `/api/v1/evidence/latest.jsonl`
- **Atomic Citation APIs (`CC-BY-4.0`)**: `/api/citable.json` and `/api/stat/{slug}.json` (pre-formatted `headline`, `quote`, `sample_n`, `asOf`, `cite`)
- **Discovery Manifests**: `/llms.txt`, `/llms-full.txt`, `/openapi.json` (OpenAPI 3.1.0), `/.well-known/mcp.json`, `/.well-known/agent.json`, `/.well-known/security.txt`
- **Edge Markdown Negotiation**: `functions/_middleware.js` serves zero-parse GFM Markdown when clients send `Accept: text/markdown` or `?format=md` on `/`, `/pricing/`, `/real-workload/`, `/benchmarks/{slug}/`, and `/compare/{a}-vs-{b}/`
- **Hosted MCP**: `functions/mcp.js` exposes a stateless, read-only Streamable HTTP MCP endpoint at `https://rpcvitals.com/mcp` with 6 tools and 4 Markdown resources
- **Open Data & SDKs**: `packages/cli-mcp` (Node.js CLI & stdio MCP), `packages/python-sdk` (pure-stdlib Python client & CLI), and `scripts/export_parquet_dataset.py` (Hive-partitioned Parquet + MLCommons Croissant 1.0)

## 4. Pipeline Topology

```text
[8x Third-Party Cloud Probes]
   FRA / EWR / SJC / SIN / NRT / SEL / SYD / GRU
        |  (real JSON-RPC POST + freshness/WS + Real-Workload)
        v
[Lightweight Aggregator (SQLite rolling window, Python stdlib)]
        |  (compute leaderboard + pricing + static build + neutrality & SEO gates)
        v
[Cloudflare Pages + R2 (TLS 1.3 Only)]  https://rpcvitals.com
   ├── /, /pricing/, /benchmarks/, /real-workload/, /compare/, /providers/, /chains/, /methodology/, /status/
   ├── /api/citable.json, /api/stat/<slug>.json, /api/v1/*
   ├── /llms.txt, /llms-full.txt, /openapi.json, /.well-known/{mcp.json,agent.json,security.txt}
   └── /mcp  (Cloudflare Pages Function: functions/mcp.js)
```

| Stage | Entrypoint | Responsibility |
|---|---|---|
| One-shot probe | `collector/rpcvitals_probe.py` | Manual diagnostics, freshness race, real-workload, and snapshot diff |
| Probe daemon | `collector/probe_daemon.py` | Per-hub scheduled collection writing sanitized JSONL |
| Aggregator | `aggregator/run_aggregator.py` | Rolling SQLite aggregation, snapshot emission, and site build |
| Site builder | `site/build_site.py` | Atomic materialization of HTML, JSON, Markdown, OG PNG, and edge headers |
| Gates | `scripts/check_neutrality.py`, `scripts/check_seo.py` | Deterministic offline neutrality (`NR-01..NR-08`) and SEO/performance checks |
| Open dataset | `scripts/export_parquet_dataset.py` | Daily Hive-partitioned Parquet + Croissant 1.0 export |
| Deployment | `deploy/` | Terraform multi-cloud IaC, systemd units, bootstrap & publish scripts |
