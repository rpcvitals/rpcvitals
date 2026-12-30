# @rpcvitals/cli

Zero-dependency, read-only Node.js CLI and Model Context Protocol (MCP) server for [RPCVitals](https://rpcvitals.com) ([source](https://github.com/rpcvitals/rpcvitals)).

- Pure Node.js 20+ native ESM with **zero third-party dependencies** (uses built-in `fetch`).
- Strictly read-only: queries public, unauthenticated benchmark and pricing APIs (`https://rpcvitals.com` by default), writes no local state, and never accepts API keys.
- Prefer zero install? Connect directly to the **Hosted MCP** endpoint at `https://rpcvitals.com/mcp` (manifest: `https://rpcvitals.com/.well-known/mcp.json`).
- Python developer? See the pure-stdlib [Python SDK](../python-sdk/README.md).

Override the API origin with `--base-url <url>` or `RPCVITALS_BASE_URL` (for example `http://127.0.0.1:8787` during local preview).

## CLI Usage

```bash
npx -y -p github:rpcvitals/rpcvitals rpcvitals top                                    # 6-dim composite leaderboard
npx -y -p github:rpcvitals/rpcvitals rpcvitals top --region Seoul --limit 5           # Sort by single-hub latency
npx -y -p github:rpcvitals/rpcvitals rpcvitals top --tier public                      # --tier paid requires a published Paid snapshot
npx -y -p github:rpcvitals/rpcvitals rpcvitals pricing                                # Effective $/1M & 15-method CU matrix
npx -y -p github:rpcvitals/rpcvitals rpcvitals recommend --priority cost --paid-sla   # Constraint-based ranking
npx -y -p github:rpcvitals/rpcvitals rpcvitals compare alchemy infura --json          # Canonical A-vs-B comparison
npx -y -p github:rpcvitals/rpcvitals rpcvitals workloads --chain base                 # Deep Archive & eth_getLogs track
npx -y -p github:rpcvitals/rpcvitals rpcvitals probes                                 # Multi-region third-party probe status
npx -y -p github:rpcvitals/rpcvitals rpcvitals verify drpc                            # Reproducible local curl command
npx -y -p github:rpcvitals/rpcvitals rpcvitals evidence --limit 20                    # Redacted raw probe JSONL samples
```

Global flags:

| Flag | Description |
|---|---|
| `--base-url <url>` | Override API origin (default: `$RPCVITALS_BASE_URL` or `https://rpcvitals.com`) |
| `--json` | Emit machine-readable JSON |
| `-h` / `--help`, `-v` / `--version` | Help and version |

Exit codes: `0` success, `1` request/data error, `2` invalid CLI arguments.

## MCP Server (6 Read-Only Tools + 4 Markdown Resources)

Both the local stdio server (`rpcvitals-mcp`) and the Hosted Streamable HTTP endpoint (`https://rpcvitals.com/mcp`, `functions/mcp.js`) share one source of truth (`bin/rpcvitals-mcp.mjs`).

### Tools

| Tool | Arguments | Description |
|---|---|---|
| `get_rpc_leaderboard` | `region?`, `tier?: "public" \| "paid"`, `limit?`, `offset?` | Composite 6-dim leaderboard or city-level latency ranking |
| `compare_rpc_providers` | `provider_a`, `provider_b` | Head-to-head benchmark and published pricing comparison across all 28 provider pairs |
| `get_real_workload_benchmarks` | `chain?`, `limit?`, `offset?` | Deep Archive verification, `eth_getLogs` max span, and 1M-block backfill estimates |
| `get_probe_evidence` | `limit?`, `offset?` | Redacted raw probe JSONL samples and multi-cloud hub health |
| `get_rpc_pricing` | `provider?`, `method?`, `group?`, `preset?`, `monthly_reqs_m?` | Normalized $/1M request costs, 15-method CU matrix, and custom monthly TCO |
| `recommend_rpc_provider` | `goal?`, `paid_only?`, `max_usd_per_1m?`, `chain?`, `limit?` | Deterministic provider recommendation under explicit cost/latency/freshness constraints |

### Resources (`resources/list`, `resources/read`)

- `rpcvitals://leaderboard` (`text/markdown`)
- `rpcvitals://pricing` (`text/markdown`)
- `rpcvitals://workloads` (`text/markdown`)
- `rpcvitals://llms` (`text/markdown`)

### Hosted `/mcp` (Streamable HTTP, Zero Auth)

```bash
claude mcp add --transport http rpcvitals https://rpcvitals.com/mcp
# Or local stdio transport:
claude mcp add rpcvitals -- npx -y -p github:rpcvitals/rpcvitals rpcvitals-mcp

curl -sS https://rpcvitals.com/mcp
curl -sS https://rpcvitals.com/mcp -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_rpc_pricing","arguments":{"method":"eth_getLogs"}}}'
```

Generic MCP client configuration (remote HTTP):

```json
{
  "mcpServers": {
    "rpcvitals": { "url": "https://rpcvitals.com/mcp" }
  }
}
```

Generic MCP client configuration (local stdio):

```json
{
  "mcpServers": {
    "rpcvitals": {
      "command": "npx",
      "args": ["-y", "-p", "github:rpcvitals/rpcvitals", "rpcvitals-mcp"]
    }
  }
}
```

## Local Development & Tests

```bash
node --check packages/cli-mcp/bin/rpcvitals.mjs
node --check packages/cli-mcp/bin/rpcvitals-mcp.mjs
node --check functions/mcp.js
python3 -m unittest tests/test_cli_mcp_contracts.py tests/test_cli_mcp.py -v
```
