#!/usr/bin/env bash
# Prove that escrowed encryption keys open this app's data, without printing a secret.
# Used by restore-check.sh; needs only openssl, base64, od, head and tail.
#
#   key-check.sh fernet TOKEN    exit 0 when one key in DATA_KEYS (comma list, environment) opens the
#                                Fernet TOKEN: its HMAC-SHA256 matches and AES-128-CBC decrypts it
#                                (what app/crypto.py does). Prints nothing on success.
#   key-check.sh siv-ids         print the key id of each key in PII_SIV_KEYS (environment), one a line:
#                                the first 8 hex of HMAC-SHA256(key, "mfd-office pii key id"), the id a
#                                stored PAN carries (pd1:<key id>:...; app/crypto_fields.py)
#
# Exit 1 when no key fits, 2 on bad use.
set -euo pipefail

die() { printf 'key-check: %s\n' "$*" >&2; exit 2; }

# urlsafe base64 (padded or not) on stdin -> raw bytes on stdout
unb64() {
  local s
  s="$(tr -d ' \n\r' | tr '_-' '/+')"
  case $(( ${#s} % 4 )) in
    2) s="$s==" ;;
    3) s="$s=" ;;
  esac
  printf '%s' "$s" | base64 -d 2>/dev/null
}

hex() { od -An -tx1 -v | tr -d ' \n'; }

# 0 when the Fernet key $1 opens the token kept in the file $2
fernet_opens() {
  local keyhex sign enc size iv want got
  keyhex="$(printf '%s' "$1" | unb64 | hex)" || return 1
  [ "${#keyhex}" -eq 64 ] || return 1
  sign="${keyhex:0:32}"
  enc="${keyhex:32:32}"
  size=$(wc -c < "$2" | tr -d ' ')
  # version (1) + timestamp (8) + IV (16) + at least one AES block (16) + HMAC (32)
  [ "$size" -ge 73 ] || return 1
  [ "$(head -c 1 "$2" | hex)" = "80" ] || return 1
  want="$(tail -c 32 "$2" | hex)"
  got="$(head -c $(( size - 32 )) "$2" | openssl dgst -sha256 -mac HMAC -macopt "hexkey:$sign" | awk '{print $NF}')"
  [ -n "$got" ] && [ "$got" = "$want" ] || return 1
  iv="$(head -c 25 "$2" | tail -c 16 | hex)"
  head -c $(( size - 32 )) "$2" | tail -c $(( size - 32 - 25 )) \
    | openssl enc -d -aes-128-cbc -K "$enc" -iv "$iv" >/dev/null 2>&1
}

case "${1:-}" in
  fernet)
    [ -n "${2:-}" ] || die "usage: key-check.sh fernet TOKEN (with DATA_KEYS set)"
    [ -n "${DATA_KEYS:-}" ] || die "DATA_KEYS is not set"
    work="$(mktemp -d)"
    trap 'rm -rf -- "$work"' EXIT
    printf '%s' "$2" | unb64 > "$work/token" || exit 1
    for key in $(printf '%s' "$DATA_KEYS" | tr ',' ' '); do
      if fernet_opens "$key" "$work/token"; then
        exit 0
      fi
    done
    exit 1
    ;;
  siv-ids)
    [ -n "${PII_SIV_KEYS:-}" ] || die "PII_SIV_KEYS is not set"
    for key in $(printf '%s' "$PII_SIV_KEYS" | tr ',' ' '); do
      keyhex="$(printf '%s' "$key" | unb64 | hex)" || die "PII_SIV_KEYS holds something that is not base64"
      [ "${#keyhex}" -eq 128 ] || die "PII_SIV_KEYS holds a value that is not a 64-byte key"
      printf 'mfd-office pii key id' | openssl dgst -sha256 -mac HMAC -macopt "hexkey:$keyhex" \
        | awk '{print substr($NF, 1, 8)}'
    done
    ;;
  *)
    die "usage: key-check.sh fernet TOKEN | key-check.sh siv-ids"
    ;;
esac
