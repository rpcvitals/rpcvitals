# RPCVitals Neutrality & Independence Policy

> This document defines the binding neutrality and reproducibility constitution for RPCVitals (`NR-01` .. `NR-08`). All rules are enforced automatically by `scripts/check_neutrality.py` across source code, configuration, documentation, baselines, and materialized static artifacts (`dist/`).

## Eight Binding Neutrality Rules (`NR-01` .. `NR-08`)

### `NR-01` Zero Internal Infrastructure or Private Metadata Leakage
- Public source code, configurations, documentation, tests, baselines, and static site artifacts (`dist/`) must never expose internal infrastructure hostnames, private IP ranges, private repositories, internal standard IDs, or internal governance annotations.
- Public releases are audited with zero exemptions before publication.

### `NR-02` Objective Verifiable Capability Labels Only
- Published pages and APIs must never expose internal routing or proxy topology labels (`Self-Hosted`, `Proxied`, etc.).
- Only objective, probe-verifiable capability labels may be published: `WebSocket`, `Full History`, `1,000-block getLogs`, `Data API`, measured P50/P95/P99 latency, and live availability.

### `NR-03` Zero Hardcoded Single-Provider Logic in Code
- `collector/*.py`, `aggregator/*.py`, and `site/*.py` must never hardcode any single RPC provider domain, URL, or privileged column header.
- Every benchmarked provider, probe region, chain, and pricing schedule is 100% configuration-driven via `config/providers*.json` and `config/workloads.json`, rendered under identical rules.

### `NR-04` No Selective Publication or Anti-Neutral Gating
- Release gates are anchored strictly on objective engineering criteria: third-party probe precision, Paid/Public tier isolation, reproducible verification commands, and redacted raw evidence — never on any provider's leaderboard rank.

### `NR-05` Third-Party Cloud Probes & Strict Tier Isolation
- Production probes target 19 global hubs on third-party cloud infrastructure and never inside any benchmarked provider's own facility:
  - Europe (7): `Frankfurt`, `Stockholm`, `London`, `Dublin`, `Paris`, `Falkenstein`, `Helsinki`
  - North America (5): `N. Virginia`, `Ohio`, `San Jose`, `Oregon`, `Montreal`
  - Asia (5): `Singapore`, `Tokyo`, `Seoul`, `Osaka`, `Mumbai`
  - Oceania (1): `Sydney`
  - South America (1): `Sao Paulo`
- `config/providers*.json` must declare `probe_regions` (unique `id` and `city`, `>= 8` distinct cities including `Seoul`, a known `continent`), a non-empty `forbidden_clouds` list, and a `tier_policy` object (`isolation`, `public`, `paid`). No `cloud_hint` may match a forbidden cloud or any benchmarked provider.
- `Paid / Production` and `Public / Free` tiers are measured, aggregated, and published on strictly separate tracks.

### `NR-06` Zero Secrets/PII Leakage & Safe Verification Commands
- Never commit, print, or persist API keys, bearer tokens, payment details, or personal email PII. Public contact addresses are restricted to neutral domain mailboxes (`ops@rpcvitals.com`, `submit@rpcvitals.com`).
- Keyless Public entries must never list broken placeholder URLs (such as `/v3/` without a project ID).
- Static `Verify` buttons must pass commands via `data-cmd` attributes rather than unsafe inline `onclick="copyCmd('...')"` string interpolation.

### `NR-07` Real JSON-RPC POST & Semantic Error Validation
- `HTTP OPTIONS` (edge CDN 204 checks) is never used as the RPC leaderboard ranking basis.
- Every probe sends a real JSON-RPC `POST` request and verifies that the response is a valid JSON object containing `"result"` and no `"error"` object (preventing HTTP 200 rate-limit or out-of-sync errors from recording artificial low latency).
- The gate executes the shared validator against a fixed truth table (valid result, error object, null or missing result, non-object, malformed JSON, `NaN`, empty body) and requires the probe daemon to call it in executable code.

### `NR-08` Independent Brand, DNS, Zero-History Public Repository & Transparent Disclosure
- **Domain & DNS Independence**: `https://rpcvitals.com` is the sole canonical origin (`www.rpcvitals.com`, `rpcvitals.org`, and `rpcvitals.io` 301-redirect to apex) operated on an independent Cloudflare account and nameservers separate from any benchmarked provider.
- **Zero-History Public Release**: Public repository releases start from a clean, audited genesis snapshot at `https://github.com/rpcvitals/rpcvitals`.
- **Transparent Disclosure**: Every page footer and `/llms.txt` prominently discloses the independent third-party cloud probe methodology, Paid vs Public isolation, infrastructure stewardship, and equal PR correction / private test-key submission channels for all providers.

## Running the Automated Gate

```bash
python3 site/build_site.py \
  --input data/baselines/2026-12-18-baseline-v1.json \
  --config config/providers.example.json \
  --out dist

python3 scripts/check_neutrality.py --root . --dist dist
```
