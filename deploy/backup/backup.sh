#!/usr/bin/env bash
# Nightly logical backup: pg_dump (custom format) -> age encryption -> S3 (or a local folder).
#
# Settings (environment):
#   DATABASE_URL            the app's URL (postgresql+psycopg://...); BACKUP_DATABASE_URL overrides it
#   BACKUP_AGE_RECIPIENTS   age public keys (age1...), space or comma separated; or
#   BACKUP_AGE_RECIPIENTS_FILE  a file of them. The private key is NOT on this host (see README).
#   BACKUP_S3_URI           s3://bucket/prefix  (empty: write to BACKUP_LOCAL_DIR instead)
#   BACKUP_LOCAL_DIR        default /backups
#   BACKUP_RETENTION_DAYS   delete dumps older than this (default 35; 0 keeps everything)
#   BACKUP_KEEP_MIN         never keep fewer than this many dumps, however old (default 7)
#   BACKUP_S3_SSE           server-side encryption on top of age (default AES256; "none" to skip)
#   AWS credentials come from the instance role (or the usual AWS_* variables).
#
# Exit 0 only when the encrypted dump is stored; any failure exits non-zero (cron mails it).
set -euo pipefail

log() { printf '%s backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "FAILED: $*" >&2; exit 1; }

libpq_url() {
  # SQLAlchemy's driver suffix means nothing to pg_dump
  printf '%s' "$1" | sed -E 's#^postgresql\+[a-z0-9]+://#postgresql://#; s#^postgres\+[a-z0-9]+://#postgresql://#'
}

DB_URL="$(libpq_url "${BACKUP_DATABASE_URL:-${DATABASE_URL:-}}")"
[ -n "$DB_URL" ] || die "DATABASE_URL is not set"

recipients=()
if [ -n "${BACKUP_AGE_RECIPIENTS_FILE:-}" ]; then
  [ -r "$BACKUP_AGE_RECIPIENTS_FILE" ] || die "cannot read $BACKUP_AGE_RECIPIENTS_FILE"
  recipients+=(-R "$BACKUP_AGE_RECIPIENTS_FILE")
fi
for r in $(printf '%s' "${BACKUP_AGE_RECIPIENTS:-}" | tr ',' ' '); do
  case "$r" in
    age1*) recipients+=(-r "$r") ;;
    *) die "BACKUP_AGE_RECIPIENTS holds something that is not an age public key" ;;
  esac
done
[ ${#recipients[@]} -gt 0 ] || die "no age recipient: set BACKUP_AGE_RECIPIENTS (age-keygen -y key.txt prints one)"

S3_URI="${BACKUP_S3_URI:-}"
S3_URI="${S3_URI%/}"
LOCAL_DIR="${BACKUP_LOCAL_DIR:-/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-35}"
KEEP_MIN="${BACKUP_KEEP_MIN:-7}"
SSE="${BACKUP_S3_SSE:-AES256}"

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="mfd-office-${stamp}.dump.age"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT

log "dumping"
started=$(date +%s)
pg_dump --format=custom --compress=6 --no-owner --no-privileges --dbname="$DB_URL" \
  | age "${recipients[@]}" -o "$work/$name"
bytes=$(wc -c < "$work/$name" | tr -d ' ')
[ "$bytes" -gt 1024 ] || die "the encrypted dump is only $bytes bytes"
sha=$(sha256sum "$work/$name" | cut -d' ' -f1)
printf '%s  %s\n' "$sha" "$name" > "$work/$name.sha256"
log "dumped $bytes bytes in $(( $(date +%s) - started ))s (sha256 $sha)"

if [ -n "$S3_URI" ]; then
  sse_args=()
  [ "$SSE" != "none" ] && sse_args=(--sse "$SSE")
  aws s3 cp --only-show-errors "${sse_args[@]}" "$work/$name" "$S3_URI/$name"
  aws s3 cp --only-show-errors "${sse_args[@]}" "$work/$name.sha256" "$S3_URI/$name.sha256"
  log "stored $S3_URI/$name"
else
  mkdir -p "$LOCAL_DIR"
  mv "$work/$name" "$work/$name.sha256" "$LOCAL_DIR/"
  log "stored $LOCAL_DIR/$name"
fi

# ---- retention: dumps older than RETENTION_DAYS go, but the newest KEEP_MIN always stay
if [ "$RETENTION_DAYS" -gt 0 ]; then
  cutoff=$(date -u -d "@$(( $(date +%s) - RETENTION_DAYS * 86400 ))" +%Y%m%dT%H%M%SZ)
  if [ -n "$S3_URI" ]; then
    mapfile -t all < <(aws s3 ls "$S3_URI/" | awk '{print $4}' | grep -E '^mfd-office-[0-9TZ]+\.dump\.age$' | sort)
  else
    mapfile -t all < <(ls -1 "$LOCAL_DIR" | grep -E '^mfd-office-[0-9TZ]+\.dump\.age$' | sort)
  fi
  total=${#all[@]}
  removed=0
  for (( i = 0; i < total - KEEP_MIN; i++ )); do
    f="${all[$i]}"
    taken="${f#mfd-office-}"
    taken="${taken%.dump.age}"
    [[ "$taken" < "$cutoff" ]] || continue
    if [ -n "$S3_URI" ]; then
      aws s3 rm --only-show-errors "$S3_URI/$f"
      aws s3 rm --only-show-errors "$S3_URI/$f.sha256" || true
    else
      rm -f -- "$LOCAL_DIR/$f" "$LOCAL_DIR/$f.sha256"
    fi
    removed=$((removed + 1))
  done
  log "retention: kept $((total - removed)), removed $removed older than ${RETENTION_DAYS} days"
fi
log "done"
