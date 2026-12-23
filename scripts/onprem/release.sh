#!/usr/bin/env bash
# A full release on an on-prem host (docs/operations/rebuild-and-index-storage.md, "Full rebuild
# on-prem"; #283, #917): run inside the release container as its usnm user,
# one step at a time, each in its own run directory.
#
#   scripts/onprem/release.sh --run-dir DIR --step mirror
#   scripts/onprem/release.sh --run-dir DIR --step curate [--list PATH_OR_URL] [--dry-run]
#   scripts/onprem/release.sh --run-dir DIR --step seed [--sample 1pct]
#   scripts/onprem/release.sh --run-dir DIR --step release [--split-docs N] (--expect-revoked N | --no-db-holds)
#   scripts/onprem/release.sh --run-dir DIR --step finish --index-version V [--split-docs N] (--expect-revoked N | --no-db-holds)
#   scripts/onprem/release.sh --run-dir DIR --step publish (--dry-run | --cosmos-endpoint URL)
#   scripts/onprem/release.sh --run-dir DIR --step restore [--dry-run]
#   scripts/onprem/release.sh --run-dir DIR --step ready --app-url URL --index-version V
#   scripts/onprem/release.sh --run-dir DIR --step prune --app-url URL --index-version V [--delete]
#
# mirror   copies the lake's current.json, catalog/ and the serving
#          version's snapshot into DIR/reference.
# curate   curates the batches LoC published since the serving version into
#          the local copy of curated, so the release includes them (#1702).
#          Run it after mirror and before seed. It writes DIR/state.json's
#          batch records from the serving version's batch list, queues from
#          LoC's batch listing every batch that list lacks and every newer
#          version of a batch it has (usnm-ingest enqueue), and curates what
#          it queued (usnm-ingest curate, paced for LoC's bulk limit). --list
#          names a saved copy of the listing, or another https URL. If the
#          listing can't be read the step stops with nothing curated.
#          --dry-run lists what it would curate and curates nothing: it
#          queues in a scratch state file that it removes. With nothing new
#          the step curates nothing, and the release is the one seed alone
#          gives. A rerun continues: it queues again a batch that failed and
#          curates what is still queued (a batch a stopped run was curating
#          is free again when its 2 hour lease ends). The step exits 1 while
#          a batch it queued isn't curated. seed may still follow: the
#          release leaves such a batch out, and keeps the served version of
#          a batch whose newer version isn't curated. A curated batch that
#          names a title the mirrored catalog lacks is listed: the release
#          leaves it out until the lake's catalog has the title. A served
#          batch isn't lost that way. The release reads a record's curation
#          whatever the record's status, so when a served batch's record
#          holds a curation other than the served one that names such a
#          title, the step puts back the record it is served from
#          (kept-served in the report, with that curation's version). This
#          doesn't depend on what else the record has queued: a version
#          that is still queued or failed is reported as that, counts as
#          not curated, and is queued again by a later run of the step.
#          seed does the same for a run of this step that was stopped, a
#          dry run names such a record and leaves it, and release refuses
#          to start while the state holds one, or lacks the record of a
#          serving batch (a seeding that was stopped: seed writes it). The
#          batches and their state are also in DIR/curate-report.tsv.
#          USNM_CURATED must be writable for this step, and the new files
#          are in that copy only, not in the lake.
#          USNM_CURATE_MAX_RUNTIME_SECS (optional) stops curation claiming
#          batches after that many seconds. USNM_RAW_URL, if the environment
#          has it, is usnm-ingest's raw store: the step then keeps there a
#          copy of a listing fetched over https and each archive it
#          downloads, and reads an archive it holds from there, not from
#          LoC. A store it can't write stops the step at the listing. Prod
#          keeps no raw store, so leave it unset or name a local directory.
#          A dry run ignores it, and writes nothing but its scratch state.
# seed     writes DIR/state.json's batch records from the serving version's
#          batch list (--sample 1pct: every 100th batch from the 40th), and
#          reserves the version names the lake has for today and the next
#          two days. Run it the day the release starts. It keeps the
#          records the curate step wrote, and refuses --sample after it.
# release  builds a full staged version: the Quickwit writer on DIR/qw
#          (file://), the WAL in DIR/wal, curated read from the local copy
#          USNM_CURATED names, with the
#          #283 settings (one text field, decades, page languages, American
#          Stories, our OCR, the Latin text, v1 ingest). It writes
#          DIR/reference/index-storage-pending.json and nothing in Azure.
#          Its merge wait is USNM_MERGE_TIMEOUT_SECS (default 14400).
#          It fails closed on the quality database's holds (#1956): it needs
#          USNM_QUALITY_DSN_FILE and a readable quality.boinc_page_holds with
#          rows, and --expect-revoked N stops it before publishing if fewer than N
#          pages came out revoked (ocr_local.json kept.revoked). Give N, or
#          --no-db-holds on purpose to run without the holds; the two conflict.
# finish   finishes the release of version V in DIR when it stopped after its
#          main index passed the exact count (its merge wait ran out):
#          usnm-ingest release-finish with the release's settings, checked
#          against DIR/release.log. Its merge wait is
#          USNM_FINISH_MERGE_TIMEOUT_SECS (default 86400). Give it the
#          release's Kafka settings (USNM_WRITER_KAFKA and its partitions)
#          and --split-docs, and log it to another file than release.log. Give it
#          the release's --expect-revoked or --no-db-holds too.
#          Give it the release's --expect-revoked or --no-db-holds as well.
# publish  copies the staged version into the index account and the lake
#          (usnm-ingest publish-staged), then records its run in Cosmos
#          index_runs (usnm-ingest import-staged-run, #1096), so /v1/versions
#          and /datasets list it. --cosmos-endpoint, or USNM_COSMOS_ENDPOINT,
#          is https://<account>.documents.azure.com/; it is checked before
#          anything is copied. --dry-run copies and records nothing and needs
#          no endpoint. A rerun continues a copy and keeps a run already
#          recorded. Promotion is a separate operator step.
# restore  copies the version the lake already serves back to Azure, to serve
#          from there again after Azure serving was retired (usnm-ingest
#          publish-staged --restore; the disaster recovery runbook, 09 §9.6).
#          DIR is the run directory that built that version, with its
#          state.json, reference/index-storage-pending.json and qw/. It
#          refuses unless the lake's current.json names that version and its
#          indexes, and it writes neither current.json nor the pending pointer.
#          It writes nothing to Cosmos and needs no endpoint.
# ready    waits until the app at --app-url answers /readyz and /v1/meta
#          names --index-version, in USNM_READY_TRIES tries (default 60)
#          USNM_READY_WAIT_SECS apart (default 10), and exits 1 if it never
#          does. Run it before pointing a Worker at the app. It needs only
#          curl and jq.
# prune    removes the index versions older than the rollback from the index
#          account (usnm-ingest prune, #1703), after a release is verified. Off
#          unless USNM_RELEASE_PRUNE=true, and it needs the host's prune role
#          (USNM_ONPREM_RELEASE_PRUNE). It runs the ready step first, so the
#          app at --app-url must serve V; then a dry run that lists what it
#          would delete and what it keeps. It refuses unless the lake's
#          current.json names V as serving and a rollback version, and no
#          published version is newer than V. Without --delete it stops after
#          the dry run (the report is in DIR/prune-dry-run.log). With --delete
#          it then deletes, keeping V and its rollback. The pipeline state is a
#          fresh file in DIR (the Cosmos writer lock isn't taken: keep ingest
#          jobs off, and never run it beside a release). Quickwit gets its
#          Blob tokens from the Arc identity through arc-token-shim.py on
#          loopback, started for the step (it needs python3).
#
# Writer cluster (optional; docs/operations/rebuild-and-index-storage.md,
# "Writer cluster"). With USNM_WRITER_CLUSTER_URL set to the REST URL of a
# Quickwit cluster that is already running (http://indexer-1:7280), release
# and finish write through it: they start and restart no Quickwit, need no
# USNM_QUICKWIT_BIN, and wait for the cluster's merges before the exact
# count. The cluster's nodes must have file://DIR/qw as their metastore and
# index root, with DIR at the same path on each of them and here, since
# publish reads DIR/qw. USNM_WRITER_CLUSTER_NODES (every node's REST URL,
# separated by commas), USNM_WRITER_CLUSTER_QUIET_SECS (default 600) and
# USNM_WRITER_CLUSTER_MAX_SPLITS (report, policy or a number; default
# report) are passed on as set. Unset, nothing changes. The prune step never
# uses the cluster: it runs its own Quickwit on the index account. Stop the
# cluster before publish or restore, and keep it stopped until the copy and
# any retry are done: a running node can still change DIR/qw. DIR/writer-cluster
# records the nodes, and both steps refuse until each refuses connections. So
# does a finish without the URL, which runs its own writer.
#
# Settings come from the environment, with prod's defaults: USNM_LAKE
# (stusnmdffapzy), USNM_INDEX_ACCOUNT (usnmqwstprodffapzy), USNM_INGEST
# (the usnm-ingest binary), USNM_QUICKWIT_BIN. USNM_CURATED (required for
# every step but ready) is the local copy of curated, an absolute directory:
# releases never read curated from the lake, whose egress is billed, and an
# unset value or a URL stops the step. The copy must keep each blob's
# last-modified time as its file's (`azcopy copy --preserve-last-modified-time`):
# a finish lists curated as of the run's start by those times. Azure access is
# the host's Arc identity: usnm must be in the himds group.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,148s/^# \{0,1\}//p' "$0" >&2; exit 2; }
EXPECT_REVOKED="" NO_DB_HOLDS=false
RUN="" STEP="" SAMPLE="" LIST="" SPLIT_DOCS=60000 DRY_RUN=false VERSION="" APP_URL="" DELETE=false COSMOS_ENDPOINT=${USNM_COSMOS_ENDPOINT:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --run-dir) RUN=${2:-}; shift 2 ;;
    --step) STEP=${2:-}; shift 2 ;;
    --sample) SAMPLE=${2:-}; shift 2 ;;
    --list) LIST=${2:-}; shift 2 ;;
    --split-docs) SPLIT_DOCS=${2:-}; shift 2 ;;
    --index-version) VERSION=${2:-}; shift 2 ;;
    --app-url) APP_URL=${2:-}; shift 2 ;;
    --cosmos-endpoint) COSMOS_ENDPOINT=${2:-}; shift 2 ;;
    --expect-revoked) EXPECT_REVOKED=${2:-}; shift 2 ;;
    --no-db-holds) NO_DB_HOLDS=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    --delete) DELETE=true; shift ;;
    -h|--help) usage ;;
    *) die "unknown option $1" ;;
  esac
done
[ -n "$RUN" ] && [ -n "$STEP" ] || usage
[[ $RUN == /* ]] || die "--run-dir: an absolute path"
[ -z "$SAMPLE" ] || [ "$SAMPLE" = 1pct ] || die "--sample: 1pct"
[[ $SPLIT_DOCS =~ ^[0-9]+$ ]] || die "--split-docs: a number"
[ -z "$EXPECT_REVOKED" ] || [[ $EXPECT_REVOKED =~ ^[0-9]+$ ]] || die "--expect-revoked: a number"
if $NO_DB_HOLDS && [ -n "$EXPECT_REVOKED" ] && [ "$EXPECT_REVOKED" -gt 0 ]; then
  die "--expect-revoked $EXPECT_REVOKED conflicts with --no-db-holds"
fi
[ -z "$VERSION" ] || [[ $VERSION =~ ^pages-v[0-9]{8}-[0-9]+$ ]] || die "--index-version: pages-vYYYYMMDD-N"
APP_URL_PATTERN='^(https://[A-Za-z0-9.-]+|http://(localhost|127\.0\.0\.1))(:[0-9]+)?/?$'
[ -z "$APP_URL" ] || [[ $APP_URL =~ $APP_URL_PATTERN ]] || die "--app-url: https://HOST (http only for localhost)"
APP_URL=${APP_URL%/}
MERGE_TIMEOUT=${USNM_MERGE_TIMEOUT_SECS:-14400}
FINISH_TIMEOUT=${USNM_FINISH_MERGE_TIMEOUT_SECS:-86400}
[[ $MERGE_TIMEOUT =~ ^[0-9]+$ ]] || die "USNM_MERGE_TIMEOUT_SECS: a number of seconds"
[[ $FINISH_TIMEOUT =~ ^[0-9]+$ ]] || die "USNM_FINISH_MERGE_TIMEOUT_SECS: a number of seconds"
READY_TRIES=${USNM_READY_TRIES:-60}
READY_WAIT=${USNM_READY_WAIT_SECS:-10}
[[ $READY_TRIES =~ ^[1-9][0-9]*$ ]] || die "USNM_READY_TRIES: a number of tries, at least 1"
[[ $READY_WAIT =~ ^[0-9]+$ ]] || die "USNM_READY_WAIT_SECS: a number of seconds"
CURATE_MAX_RUNTIME=${USNM_CURATE_MAX_RUNTIME_SECS:-}
[ -z "$CURATE_MAX_RUNTIME" ] || [[ $CURATE_MAX_RUNTIME =~ ^[1-9][0-9]*$ ]] || die "USNM_CURATE_MAX_RUNTIME_SECS: a number of seconds, at least 1"
LAKE=${USNM_LAKE:-stusnmdffapzy}
INDEX_ACCOUNT=${USNM_INDEX_ACCOUNT:-usnmqwstprodffapzy}
INGEST=${USNM_INGEST:-/srv/usnm/target/release/usnm-ingest}
QUICKWIT=${USNM_QUICKWIT_BIN:-/srv/usnm/bin/quickwit}
[ "$STEP" = ready ] || [ -x "$INGEST" ] || die "no usnm-ingest at $INGEST"
LAKE_URL=https://$LAKE.blob.core.windows.net
CURATED=${USNM_CURATED:-}
if [ "$STEP" != ready ]; then
  [ -n "$CURATED" ] || die "USNM_CURATED isn't set: give the local copy of curated (an absolute directory); releases don't read curated from the lake"
  [[ $CURATED == /* ]] || die "USNM_CURATED: the local copy of curated as an absolute directory, not \"$CURATED\""
  [ -d "$CURATED" ] || die "USNM_CURATED: no directory $CURATED"
fi
export IDENTITY_ENDPOINT=http://localhost:40342/metadata/identity/oauth2/token
export IMDS_ENDPOINT=http://localhost:40342
export RUST_LOG=${RUST_LOG:-info}
# usnm-ingest takes its state from Cosmos (--cosmos) or from a file (--state-file), never both,
# and reads both from these variables too. The steps pass --state-file and the record passes
# --cosmos, so neither call gets the other's setting from the environment.
unset USNM_COSMOS_ENDPOINT USNM_STATE_FILE
mkdir -p "$RUN"
serving() { jq -r .index_version "$RUN/reference/current.json"; }
# The version the release staged, from the pointer publish-staged copies.
staged_version() {
  local pointer=$RUN/reference/index-storage-pending.json v
  [ -s "$pointer" ] || die "no $pointer: this run directory has no finished release to publish"
  v=$(jq -r '.index_version // empty' "$pointer") || die "$pointer isn't JSON"
  [[ $v =~ ^pages-v[0-9]{8}-[0-9]+$ ]] || die "$pointer: index_version isn't pages-vYYYYMMDD-N"
  echo "$v"
}
# What the curate step leaves for seed, and for a reader: the batches it queued.
CURATE_REPORT=$RUN/curate-report.tsv
# The batch records a listing queued in state file $1, one per line: the batch with its version,
# a tab, and its status (curated only once the listed version is). seed-state's records name
# their source "seeded:<version>", and enqueue replaces that with the listing's URL.
listed_batches() {
  jq -r '.[] | select(.[0] == "batches") | .[2]
    | select((.source_url // "") | startswith("seeded:") | not)
    | (.version | tostring | if length < 2 then "0" + . else . end) as $v
    | (if .status == "curated" and .curated.version == .version then "curated" else .status end) as $status
    | "\(.batch)_ver\($v)\t\($status)"' "$1"
}
TITLES=$RUN/reference/catalog/titles.json
# A release reads a batch's record for its `curated` alone, whatever the record's status or the
# version it has queued, and leaves out a batch whose curation names a title the catalog lacks.
# held_served STATE VERSION prints the served batches a release would lose that way: each whose
# record holds a curation other than the served one that names such a title, or holds none. One
# per line, tab-separated: the batch, the batch with that curation's version, the LCCNs, and
# where the record has another version queued or failed, that version and its status.
held_served() {
  local state=$1 served=$RUN/reference/$2/batches.json
  [ -s "$TITLES" ] || die "no $TITLES: run --step mirror first"
  [ -s "$served" ] || die "no $served: run --step mirror first"
  jq -r --slurpfile titles "$TITLES" --slurpfile served "$served" '
    ($titles[0] | map(.lccn)) as $have
    | ($served[0] | map({key: .batch, value: .curated}) | from_entries) as $by
    | .[] | select(.[0] == "batches") | .[2]
    | .batch as $b | select($by | has($b))
    | $by[$b] as $s | .curated as $c
    | (($c.lccns // []) - $have) as $lacks
    | select($c == null or (($lacks | length > 0)
        and ($c.version != $s.version or (($c.lccns // []) | sort) != (($s.lccns // []) | sort))))
    | (if $c == null then "" else "_ver" + ($c.version | tostring | if length < 2 then "0" + . else . end) end) as $v
    | (if $c == null or .version != $c.version
        then "\($b)_ver\(.version | tostring | if length < 2 then "0" + . else . end)\t\(.status)"
        else "\t" end) as $pending
    | "\($b)\t\($b)\($v)\t\($lacks | join(","))\t\($pending)"' "$state" \
    || die "could not read $state, $TITLES or $served"
}
# unseeded STATE VERSION prints the served batches STATE has no record for, all of them when
# there is no such file. seed-state writes the records one at a time, so one that was stopped
# leaves the file short of them, and so does keep_served when its seed-state fails.
unseeded() {
  local state=$1 served=$RUN/reference/$2/batches.json
  [ -s "$served" ] || die "no $served: run --step mirror first"
  if [ ! -e "$state" ]; then
    jq -r '.[].batch' "$served" || die "could not read $served"
    return 0
  fi
  jq -r --slurpfile served "$served" '
    ([.[] | select(.[0] == "batches") | {key: .[2].batch, value: true}] | from_entries) as $have
    | $served[0][] | .batch | select(. as $b | $have | has($b) | not)' "$state" \
    || die "could not read $state or $served"
}
# not_curated HELD prints the versions held_served found queued or failed, each with its status.
not_curated() { awk -F '\t' '$4 != "" { print $4 "\t" $5 }' <<< "$1"; }
# keep_served STATE VERSION HELD puts each batch in HELD, held_served's lines, back on the record
# it is served from: the record is taken out of the state file and seed-state writes the served
# one again (the served files are still there: a version is curated under its own path). A
# version the record had queued or failed goes with it, and a later enqueue queues it again.
# Prints the batches: the name with the held curation's version, a tab, kept-served, a tab, the
# LCCNs.
keep_served() {
  local state=$1 version=$2 held=$3 pending
  [ -n "$held" ] || return 0
  jq --arg names "$(cut -f1 <<< "$held")" '
    ($names | split("\n")) as $names
    | map(select((.[0] == "batches" and (.[2].batch as $b | any($names[]; . == $b))) | not))' "$state" > "$state.tmp" \
    || die "could not rewrite $state"
  mv "$state.tmp" "$state" || die "could not rewrite $state"
  "$INGEST" --state-file "$state" --curated "$CURATED" --reference "$RUN/reference" \
    seed-state --from-version "$version" >&2 \
    || die "seed-state could not put the served records back in $state: run --step curate again before --step seed"
  echo "note: these served batches stay on the curation they are served from. The state file held another curation of each, which names titles the mirrored catalog lacks, and the release would leave the whole batch out (that curation's version, then the LCCNs):" >&2
  awk -F '\t' '{ print "  " $2 "\t" $3 }' <<< "$held" >&2
  pending=$(not_curated "$held")
  if [ -n "$pending" ]; then
    echo "note: these versions of them were queued or failed, so they aren't curated and a release seeded now leaves them out. A later run of --step curate queues them again:" >&2
    sed 's/^/  /' <<< "$pending" >&2
  fi
  awk -F '\t' '{ print $2 "\tkept-served\t" $3 }' <<< "$held"
}
# report_with_kept LISTED KEPT prints the report: the listed lines, less any that a kept-served
# line has the name of, then the kept-served lines.
report_with_kept() {
  awk -F '\t' 'NR == FNR { if (NF) k[$1]; next } NF && !($1 in k)' <(printf '%s\n' "$2") <(printf '%s\n' "$1")
  [ -z "$2" ] || printf '%s\n' "$2"
}
# What release and finish share: the writer's environment (the E4
# profile's tuning, infra/modules/ingestjobs.bicep, so a run here compares
# with the Azure ones), the #283 settings and the writer's data. A finish
# must have the release's: the run's build record is checked.
WRITER_ENV=(USNM_WORK_DIR="$RUN/work" USNM_WRITER_WAL_DIR="$RUN/wal"
  USNM_WRITER_HEAP=6GiB USNM_WRITER_COMMIT_SECS=120 USNM_WRITER_QUEUE=4GiB
  USNM_WRITER_INGEST=v1 QW_DISABLE_TELEMETRY=1)
# The release fails closed on the quality database's holds: the steps that build need a count
# or the opt-out, said on purpose (#1956).
HOLDS=()
case "$STEP" in
  release|finish)
    if $NO_DB_HOLDS; then
      HOLDS=(--no-db-holds)
    else
      [ -n "$EXPECT_REVOKED" ] || die "--step $STEP needs --expect-revoked N (the pages the database holds revoke), or --no-db-holds for a release meant to run without them"
      HOLDS=(--expect-revoked "$EXPECT_REVOKED")
    fi ;;
esac
SETTINGS=(--full --stage-index-storage
  --american-stories --ja-latin --ocr-local
  --partition-decade --single-text-field --page-language --split-docs "$SPLIT_DOCS"
  ${HOLDS[@]+"${HOLDS[@]}"})
# The writer: a Quickwit the step runs on DIR/qw, or a cluster that is
# running already (USNM_WRITER_CLUSTER_URL), whose nodes have DIR/qw as
# their metastore and index root. usnm-ingest reads the cluster's other
# settings from the environment; the settings of a writer it would run are
# kept from it then.
CLUSTER=${USNM_WRITER_CLUSTER_URL:-}
if [ -n "$CLUSTER" ]; then
  SETTINGS+=(--writer-cluster-url "$CLUSTER" --quickwit-index-root "file://$RUN/qw")
  WRITER_ENV=(-u USNM_QUICKWIT_BIN -u USNM_QUICKWIT_URL -u USNM_QUICKWIT_METASTORE -u USNM_INDEX_DIR
    "${WRITER_ENV[@]}")
else
  SETTINGS+=(--quickwit-bin "$QUICKWIT"
    --quickwit-metastore "file://$RUN/qw" --quickwit-index-root "file://$RUN/qw")
fi
# A release or a finish needs a writer: the binary, unless a cluster writes. A writer of its own
# opens the metastore a cluster may have written before, so that cluster must be stopped.
need_writer() {
  [ -z "$CLUSTER" ] || return 0
  [ -x "$QUICKWIT" ] || die "no quickwit at $QUICKWIT"
  cluster_stopped
}
# cluster_ids URL FILTER prints the node ids FILTER takes from the node's view of its cluster, as
# "cluster id/node id": another cluster can have a node of the same name.
cluster_ids() {
  curl -sf --noproxy '*' --connect-timeout 5 --max-time 10 "$1/api/v1/cluster" |
    jq -er ".cluster_id as \$c | [$2] | unique
      | if length > 0 and all(.[], \$c; type == \"string\") then .[] | \"\(\$c)/\(.)\" else error(\"no node ids\") end"
}
# The nodes of a cluster that writes DIR/qw, kept for the later steps, which may run without the
# settings. Added to, not replaced: a finish can be given other nodes than its release. The nodes
# usnm-ingest polls (the list, or the cluster URL without one) must be every member, whatever it
# runs: a merge on another node goes unseen, and a metastore or janitor node changes DIR/qw too.
# Compared by node id, since one node can be listed under two names. A member the cluster counts as
# dead must answer too: it may still run, cut off from the others. Each node must have DIR/qw as its
# metastore: an index created on another run's metastore builds to the end, and publish can't find it.
record_cluster() {
  [ -n "$CLUSTER" ] || return 0
  local url listed node id seen ids="" members="" missing recorded config metastore writers=""
  local -A views=()
  listed=$(tr -s ', ' '\n' <<< "${USNM_WRITER_CLUSTER_NODES:-}" | sed 's,/*$,,; /^$/d' | sort -u)
  url=$(sed 's,/*$,,' <<< "$CLUSTER")
  [ -n "$listed" ] || listed=$url
  # Before any is recorded: publish and restore couldn't read a bad one back. A bad one may hold a
  # password, so it isn't printed.
  while read -r node; do
    node_url "$node" || die "USNM_WRITER_CLUSTER_URL and each of USNM_WRITER_CLUSTER_NODES must be http://host:port, with no path or credentials"
  done <<< "$url"$'\n'"$listed"
  # Every node's view counts: one can know a member that another doesn't yet.
  while read -r node; do
    seen=$(cluster_ids "$node" '(.ready_nodes[], .live_nodes[], .dead_nodes[] | .node_id), .self_node_id') &&
      id=$(cluster_ids "$node" .self_node_id) ||
      die "the writer cluster's node $node did not list its cluster's nodes (/api/v1/cluster)"
    ids+=$id$'\n' members+=$seen$'\n' views[$node]=$seen
  done <<< "$listed"
  # The cluster URL is where the writes go: it must be one of the nodes polled.
  id=$(cluster_ids "$url" .self_node_id) ||
    die "the writer cluster at $CLUSTER did not list its nodes (/api/v1/cluster)"
  members=$(printf '%s' "$members$id"$'\n' | sort -u)
  missing=$(grep -vxFf <(printf '%s' "$ids") <<< "$members" || true)
  [ -z "$missing" ] ||
    die "USNM_WRITER_CLUSTER_NODES lacks these nodes of the writer cluster: $(paste -s -d ' ' <<< "$missing"). List every node, those that only run the metastore or the janitor too. If the cluster counts one as dead, stop it and wait until /api/v1/cluster no longer has it"
  [ "$(cut -d / -f 1 <<< "$members" | sort -u | wc -l)" -eq 1 ] ||
    die "USNM_WRITER_CLUSTER_NODES has nodes of more than one cluster ($(paste -s -d ' ' <<< "$members")): only one may write $RUN/qw"
  # Nodes that share a cluster id and never joined each other are clusters of their own.
  for node in "${!views[@]}"; do
    missing=$(grep -vxFf <(printf '%s\n' "${views[$node]}") <<< "$members" || true)
    [ -z "$missing" ] ||
      die "the writer cluster's node $node doesn't see these listed nodes: $(paste -s -d ' ' <<< "$missing"). Nodes that haven't joined one cluster (peer_seeds) can't write $RUN/qw together"
  done
  while read -r node; do
    config=$(curl -sf --noproxy '*' --connect-timeout 5 --max-time 10 "$node/api/v1/config") &&
      metastore=$(jq -er '.metastore_uri | strings | sub("#.*$"; "") | sub("/+$"; "")' <<< "$config") ||
      die "the writer cluster's node $node did not say what its metastore is (/api/v1/config)"
    # A run directory given with a slash at its end is the same one.
    # Not printed: a metastore's address can hold a password.
    [ "$(tr -s / <<< "$metastore")" = "$(tr -s / <<< "file://$RUN/qw")" ] ||
      die "the writer cluster's node $node has another metastore than file://$RUN/qw: set the cluster up for this run directory first"
    # The node's name if it runs the metastore, or nothing.
    id=$(jq -er 'if (.enabled_services | type) == "array" and (.node_id | type) == "string"
        then (if any(.enabled_services[]; . == "metastore") then .node_id else "" end)
        else error("no services") end' <<< "$config") ||
      die "the writer cluster's node $node did not say which services it runs (/api/v1/config)"
    writers+=$id$'\n'
  done <<< "$listed"
  # A file-backed metastore has one writer: two services on the same files lose each other's changes.
  # Counted by name, since one node can be listed under two addresses.
  writers=$(sed '/^$/d' <<< "$writers" | sort -u)
  [ "$(grep -c . <<< "$writers")" -eq 1 ] ||
    die "exactly one node of the writer cluster may run the metastore service, not $(paste -s -d ' ' <<< "${writers:-none}")"
  # A node an earlier step recorded is one of these, or stopped: two clusters never share DIR/qw.
  recorded=$(recorded_nodes) || die "can't read $RUN/writer-cluster, the nodes of the cluster that wrote $RUN/qw"
  while read -r node; do
    [ -n "$node" ] || continue
    ! id=$(cluster_ids "$node" .self_node_id 2>/dev/null) || ! grep -qxF -- "$id" <<< "$ids" || continue
    node_stopped "$node"
  done <<< "$recorded"
  printf '%s\n' "$url" "$listed" | sort -u >> "$RUN/writer-cluster"
  # usnm-ingest takes commas only, and polls the nodes checked here.
  export USNM_WRITER_CLUSTER_NODES
  USNM_WRITER_CLUSTER_NODES=$(paste -s -d , <<< "$listed")
}
# The recorded nodes, one a line; none without a record.
recorded_nodes() {
  [ ! -e "$RUN/writer-cluster" ] || sort -u "$RUN/writer-cluster"
}
# Publish copies DIR/qw file by file and compares it on a retry, and a writer of the step's own
# deletes the staged splits it finds, so no node may still run. Only a refused connection says a
# node is stopped: after a timeout or a failed lookup it may be running out of reach.
cluster_stopped() {
  local urls url
  urls=$(recorded_nodes) || die "can't read $RUN/writer-cluster, the nodes of the cluster that wrote $RUN/qw"
  [ -n "$urls" ] || return 0
  while read -r url; do
    node_stopped "$url"
  done <<< "$urls"
}
# http://host, http://host:port or http://[::1]:port, as usnm-ingest takes them; sets BASH_REMATCH.
node_url() {
  [[ $1 =~ ^([Hh][Tt][Tt][Pp][Ss]?)://(\[([^]]+)\]|[^]:/[@?#[:space:]]+)(:([0-9]+))?$ ]]
}
node_stopped() {
  local url=$1 host port said
  node_url "$url" || die "$RUN/writer-cluster: not a node's URL: $url. Correct or remove that line"
  host=${BASH_REMATCH[3]:-${BASH_REMATCH[2]}}
  port=${BASH_REMATCH[5]}
  [ -n "$port" ] || case "${BASH_REMATCH[1],,}" in https) port=443 ;; *) port=80 ;; esac
  if said=$(LC_ALL=C timeout 10 bash -c 'exec 3<> "/dev/tcp/$1/$2"' _ "$host" "$port" 2>&1); then
    die "the writer cluster's node $url still accepts connections: stop the cluster and keep it stopped until this step and any retry are done, since a running node can change $RUN/qw"
  fi
  [[ $said == *"Connection refused"* ]] ||
    die "can't tell whether the writer cluster's node $url is stopped (it didn't refuse a connection: ${said:-no answer in 10 s}). If you know it is stopped, remove its line from $RUN/writer-cluster"
}

case "$STEP" in
  mirror)
    [ ! -e "$RUN/reference" ] || die "$RUN/reference exists: mirror into a new run directory"
    "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      mirror-store --from "$LAKE_URL/reference" --to "$RUN/reference" --files current.json
    "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      mirror-store --from "$LAKE_URL/reference" --to "$RUN/reference" --prefixes "catalog,$(serving)"
    ;;
  curate)
    [ -z "$SAMPLE" ] || die "--sample: not with --step curate (a sample is seeded in a run directory without it)"
    [ -s "$RUN/reference/current.json" ] || die "no $RUN/reference/current.json: run --step mirror first"
    version=$(serving)
    [ -n "$version" ] && [ "$version" != null ] || die "$RUN/reference/current.json names no index_version"
    [ -s "$TITLES" ] || die "no $TITLES: run --step mirror first"
    list=()
    if [ -n "$LIST" ]; then
      [[ $LIST == https://* ]] || [ -r "$LIST" ] || die "--list: no readable file $LIST (a saved copy of LoC's batch listing, or an https URL)"
      list=(--list "$LIST")
    fi
    state=$RUN/state.json
    if $DRY_RUN; then
      state=$RUN/curate-dry-run-state.json
      trap 'rm -f "$state"' EXIT
      rm -f "$state"
      [ ! -e "$RUN/state.json" ] || cp "$RUN/state.json" "$state"
      # With a raw store usnm-ingest keeps a copy of a listing it fetches, which a dry run must not.
      unset USNM_RAW_URL
    else
      # A state file from seed alone may hold a sample, which seeding every batch here would undo.
      [ ! -e "$state" ] || [ -e "$CURATE_REPORT" ] || die "$state exists and the curate step didn't write it: curate comes before seed, in a run directory of its own (mirror into a new one)"
      pages=$CURATED
      [ ! -d "$CURATED/pages" ] || pages=$CURATED/pages
      [ -w "$pages" ] || die "USNM_CURATED: $pages isn't writable, and the curate step writes the new batches' curated files there"
      [ -e "$CURATE_REPORT" ] || : > "$CURATE_REPORT"
    fi
    ingest=("$INGEST" --state-file "$state" --curated "$CURATED" --reference "$RUN/reference")
    # The serving version's records go in first, so a batch whose newer version fails or stays
    # queued keeps the curation it is served from (enqueue keeps `curated` on a new version).
    "${ingest[@]}" seed-state --from-version "$version"
    raw=""
    [ -z "${USNM_RAW_URL:-}" ] || raw=" (or its copy could not be written to the raw store, USNM_RAW_URL)"
    "${ingest[@]}" enqueue ${list[@]+"${list[@]}"} \
      || die "the batch listing (${LIST:-LoC's own, usnm-ingest's default}) could not be read or queued from$raw, so nothing was curated: rerun the step, or give a saved copy of the listing with --list"
    new=$(listed_batches "$state")
    total=$(awk 'NF { n++ } END { print n + 0 }' <<< "$new")
    left=$(awk -F '\t' 'NF && $2 != "curated" { n++ } END { print n + 0 }' <<< "$new")
    if $DRY_RUN; then
      echo "curate (dry run): $left batches published since $version would be curated"
      [ "$left" -eq 0 ] || awk -F '\t' '$2 != "curated" { print "  " $1 }' <<< "$new"
      held=$(held_served "$state" "$version")
      if [ -n "$held" ]; then
        echo "note: the state file holds a curation the release would leave out for these served batches. The step, or seed, would put back the curation they are served from (the held curation's version, then the LCCNs the mirrored catalog lacks):" >&2
        awk -F '\t' '{ print "  " $2 "\t" $3 }' <<< "$held" >&2
      fi
      exit 0
    fi
    stopped=0
    if [ "$left" -gt 0 ]; then
      runtime=()
      [ -z "$CURATE_MAX_RUNTIME" ] || runtime=(--max-runtime-secs "$CURATE_MAX_RUNTIME")
      "${ingest[@]}" curate ${runtime[@]+"${runtime[@]}"} || stopped=$?
    fi
    # Listed first: a batch that is put back on its served record loses what it had queued, and a
    # version that is still queued or failed must count as not curated in this run.
    new=$(listed_batches "$state")
    total=$(awk 'NF { n++ } END { print n + 0 }' <<< "$new")
    left=$(awk -F '\t' 'NF && $2 != "curated" { n++ } END { print n + 0 }' <<< "$new")
    # Whatever the curation's end, and with nothing queued too (an earlier run may have been
    # stopped): no served batch is left on a curation the release would leave out.
    held=$(held_served "$state" "$version")
    kept=$(keep_served "$state" "$version" "$held")
    report_with_kept "$new" "$kept" > "$CURATE_REPORT"
    curated=$(awk -F '\t' '$2 == "curated" { n++ } END { print n + 0 }' "$CURATE_REPORT")
    nkept=$(awk 'NF { n++ } END { print n + 0 }' <<< "$kept")
    echo "curate: $total batches published since $version, $curated curated, $nkept kept on the served version"
    [ ! -s "$CURATE_REPORT" ] || sed 's/^/  /' "$CURATE_REPORT"
    waiting=$(jq -r --slurpfile titles "$TITLES" '
      ($titles[0] | map(.lccn)) as $have
      | .[] | select(.[0] == "batches") | .[2]
      | select((.source_url // "") | startswith("seeded:") | not)
      | select(.status == "curated" and .curated.version == .version)
      | ((.curated.lccns // []) - $have) as $lacks
      | select($lacks | length > 0)
      | "  \(.batch)\t\($lacks | join(","))"' "$state")
    if [ -n "$waiting" ]; then
      echo "note: curated, but the release leaves these batches out until the lake's catalog has their titles (the LCCNs the mirrored catalog lacks):" >&2
      echo "$waiting" >&2
    fi
    [ "$stopped" -eq 0 ] || die "usnm-ingest curate stopped with exit $stopped (its log says why): rerun the step to continue"
    [ "$left" -eq 0 ] || die "$left of $total new batches aren't curated (listed above, usnm-ingest's log says why): rerun the step to continue. A release seeded now leaves them out"
    ;;
  seed)
    [ -z "$SAMPLE" ] || [ ! -e "$CURATE_REPORT" ] || die "--sample: the curate step ran in $RUN, so its state holds every serving batch: seed a sample in a new run directory, without the curate step"
    if [ -e "$CURATE_REPORT" ] && [ -e "$RUN/state.json" ]; then
      # The curate step does this itself. A run of it that was stopped may not have, and its
      # report then lacks the versions the records had queued or failed.
      held=$(held_served "$RUN/state.json" "$(serving)")
      kept=$(keep_served "$RUN/state.json" "$(serving)" "$held")
      if [ -n "$kept" ]; then
        pending=$(not_curated "$held")
        report_with_kept "$(report_with_kept "$(cat "$CURATE_REPORT")" "$pending")" "$kept" > "$CURATE_REPORT.tmp"
        mv "$CURATE_REPORT.tmp" "$CURATE_REPORT"
      fi
    fi
    every=()
    [ "$SAMPLE" != 1pct ] || every=(--every 100 --offset 39)
    "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      seed-state --from-version "$(serving)" --reserve-from "$LAKE_URL/reference" "${every[@]}"
    ;;
  release)
    if [ -e "$CURATE_REPORT" ]; then
      # The curate step ran here, so the state file is to hold every serving batch (seed refuses
      # a sample after it). seed writes the records it lacks and puts back the ones held. A
      # release started without it, after a seeding or a curate step that was stopped, would
      # leave those batches out.
      missing=$(unseeded "$RUN/state.json" "$(serving)")
      if [ -n "$missing" ]; then
        n=$(awk 'END { print NR }' <<< "$missing")
        more=""
        [ "$n" -le 5 ] || more=" and more"
        die "$RUN/state.json has no record for $n of the $(jq length "$RUN/reference/$(serving)/batches.json") batches the serving version has ($(head -n 5 <<< "$missing" | paste -s -d ' ')$more): run --step seed first, which writes them"
      fi
      held=$(held_served "$RUN/state.json" "$(serving)")
      [ -z "$held" ] || die "$RUN/state.json holds a curation the release would leave out for served batches ($(cut -f2 <<< "$held" | paste -s -d ' ')): run --step seed first, which puts back the curation they are served from"
    fi
    need_writer
    [ ! -e "$RUN/reference/index-storage-pending.json" ] || die "$RUN has a staged version already"
    mkdir -p "$RUN/work" "$RUN/wal" "$RUN/qw"
    record_cluster
    env "${WRITER_ENV[@]}" USNM_MERGE_TIMEOUT_SECS="$MERGE_TIMEOUT" \
      "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      release "${SETTINGS[@]}"
    ;;
  finish)
    [ -n "$VERSION" ] || die "--step finish needs --index-version (the stopped run's)"
    need_writer
    [ -s "$RUN/release.log" ] || die "no $RUN/release.log: the finish checks itself against the run's log"
    [ ! -e "$RUN/reference/index-storage-pending.json" ] || die "$RUN has a staged version already"
    record_cluster
    env "${WRITER_ENV[@]}" \
      "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      release-finish --run "$VERSION" --release-log "$RUN/release.log" \
      --merge-timeout-secs "$FINISH_TIMEOUT" "${SETTINGS[@]}"
    ;;
  publish|restore)
    cluster_stopped
    mode=()
    if [ "$STEP" = restore ]; then
      [ -s "$RUN/reference/index-storage-pending.json" ] ||
        die "no $RUN/reference/index-storage-pending.json: restore from the run directory that built the version"
      mode=(--restore)
    fi
    dry=()
    ! $DRY_RUN || dry=(--dry-run)
    # Only a publish records the run: a restore writes nothing to Cosmos. What the record needs is
    # checked first, so a missing endpoint doesn't leave a long copy done and its run unrecorded.
    record=false
    if [ "$STEP" = publish ] && ! $DRY_RUN; then
      record=true
      [ -n "$COSMOS_ENDPOINT" ] ||
        die "--step publish records the run in Cosmos: give --cosmos-endpoint (https://<account>.documents.azure.com/) or set USNM_COSMOS_ENDPOINT"
      # The Arc identity's token goes to this host, so only a Cosmos account's will do.
      cosmos_re='^https://[a-z0-9-]+\.documents\.azure\.com(:443)?/?$'
      [[ $COSMOS_ENDPOINT =~ $cosmos_re ]] ||
        die "the Cosmos endpoint (--cosmos-endpoint or USNM_COSMOS_ENDPOINT) isn't https://<account>.documents.azure.com/"
      V=$(staged_version)
    fi
    "$INGEST" --state-file "$RUN/state.json" --curated "$CURATED" --reference "$RUN/reference" \
      publish-staged --local-index-root "$RUN/qw" \
      --to-reference "$LAKE_URL/reference" \
      --to-index "https://$INDEX_ACCOUNT.blob.core.windows.net/qw-index" \
      ${dry[@]+"${dry[@]}"} ${mode[@]+"${mode[@]}"}
    if $record; then
      # The run's record is the snapshot's index_run.json, which publish-staged wrote into the
      # local reference from the state file. import-staged-run creates the run, keeps an identical
      # published one (a rerun), replaces a failed placeholder and refuses a different published
      # run of the name. No state file, and no --current: the host's role covers index_runs
      # only, so ops/current stays the ingest job's step after the switch.
      "$INGEST" --cosmos "$COSMOS_ENDPOINT" --curated "$CURATED" --reference "$RUN/reference" \
        import-staged-run --version "$V" ||
        die "$V is copied to Azure, but its run isn't recorded in Cosmos: fix the cause and run --step publish again (it skips what is copied and keeps a run recorded already)"
    fi
    ;;
  ready)
    [ -n "$APP_URL" ] || die "--step ready needs --app-url (the app's base URL)"
    [ -n "$VERSION" ] || die "--step ready needs --index-version (the version the app should serve)"
    last="no try yet"
    for ((try = 1; try <= READY_TRIES; try++)); do
      if curl -fsS --max-time 10 -o /dev/null "$APP_URL/readyz"; then
        # In the if, a failure of either command (pipefail) is a failed fetch, not a version.
        if seen=$(curl -fsS --max-time 10 "$APP_URL/v1/meta" | jq -r '.index_version // empty'); then
          if [ "$seen" = "$VERSION" ]; then
            echo "ready: $APP_URL answers /readyz and serves $VERSION"
            exit 0
          fi
          last="/readyz passes, and /v1/meta names ${seen:-no version}"
        else
          last="/readyz passes, and /v1/meta doesn't answer in full with JSON"
        fi
      else
        last="/readyz doesn't pass"
      fi
      echo "try $try of $READY_TRIES: $last" >&2
      [ "$try" -ge "$READY_TRIES" ] || sleep "$READY_WAIT"
    done
    die "$APP_URL isn't ready on $VERSION after $READY_TRIES tries: $last"
    ;;
  prune)
    [ "${USNM_RELEASE_PRUNE:-false}" = true ] ||
      die "--step prune is off: set USNM_RELEASE_PRUNE=true once the host has the prune role (USNM_ONPREM_RELEASE_PRUNE; docs/operations/rebuild-and-index-storage.md, \"Prune from the on-prem release\")"
    { [ "$DRY_RUN" != true ] || [ "$DELETE" != true ]; } || die "--step prune: --dry-run and --delete conflict; without --delete the step is a dry run"
    [ -n "$APP_URL" ] || die "--step prune needs --app-url (the app that serves the version)"
    [ -n "$VERSION" ] || die "--step prune needs --index-version (the version the app serves)"
    [ -x "$QUICKWIT" ] || die "no quickwit at $QUICKWIT"
    command -v jq > /dev/null 2>&1 || die "--step prune needs jq"
    command -v awk > /dev/null 2>&1 || die "--step prune needs awk"
    # After a release is verified: the app answers on the version. Its own errors say why not.
    "$0" --run-dir "$RUN" --step ready --app-url "$APP_URL" --index-version "$VERSION"
    # Pipeline state is a fresh file: prune reads the serving version's run from its snapshot, and
    # the Arc identity has no grant on the Cosmos `ops` container, where the writer lock lives.
    rm -f "$RUN/prune-state.json"
    # Quickwit can't answer the Arc agent's challenge, so its Blob tokens come from
    # arc-token-shim.py on loopback, for this step only (quickwit-arc.sh points Quickwit at it).
    command -v python3 > /dev/null 2>&1 || die "--step prune needs python3 (arc-token-shim.py)"
    shim_header=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    shim_port_file="$RUN/arc-token-shim.port"
    rm -f "$shim_port_file"
    USNM_ARC_SHIM_HEADER=$shim_header python3 "$HERE/arc-token-shim.py" --port-file "$shim_port_file" &
    shim_pid=$!
    trap 'kill "$shim_pid" 2> /dev/null && wait "$shim_pid" 2> /dev/null || true' EXIT
    for _ in $(seq 50); do
      [ -s "$shim_port_file" ] || ! kill -0 "$shim_pid" 2> /dev/null && break
      sleep 0.1
    done
    shim_port=$(cat "$shim_port_file" 2> /dev/null || true)
    [[ $shim_port =~ ^[0-9]+$ ]] || die "arc-token-shim.py didn't start"
    # Prune runs its own Quickwit on the index account and refuses a writer cluster, so a
    # cluster URL left in the environment from a release is kept from it.
    prune_ingest() {
      env -u USNM_WRITER_CLUSTER_URL \
        QW_AZURE_STORAGE_ACCOUNT="$INDEX_ACCOUNT" USNM_ARC_QUICKWIT="$QUICKWIT" \
        USNM_ARC_SHIM_ENDPOINT="http://127.0.0.1:$shim_port/token" USNM_ARC_SHIM_HEADER="$shim_header" \
        "$INGEST" --state-file "$RUN/prune-state.json" \
        --curated "$CURATED" --reference "$LAKE_URL/reference" \
        prune --quickwit-bin "$HERE/quickwit-arc.sh" --quickwit-metastore azure://qw-index \
        --quickwit-index-root azure://qw-index "$@"
    }
    prune_report() { # the pretty JSON report that ends the log, from its last line that is just "{"
      awk '/^\{$/ { buf = "" } { buf = buf $0 "\n" } END { printf "%s", buf }' "$1"
    }
    prune_ingest | tee "$RUN/prune-dry-run.log"
    report=$(prune_report "$RUN/prune-dry-run.log")
    # Both versions to keep must be known, and nothing newer: a hand rollback leaves a published
    # version newer than the serving one, whose run this fresh state doesn't show. Prune also leaves
    # newer indexes alone (newer_than_serving), but a release's own prune waits for the roll-forward.
    jq -e 'type == "object" and (.kept | type) == "object" and (.dry_run | type) == "boolean"' <<< "$report" > /dev/null 2>&1 ||
      die "no prune report (a JSON object with kept and dry_run) ends $RUN/prune-dry-run.log: nothing is deleted"
    serving=$(jq -r '.kept.serving // empty' <<< "$report")
    rollback=$(jq -r '.kept.rollback // empty' <<< "$report")
    newer=$(jq -r '(.kept.newer // []) | length' <<< "$report")
    was_dry=$(jq -r '.dry_run' <<< "$report")
    [ "$was_dry" = true ] || die "the prune dry run reports dry_run=$was_dry: nothing is deleted"
    [ "$serving" = "$VERSION" ] || die "the lake serves ${serving:-no version}, not $VERSION: nothing is deleted"
    [[ $rollback =~ ^pages-v[0-9]{8}-[0-9]+$ ]] ||
      die "current.json names no rollback version (${rollback:-none}): can't identify both versions to keep, nothing is deleted"
    [ "$rollback" != "$VERSION" ] || die "the rollback is the serving version: nothing is deleted"
    [ "$newer" = 0 ] || die "$newer published version(s) are newer than $VERSION (a hand rollback?): nothing is deleted"
    echo "prune keeps $VERSION (serving) and $rollback (rollback); candidates and sizes are above"
    if [ "$DELETE" != true ]; then
      echo "dry run only: rerun with --delete to delete the candidates"
      exit 0
    fi
    # The delete run plans again and rechecks what it keeps before each delete.
    prune_ingest --delete | tee "$RUN/prune.log"
    ;;
  *) die "--step: mirror, curate, seed, release, finish, publish, restore, ready or prune" ;;
esac
