#!/bin/bash
# RPCVitals probe host bootstrap + runtime entrypoint.
#   sudo deploy/scripts/bootstrap-probe.sh install --region-id eu-fra [--cloud-provider Vultr]   (root, once)
#   deploy/scripts/bootstrap-probe.sh run                                                         (probe unit)
# run = collector/probe_daemon.py --once -> <outbox>/*.jsonl -> push-only upload to the private R2 ingest bucket.
set -euo pipefail
umask 077

VITALS_HOME="${RPCVITALS_HOME:-/opt/rpcvitals}"
VITALS_STATE="${RPCVITALS_STATE:-/var/lib/rpcvitals}"
OUTBOX="$VITALS_STATE/outbox"
QUARANTINE="$VITALS_STATE/quarantine"
ETC_DIR=/etc/rpcvitals
SECRETS_FILE="$ETC_DIR/secrets.env"
SVC_USER=rpcvitals
UNIT_DIR=/etc/systemd/system
REGION_RE='^[a-z0-9][a-z0-9-]{1,31}$'
CLOUD_RE='^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$'

log() { printf '[rpcvitals-probe] env=rpcvitals-prod %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Code executed by root/systemd must be root-owned and not group/world writable (no service-user tampering).
harden_vitals_home() {
  local bad
  chown -R root:root "$VITALS_HOME"
  chmod -R go-w "$VITALS_HOME"
  bad="$(find "$VITALS_HOME" "$(dirname "$VITALS_HOME")" -maxdepth 0 ! -user root -print -quit)"
  [ -z "$bad" ] || die "parent of $VITALS_HOME must be root-owned: $bad"
  bad="$(find "$VITALS_HOME" ! -type l \( -perm /022 -o ! -user root \) -print -quit)"
  [ -z "$bad" ] || die "$VITALS_HOME must be root-owned and not group/world writable: $bad"
}

# The daemon only accepts probe_regions[].id from the config SSOT; fail at install time, not every minute.
region_declared() {
  python3 -c 'import json, sys
ids = {r.get("id") for r in json.load(open(sys.argv[1], encoding="utf-8")).get("probe_regions") or []}
sys.exit(0 if sys.argv[2] in ids else 1)' "$1" "$2"
}

# NR-06 pre-upload gate: a file the shared sanitizer would still change is quarantined, never uploaded.
upload_gate_ok() {
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import sanitizer
sys.exit(1 if sanitizer.contains_secret(open(sys.argv[2], encoding="utf-8").read()) else 0)' \
    "$VITALS_HOME/collector" "$1" 2>/dev/null
}

usage() {
  sed -n '2,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

write_secrets_template() {
  local region_id="$1" cloud="$2"
  ( umask 077 && cat >"$SECRETS_FILE" <<EOF
# RPCVitals probe settings + secrets: root:root 0600. Never commit, print or paste these values.
PROBE_REGION_ID=${region_id}
CONFIG_PATH=${VITALS_HOME}/config/providers.example.json
# public | paid | both (records carry their tier; the aggregator never mixes tiers).
PROBE_TIER=public
# Real-Workload runs when the UTC minute is a multiple of this value (0 = never).
PROBE_WORKLOAD_EVERY=15
PROBE_CLOUD_PROVIDER=${cloud}
PROBE_ASN=0
# Optional direct HTTPS (TLS 1.3) push; needs RPCVITALS_PROBE_TOKEN.
PROBE_SINK_URL=
RPCVITALS_PROBE_TOKEN=
R2_ACCOUNT_ID=
R2_INGEST_BUCKET=rpcvitals-ingest
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
EOF
  )
}

cmd_install() {
  local region_id="" cloud="third-party-vps" cfg="$VITALS_HOME/config/providers.example.json"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --region-id) region_id="${2:?--region-id needs a value}"; shift 2 ;;
      --cloud-provider) cloud="${2:?--cloud-provider needs a value}"; shift 2 ;;
      *) die "unknown install flag: $1" ;;
    esac
  done
  [ "$(id -u)" -eq 0 ] || die "install must run as root"
  [[ "$region_id" =~ $REGION_RE ]] || die "--region-id is required and must match $REGION_RE"
  [[ "$cloud" =~ $CLOUD_RE ]] || die "--cloud-provider must match $CLOUD_RE"
  [ -f "$VITALS_HOME/collector/probe_daemon.py" ] || die "repository checkout missing at $VITALS_HOME"
  region_declared "$cfg" "$region_id" || die "--region-id $region_id is not declared in $cfg probe_regions"
  harden_vitals_home

  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends chrony python3 curl ca-certificates
  systemctl enable --now chrony
  chronyc -a makestep >/dev/null 2>&1 || true
  chronyc waitsync 30 0.05 >/dev/null 2>&1 || log "WARN: chrony not yet synchronized; re-check with 'chronyc tracking'"

  if ! id -u "$SVC_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$VITALS_STATE" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
  fi
  install -d -m 0700 -o root -g root "$ETC_DIR"
  [ -f "$SECRETS_FILE" ] || write_secrets_template "$region_id" "$cloud"
  chown root:root "$SECRETS_FILE"
  chmod 0600 "$SECRETS_FILE"
  install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$VITALS_STATE" "$OUTBOX" "$QUARANTINE"

  install -m 0644 "$VITALS_HOME/deploy/systemd/rpcvitals-probe.service" "$UNIT_DIR/"
  install -m 0644 "$VITALS_HOME/deploy/systemd/rpcvitals-probe.timer" "$UNIT_DIR/"
  systemctl daemon-reload
  systemctl enable --now rpcvitals-probe.timer
  log "installed; fill $SECRETS_FILE (0600) then check: systemctl list-timers rpcvitals-probe.timer"
}

push_file() {
  local file="$1" key="$2"
  # Credentials travel via curl config on stdin (printf is a builtin), never via argv.
  printf 'user = "%s:%s"\n' "$R2_ACCESS_KEY_ID" "$R2_SECRET_ACCESS_KEY" |
    curl --proto '=https' --tlsv1.3 -fsS --retry 2 --max-time 20 -K - \
      --aws-sigv4 'aws:amz:auto:s3' -H 'Content-Type: application/x-ndjson' -T "$file" -o /dev/null \
      "https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com/${R2_INGEST_BUCKET}/${key}"
}

# One deterministic daemon round; the .jsonl lands atomically in $OUTBOX (redacted before touching disk).
run_daemon() {
  local tier="${PROBE_TIER:-public}" every="${PROBE_WORKLOAD_EVERY:-15}" wl=0
  case "$tier" in public|paid|both) ;; *) die "PROBE_TIER must be public, paid or both" ;; esac
  [[ "$every" =~ ^[0-9]+$ ]] || die "PROBE_WORKLOAD_EVERY must be a non-negative integer"
  if [ "$every" -gt 0 ] && [ $(( $(date -u +%s) / 60 % every )) -eq 0 ]; then wl=1; fi
  local -a cmd=(python3 "$VITALS_HOME/collector/probe_daemon.py" --region-id "$PROBE_REGION_ID"
    --config "$CONFIG_PATH" --sink-dir "$OUTBOX" --env rpcvitals-prod --once --tier "$tier" --workload-every "$wl")
  if [ -n "${PROBE_CLOUD_PROVIDER:-}" ]; then
    [[ "$PROBE_CLOUD_PROVIDER" =~ $CLOUD_RE ]] || die "PROBE_CLOUD_PROVIDER must match $CLOUD_RE"
    cmd+=(--cloud-provider "$PROBE_CLOUD_PROVIDER")
  fi
  if [ -n "${PROBE_ASN:-}" ]; then
    [[ "$PROBE_ASN" =~ ^[0-9]{1,10}$ ]] || die "PROBE_ASN must be numeric"
    cmd+=(--asn "$PROBE_ASN")
  fi
  if [ -n "${PROBE_SINK_URL:-}" ]; then
    [[ "$PROBE_SINK_URL" == https://* ]] || die "PROBE_SINK_URL must be https://"
    cmd+=(--sink-url "$PROBE_SINK_URL")
  fi
  "${cmd[@]}"
}

cmd_run() {
  : "${PROBE_REGION_ID:?PROBE_REGION_ID missing in $SECRETS_FILE}"
  [[ "$PROBE_REGION_ID" =~ $REGION_RE ]] || die "PROBE_REGION_ID must match $REGION_RE"
  [ ! -w "$VITALS_HOME/collector" ] || die "$VITALS_HOME/collector is writable by the service user; re-run install"
  CONFIG_PATH="${CONFIG_PATH:-$VITALS_HOME/config/providers.example.json}"
  local file rc=0
  mkdir -p -m 0700 "$OUTBOX" "$QUARANTINE"

  if ! run_daemon; then
    log "WARN: probe daemon round failed (region=$PROBE_REGION_ID)"
    rc=1
  fi

  if [ -z "${R2_ACCOUNT_ID:-}" ] || [ -z "${R2_ACCESS_KEY_ID:-}" ] || [ -z "${R2_SECRET_ACCESS_KEY:-}" ]; then
    log "WARN: R2 ingest credentials not configured; samples kept locally in $OUTBOX"
  else
    [[ "$R2_ACCOUNT_ID" =~ ^[a-f0-9]{32}$ ]] || die "R2_ACCOUNT_ID must be 32 lowercase hex chars"
    [[ "${R2_INGEST_BUCKET:-}" =~ ^[a-z0-9][a-z0-9-]{2,62}$ ]] || die "R2_INGEST_BUCKET is not a valid bucket name"
    case "$R2_ACCESS_KEY_ID$R2_SECRET_ACCESS_KEY" in *[!A-Za-z0-9]*) die "R2 credentials contain unexpected characters" ;; esac
    for file in "$OUTBOX"/*.jsonl; do
      [ -s "$file" ] || continue
      if ! upload_gate_ok "$file"; then
        mv -f -- "$file" "$QUARANTINE/"
        log "WARN: sanitizer gate blocked $(basename "$file"); moved to quarantine, not uploaded"
        rc=1
        continue
      fi
      # Object key contract with bootstrap-aggregator.sh pull: <region-id>/<region-id>-<UTC>-r<round>.jsonl
      if push_file "$file" "${PROBE_REGION_ID}/$(basename "$file")"; then
        rm -f -- "$file"
      else
        log "WARN: upload failed for $(basename "$file"); will retry next run"
        rc=1
      fi
    done
  fi
  # Bound local backlog to 24h so a long ingest outage can never fill the disk.
  find "$OUTBOX" -type f -name '*.jsonl' -mmin +1440 -delete
  find "$QUARANTINE" -type f -mmin +10080 -delete
  return "$rc"
}

main() {
  local cmd="${1:-}"
  [ "$#" -gt 0 ] && shift
  case "$cmd" in
    install) cmd_install "$@" ;;
    run) cmd_run ;;
    -h|--help|help) usage ;;
    *) usage; exit 2 ;;
  esac
}

main "$@"
