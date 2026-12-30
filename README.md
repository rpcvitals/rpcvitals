# RPCVitals (Core RPC Vitals)

[![Live Dashboard](https://img.shields.io/badge/Live%20Dashboard-rpcvitals.com-0e7490)](https://rpcvitals.com)
[![Code License: MIT](https://img.shields.io/badge/Code%20License-MIT-blue.svg)](LICENSE)
[![Data License: CC BY 4.0](https://img.shields.io/badge/Data%20License-CC%20BY%204.0-lightgrey.svg)](DATA_LICENSE)
[![Hosted MCP](https://img.shields.io/badge/Hosted%20MCP-rpcvitals.com%2Fmcp-199e70)](https://rpcvitals.com/mcp)

Independent, open-source, reproducible global Web3 RPC latency, head-freshness, real-workload, and normalized pricing benchmark built for engineers and AI agents.

## Live Platform & Machine-Readable Endpoints

| Surface | Canonical URL | Purpose |
|---|---|---|
| **Global Leaderboard** | <https://rpcvitals.com/> | 6-dim composite score, regional POST latency heatmap, and freshness race |
| **Pricing & TCO Panorama** | <https://rpcvitals.com/pricing/> | 15-method vertical cost matrix, effective $/1M requests, and interactive monthly TCO |
| **Single-Metric Studies** | <https://rpcvitals.com/benchmarks/> | Focused studies: `rpc-cost`, `rpc-free-tier`, `getlogs-latency`, `ws-head-freshness` |
| **Real-Workload Track** | <https://rpcvitals.com/real-workload/> | Cross-checked Deep Archive verification, `eth_getLogs` max span, and 1M-block backfill |
| **Head-to-Head Compares** | <https://rpcvitals.com/compare/> | Pairwise benchmark and commercial pricing comparisons |
| **Methodology & Probes** | <https://rpcvitals.com/methodology/> & <https://rpcvitals.com/status/> | Open scoring anchors, neutrality rules (`NR-01..NR-08`), and live third-party cloud probe telemetry |
| **Hosted MCP Server** | <https://rpcvitals.com/mcp> | Zero-auth Streamable HTTP MCP (6 read-only tools + 4 Markdown resources) |
| **Atomic Citation API** | <https://rpcvitals.com/api/citable.json> | Pre-formatted `headline`, `quote`, `sample_n`, `asOf`, and `CC-BY-4.0` citations |
| **LLM & Discovery Manifests** | `/llms.txt` · `/openapi.json` · `/.well-known/mcp.json` · `/.well-known/agent.json` | Zero-parse Markdown digests, OpenAPI 3.1.0, MCP manifest, and A2A Agent Card |

> Every core HTML route (`/`, `/pricing/`, `/real-workload/`, `/benchmarks/{slug}/`, `/compare/{a}-vs-{b}/`) supports `Accept: text/markdown` (or `?format=md`) content negotiation.

## 6-Dim Composite Scoring Model

1. **Global E2E Latency (25%)**: Real JSON-RPC `POST` P50/P95/P99 across 19 third-party cloud hubs with semantic `result`/`error` validation (`NR-07`).
   - **Europe (7)**  `Frankfurt`, `Stockholm`, `London`, `Dublin`, `Paris`, `Falkenstein`, `Helsinki`
   - **North America (5)**  `N. Virginia`, `Ohio`, `San Jose`, `Oregon`, `Montreal`
   - **Asia (5)**  `Singapore`, `Tokyo`, `Seoul`, `Osaka`, `Mumbai`
   - **Oceania (1)**  `Sydney`
   - **South America (1)**  `Sao Paulo`
2. **Block Freshness (20%)**: New-head arrival lag (`Delta ms` vs first-seen block) to expose stale cached headers.
3. **Total Data Freshness (20%)**: Head arrival lag + RPC P95 — true end-to-end time from on-chain state to usable response.
4. **Method Consistency (15%)**: Balance across head, state, `eth_call`, `eth_getLogs`, and Deep Archive calls.
5. **Reliability & WS (10%)**: Availability, HTTP/JSON-RPC error rate, P99/P50 jitter, and WebSocket `newHeads` stability.
6. **Efficiency & Value (10%)**: Verified published effective USD per 1M Standard Mix requests, `eth_getLogs` cost, and multi-chain breadth.

## Stewardship & Neutrality

RPCVitals is an independent, open-source Web3 RPC benchmark initiated and infrastructure-funded by the BlockVectra team. All production probes run on third-party cloud infrastructure — never inside any provider facility — Paid and Public tiers stay strictly separated, and every provider is measured and scored under identical public rules ([docs/neutrality-policy.md](docs/neutrality-policy.md), `NR-01..NR-08`).

## Quick Start

```bash
# 1. Run offline unit tests
python3 -m unittest discover -s tests -p 'test_*.py' -v

# 2. Materialize the static site and AI-first endpoints into dist/
python3 site/build_site.py \
  --input data/baselines/2026-12-18-baseline-v1.json \
  --config config/providers.example.json \
  --out dist

# 3. Run neutrality & SEO gates + local preview
python3 scripts/check_neutrality.py --root . --dist dist
python3 scripts/check_seo.py --dist dist
python3 scripts/serve_preview.py --dir dist

# 4. Run a single-shot probe or freshness race locally
python3 collector/rpcvitals_probe.py freshness-race --mode dual --duration 30
python3 collector/rpcvitals_probe.py real-workload --chain eth --json-out /tmp/rw.json
```

## CLI, Python SDK & MCP

- **Node.js CLI & Local MCP** (`packages/cli-mcp`): see [packages/cli-mcp/README.md](packages/cli-mcp/README.md)
  ```bash
  npx -y -p github:rpcvitals/rpcvitals rpcvitals top --limit 10
  npx -y -p github:rpcvitals/rpcvitals rpcvitals-mcp
  ```
- **Zero-Dependency Python SDK** (`packages/python-sdk`): see [packages/python-sdk/README.md](packages/python-sdk/README.md)
- **Hosted MCP (No Install)**:
  ```bash
  curl -sS https://rpcvitals.com/mcp
  ```
- **Deployment & Infrastructure**: see [deploy/README.md](deploy/README.md) and [docs/architecture.md](docs/architecture.md)

## Contributing & Contact

- **Provider, pricing, or chain updates**: open a Pull Request against `main` (see [CONTRIBUTING.md](CONTRIBUTING.md)).
- **Paid-tier test keys**: email `submit@rpcvitals.com` privately — never submit API keys in a public PR or issue.
- **Operations & Security**: `ops@rpcvitals.com` (see [SECURITY.md](SECURITY.md)).
- **Licensing**: source code under [MIT](LICENSE); benchmark datasets and citation APIs under [CC-BY-4.0](DATA_LICENSE).
