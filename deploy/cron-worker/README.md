# RPCVitals Cloudflare Worker Cron Trigger

Zero-cost ($0/month on Cloudflare Workers Free tier: 100,000 requests/day, up to 5 Cron Triggers) edge scheduler that dispatches the `live-refresh.yml` GitHub Actions workflow on a precise schedule, eliminating GitHub Actions `on.schedule` queue drift and missed runs.

## Design

- **Zero public attack surface**: `workers_dev = false` and `preview_urls = false`; HTTP `fetch()` always returns `404`.
- **Idempotent overlap guard**: queries the latest 5 workflow runs before dispatching and skips when a run is already `in_progress` / `queued` / `waiting` or when the latest successful run is newer than `MIN_INTERVAL_MINUTES` (default `90`).
- **Schedule**: `17 */2 * * *` (every 2 hours). Change `crons` in `wrangler.toml` to `["17 */4 * * *"]` for a 4-hour cadence and re-deploy.

## Least-Privilege GitHub Token

Create a Fine-Grained Personal Access Token at `https://github.com/settings/personal-access-tokens/new`:

- **Repository access**: Only select repositories -> `<your-org>/rpcvitals`
- **Repository permissions**: `Actions: Read and write` (no code, secrets, or org permissions)

## Deploy & Configure Secret

```bash
# 1. Deploy the worker and bind your GitHub org/owner
npx -y wrangler@4.176.0 deploy \
  --config deploy/cron-worker/wrangler.toml \
  --var GH_OWNER:<your-github-org>

# 2. Store the least-privilege Fine-Grained PAT as an encrypted Worker secret
npx -y wrangler@4.176.0 secret put GH_DISPATCH_TOKEN \
  --config deploy/cron-worker/wrangler.toml
```
