#!/bin/bash
# Publish the artifacts materialized by aggregator/run_aggregator.py: neutrality gate (hard stop) -> Pages -> R2.
#   deploy/scripts/publish-pages.sh [--dry-run]   (called by bootstrap-aggregator.sh run; never builds by itself)
# Env: DIST_DIR, SNAPSHOT_DIR, CF_PAGES_PROJECT, CF_PAGES_BRANCH, R2_EVIDENCE_BUCKET, WRANGLER,
#      CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID (secrets are never printed).
set -euo pipefail

ROOT="${RPCVITALS_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
VITALS_STATE="${RPCVITALS_STATE:-/var/lib/rpcvitals}"
DIST_DIR="${DIST_DIR:-$VITALS_STATE/dist}"
SNAPSHOT_DIR="${SNAPSHOT_DIR:-$VITALS_STATE/snapshots}"
# The only object the public evidence bucket ever receives; paid evidence never leaves the host via R2.
EVIDENCE_FILE="$SNAPSHOT_DIR/evidence_public.jsonl"
PAGES_PROJECT="${CF_PAGES_PROJECT:-rpcvitals}"
PAGES_BRANCH="${CF_PAGES_BRANCH:-preview}"
EVIDENCE_BUCKET="${R2_EVIDENCE_BUCKET:-rpcvitals-evidence}"
WRANGLER="${WRANGLER:-$VITALS_STATE/tools/node_modules/.bin/wrangler}"
# wrangler bundles ./functions (hosted /mcp) and writes .wrangler/tmp in its cwd: the checkout is read-only.
PAGES_WORK="$VITALS_STATE/pages-work"
DRY_RUN=0

log() { printf '[rpcvitals-publish] env=rpcvitals-prod %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown flag: $1" ;;
  esac
done

cd "$ROOT"
[ -s "$DIST_DIR/index.html" ] || die "nothing to publish: $DIST_DIR/index.html missing (run_aggregator --build-out)"
DIST_DIR="$(cd "$DIST_DIR" && pwd)"  # absolute: wrangler runs from $PAGES_WORK
[ -s "$SNAPSHOT_DIR/snapshot_public.json" ] || die "missing $SNAPSHOT_DIR/snapshot_public.json"
[ -f "$EVIDENCE_FILE" ] || die "missing $EVIDENCE_FILE"

# Hard gate: no artifact leaves this host unless NR-01..NR-08 report zero violations.
if ! python3 scripts/check_neutrality.py --root . --dist "$DIST_DIR"; then
  die "neutrality gate failed; publish aborted"
fi

# Tier gate (NR-05) + secret gate (NR-06) on the public evidence file before it can reach R2.
if ! python3 -c 'import json, sys
sys.path.insert(0, sys.argv[1]); import sanitizer
text = open(sys.argv[2], encoding="utf-8").read()
if sanitizer.contains_secret(text):
    sys.exit("evidence_public.jsonl failed the sanitizer gate")
for n, line in enumerate(text.splitlines(), 1):
    if not line.strip():
        continue
    rec = json.loads(line)
    if rec.get("kind") != "heartbeat" and rec.get("tier") != "public":
        sys.exit("evidence_public.jsonl line %d is not tier=public" % n)' "$ROOT/collector" "$EVIDENCE_FILE"; then
  die "public evidence gate failed; publish aborted"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  log "dry-run: gates passed; would deploy $DIST_DIR + functions/ to Pages project '$PAGES_PROJECT' (branch '$PAGES_BRANCH')"
  log "dry-run: would put evidence_public.jsonl to R2 bucket '$EVIDENCE_BUCKET'"
  exit 0
fi

[ -n "${CLOUDFLARE_API_TOKEN:-}" ] || die "CLOUDFLARE_API_TOKEN not set"
[ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ] || die "CLOUDFLARE_ACCOUNT_ID not set"
command -v "$WRANGLER" >/dev/null 2>&1 || die "wrangler not installed at $WRANGLER"

rm -rf -- "$PAGES_WORK" && mkdir -p -m 0700 "$PAGES_WORK"
[ ! -d "$ROOT/functions" ] || cp -R -- "$ROOT/functions" "$PAGES_WORK/functions"
(cd "$PAGES_WORK" && "$WRANGLER" pages deploy "$DIST_DIR" --project-name "$PAGES_PROJECT" --branch "$PAGES_BRANCH")
log "pages deploy complete (project=$PAGES_PROJECT branch=$PAGES_BRANCH)"

"$WRANGLER" r2 object put "$EVIDENCE_BUCKET/evidence_public.jsonl" --file "$EVIDENCE_FILE" \
  --content-type 'application/x-ndjson' --remote >/dev/null
log "evidence sync complete (evidence_public.jsonl -> $EVIDENCE_BUCKET)"
