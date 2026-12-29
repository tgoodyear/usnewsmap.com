#!/usr/bin/env bash
# Deploys bench.usnewsmap.com (edge/bench) when its files differ from what is live. Run by hand, on
# merged main. It doesn't touch the database, the pictures or the admin token (README.md).
#
#   edge/bench/deploy.sh [--vault usnmtlskvprodffapzy] [--force]
#
# The site serves /build.txt, the git tree hash of edge/bench it was built from.
# Needs az signed in with read access to the vault's secrets, git, curl and Node 22 or later.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
VAULT=usnmtlskvprodffapzy FORCE=false
while [ $# -gt 0 ]; do
  case "$1" in
    --vault) VAULT=${2:-}; shift; [ $# -eq 0 ] || shift ;;
    --force) FORCE=true; shift ;;
    *) die "unknown option $1" ;;
  esac
done
[[ $VAULT =~ ^[a-z0-9-]+$ ]] || die "bad --vault"
cd "$(dirname "$0")"
SITE=https://bench.usnewsmap.com

[ -z "$(git status --porcelain -- .)" ] || die "edge/bench has uncommitted changes"
tree=$(git rev-parse HEAD:./)
live=$(curl --silent --max-time 20 --retry 3 "$SITE/build.txt" || true)
if [ "$live" = "$tree" ] && ! $FORCE; then echo "bench.usnewsmap.com already runs edge/bench $tree"; exit 0; fi

CLOUDFLARE_ACCOUNT_ID=$(az keyvault secret show --vault-name "$VAULT" -n usnm-prod-cloudflare-account-id --query value -o tsv)
CLOUDFLARE_API_TOKEN=$(az keyvault secret show --vault-name "$VAULT" -n usnm-prod-workers-ci-token --query value -o tsv)
[ -n "$CLOUDFLARE_ACCOUNT_ID" ] && [ -n "$CLOUDFLARE_API_TOKEN" ] || die "Cloudflare account or Workers token is empty"
export CLOUDFLARE_ACCOUNT_ID CLOUDFLARE_API_TOKEN WRANGLER_SEND_METRICS=false

echo "deploying edge/bench $tree"
printf '%s\n' "$tree" > public/build.txt
trap 'rm -f public/build.txt' EXIT
npx --yes wrangler@4.154.0 deploy --message "edge/bench $tree"

# A new version can take minutes to reach every request.
deadline=$((SECONDS + 600))
until [ "$(curl --silent --max-time 10 "$SITE/build.txt?$RANDOM" || true)" = "$tree" ]; do
  [ "$SECONDS" -lt "$deadline" ] || die "bench.usnewsmap.com doesn't serve build $tree ten minutes after the deploy"
  sleep 10
done
code=$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 20 "$SITE/api/me")
[ "$code" = 401 ] || die "bench.usnewsmap.com/api/me answered $code without a token, not 401"
echo "bench.usnewsmap.com serves edge/bench $tree"
