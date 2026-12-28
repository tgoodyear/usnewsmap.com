#!/usr/bin/env bash
# Deploys the BOINC dashboard feed Worker (edge/boinc-feed) when its files differ from what is live.
#
#   edge/boinc-feed/deploy.sh [--vault usnmtlskvprodffapzy] [--force]
#
# Each version is tagged with the start of the git tree hash of edge/boinc-feed, and the Worker
# answers with that tag in x-feed-build. A run whose tree matches the live tag does nothing, so
# main's other merges don't make new versions; --force deploys anyway. In GitHub Actions it also
# does nothing unless DEPLOY_SHA is still main's head (head-of-main.sh), so a slow run can't
# replace a newer deploy.
# After a deploy it waits until the feed's address serves the new version with a usable document.
# If that doesn't happen in ten minutes it puts the previous version back and fails.
# Needs az signed in with read access to the vault's secrets, git, node, npx and curl.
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
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
WRANGLER=wrangler@4.154.0
WORKER=$(sed -nE 's/^ *"name": "([a-z0-9-]+)",$/\1/p' edge/boinc-feed/wrangler.jsonc)
[[ $WORKER =~ ^[a-z0-9-]+$ ]] || die "no Worker name in wrangler.jsonc"

in_actions() { [ "${GITHUB_ACTIONS:-false}" = true ]; }
mask() { if in_actions; then echo "::add-mask::$1"; fi; }

if in_actions; then
  current=$(mktemp)
  GITHUB_SHA="${DEPLOY_SHA:?error: DEPLOY_SHA is required in CI}" GITHUB_OUTPUT="$current" \
    scripts/ci/head-of-main.sh
  if ! grep -qx current=true "$current"; then
    rm -f "$current"
    echo "not main's head: the newer commit's run deploys"
    exit 0
  fi
  rm -f "$current"
fi

[ -z "$(git status --porcelain -- edge/boinc-feed)" ] || die "edge/boinc-feed has uncommitted changes"
tree=$(git rev-parse HEAD:edge/boinc-feed)
build=${tree:0:12}

ACCOUNT=$(az keyvault secret show --vault-name "$VAULT" -n usnm-prod-cloudflare-account-id --query value -o tsv)
TOKEN=$(az keyvault secret show --vault-name "$VAULT" -n usnm-prod-workers-ci-token --query value -o tsv)
[ -n "$ACCOUNT" ] && [ -n "$TOKEN" ] || die "Cloudflare account or Workers token is empty"
mask "$TOKEN"
mask "$ACCOUNT"

# A GET on the account's Workers API. The token goes to curl on its standard input, never on a
# command line.
api() {
  printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
    curl --config - --fail --silent --show-error --max-time 30 --retry 3 \
      "https://api.cloudflare.com/client/v4/accounts/$ACCOUNT/workers/$1"
}
# The account's workers.dev subdomain stays out of the public log, so it is masked before use.
subdomain=$(api subdomain | node -e '
  const d = JSON.parse(require("fs").readFileSync(0, "utf8")); console.log(d.result?.subdomain ?? "")')
[[ $subdomain =~ ^[a-z0-9-]+$ ]] || die "no workers.dev subdomain for the account"
mask "$subdomain"
FEED="https://$WORKER.$subdomain.workers.dev/feed.json"

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
# Fetches the feed; sets status and served (the build that answered, empty when it has no tag).
probe() {
  : > "$scratch/headers"; : > "$scratch/body"
  status=$(curl --silent --max-time 15 -D "$scratch/headers" -o "$scratch/body" -w '%{http_code}' "$1") || true
  served=$(tr -d '\r' < "$scratch/headers" | sed -nE 's/^x-feed-build: *([0-9a-f]+)$/\1/Ip' | tail -n 1)
}
usable() {
  [ "$status" = 200 ] && node -e '
    const d = JSON.parse(require("fs").readFileSync(0, "utf8"));
    process.exit(d.schema === 1 && Array.isArray(d.sections) && d.sections.length > 0 ? 0 : 1)' \
    < "$scratch/body" 2> /dev/null
}

probe "$FEED"
if [ "$served" = "$build" ] && ! $FORCE; then
  echo "$WORKER already runs edge/boinc-feed $build"
  exit 0
fi
echo "deploying edge/boinc-feed $build (live: ${served:-untagged})"

# The version to put back: the one serving all requests now. Without one there is nothing to
# compare with or return to, so stop before changing anything.
previous=$(api "scripts/$WORKER/deployments" | node -e '
  const d = JSON.parse(require("fs").readFileSync(0, "utf8"));
  const v = d.result?.deployments?.[0]?.versions ?? [];
  console.log(v.length === 1 && v[0].percentage === 100 ? v[0].version_id : "")')
[[ $previous =~ ^[0-9a-f-]{36}$ ]] || die "$WORKER has no single live version to return to"

wrangler() {
  (cd edge/boinc-feed && CLOUDFLARE_ACCOUNT_ID="$ACCOUNT" CLOUDFLARE_API_TOKEN="$TOKEN" \
    WRANGLER_SEND_METRICS=false npx --yes "$WRANGLER" "$@")
}
put_back() {
  echo "error: $1; putting version $previous back" >&2
  wrangler rollback "$previous" --yes --message "edge/boinc-feed $build failed its check" ||
    die "the rollback to $previous failed too: $WORKER needs a person"
  die "edge/boinc-feed $build was rolled back"
}
wrangler deploy --tag "$build" --message "edge/boinc-feed $tree" || put_back "the deploy failed"

# A new version can take minutes to reach every request. FEED_DEPLOY_WAIT_SECONDS shortens the
# wait for deploy.test.mjs.
deadline=$((SECONDS + ${FEED_DEPLOY_WAIT_SECONDS:-600}))
until probe "$FEED?$RANDOM"; [ "$served" = "$build" ] && usable; do
  [ "$SECONDS" -lt "$deadline" ] ||
    put_back "the feed answered ${status:-nothing} from build ${served:-untagged} at the end of the wait"
  sleep 10
done
echo "verified $WORKER serves edge/boinc-feed $build"
