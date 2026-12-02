#!/usr/bin/env bash
# Quarterly (and after any backup change): prove the newest dump restores.
# Fetches the newest encrypted dump, decrypts it, restores it into a throwaway Postgres, checks it
# looks like this app's database, then throws the copy away. It never writes to the live database.
#
# Settings (environment):
#   BACKUP_S3_URI / BACKUP_LOCAL_DIR   where backup.sh stores dumps (same meaning as there)
#   BACKUP_AGE_IDENTITY_FILE    the age PRIVATE key. Default: /run/secrets/backup.agekey when it is
#                               there, else /keys/backup.agekey. Bring it from the offline copy for the
#                               check and mount it at /run/secrets (compose already mounts /keys
#                               read-only, so a file cannot be mounted inside it); do not leave it on
#                               the server.
#   RESTORE_CHECK_ADMIN_URL     a Postgres server to restore into, as a URL to a database there
#                               with CREATEDB (e.g. postgresql://u:p@scratch-host/postgres). Empty
#                               (default): a private server started inside this container.
#   RESTORE_CHECK_MAX_AGE_HOURS refuse a newest dump older than this (default 36: "last night's")
#   RESTORE_CHECK_MIN_USERS     the restored copy must have at least this many logins (default 1)
#   RESTORE_CHECK_FILE          check this local dump file instead of finding the newest
#   RESTORE_CHECK_KEYS_FILE     the ESCROWED application keys (DATA_KEYS=, PII_SIV_KEYS=, LOOKUP_KEY=
#                               lines, as in deploy/.env.prod). Default: /run/secrets/app-keys.env when
#                               it is there. With it, one stored secret (a TOTP secret, a registrar
#                               password or a bank account number) must decrypt under DATA_KEYS and
#                               every stored PAN's key id must be one of PII_SIV_KEYS: a dump without
#                               its keys cannot be read. The file is parsed, never run as a script.
#   RESTORE_CHECK_REQUIRE_KEYS  1: fail when no keys file is given (default 0: pass, but say the
#                               encrypted values were not tested)
#
# Prints one line per check and "RESTORE CHECK PASSED" at the end; exits non-zero on any failure.
set -euo pipefail

log() { printf '%s restore-check: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "FAILED: $*" >&2; exit 1; }

S3_URI="${BACKUP_S3_URI:-}"
S3_URI="${S3_URI%/}"
LOCAL_DIR="${BACKUP_LOCAL_DIR:-/backups}"
IDENTITY="${BACKUP_AGE_IDENTITY_FILE:-}"
if [ -z "$IDENTITY" ]; then
  IDENTITY=/keys/backup.agekey
  [ -e /run/secrets/backup.agekey ] && IDENTITY=/run/secrets/backup.agekey
fi
MAX_AGE_HOURS="${RESTORE_CHECK_MAX_AGE_HOURS:-36}"
MIN_USERS="${RESTORE_CHECK_MIN_USERS:-1}"
ADMIN_URL="${RESTORE_CHECK_ADMIN_URL:-}"
KEYS_FILE="${RESTORE_CHECK_KEYS_FILE:-}"
if [ -z "$KEYS_FILE" ] && [ -e /run/secrets/app-keys.env ]; then
  KEYS_FILE=/run/secrets/app-keys.env
fi
REQUIRE_KEYS="${RESTORE_CHECK_REQUIRE_KEYS:-0}"
KEY_CHECK="$(dirname "$0")/key-check.sh"

[ -r "$IDENTITY" ] || die "cannot read the age identity $IDENTITY"
if [ -n "$KEYS_FILE" ]; then
  [ -r "$KEYS_FILE" ] || die "cannot read the keys file $KEYS_FILE"
elif [ "$REQUIRE_KEYS" = "1" ]; then
  die "RESTORE_CHECK_REQUIRE_KEYS=1 but no keys file: mount the escrowed keys at /run/secrets/app-keys.env"
fi

# one setting from the keys file (KEY=value, optional quotes); empty when absent
key_setting() {
  local line value
  value=""
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$1="*) value="${line#"$1="}" ;;
    esac
  done < "$KEYS_FILE"
  value="${value%$'\r'}"
  case "$value" in
    \"*\") value="${value:1:${#value}-2}" ;;
    \'*\') value="${value:1:${#value}-2}" ;;
  esac
  printf '%s' "$value"
}

work="$(mktemp -d)"
pgdata=""
dbname="restore_check_$(date -u +%Y%m%d%H%M%S)"
cleanup() {
  if [ -n "$ADMIN_URL" ]; then
    psql "$ADMIN_URL" -qAtc "DROP DATABASE IF EXISTS \"$dbname\" WITH (FORCE)" >/dev/null 2>&1 || true
  fi
  if [ -n "$pgdata" ] && [ -f "$pgdata/postmaster.pid" ]; then
    pg_ctl -D "$pgdata" -m immediate stop >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

# ---- the newest dump
if [ -n "${RESTORE_CHECK_FILE:-}" ]; then
  file="$RESTORE_CHECK_FILE"
  name="$(basename "$file")"
elif [ -n "$S3_URI" ]; then
  name=$(aws s3 ls "$S3_URI/" | awk '{print $4}' | grep -E '^mfd-office-[0-9TZ]+\.dump\.age$' | sort | tail -n 1 || true)
  [ -n "$name" ] || die "no dump under $S3_URI"
  aws s3 cp --only-show-errors "$S3_URI/$name" "$work/$name"
  aws s3 cp --only-show-errors "$S3_URI/$name.sha256" "$work/$name.sha256" || true
  file="$work/$name"
else
  name=$(ls -1 "$LOCAL_DIR" 2>/dev/null | grep -E '^mfd-office-[0-9TZ]+\.dump\.age$' | sort | tail -n 1 || true)
  [ -n "$name" ] || die "no dump in $LOCAL_DIR"
  file="$LOCAL_DIR/$name"
fi
log "dump: $name"

taken="${name#mfd-office-}"
taken="${taken%.dump.age}"
if [[ "$taken" =~ ^([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z$ ]]; then
  taken_s=$(date -u -d "${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]} ${BASH_REMATCH[4]}:${BASH_REMATCH[5]}:${BASH_REMATCH[6]}" +%s)
  age_h=$(( ($(date +%s) - taken_s) / 3600 ))
  [ "$age_h" -le "$MAX_AGE_HOURS" ] || die "the newest dump is ${age_h}h old (limit ${MAX_AGE_HOURS}h): backups have stopped"
  log "ok: taken ${age_h}h ago"
fi

sidecar="$(dirname "$file")/$name.sha256"
if [ -r "$sidecar" ]; then
  (cd "$(dirname "$file")" && sha256sum -c --status "$name.sha256") || die "checksum does not match $name.sha256"
  log "ok: checksum matches"
fi

# ---- decrypt
age -d -i "$IDENTITY" -o "$work/db.dump" "$file" || die "age could not decrypt the dump with $IDENTITY"
pg_restore --list "$work/db.dump" > "$work/toc.txt" || die "pg_restore cannot read the decrypted file"
log "ok: decrypted, $(grep -c ' TABLE DATA ' "$work/toc.txt" || true) tables of data in the archive"

# ---- somewhere to restore into
if [ -z "$ADMIN_URL" ]; then
  pgdata="$work/pgdata"
  initdb -D "$pgdata" -U restore --auth=trust --no-sync >/dev/null
  pg_ctl -D "$pgdata" -o "-c listen_addresses='' -c unix_socket_directories='$work' -c fsync=off" -w start >/dev/null
  ADMIN_URL="postgresql:///postgres?host=$work&user=restore"
  log "ok: throwaway Postgres $(postgres --version | awk '{print $3}') started"
fi
psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -qAtc "CREATE DATABASE \"$dbname\"" >/dev/null
case "$ADMIN_URL" in
  *\?*) target="$(printf '%s' "$ADMIN_URL" | sed -E "s#/[^/?]*\?#/$dbname?#")" ;;
  *) target="${ADMIN_URL%/*}/$dbname" ;;
esac

# ---- restore and look inside
started=$(date +%s)
pg_restore --no-owner --no-privileges --exit-on-error --jobs=2 --dbname="$target" "$work/db.dump" \
  || die "pg_restore failed"
log "ok: restored in $(( $(date +%s) - started ))s"

q() { psql "$target" -v ON_ERROR_STOP=1 -qAtc "$1"; }
revision=$(q "select version_num from alembic_version" 2>/dev/null || true)
[ -n "$revision" ] || die "no alembic_version row: not this app's database, or the dump is partial"
tables=$(q "select count(*) from information_schema.tables where table_schema = 'public'")
users=$(q "select count(*) from users")
firms=$(q "select count(*) from firms")
txns=$(q "select count(*) from transactions")
[ "$tables" -ge 20 ] || die "only $tables tables restored"
[ "$users" -ge "$MIN_USERS" ] || die "$users logins restored (expected at least $MIN_USERS)"
log "ok: migration $revision, $tables tables, $users logins, $firms firms, $txns transactions"

# ---- the escrowed keys open the restored data
has_table() { [ "$(q "select to_regclass('public.$1') is not null")" = "t" ]; }
if [ -z "$KEYS_FILE" ]; then
  log "RESTORE CHECK PASSED for $name, but encrypted values were NOT tested (no RESTORE_CHECK_KEYS_FILE):"
  log "without the escrowed DATA_KEYS, PII_SIV_KEYS and LOOKUP_KEY this dump restores but cannot be read"
  exit 0
fi
data_keys="$(key_setting DATA_KEYS)"
siv_keys="$(key_setting PII_SIV_KEYS)"
[ -n "$data_keys" ] || die "the keys file has no DATA_KEYS"
[ -n "$siv_keys" ] || die "the keys file has no PII_SIV_KEYS"
[ -n "$(key_setting LOOKUP_KEY)" ] || die "the keys file has no LOOKUP_KEY (it cannot be tested, but it must be kept)"

# DATA_KEYS: the first stored Fernet value found must open (TOTP secrets, registrar passwords, accounts)
tested=""
for spec in user_mfa.secret rta_passwords.secret rta_credentials.zip_password rta_credentials.mailback_password \
            inbound_settings.imap_password bank_accounts.account_no; do
  table="${spec%%.*}"
  col="${spec#*.}"
  has_table "$table" || continue
  value=$(q "select $col from $table where $col like 'gAAAAA%' or $col like 'ac1:%:gAAAAA%' limit 1")
  [ -n "$value" ] || continue
  value="${value##*:}"  # an account number is ac1:<last four>:<Fernet token>
  DATA_KEYS="$data_keys" "$KEY_CHECK" fernet "$value" \
    || die "DATA_KEYS from $KEYS_FILE cannot decrypt $spec: these are not the keys this data was written with"
  tested="$spec"
  break
done
if [ -n "$tested" ]; then
  log "ok: DATA_KEYS decrypt $tested"
else
  log "ok: no Fernet-encrypted value in this dump to test DATA_KEYS on"
fi

# PII_SIV_KEYS: every key id a stored PAN carries must be one of the escrowed keys
ids="$(PII_SIV_KEYS="$siv_keys" "$KEY_CHECK" siv-ids)" || die "PII_SIV_KEYS in $KEYS_FILE is not a list of AES-SIV keys"
pans=0
for spec in clients.pan folio_details.pan folio_details.guardian_pan folio_joint_holders.pan; do
  table="${spec%%.*}"
  col="${spec#*.}"
  has_table "$table" || continue
  for kid in $(q "select distinct split_part($col, ':', 2) from $table where $col like 'pd1:%'"); do
    printf '%s\n' "$ids" | grep -qx "$kid" \
      || die "PANs in $spec are under key id $kid, which PII_SIV_KEYS from $KEYS_FILE does not hold"
    pans=$((pans + 1))
  done
done
log "ok: PII_SIV_KEYS hold the key of every stored PAN ($pans key ids checked)"
log "RESTORE CHECK PASSED for $name (escrowed keys open the data)"
