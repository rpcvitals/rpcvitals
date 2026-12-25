# Contributing to RPCVitals

RPCVitals (Core RPC Vitals, <https://rpcvitals.com>, source <https://github.com/rpcvitals/rpcvitals>) is an independent, open-source and reproducible benchmark of Web3 RPC services. Every provider — large or small, sponsor or not — goes through **the same process, the same probes and the same scoring rules**. The neutrality rules in [docs/neutrality-policy.md](docs/neutrality-policy.md) (`NR-01` .. `NR-08`) apply to every contribution and are enforced automatically in CI.

## 1. Add or update a provider (open PR flow)

1. Open an issue with the **Add or update an RPC provider** template, or send a PR directly.
2. Edit `config/providers.example.json` for provider endpoints/probe regions, or `config/workloads.json` for published pricing schedules, CU weights, and the multi-chain catalog. Providers, chains, pricing, and probe regions are 100% configuration-driven; PRs that hardcode a provider in `collector/` or `site/` are rejected by the gate.
3. Public entries must be **keyless** endpoints that work as-is. URLs that only function with an embedded key or project id are not accepted in the Public tier.
4. Capability labels (`WebSocket`, `Full History`, `1,000-block getLogs`, `Data API`) are measured by the probes — a label claimed in a PR only appears once the probes confirm it.
5. Run the local checks before pushing:

   ```bash
   python3 -m unittest discover -s tests -p 'test_*.py' -v
   python3 site/build_site.py --input data/baselines/2026-12-18-baseline-v1.json \
     --config config/providers.example.json --out dist
   python3 scripts/check_neutrality.py --root . --dist dist
   ```

## 2. Join the Production / Paid tier

- Paid-tier comparisons use standard, publicly purchasable plans at the same request rate for every provider.
- Send a **dedicated, rate-limited test key** to **`submit@rpcvitals.com`** — never in an issue, PR, commit or chat log.
- Keys are stored only in `0600` secret files on the probe hosts, injected through environment variables, never printed and never persisted in the repository or in published evidence.
- You may rotate or revoke your key at any time; the provider is then shown as "no data" for the affected window, never silently removed.

## 3. Challenge a result (equal, transparent review)

1. Open an issue with the **Challenge a benchmark result** template and attach reproducible evidence: the row's `Verify` command output, raw `.jsonl` samples, timestamps (UTC) and your vantage point.
2. Maintainers reproduce the measurement from the same third-party probe region and publish the outcome in the issue.
3. If a methodology error is confirmed, it is fixed for **all** providers at once and the change is noted in the changelog. Individual results are never hand-edited.
4. Challenges are handled in arrival order regardless of who files them.

## 4. Ground rules

- Disclose any affiliation with a benchmarked provider in your issue or PR.
- Results are published as measured, favourable or not. Inclusion, ranking and review priority cannot be bought.
- No secrets, tokens, real host addresses or personal emails in any contribution. Public contact addresses are `ops@rpcvitals.com` (operations) and `submit@rpcvitals.com` (test keys).
- Commits follow [Conventional Commits](https://www.conventionalcommits.org/). Pull requests target `main`.
- Every `.py` / `.sh` / `.mjs` / `.js` file stays within the repository line limits enforced by CI.

## 5. Security

Report vulnerabilities privately to `ops@rpcvitals.com` instead of opening a public issue. We acknowledge reports within 72 hours.

By contributing you agree that your contributions are licensed under the [MIT License](LICENSE).
