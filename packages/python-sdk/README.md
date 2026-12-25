# rpcvitals (Python SDK & CLI)

Zero-dependency, read-only Python 3.9+ client for [RPCVitals](https://rpcvitals.com) — independent, open-source Web3 RPC latency, head-freshness, real-workload, normalized pricing, and CC-BY-4.0 atomic citation APIs.

## Install

```bash
pip install rpcvitals
```

## Quick Start (Python)

```python
from rpcvitals import RPCVitalsClient

client = RPCVitalsClient()
lb = client.get_leaderboard()
pricing = client.get_pricing()
citable = client.get_citable()
stat = client.get_stat("rpc-standard-mix-cost")
pair = client.compare("provider-a", "provider-b")
picks = client.recommend(goal="cost", paid_only=True, limit=3)
```

## Quick Start (CLI)

```bash
rpcvitals leaderboard
rpcvitals pricing
rpcvitals citable
rpcvitals stat rpc-standard-mix-cost
rpcvitals compare <providerA> <providerB>
```

## Neutrality & Data License

All benchmark snapshots and atomic citation APIs are published under **CC-BY-4.0**; code is MIT-licensed. Every provider is measured and scored under identical public rules (`NR-01..NR-08`) with strict Paid vs Public tier isolation.
