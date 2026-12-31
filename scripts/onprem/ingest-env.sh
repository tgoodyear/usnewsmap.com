#!/usr/bin/env bash
# Print the settings file for usnm-ingest on an on-prem host (#917): what the Azure jobs
# usnm-ocrs-caj, caj-usnm-ingest and caj-usnm-backfill had in their environment, from the
# environment's settings (scripts/lib/env.sh): the stack's outputs (the Cosmos, lake,
# exchange account and Application Insights endpoints) and the committed choices
# (USNM_OCR_SEED_*, USNM_OCR_BULK_*, USNM_OCR_USER_DAILY_MAX). Run from the repository
# root with az signed in to the environment's subscription; the host installs it as
# /etc/usnm/ingest.env (home-infra scripts/lab/batch-ct-ingest.sh --env-file -).
#
#   scripts/onprem/ingest-env.sh --env prod --curated DIR [--handoff DIR] > ingest.env
#   scripts/onprem/ingest-env.sh --env prod --curated DIR | ssh root@<proxmox host> /root/batch-ct-ingest.sh --env-file -
#   scripts/onprem/ingest-env.sh --env prod --curated DIR --queue URL --ocr-out DIR --quarantine DIR [--reference DIR] [--handoff DIR] [--page-table]
#
# --curated DIR (required) is the host's local copy of curated, an absolute directory as
# the container sees it: on-prem jobs never read curated from the lake, whose egress is
# billed.
# --handoff DIR is the BOINC controller's hand-off state as the container sees it (a
# read-only view; scheduler/held-pages/ is under it), an absolute directory. Without it
# USNM_OCR_HANDOFF_URL is left out and the seeder treats no page as settled (#1613).
#
# The OCR pickup's queue and exchange stores have two forms (#2532). Without --queue the
# file names the Azure exchange account from the stack's outputs (OCR_QUEUE_ENDPOINT,
# OCR_BLOB_ENDPOINT), for a stack that still uses it. With the three flags below, given
# together, it names the on-prem ones and reads neither output:
# --queue URL is the PostgreSQL queue (scripts/onprem/queue/README.md), in the
# client-certificate form only:
#   postgres://<host>/<database>?user=<role>&sslcert=<file>&sslkey=<file>&sslrootcert=<file>
# The three files are absolute paths as the container sees them. A URL with a password,
# or with anything before an @ in the host part, is refused.
# --ocr-out DIR and --quarantine DIR are the local ocr-out and quarantine directories,
# absolute as the container sees them.
# --reference DIR is a local reference store, an absolute directory as the container
# sees it. Without it USNM_REFERENCE_URL is the lake's reference container. It doesn't
# depend on --queue.
# --page-table turns on the writes to the page table (docs/boinc/server/page-table.md), which is
# in the queue's database, so it needs --queue.
#
# Nothing in it is a secret: every Azure store takes Entra tokens only (the host's Arc
# identity), the queue URL names certificate files and holds no password, and the
# Application Insights component refuses ingestion without a token, so its connection
# string names the component and nothing more. No AZURE_CLIENT_ID: the Arc identity is
# the machine's own.
set -euo pipefail
usage() { sed -n '2,/^set -euo pipefail$/{/^set /d;s/^# \{0,1\}//p}' "$0" >&2; exit 2; }
die() { echo "error: $*" >&2; exit 1; }
# An optional flag with an empty value (an unset shell variable, say) is an error, not the
# flag left out: left out, --queue means the Azure form and --handoff no settled pages.
given() { [ -n "$2" ] || die "$1: an empty value; leave the flag out if it isn't meant"; }
ENV_NAME="" CURATED="" HANDOFF="" QUEUE="" OCR_OUT="" QUARANTINE="" REFERENCE="" PAGE_TABLE=""
while [ $# -gt 0 ]; do
  case $1 in
    --env) [ $# -ge 2 ] || usage; ENV_NAME=$2; shift 2 ;;
    --curated) [ $# -ge 2 ] || usage; CURATED=$2; shift 2 ;;
    --handoff) [ $# -ge 2 ] || usage; given "$1" "$2"; HANDOFF=$2; shift 2 ;;
    --queue) [ $# -ge 2 ] || usage; given "$1" "$2"; QUEUE=$2; shift 2 ;;
    --ocr-out) [ $# -ge 2 ] || usage; given "$1" "$2"; OCR_OUT=$2; shift 2 ;;
    --quarantine) [ $# -ge 2 ] || usage; given "$1" "$2"; QUARANTINE=$2; shift 2 ;;
    --reference) [ $# -ge 2 ] || usage; given "$1" "$2"; REFERENCE=$2; shift 2 ;;
    --page-table) PAGE_TABLE=1; shift ;;
    -h|--help) usage ;;
    *) echo "error: unexpected \"$1\"" >&2; usage ;;
  esac
done
[ -n "$ENV_NAME" ] || usage
[ -n "$CURATED" ] || die "--curated DIR: the host's local copy of curated (on-prem jobs don't read curated from the lake)"
[[ $CURATED == /* ]] || die "--curated: an absolute directory, not \"$CURATED\""
[ -z "$HANDOFF" ] || [[ $HANDOFF == /* ]] || die "--handoff: an absolute directory, not \"$HANDOFF\""
[ -z "$REFERENCE" ] || [[ $REFERENCE == /* ]] || die "--reference: an absolute directory, not \"$REFERENCE\""
# The on-prem form is all three or none: a file that named the PostgreSQL queue with the
# Azure containers, or the other way round, would split the pickup between two places.
if [ -n "$QUEUE$OCR_OUT$QUARANTINE" ]; then
  [ -n "$QUEUE" ] && [ -n "$OCR_OUT" ] && [ -n "$QUARANTINE" ] ||
    die "--queue, --ocr-out and --quarantine go together: all three for the on-prem queue and directories, none for the Azure exchange account"
  [[ $OCR_OUT == /* ]] || die "--ocr-out: an absolute directory, not \"$OCR_OUT\""
  [[ $QUARANTINE == /* ]] || die "--quarantine: an absolute directory, not \"$QUARANTINE\""
  # One spelling per directory, so the comparison below is of directories and not of
  # strings: no . or .. part, single slashes, no slash at the end. Nothing is resolved on
  # this machine, since the paths are the container's.
  plain() {
    local dir=$2
    [[ ! $dir/ =~ /\.\.?/ ]] || die "$1: no . or .. part in \"$2\""
    while [[ $dir == *//* ]]; do dir=${dir//\/\//\/}; done
    [ "$dir" = / ] || dir=${dir%/}
    printf '%s' "$dir"
  }
  OCR_OUT=$(plain --ocr-out "$OCR_OUT") || exit 1
  QUARANTINE=$(plain --quarantine "$QUARANTINE") || exit 1
  [ "$OCR_OUT" != "$QUARANTINE" ] || die "--ocr-out and --quarantine: two directories, not one"
  # The file is not a secret, so the URL must not hold one. The value isn't echoed in
  # these two messages, since it may.
  [[ $QUEUE =~ ^postgres(ql)?:// ]] || die "--queue: a postgres:// URL (scripts/onprem/queue/README.md)"
  authority=${QUEUE#*://} authority=${authority%%[/?#]*}
  [[ $authority != *@* ]] ||
    die "--queue: no user or password before the host; name the role with ?user= and its certificate files"
  [[ ! ${QUEUE,,} =~ [?\&][a-z_]*(password|passfile)= ]] ||
    die "--queue: no password in the URL; the queue takes client certificates only"
  [[ $QUEUE =~ ^postgres(ql)?://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9_]+\?[A-Za-z0-9._/=\&-]+$ ]] ||
    die "--queue: expected postgres://<host>/<database>?user=<role>&sslcert=<file>&sslkey=<file>&sslrootcert=<file>"
  # A port, if given, is one a connection can use.
  if [[ $authority == *:* ]]; then
    port=${authority##*:}
    [ "${#port}" -le 5 ] && [ "$((10#$port))" -ge 1 ] && [ "$((10#$port))" -le 65535 ] ||
      die "--queue: the port is 1 to 65535"
  fi
  # Only what usnm_store::pgmq's parser takes, so a URL this script writes opens: each of
  # the four parameters once, and sslmode, if given, only as verify-full.
  seen=" "
  # read drops an empty last field, so a trailing & is refused here.
  [[ $QUEUE != *\& ]] || die "--queue: the URL ends with an empty parameter"
  IFS='&' read -r -a params <<< "${QUEUE#*\?}"
  for param in "${params[@]}"; do
    k=${param%%=*} v=${param#*=}
    [[ $param == *=* && -n $v ]] || die "--queue: \"$param\" isn't name=value"
    [[ $seen != *" $k "* ]] || die "--queue: $k= is given twice"
    seen+="$k "
    case $k in
      user) ;;
      sslcert | sslkey | sslrootcert) [[ $v == /* ]] || die "--queue: $k= is an absolute file as the container sees it" ;;
      sslmode) [ "$v" = verify-full ] || die "--queue: sslmode= can only be verify-full" ;;
      *) die "--queue: unsupported parameter $k=; the queue client takes user, sslcert, sslkey, sslrootcert and sslmode=verify-full" ;;
    esac
  done
  for k in user sslcert sslkey sslrootcert; do
    [[ $seen == *" $k "* ]] || die "--queue: no $k= in the URL"
  done
fi
[ -z "$PAGE_TABLE" ] || [ -n "$QUEUE" ] || die "--page-table needs --queue: the table is in the queue's database"
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/lib/env.sh
. scripts/lib/env.sh
[ -s "$ENV_FILE" ] || die "no settings for $ENV_NAME"
need() {
  local v
  v=$(aget "$1")
  [ -n "$v" ] || die "$1 isn't set for $ENV_NAME (is the stack provisioned?)"
  printf '%s' "$v"
}
lake=$(need STORAGE_ACCOUNT)
[[ $lake =~ ^[a-z0-9]{3,24}$ ]] || die "STORAGE_ACCOUNT \"$lake\" isn't a storage account name"
blob="https://$lake.blob.core.windows.net/"
cosmos=$(need COSMOS_ENDPOINT)
[[ $cosmos =~ ^https://[a-z0-9-]+\.documents\.azure\.com(:443)?/$ ]] || die "COSMOS_ENDPOINT \"$cosmos\" isn't a Cosmos endpoint"
line() {
  [[ $2 =~ ^[^[:space:]]*$ ]] || die "$1's value has white space"
  [ -z "$2" ] || printf '%s=%s\n' "$1" "$2"
}
echo "# usnm-ingest's settings for $ENV_NAME, written by scripts/onprem/ingest-env.sh on $(date -u +%Y-%m-%dT%H:%MZ)."
line USNM_COSMOS_ENDPOINT "$cosmos"
line USNM_CURATED_URL "$CURATED"
line USNM_REFERENCE_URL "${REFERENCE:-${blob}reference}"
line RUST_LOG info
line APPLICATIONINSIGHTS_CONNECTION_STRING "$(aget APPLICATIONINSIGHTS_CONNECTION_STRING)"
# The OCR pickup (ocr-sync, ocr-seed, ocr-enqueue, ocr-requeue): the on-prem queue and
# directories with --queue, otherwise the exchange account when the stack has one.
if [ -n "$QUEUE" ]; then
  queue=$QUEUE ocr_out=$OCR_OUT quarantine=$QUARANTINE
else
  queue=$(aget OCR_QUEUE_ENDPOINT)
  if [ -n "$queue" ]; then
    out=$(need OCR_BLOB_ENDPOINT)
    ocr_out="${out}ocr-out" quarantine="${out}ocr-quarantine"
  fi
fi
if [ -n "$queue" ]; then
  line USNM_OCR_QUEUE_URL "$queue"
  line USNM_PAGE_TABLE_WRITE "$PAGE_TABLE"
  line USNM_OCR_OUT_URL "$ocr_out"
  line USNM_OCR_QUARANTINE_URL "$quarantine"
  # The controller's held-pages lists (scheduler/held-pages/), which the seeder leaves settled
  # pages out by (#1754); read only. The controller writes them on its own host since the
  # hand-off state moved on-prem (#1367), not to the exchange account's boinc-handoff, so
  # only a directory the container can read is named here (--handoff); none, no line.
  line USNM_OCR_HANDOFF_URL "$HANDOFF"
  line USNM_OCR_REQUESTS_URL "${blob}ocr-requests"
  line USNM_OCR_USER_DAILY_MAX "$(aget USNM_OCR_USER_DAILY_MAX)"
  # The seeder's settings (infra/main.bicepparam's ocrSeed); empty ones are left out, so
  # the command's defaults apply, as in the job.
  for k in USNM_OCR_SEED_PLAN USNM_OCR_SEED_BATCHES USNM_OCR_SEED_LANGUAGES USNM_OCR_SEED_YEARS \
    USNM_OCR_SEED_MIN_DAMAGE USNM_OCR_SEED_MAX_PAGES USNM_OCR_SEED_PILOT \
    USNM_OCR_SEED_SKIP_AMERICAN_STORIES USNM_OCR_SEED_SOURCE USNM_OCR_SEED_MANIFEST \
    USNM_OCR_SEED_SUPERSESSION USNM_OCR_SEED_FETCHED_SETS USNM_OCR_SEED_FETCHED_LIST USNM_OCR_SEED_FROZEN USNM_OCR_BULK_WINDOW USNM_OCR_BULK_REFILL_BELOW \
    USNM_OCR_BULK_VISIBLE_TARGET; do
    line "$k" "$(aget "$k")"
  done
fi
