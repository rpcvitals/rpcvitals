## Summary

<!-- RPCVitals (https://github.com/rpcvitals/rpcvitals). Never include API keys; paid-tier test keys go privately to submit@rpcvitals.com. -->

<!-- What changes and why. Link the related issue (add-provider / challenge-benchmark) if any. -->

## Type of change

- [ ] Provider or pricing config add / update (`config/providers.example.json` or `config/workloads.json`)
- [ ] Methodology / scoring change (requires a public rationale)
- [ ] Collector / site / tooling
- [ ] Docs / governance

## Affiliation disclosure

- [ ] I am not affiliated with any benchmarked RPC provider.
- [ ] I am affiliated with: <!-- provider name, role -->

## Neutrality checklist (NR-01 .. NR-08)

- [ ] Providers, pricing, chains, and probe regions are driven only by `config/providers*.json` and `config/workloads.json`; no provider is hardcoded in `collector/` or `site/`.
- [ ] Probes send real JSON-RPC `POST` requests and reject responses carrying an `"error"` member.
- [ ] Paid and Public tiers stay in separate views; nothing is compared across tiers.
- [ ] No API keys, tokens, real host addresses or personal emails are included.
- [ ] `python3 scripts/check_neutrality.py --root . --dist dist` passes with 0 violations.
- [ ] `python3 -m unittest discover -s tests -p 'test_*.py'` passes offline.
- [ ] Deploy changes keep every `deploy/scripts/*.sh` and `deploy/terraform/*.tf` within 250 lines.

## Reproducibility

<!-- Commands a reviewer can run to reproduce the change or the measurement it affects. -->
