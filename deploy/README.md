# RPCVitals Deployment Guide

Declarative infrastructure for 8 third-party multi-cloud probe nodes, a lightweight SQLite aggregator, and Cloudflare Pages + R2 static hosting. All deployment steps enforce [docs/neutrality-policy.md](../docs/neutrality-policy.md) (`NR-01` .. `NR-08`) and TLS 1.3-only security defaults.

## Layout

| Path | Purpose |
|---|---|
| `terraform/` | DigitalOcean (`fra1`, `sgp1`, `syd1`) + Vultr (`ewr`, `sjc`, `nrt`, `icn`, `gru`) probes, Aggregator VM, SSH-only firewall, Cloudflare Pages project, Zero Trust Access for `*.pages.dev` previews, private ingest & public evidence R2 buckets, TLS 1.3-only Zone settings, and 301 canonical redirects (`www.rpcvitals.com`, `rpcvitals.org`, `rpcvitals.io` -> `https://rpcvitals.com`) |
| `systemd/` | Hardened probe (60s) and aggregator (5m) timers with `NoNewPrivileges`, `ProtectSystem=strict`, `PrivateTmp`, `MemoryMax=128M`, `CPUWeight=100`, and `EnvironmentFile=-/etc/rpcvitals/secrets.env` |
| `scripts/bootstrap-probe.sh` | Probe host setup (`chrony`, `0700` `/etc/rpcvitals`, `0600` `secrets.env`, probe timer) and single-round R2 upload |
| `scripts/bootstrap-aggregator.sh` | Aggregator setup (pinned official Node `22.24.0` tarball with SHA-256 verification + `wrangler@4.176.0`, WAL SQLite, disk guard at 80% warn / >=95% skip) |
| `scripts/publish-pages.sh` | Runs `check_neutrality.py` and evidence secret/tier checks before `wrangler pages deploy` and public R2 evidence upload |
| `cron-worker/` | Optional Cloudflare Worker Cron Trigger for scheduled refresh runs |

## End-to-End Pipeline

```text
Probe (every 60s, bootstrap-probe.sh run)
  collector/probe_daemon.py --once -> /var/lib/rpcvitals/outbox/*.jsonl -> R2 rpcvitals-ingest/<region>/

Aggregator (every 5m, bootstrap-aggregator.sh run)
  R2 rpcvitals-ingest -> /var/lib/rpcvitals/ingest/<region>/*.jsonl
  -> aggregator/run_aggregator.py (SQLite rolling window + site/build_site.py)
  -> deploy/scripts/publish-pages.sh (check_neutrality.py -> Pages deploy -> R2 rpcvitals-evidence)
```

## 1. Independent Asset Prerequisites

1. **Canonical Domain**: Register `rpcvitals.com` (and redirect domains `rpcvitals.org` / `rpcvitals.io`) under a neutral registrar account (`ops@rpcvitals.com`).
2. **Independent Cloudflare Account**: Operate all three zones on a dedicated Cloudflare account separate from any benchmarked RPC provider (`NR-08`).
3. **Scoped Cloud Tokens**: Least-privilege API tokens for DigitalOcean, Vultr, Cloudflare Pages/R2/Zones, and per-bucket R2 S3 credentials (`rpcvitals-ingest` write-only for probes; read/write for aggregator; `rpcvitals-evidence` write-only for public evidence).

## 2. Provision with Terraform

```bash
cd deploy/terraform
cp terraform.tfvars.example terraform.tfvars
# Populate admin SSH CIDRs, SSH public key, Cloudflare account/zone IDs, and preview_access_emails
read -rs DIGITALOCEAN_TOKEN && export DIGITALOCEAN_TOKEN
read -rs VULTR_API_KEY && export VULTR_API_KEY
read -rs CLOUDFLARE_API_TOKEN && export CLOUDFLARE_API_TOKEN
terraform init
terraform plan -out tfplan
terraform apply tfplan
terraform output probe_disclosure
```

- Never commit `terraform.tfvars`, `*.tfstate*`, `.terraform/`, or `tfplan`.
- Keep `attach_public_domain = false` during staging validation (`*.pages.dev` stays protected behind Cloudflare Access); set `attach_public_domain = true` for production cutover to `https://rpcvitals.com` (TLS 1.3 only).
- `aggregator_node_version` defaults to `22.24.0` (verified against pinned official SHA-256 digests) and `wrangler_version` defaults to `4.176.0`.
- Vultr `ewr` maps to `probe_id = "na-ewr"` (`Newark`, US-East) and must match `config/providers*.json`.

## 3. Host Bootstrap

```bash
sudo git clone --depth 1 https://github.com/rpcvitals/rpcvitals.git /opt/rpcvitals

# Probe host (region ID from terraform output probe_disclosure)
sudo /opt/rpcvitals/deploy/scripts/bootstrap-probe.sh install --region-id eu-fra
sudoedit /etc/rpcvitals/secrets.env   # R2 ingest credentials; keep root:root 0600

# Aggregator host
sudo /opt/rpcvitals/deploy/scripts/bootstrap-aggregator.sh install
sudoedit /etc/rpcvitals/secrets.env   # Cloudflare API token, account ID, R2 credentials
sudo /opt/rpcvitals/deploy/scripts/bootstrap-aggregator.sh verify
```

### Security Hardening Enforced by Bootstrap Scripts

- `/opt/rpcvitals` is locked read-only (`root:root`, no group/other write); `umask 077`, `UMask=0077`, `SystemCallFilter=@system-service`, `TasksMax=64`, `ProtectProc=invisible`.
- Every probe upload passes `contains_secret` sanitization; flagged files are moved to `/var/lib/rpcvitals/quarantine` (`0700`) and never uploaded.
- Probe RPC calls enforce TLS 1.3, disable redirects, ignore ambient proxy env vars, and pass key-bearing URLs to `curl` over stdin (`-K -`).

## 4. Staging Acceptance & Production Cutover

| Check | Target |
|---|---|
| Clock sync | `chronyc tracking`: `System time` offset < 5 ms |
| Runtime | `bootstrap-aggregator.sh verify`: `node -v >= v22.24.0`, `wrangler --version == 4.176.0` |
| Neutrality gate | `bootstrap-aggregator.sh run --dry-run` exits 0 with `[PASS]` |
| Disk guard | Logs `WARN` at 80% disk usage and skips runs at >=95% without stopping services |
| Production TLS & 301 | `curl --tlsv1.3 -fsS https://rpcvitals.com/llms.txt` (200) and `https://rpcvitals.org/...` (301 to apex) |

## 5. Rollback

```bash
sudo systemctl disable --now rpcvitals-aggregator.timer
sudo -u rpcvitals /var/lib/rpcvitals/tools/node_modules/.bin/wrangler pages deployment list --project-name rpcvitals
terraform apply -var attach_public_domain=false
```
