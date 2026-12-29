#!/bin/bash
# RPCVitals aggregator host bootstrap + single deterministic pipeline entrypoint.
#   sudo deploy/scripts/bootstrap-aggregator.sh install   (root, once per host; official Node >= 22.24.0 + wrangler)
#   deploy/scripts/bootstrap-aggregator.sh run [--dry-run] | guard | verify   (aggregator unit / operator checks)
# run = pull probe .jsonl -> aggregator/run_aggregator.py (snapshots + dist + gate) -> publish-pages.sh
set -euo pipefail
umask 077

VITALS_HOME="${RPCVITALS_HOME:-/opt/rpcvitals}"
VITALS_STATE="${RPCVITALS_STATE:-/var/lib/rpcvitals}"
DB_PATH="$VITALS_STATE/rpcvitals-v3.sqlite3"
INGEST_DIR="$VITALS_STATE/ingest"
SNAPSHOT_DIR="$VITALS_STATE/snapshots"
DIST_DIR="$VITALS_STATE/dist"
ETC_DIR=/etc/rpcvitals
SECRETS_FILE="$ETC_DIR/secrets.env"
AGG_ENV_FILE="$ETC_DIR/aggregator.env"
RUNTIME_ENV="$ETC_DIR/runtime.env"
SVC_USER=rpcvitals
UNIT_DIR=/etc/systemd/system
# Ingest object key contract with bootstrap-probe.sh: <region-id>/<region-id>-<UTC>-r<round>.jsonl
KEY_RE='^[a-z0-9][a-z0-9-]{1,31}/[a-z0-9][a-z0-9-]{1,31}-[0-9]{8}T[0-9]{6}Z-r[0-9]{6}\.jsonl$'

# wrangler@4.176.0 + security floor requires Node >= 22.24.0. Official tarball sha256 is compiled in: bump via PR.
NODE_MIN_VERSION="22.24.0"
NODE_PINNED_VERSION="22.24.0"
NODE_SHA256_X64="d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2"
NODE_SHA256_ARM64="2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152"
NODE_PREFIX="${RPCVITALS_NODE_PREFIX:-/usr/local/lib/rpcvitals-node}"
TOOLS_DIR="$VITALS_STATE/tools"
WRANGLER_BIN="$TOOLS_DIR/node_modules/.bin/wrangler"

log() { printf '[rpcvitals-aggregator] env=rpcvitals-prod %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Non-secret pins rendered by Terraform cloud-init (aggregator_node_version / wrangler_version).
pin() {
  local v; v="$(sed -n "s/^$1=\([0-9][0-9.]*\)\$/\1/p" "$RUNTIME_ENV" 2>/dev/null | tail -n 1 || true)"; printf '%s' "${v:-$2}"
}
NODE_VERSION="$(pin NODE_VERSION "$NODE_PINNED_VERSION")"
# Exact pin (no ranges). Installed per-service-user, never root/global.
WRANGLER_VERSION="$(pin WRANGLER_VERSION 4.176.0)"

# Code executed by root/systemd must be root-owned and not group/world writable (no service-user tampering).
harden_vitals_home() {
  local bad
  chown -R root:root "$VITALS_HOME" && chmod -R go-w "$VITALS_HOME"
  bad="$(find "$VITALS_HOME" "$(dirname "$VITALS_HOME")" -maxdepth 0 ! -user root -print -quit)"
  [ -z "$bad" ] || die "parent of $VITALS_HOME must be root-owned: $bad"
  bad="$(find "$VITALS_HOME" ! -type l \( -perm /022 -o ! -user root \) -print -quit)"
  [ -z "$bad" ] || die "$VITALS_HOME must be root-owned and not group/world writable: $bad"
}

# node -v output (vX.Y.Z) >= NODE_MIN_VERSION
node_version_ok() {
  local maj min pat rmaj rmin rpat
  IFS=. read -r maj min pat <<<"${1#v}"
  IFS=. read -r rmaj rmin rpat <<<"$NODE_MIN_VERSION"
  [[ "$maj.$min.$pat" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  [ "$maj" -ne "$rmaj" ] && { [ "$maj" -gt "$rmaj" ]; return; }
  [ "$min" -ne "$rmin" ] && { [ "$min" -gt "$rmin" ]; return; }
  [ "$pat" -ge "$rpat" ]
}

install_node() {
  local arch sha tarball tmp
  [ "$("$NODE_PREFIX/bin/node" -v 2>/dev/null || true)" != "v$NODE_VERSION" ] || return 0
  [ "$NODE_VERSION" = "$NODE_PINNED_VERSION" ] || die "no compiled-in sha256 for Node $NODE_VERSION; bump NODE_PINNED_* via PR"
  case "$(dpkg --print-architecture)" in
    amd64) arch=x64 sha="$NODE_SHA256_X64" ;;
    arm64) arch=arm64 sha="$NODE_SHA256_ARM64" ;;
    *) die "unsupported architecture for the official Node.js tarball" ;;
  esac
  tarball="node-v${NODE_VERSION}-linux-${arch}.tar.xz"
  tmp="$(mktemp -d)"
  curl --proto '=https' --tlsv1.3 -fsSL --retry 3 --max-time 600 -o "$tmp/$tarball" \
    "https://nodejs.org/dist/v${NODE_VERSION}/${tarball}"
  printf '%s  %s\n' "$sha" "$tmp/$tarball" | sha256sum -c --quiet - || { rm -rf "$tmp"; die "sha256 mismatch: $tarball"; }
  rm -rf "$NODE_PREFIX.new" && install -d -m 0755 -o root -g root "$NODE_PREFIX.new"
  tar -xJf "$tmp/$tarball" -C "$NODE_PREFIX.new" --strip-components=1 --no-same-owner
  rm -rf "$tmp" "$NODE_PREFIX" && mv "$NODE_PREFIX.new" "$NODE_PREFIX" && chmod -R go-w "$NODE_PREFIX"
}

as_svc() {
  if [ "$(id -u)" -eq 0 ]; then runuser -u "$SVC_USER" -- env HOME="$VITALS_STATE" PATH="$NODE_PREFIX/bin:/usr/bin:/bin" "$@"
  else PATH="$NODE_PREFIX/bin:$PATH" "$@"; fi
}

install_wrangler() {
  [[ "$WRANGLER_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "WRANGLER_VERSION must be an exact x.y.z pin"
  install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$TOOLS_DIR"
  as_svc npm install --prefix "$TOOLS_DIR" --no-fund --no-audit --save-exact "wrangler@${WRANGLER_VERSION}" >/dev/null
  [ -x "$WRANGLER_BIN" ] || die "wrangler install failed at $WRANGLER_BIN"
}

# Acceptance: node -v >= 22.19.0 and wrangler --version reports the exact pin.
cmd_verify() {
  local nv wv
  nv="$("$NODE_PREFIX/bin/node" -v 2>/dev/null)" || die "node not runnable at $NODE_PREFIX/bin/node"
  node_version_ok "$nv" || die "node $nv < required v$NODE_MIN_VERSION (wrangler@$WRANGLER_VERSION)"
  wv="$(as_svc "$WRANGLER_BIN" --version 2>&1)" || die "wrangler --version failed"
  local parsed_wv
  parsed_wv="$(printf '%s\n' "$wv" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
  [ "$parsed_wv" = "$WRANGLER_VERSION" ] || die "wrangler --version mismatch; expected $WRANGLER_VERSION, got ${parsed_wv:-$wv}"
  log "verified: node $nv (>= v$NODE_MIN_VERSION), wrangler $WRANGLER_VERSION"
}

usage() { sed -n '2,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

write_secrets_template() {
  ( umask 077 && cat >"$SECRETS_FILE" <<'EOF'
# RPCVitals aggregator secrets: root:root 0600. Never commit, print or paste these values.
CLOUDFLARE_API_TOKEN=
CLOUDFLARE_ACCOUNT_ID=
R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
EOF
  )
}

write_aggregator_env() {
  cat >"$AGG_ENV_FILE" <<EOF
# Non-secret aggregator settings (monitoring label env=rpcvitals-prod). Paths are fixed by the run pipeline.
RPCVITALS_ENV=rpcvitals-prod
CONFIG_PATH=${VITALS_HOME}/config/providers.example.json
RPCVITALS_RETENTION_DAYS=30
RPCVITALS_DISK_WARN_PCT=80
RPCVITALS_DISK_STOP_PCT=95
RPCVITALS_PULL_MAX_KEYS=500
WRANGLER=${WRANGLER_BIN}
CF_PAGES_PROJECT=rpcvitals
CF_PAGES_BRANCH=preview
R2_INGEST_BUCKET=rpcvitals-ingest
R2_EVIDENCE_BUCKET=rpcvitals-evidence
EOF
  chown root:root "$AGG_ENV_FILE" && chmod 0644 "$AGG_ENV_FILE"
}

cmd_install() {
  [ "$(id -u)" -eq 0 ] || die "install must run as root"
  [ -f "$VITALS_HOME/aggregator/run_aggregator.py" ] || die "repository checkout missing at $VITALS_HOME"
  harden_vitals_home
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends chrony python3 sqlite3 curl ca-certificates xz-utils
  # Debian 12 apt ships Node 18, which wrangler 4.x rejects: never use it.
  if dpkg -s nodejs >/dev/null 2>&1; then apt-get purge -y -qq nodejs npm; fi
  systemctl enable --now chrony
  chronyc waitsync 30 0.05 >/dev/null 2>&1 || log "WARN: chrony not yet synchronized; re-check with 'chronyc tracking'"

  id -u "$SVC_USER" >/dev/null 2>&1 ||
    useradd --system --home-dir "$VITALS_STATE" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
  install -d -m 0700 -o root -g root "$ETC_DIR"
  [ -f "$SECRETS_FILE" ] || write_secrets_template
  chown root:root "$SECRETS_FILE"
  chmod 0600 "$SECRETS_FILE"
  [ -f "$AGG_ENV_FILE" ] || write_aggregator_env

  install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" \
    "$VITALS_STATE" "$INGEST_DIR" "$SNAPSHOT_DIR" "$DIST_DIR" "$VITALS_STATE/.config"
  install_node
  install_wrangler
  cmd_verify
  # SQLite 30d rolling store: WAL mode, owned by the unprivileged service user.
  runuser -u "$SVC_USER" -- sh -c 'umask 077 && exec "$@"' sh python3 -c \
    'import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute("PRAGMA journal_mode=WAL"); c.close()' "$DB_PATH"

  install -m 0644 "$VITALS_HOME/deploy/systemd/rpcvitals-aggregator.service" "$UNIT_DIR/"
  install -m 0644 "$VITALS_HOME/deploy/systemd/rpcvitals-aggregator.timer" "$UNIT_DIR/"
  systemctl daemon-reload && systemctl enable --now rpcvitals-aggregator.timer
  log "installed; fill $SECRETS_FILE (0600), keep CF_PAGES_BRANCH=preview until the 72h acceptance passes"
}

cmd_guard() {
  local warn="${RPCVITALS_DISK_WARN_PCT:-80}" stop="${RPCVITALS_DISK_STOP_PCT:-95}" pct
  pct="$(df -P "$VITALS_STATE" | awk 'NR == 2 { gsub("%", "", $5); print $5 }')"
  [ -n "$pct" ] || die "unable to read disk usage for $VITALS_STATE"
  [ "$pct" -lt "$stop" ] || die "CRIT: disk usage ${pct}% >= ${stop}% on $VITALS_STATE; skipping run to protect the host"
  [ "$pct" -lt "$warn" ] || log "WARN: disk usage ${pct}% >= ${warn}% on $VITALS_STATE"
}

# S3 API call against the private ingest bucket; credentials via curl config on stdin, never argv.
r2() {
  local method="$1" path="$2"
  shift 2
  printf 'user = "%s:%s"\n' "$R2_ACCESS_KEY_ID" "$R2_SECRET_ACCESS_KEY" |
    curl --proto '=https' --tlsv1.3 -fsS --retry 2 --max-time 30 -K - --aws-sigv4 'aws:amz:auto:s3' \
      -X "$method" "$@" "https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com/${R2_INGEST_BUCKET}${path}"
}

# Consume the ingest queue: download each probe .jsonl into $INGEST_DIR/<key>, then delete it remotely.
pull_ingest() {
  [ -n "${R2_ACCOUNT_ID:-}" ] && [ -n "${R2_ACCESS_KEY_ID:-}" ] && [ -n "${R2_SECRET_ACCESS_KEY:-}" ] ||
    { log "WARN: R2 ingest credentials not configured; aggregating local $INGEST_DIR only"; return 0; }
  [[ "$R2_ACCOUNT_ID" =~ ^[a-f0-9]{32}$ ]] || die "R2_ACCOUNT_ID must be 32 lowercase hex chars"
  [[ "${R2_INGEST_BUCKET:-}" =~ ^[a-z0-9][a-z0-9-]{2,62}$ ]] || die "R2_INGEST_BUCKET is not a valid bucket name"
  case "$R2_ACCESS_KEY_ID$R2_SECRET_ACCESS_KEY" in *[!A-Za-z0-9]*) die "R2 credentials contain unexpected characters" ;; esac
  local max="${RPCVITALS_PULL_MAX_KEYS:-500}" listing key dest n=0
  [[ "$max" =~ ^[0-9]{1,4}$ ]] || die "RPCVITALS_PULL_MAX_KEYS must be numeric"
  listing="$(r2 GET "?list-type=2&max-keys=${max}")" || { log "WARN: ingest listing failed"; return 1; }
  while IFS= read -r key; do
    [[ "$key" =~ $KEY_RE ]] || { log "WARN: ignoring unexpected ingest object key"; continue; }
    dest="$INGEST_DIR/$key"
    if [ ! -s "$dest" ]; then
      mkdir -p -m 0700 "${dest%/*}"
      r2 GET "/$key" -o "$dest.part" || { rm -f -- "$dest.part"; log "WARN: download failed: $key"; continue; }
      mv -f -- "$dest.part" "$dest"
    fi
    r2 DELETE "/$key" -o /dev/null || log "WARN: remote delete failed (re-listed next run): $key"
    n=$((n + 1))
  done < <(printf '%s' "$listing" | python3 -c 'import sys, xml.etree.ElementTree as ET
for el in ET.fromstring(sys.stdin.read()).iter():
    if el.tag.rsplit("}", 1)[-1] == "Key" and el.text:
        print(el.text)')
  log "pulled $n probe object(s) into $INGEST_DIR"
}

cmd_run() {
  local dry=0 rc=0
  [ "${1:-}" != "--dry-run" ] || dry=1
  export PATH="$NODE_PREFIX/bin:$PATH"
  CONFIG_PATH="${CONFIG_PATH:-$VITALS_HOME/config/providers.example.json}"
  mkdir -p -m 0700 "$INGEST_DIR" "$SNAPSHOT_DIR" "$DIST_DIR"
  pull_ingest || log "WARN: ingest pull incomplete; aggregating what is already local"
  python3 "$VITALS_HOME/aggregator/run_aggregator.py" --db "$DB_PATH" --ingest-dir "$INGEST_DIR" \
    --out-dir "$SNAPSHOT_DIR" --build-out "$DIST_DIR" --env rpcvitals-prod --config "$CONFIG_PATH" \
    --retention-days "${RPCVITALS_RETENTION_DAYS:-30}" \
    --warn-pct "${RPCVITALS_DISK_WARN_PCT:-80}" --stop-pct "${RPCVITALS_DISK_STOP_PCT:-95}" || rc=$?
  # Raw .jsonl older than 48h is already in SQLite; drop it so the queue mirror never fills the disk.
  find "$INGEST_DIR" -type f \( -name '*.jsonl' -mmin +2880 -o -name '*.part' -mmin +60 \) -delete
  if [ "$rc" -eq 75 ]; then log "SKIP: another aggregator run holds the lock"; return 0; fi
  [ "$rc" -eq 0 ] || die "run_aggregator or its neutrality gate failed (rc=$rc); nothing published"

  local -a publish=("$VITALS_HOME/deploy/scripts/publish-pages.sh"); [ "$dry" -eq 0 ] || publish+=(--dry-run)
  DIST_DIR="$DIST_DIR" SNAPSHOT_DIR="$SNAPSHOT_DIR" "${publish[@]}"
}

main() {
  local cmd="${1:-}"
  [ "$#" -gt 0 ] && shift
  case "$cmd" in
    install|guard|verify) "cmd_$cmd" ;;
    run) cmd_run "$@" ;;
    -h|--help|help) usage ;;
    *) usage; exit 2 ;;
  esac
}

main "$@"
