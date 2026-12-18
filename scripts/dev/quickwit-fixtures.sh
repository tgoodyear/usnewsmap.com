#!/usr/bin/env bash
# Load the synthetic fixture indexes into a local Quickwit node, then serve
# them the way production does (08 §8.4.1): the writer stops and a read-only
# searcher polls the file-backed metastore. For the parity test
# (crates/usnm-search/tests/quickwit_parity.rs) and for running the API with
# USNM_BACKEND=quickwit locally.
#
#   scripts/dev/quickwit-fixtures.sh [--workdir DIR]    # prints the searcher URL
#   kill "$(cat DIR/quickwit.pid)"                  # stops it
#
# Without --workdir it works in a new temporary directory.
#
# QUICKWIT_BIN     path to the quickwit binary (default: quickwit on PATH)
# QUICKWIT_PORT    REST port (default 7280)
# FIXTURE_JOBS     how many indexes load at once, 1 to 64 (default 1)
# FIXTURE_TIMEOUT  seconds the loads and the example build may take (default 900)
set -euo pipefail

usage() { sed -n '2,16s/^# \{0,1\}//p' "$0" >&2; exit 2; }
# The positional form (`quickwit-fixtures.sh DIR`) works for one release,
# with a warning (#277).
if [ $# -eq 1 ] && [[ $1 != -* ]]; then
  echo "warning: \`scripts/dev/quickwit-fixtures.sh DIR\` is deprecated; use --workdir (#277)" >&2
  set -- --workdir "$1"
fi
work=""
while [ $# -gt 0 ]; do
  case $1 in
    --workdir) [ $# -ge 2 ] || usage; work=$2; shift 2 ;;
    -h|--help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
root="$(cd "$(dirname "$0")/../.." && pwd)"
[ -n "$work" ] || work=$(mktemp -d)
bin="${QUICKWIT_BIN:-quickwit}"
port="${QUICKWIT_PORT:-7280}"
url="http://127.0.0.1:${port}"

mkdir -p "$work/data" "$work/meta" "$work/indexes"

# node.yaml for one role: `writer` (default services) or `searcher`.
node_config() {
  cat <<YAML
version: 0.8
cluster_id: usnm-$1
node_id: $1
listen_address: 127.0.0.1
rest:
  listen_port: ${port}
data_dir: ${work}/data
default_index_root_uri: file://${work}/indexes
YAML
  if [ "$1" = searcher ]; then
    # Same shape as the sidecar in infra/modules/containerapp.bicep.
    printf 'enabled_services: [searcher, metastore]\nmetastore_uri: file://%s/meta#polling_interval=5s\n' "$work"
  else
    printf 'metastore_uri: file://%s/meta\n' "$work"
  fi
}

start() {
  # Another node already answering here would take the requests meant for
  # this one (a leftover of an earlier run, or another job on this host).
  if curl -sf --max-time 5 "$url/api/v1/version" > /dev/null; then
    echo "error: something already answers at $url; set QUICKWIT_PORT" >&2
    exit 1
  fi
  node_config "$1" > "$work/$1.yaml"
  "$bin" run --config "$work/$1.yaml" > "$work/$1.log" 2>&1 &
  node_pid=$!
  echo "$node_pid" > "$work/quickwit.pid"
  for _ in $(seq 1 60); do
    curl -sf --max-time 5 "$url/api/v1/version" > /dev/null && return 0
    # The example build is already running against the time limit while the
    # writer starts, so the limit holds here too.
    if [ "$1" = writer ] && [ "$SECONDS" -ge "$deadline" ]; then
      echo "the writer was not ready within the ${load_timeout}s time limit" >&2
      break
    fi
    sleep 1
  done
  cat "$work/$1.log" >&2
  exit 1
}

# A failed run leaves nothing behind: its node would otherwise keep the port
# (and a later job on the same host would talk to it).
pids=()
all_pids=()
build_pid=""
node_pid=""
# `stop_tree PID` ends PID's descendants, deepest first, and then PID.
stop_tree() {
  local child
  for child in $(pgrep -P "$1" 2> /dev/null); do
    stop_tree "$child"
  done
  kill "$1" 2> /dev/null || true
}
cleanup_failed() {
  local rc=$?
  [ "$rc" -eq 0 ] && return 0
  trap - EXIT INT TERM
  local p
  # The jobs are subshells: stop everything beneath them (cargo, curl, the
  # shells of a pipeline) and then them, and reap them, so nothing of this
  # run outlives it.
  for p in ${all_pids[@]+"${all_pids[@]}"} ${build_pid:+"$build_pid"}; do
    stop_tree "$p"
  done
  for p in ${all_pids[@]+"${all_pids[@]}"} ${build_pid:+"$build_pid"}; do
    wait "$p" 2> /dev/null || true
  done
  # The node takes about half a minute to stop; wait, so the port is free
  # when this script returns.
  # Only a node this run started: a quickwit.pid left in the directory by an
  # earlier run may be a searcher someone is using.
  if [ -n "$node_pid" ]; then
    p="$node_pid"
    kill "$p" 2> /dev/null || true
    for _ in $(seq 1 180); do
      kill -0 "$p" 2> /dev/null || break
      sleep 1
    done
    # A node that will not stop must still give the port back.
    kill -KILL "$p" 2> /dev/null || true
    wait "$p" 2> /dev/null || true
  fi
  return "$rc"
}
trap cleanup_failed EXIT
# An interrupt or a termination goes through the same cleanup.
trap 'exit 130' INT
trap 'exit 143' TERM

stop() {
  local pid
  pid="$(cat "$work/quickwit.pid")"
  kill "$pid"
  for _ in $(seq 1 180); do
    kill -0 "$pid" 2> /dev/null || return 0
    sleep 1
  done
  echo "quickwit writer did not stop" >&2
  tail -n 60 "$work/writer.log" >&2
  exit 1
}

# Each index below is created and loaded on its own, so several can load at once:
# a forced commit takes about five seconds whatever the size of the index
# (the indexing pipeline starts for it and flushes), and one after another
# they were most of this script's time. FIXTURE_JOBS bounds them. The default is one
# at a time: on a busy CI runner, with four at once, a node failed three ingests in one run.
max_jobs="${FIXTURE_JOBS:-1}"
# One to 64: digits only, short enough to be a number the shell can hold, and
# read as decimal ("08" is not octal, "00" is not a positive number).
case "$max_jobs" in
  "" | *[!0-9]* | ???*) max_jobs=0 ;;
  *) max_jobs=$((10#$max_jobs)) ;;
esac
if [ "$max_jobs" -lt 1 ] || [ "$max_jobs" -gt 64 ]; then
  echo "FIXTURE_JOBS must be a whole number from 1 to 64, not '${FIXTURE_JOBS:-}'" >&2
  exit 2
fi
rm -f "$work/failed"

# The loads and the example build share one time limit, counted from here: a
# job stuck on the node must fail the script with the node's log, not hang
# its caller.
load_timeout="${FIXTURE_TIMEOUT:-900}"
deadline=$((SECONDS + load_timeout))
# `timed_out PID...` says which jobs are still running and fails the script.
timed_out() {
  echo "fixture loading did not finish in ${load_timeout}s; still running: $*" >&2
  ps -o pid,etime,args -p "$(IFS=,; echo "$*")" >&2 || true
  tail -n 60 "$work/writer.log" >&2
  exit 1
}

# `spawn FUNCTION ARGS...` runs it in the background when fewer than
# $max_jobs are running; a failed one leaves $work/failed.
spawn() {
  local live p
  while :; do
    live=()
    for p in ${pids[@]+"${pids[@]}"}; do
      if kill -0 "$p" 2> /dev/null; then live+=("$p"); fi
    done
    pids=(${live[@]+"${live[@]}"})
    [ "${#pids[@]}" -lt "$max_jobs" ] && break
    [ "$SECONDS" -ge "$deadline" ] && timed_out "${pids[@]}"
    sleep 0.2
  done
  { "$@" || touch "$work/failed"; } &
  pids+=($!)
  all_pids+=($!)
}

# `create_index NAME` reads the index config on stdin.
create_index() {
  curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
    "$url/api/v1/indexes" > /dev/null || { echo "creating $1 failed" >&2; return 1; }
}

# `ingest_docs NAME FILE`: a forced commit, so the documents are searchable
# when it returns.
ingest_docs() {
  # Print the answer on a failure: a refused request (curl prints the HTTP status) and rejected
  # documents are different faults.
  local answer
  answer=$(curl -sS --fail-with-body --max-time 600 -XPOST "$url/api/v1/$1/ingest?commit=force" --data-binary @"$2") ||
    { echo "ingest of $1 failed: ${answer:0:400}" >&2; return 1; }
  grep -q '"num_rejected_docs": 0' <<< "$answer" ||
    { echo "ingest of $1 rejected documents: ${answer:0:400}" >&2; return 1; }
}

# `config_for NAME` fills NAME into the index config on stdin.
config_for() {
  sed -e "s|\${INDEX_ID}|$1|" -e "s|\${INDEX_URI}|file://${work}/indexes/$1|"
}

# The main pages, the Japanese pages (#139) and the Congress pages (#229);
# the last two have their own mappings. The main pages get `text_cg` (05
# §5.5.3), and `text_as_cg` where they have American Stories' `text_as` (05
# §5.5.4), from the same code as a release.
load_main() {
  local index=$1 template=$2 docs
  config_for "$index" < "$root/infra/quickwit/$template" | create_index "$index" || return 1
  docs="$root/fixtures/data/indexes/${index}.jsonl"
  if [ "$template" = pages-index.yaml ] || [ "$template" = congress-index.yaml ]; then
    cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-core --example add_text_cg \
      < "$docs" > "$work/${index}.jsonl" || return 1
    docs="$work/${index}.jsonl"
  fi
  ingest_docs "$index" "$docs"
}

# The same base and delta with their common-word pairs at version 1 (05
# §5.5.3), as the indexes built before #168 have them: the parity test
# searches them with queries parsed for that version.
load_cg1() {
  local index=$1 copy="$1-cg1"
  config_for "$copy" < "$root/infra/quickwit/pages-index.yaml" | create_index "$copy" || return 1
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-core --example add_text_cg -- --common-grams-version 1 \
    < "$root/fixtures/data/indexes/${index}.jsonl" > "$work/${copy}.jsonl" || return 1
  ingest_docs "$copy" "$work/${copy}.jsonl"
}

# The same base and delta laid out by decade (05 §5.5.5): their pages moved
# over four decades (fixtures/decades.rs), the base partitioned and the
# delta tagged, as a release builds them.
load_decades() {
  local from=$1 layout=$2 index="$1-decades"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example decade_fixture -- \
    --template "$layout" < "$root/infra/quickwit/pages-index.yaml" |
    config_for "$index" | create_index "$index" || return 1
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example decade_fixture -- \
    --docs < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl" || return 1
  ingest_docs "$index" "$work/${index}.jsonl"
}

# The same base and delta with one searched field for both texts (05
# §5.5.7, #283): the mapping and the `text_all` fields as a release writes
# them.
load_single() {
  local from=$1 index="$1-single"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --template < "$root/infra/quickwit/pages-index.yaml" |
    config_for "$index" | create_index "$index" || return 1
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --docs < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl" || return 1
  ingest_docs "$index" "$work/${index}.jsonl"
}

# The same base and delta with one searched field for all the texts and LoC's
# original text of the pages our OCR replaced it on (05 §5.5.7, #925): the
# layout 3 mapping, `text_loc` on those pages (fixtures/loc_original.rs),
# and `text_all` holding three texts where a page has them.
load_loc() {
  local from=$1 index="$1-loc"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --template --loc-original < "$root/infra/quickwit/pages-index.yaml" |
    config_for "$index" | create_index "$index" || return 1
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --docs --loc-original < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl" || return 1
  ingest_docs "$index" "$work/${index}.jsonl"
}

# The same base and delta with page languages (05 §5.5.8, #289): the two
# fields in the mapping and on every page (fixtures/page_language.rs), as a
# release writes them.
load_page_language() {
  local from=$1 index="$1-page-language"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example page_language_fixture -- \
    --template < "$root/infra/quickwit/pages-index.yaml" |
    config_for "$index" | create_index "$index" || return 1
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example page_language_fixture -- \
    --docs < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl" || return 1
  ingest_docs "$index" "$work/${index}.jsonl"
}

# Compile the example programs while the writer starts and the first indexes
# load; the ones that need usnm-ingest's examples wait for it (cargo's build
# lock), and it takes longer than all the loading before them.
# Its output goes to stderr: a caller that captures this script's stdout must
# not be kept waiting by the build after an early failure.
{
  cargo build -q --manifest-path "$root/Cargo.toml" -p usnm-core --example add_text_cg &&
    cargo build -q --manifest-path "$root/Cargo.toml" -p usnm-ingest \
      --example decade_fixture --example page_language_fixture --example single_field_fixture
} >&2 &
build_pid=$!

start writer
spawn load_main pages-ja-fixture pages-ja-index.yaml
spawn load_main congress-fixture congress-index.yaml
spawn load_main pages-base-fixture pages-index.yaml
spawn load_main pages-delta-fixture-1 pages-index.yaml
for index in pages-base-fixture pages-delta-fixture-1; do
  spawn load_cg1 "$index"
done
for pair in pages-base-fixture:partitioned pages-delta-fixture-1:tagged; do
  spawn load_decades "${pair%%:*}" "${pair##*:}"
done
for from in pages-base-fixture pages-delta-fixture-1; do
  spawn load_single "$from"
  spawn load_loc "$from"
  spawn load_page_language "$from"
done
# Wait for the loads and the build, up to the same time limit.
while :; do
  running=()
  for p in "${all_pids[@]}" "$build_pid"; do
    if kill -0 "$p" 2> /dev/null; then running+=("$p"); fi
  done
  [ "${#running[@]}" -eq 0 ] && break
  [ "$SECONDS" -ge "$deadline" ] && timed_out "${running[@]}"
  sleep 1
done
for pid in "${all_pids[@]}" "$build_pid"; do
  wait "$pid" || touch "$work/failed"
done
if [ -e "$work/failed" ]; then
  tail -n 100 "$work/writer.log" >&2
  exit 1
fi
stop
start searcher
echo "$url"
