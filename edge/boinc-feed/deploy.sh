#!/usr/bin/env bash
# Deploys the BOINC dashboard feed Worker (edge/boinc-feed) when its files differ from what is live.
#
#   edge/boinc-feed/deploy.sh [--vault usnmtlskvprodffapzy] [--force]
#
# Each version is tagged with the start of the git tree hash of edge/boinc-feed, and the Worker
# answers with that tag in x-feed-build. A run whose tree matches the live tag does nothing, so
# main's other merges don't make new versions; --force deploys anyway.
# After a deploy it waits until the feed's address answers from the new version, by its ID in
# x-feed-version, with a usable document that this version built (the Worker's cache is per version).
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
# Fetches the feed; sets status, served (the build that answered, empty when it has no tag) and
# version (its version ID).
probe() {
  : > "$scratch/headers"; : > "$scratch/body"
  status=$(curl --silent --max-time 15 -D "$scratch/headers" -o "$scratch/body" -w '%{http_code}' "$1") || true
  served=$(tr -d '\r' < "$scratch/headers" | sed -nE 's/^x-feed-build: *([0-9a-f]+)$/\1/Ip' | tail -n 1)
  version=$(tr -d '\r' < "$scratch/headers" | sed -nE 's/^x-feed-version: *([0-9a-f-]+)$/\1/Ip' | tail -n 1)
}
# What the project site asks of a feed before it shows the cards (cloud-boinc's dashboard-feed.md):
# schema 1 and one to eight sections, each with a title of at most 80 characters.
usable() {
  [ "$status" = 200 ] && node -e '
    const d = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const titled = (s) => typeof s?.title === "string" && s.title.trim() !== "" && [...s.title].length <= 80;
    process.exit(d.schema === 1 && Array.isArray(d.sections) && d.sections.length > 0 &&
      d.sections.length <= 8 && d.sections.every(titled) ? 0 : 1)' \
    < "$scratch/body" 2> /dev/null
}

# The ID of the version serving all requests now; empty when there is no single one.
live_version() {
  api "scripts/$WORKER/deployments" | node -e '
    const d = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const v = d.result?.deployments?.[0]?.versions ?? [];
    console.log(v.length === 1 && v[0].percentage === 100 ? v[0].version_id : "")'
}
# The version to put back. Without one there is nothing to compare with or return to, so stop
# before changing anything. An answer from any other version says nothing about what is live.
previous=$(live_version)
[[ $previous =~ ^[0-9a-f-]{36}$ ]] || die "$WORKER has no single live version to return to"
probe "$FEED"
if [ "$served" = "$build" ] && [ "$version" = "$previous" ] && ! $FORCE; then
  echo "$WORKER already runs edge/boinc-feed $build"
  exit 0
fi
echo "deploying edge/boinc-feed $build (live: ${served:-untagged})"

wrangler() {
  (cd edge/boinc-feed && CLOUDFLARE_ACCOUNT_ID="$ACCOUNT" CLOUDFLARE_API_TOKEN="$TOKEN" \
    WRANGLER_SEND_METRICS=false npx --yes "$WRANGLER" "$@")
}
new=""
# Acts only when the live version is the one this run made. Any other may be someone else's.
put_back() {
  local now
  now=$(live_version) || now=""
  [ "$now" != "$previous" ] || die "$1; version $previous is still live"
  [ -n "$now" ] && [ "$now" = "$new" ] ||
    die "$1; the live version (${now:-unknown}) isn't known to be this run's: $WORKER needs a person"
  echo "error: $1; putting version $previous back" >&2
  wrangler rollback "$previous" --yes --message "edge/boinc-feed $build failed its check" ||
    die "the rollback to $previous failed too: $WORKER needs a person"
  die "edge/boinc-feed $build was rolled back"
}
# Wrangler writes what it did to this file, one JSON object a line; the deploy's has the version ID.
deployed=0
WRANGLER_OUTPUT_FILE_PATH="$scratch/wrangler.ndjson" \
  wrangler deploy --tag "$build" --message "edge/boinc-feed $tree" || deployed=$?
if [ -s "$scratch/wrangler.ndjson" ]; then
  new=$(node -e '
    const lines = require("fs").readFileSync(0, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
    console.log(lines.find((l) => l.type === "deploy")?.version_id ?? "")' < "$scratch/wrangler.ndjson")
fi
[ "$deployed" = 0 ] || put_back "the deploy failed"
[[ $new =~ ^[0-9a-f-]{36}$ ]] || put_back "Wrangler gave no version ID"
for _ in 1 2 3 4 5 6; do
  now=$(live_version) || now=""
  [ "$now" != "$new" ] || break
  sleep 5
done
[ "$now" = "$new" ] || put_back "the new version is not the live one"

# A new version can take minutes to reach every request. FEED_DEPLOY_WAIT_SECONDS shortens the
# wait for deploy.test.mjs.
deadline=$((SECONDS + ${FEED_DEPLOY_WAIT_SECONDS:-600}))
until probe "$FEED?$RANDOM"; [ "$version" = "$new" ] && usable; do
  [ "$SECONDS" -lt "$deadline" ] ||
    put_back "the feed answered ${status:-nothing} from version ${version:-unknown} at the end of the wait"
  sleep 10
done
echo "verified $WORKER serves edge/boinc-feed $build"
