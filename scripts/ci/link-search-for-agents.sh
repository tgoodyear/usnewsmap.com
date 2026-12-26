#!/usr/bin/env bash
# Link the AI Search instance to the hostname whose /.well-known/search it answers (infra/cloudflare,
# "Search for Agents"). The Terraform provider has no field for the link. Does nothing when it is already set.
#
#   scripts/ci/link-search-for-agents.sh --instance ID --zone-id ID --hostname HOST
#
# HOST is the zone's own name. Needs curl and jq, and in the environment TF_VAR_account_id and the
# Terraform token (infra/cloudflare/README.md).
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,8s/^# \{0,1\}//p' "$0" >&2; exit 2; }
INSTANCE="" ZONE_ID="" HOST=""
while [ $# -gt 0 ]; do
  case "$1" in
    --instance) INSTANCE="${2:-}"; shift 2 || usage ;;
    --zone-id) ZONE_ID="${2:-}"; shift 2 || usage ;;
    --hostname) HOST="${2:-}"; shift 2 || usage ;;
    *) usage ;;
  esac
done
[ -n "$INSTANCE" ] && [ -n "$ZONE_ID" ] && [ -n "$HOST" ] || usage
token="${CLOUDFLARE_API_TOKEN:-}"
[ -n "$token" ] || die "the Cloudflare token is not set"
[ -n "${TF_VAR_account_id:-}" ] || die "TF_VAR_account_id is not set"

url="https://api.cloudflare.com/client/v4/accounts/$TF_VAR_account_id/ai-search/namespaces/default/instances/$INSTANCE"
want=$(jq -cnS --arg id "$ZONE_ID" --arg h "$HOST" '{zone_id: $id, zone_name: $h, hostname: $h}')

# The token goes to curl in a header read from a pipe, never as an argument (ADR-0024).
api() {
  curl -sS --max-time 60 -H @<(printf 'Authorization: Bearer %s\n' "$token") \
    -H 'Content-Type: application/json' "$@" "$url"
}
link() { jq -cS '.result.search_for_agents | if . then {zone_id, zone_name, hostname} else null end' <<<"$1"; }
ok() { jq -e '.success == true' <<<"$1" >/dev/null 2>&1; }
errors() { jq -c '.errors' <<<"$1" 2>/dev/null || echo "not JSON"; }

got=$(api) || die "could not reach Cloudflare"
ok "$got" || die "reading the instance failed: $(errors "$got")"
if [ "$(link "$got")" = "$want" ]; then
  echo "$HOST is already linked"
  exit 0
fi
got=$(api -X PUT --data "{\"search_for_agents\": $want}") || die "could not reach Cloudflare"
ok "$got" || die "linking $HOST failed: $(errors "$got")"
[ "$(link "$got")" = "$want" ] || die "Cloudflare accepted the link to $HOST but did not return it"
echo "linked $HOST"
