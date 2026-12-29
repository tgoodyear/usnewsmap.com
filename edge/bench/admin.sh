#!/usr/bin/env bash
# Runs the reading test's admin actions with the token from Key Vault. The token is never printed.
#
#   edge/bench/admin.sh --action set-token            makes the admin token if there is none and sets it on the Worker
#   edge/bench/admin.sh --action invite [--account ID]  prints an invite code that works once; --account signs that account in again
#   edge/bench/admin.sh --action accounts             lists the accounts
#   edge/bench/admin.sh --action disable --account ID   stops the account and deletes its readings
#   edge/bench/admin.sh --action load --dir DIR [--images DIR] [--readings-from N]   loads a set (load.mjs)
#
# --vault NAME: the vault, usnmtlskvprodffapzy unless given. Needs az signed in, node, and npx for set-token.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
VAULT=usnmtlskvprodffapzy SECRET=usnm-prod-bench-admin-token SITE=https://bench.usnewsmap.com ACTION="" ACCOUNT="" LOAD=()
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || die "$1 needs a value"
  case "$1" in
    --vault) VAULT=$2 ;;
    --action) ACTION=$2 ;;
    --account) ACCOUNT=$2 ;;
    --dir | --images | --readings-from) LOAD+=("$1" "$2") ;;
    *) die "unknown option $1" ;;
  esac
  shift 2
done
[[ $VAULT =~ ^[a-z0-9-]+$ ]] || die "bad --vault"
[[ $ACCOUNT =~ ^[a-z0-9_]*$ ]] || die "bad --account"
vault() { az keyvault secret show --vault-name "$VAULT" -n "$1" --query value -o tsv; }

if [ "$ACTION" = set-token ]; then
  # Only a secret that isn't there gets a new value; any other failure to read it stops here.
  err=$(mktemp)
  trap 'rm -f "$err"' EXIT
  if ! token=$(vault "$SECRET" 2>"$err"); then
    grep -q SecretNotFound "$err" || die "reading $SECRET failed: $(cat "$err")"
    token=$(openssl rand -hex 32)
    (umask 077; f=$(mktemp); trap 'rm -f "$f"' EXIT; printf %s "$token" > "$f"
      az keyvault secret set --vault-name "$VAULT" -n "$SECRET" --file "$f" --encoding utf-8 -o none)
  fi
  [ -n "$token" ] || die "$SECRET is empty"
  CLOUDFLARE_ACCOUNT_ID=$(vault usnm-prod-cloudflare-account-id) CLOUDFLARE_API_TOKEN=$(vault usnm-prod-workers-ci-token)
  export CLOUDFLARE_ACCOUNT_ID CLOUDFLARE_API_TOKEN
  cd "$(dirname "$0")"
  printf %s "$token" | npx --yes wrangler@4.154.0 secret put ADMIN_TOKEN
  exit
fi

ADMIN_TOKEN=$(vault "$SECRET")
export ADMIN_TOKEN
post() {   # path, body; the token goes to curl on a file descriptor, not its command line
  curl --silent --show-error --fail-with-body --max-time 60 -K <(printf 'header = "Authorization: Bearer %s"\n' "$ADMIN_TOKEN") \
    --data "$2" "$SITE/admin/$1"
  echo
}
case "$ACTION" in
  invite) if [ -n "$ACCOUNT" ]; then post invites "{\"account\":\"$ACCOUNT\"}"; else post invites "{}"; fi ;;
  accounts) post accounts "{}" ;;
  disable) [ -n "$ACCOUNT" ] || die "--account is needed"; post disable "{\"account\":\"$ACCOUNT\"}" ;;
  load) node "$(dirname "$0")/load.mjs" --base "$SITE" "${LOAD[@]}" ;;
  *) die "--action is set-token, invite, accounts, disable or load" ;;
esac
