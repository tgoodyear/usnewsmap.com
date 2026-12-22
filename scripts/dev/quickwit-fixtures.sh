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
# QUICKWIT_BIN   path to the quickwit binary (default: quickwit on PATH)
# QUICKWIT_PORT  REST port (default 7280), or `auto` for a free one. With
#                `auto` a node that finds its port taken starts again on
#                another, up to three times, and the searcher's port may
#                differ from the writer's: read it from the printed URL.
set -euo pipefail

usage() { sed -n '2,17s/^# \{0,1\}//p' "$0" >&2; exit 2; }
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
auto_port=no
if [ "$port" = auto ]; then
  auto_port=yes
  port=$(python3 "$root/scripts/dev/free_port.py")
fi
url="http://127.0.0.1:${port}"
# In every node's id, so that a node which answers can be told from another
# run's node on the same port.
run_id="$$-${RANDOM}"

mkdir -p "$work/data" "$work/meta" "$work/indexes"

# node.yaml for one role: `writer` (default services) or `searcher`.
node_config() {
  cat <<YAML
version: 0.8
cluster_id: usnm-$1
node_id: $1-${run_id}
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

# The node this run started and has not stopped: a failed run stops it, so it
# does not keep the port.
node_pid=""
stop_node_on_failure() {
  local rc=$?
  [ "$rc" -eq 0 ] || [ -z "$node_pid" ] && return 0
  trap - EXIT INT TERM
  # The whole log: it is the only record of why a node hung.
  [ -e "$work/writer.log" ] && cat "$work/writer.log" >&2
  echo "readiness at failure: $(curl -s --max-time 5 "$url/health/readyz" || echo "no answer")" >&2
  kill "$node_pid" 2> /dev/null || true
  for _ in $(seq 1 180); do
    kill -0 "$node_pid" 2> /dev/null || break
    sleep 1
  done
  kill -KILL "$node_pid" 2> /dev/null || true
  return "$rc"
}
trap stop_node_on_failure EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# One attempt to start a node on $port. Returns 0 when it is ready, 3 when
# the port was taken (something answers there, or the node ended saying an
# address is in use), and exits on any other failure.
start_once() {
  # Anything already answering here, with an error status too, would take the
  # requests meant for this node.
  if curl -s --max-time 5 "$url/api/v1/version" > /dev/null; then
    echo "something already answers at $url" >&2
    return 3
  fi
  node_config "$1" > "$work/$1.yaml"
  "$bin" run --config "$work/$1.yaml" > "$work/$1.log" 2>&1 &
  node_pid=$!
  echo "$node_pid" > "$work/quickwit.pid"
  # The REST server may answer before the node is ready in its cluster. An
  # ingest sent in that gap may never be answered (one CI run hung this way).
  # Another run's node may have taken the port since the check above, and it
  # would answer as ready while this run's node ends. So readiness counts only
  # while this node runs and the node that answers names this run's id.
  for _ in $(seq 1 120); do
    kill -0 "$node_pid" 2> /dev/null || break
    if [ "$(curl -sf --max-time 5 "$url/health/readyz")" = true ] &&
      curl -sf --max-time 5 "$url/api/v1/cluster" | grep -q "\"$1-${run_id}\"" &&
      kill -0 "$node_pid" 2> /dev/null; then
      return 0
    fi
    sleep 1
  done
  if ! kill -0 "$node_pid" 2> /dev/null && grep -qi 'address already in use' "$work/$1.log"; then
    echo "quickwit $1 found port $port, $((port + 1)) or UDP $port in use" >&2
    node_pid=""
    return 3
  fi
  echo "quickwit $1 did not become ready" >&2
  [ "$1" = writer ] || cat "$work/$1.log" >&2
  exit 1
}

start() {
  local attempt rc
  for attempt in 1 2 3; do
    rc=0
    start_once "$1" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    if [ "$auto_port" != yes ]; then
      echo "error: port $port is taken; set QUICKWIT_PORT (\`auto\` picks a free one)" >&2
      exit 1
    fi
    [ "$attempt" -lt 3 ] || break
    # Kept for the failure output: the next attempt writes the log again.
    [ -e "$work/$1.log" ] && mv "$work/$1.log" "$work/$1.port-taken-$attempt.log"
    port=$(python3 "$root/scripts/dev/free_port.py")
    url="http://127.0.0.1:${port}"
    echo "trying port $port" >&2
  done
  echo "error: quickwit $1 found its port taken three times" >&2
  exit 1
}

stop() {
  local pid
  pid="$(cat "$work/quickwit.pid")"
  kill "$pid"
  # The writer takes 30 to 45 s to stop (it decommissions its ingester). Now
  # and then it never does (quickwit-oss/quickwit#6616 may be the same
  # hang). Every ingest is sent with commit=force, so its splits are
  # published before it answers and nothing is lost by ending the writer.
  for _ in $(seq 1 120); do
    kill -0 "$pid" 2> /dev/null || { node_pid=""; return 0; }
    sleep 1
  done
  echo "quickwit writer did not stop in 120 s; ending it. The end of its log:" >&2
  tail -n 20 "$work/writer.log" >&2
  kill -KILL "$pid" 2> /dev/null || true
  for _ in $(seq 1 30); do
    kill -0 "$pid" 2> /dev/null || { node_pid=""; return 0; }
    sleep 1
  done
  echo "quickwit writer could not be ended" >&2
  exit 1
}

start writer
for index in pages-base-fixture pages-delta-fixture-1 pages-ja-fixture congress-fixture; do
  # The Japanese pages (#139) and the Congress pages (#229) have their own
  # mappings.
  template=pages-index.yaml
  [ "$index" = pages-ja-fixture ] && template=pages-ja-index.yaml
  [ "$index" = congress-fixture ] && template=congress-index.yaml
  sed -e "s|\${INDEX_ID}|${index}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${index}|" \
    "$root/infra/quickwit/$template" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  # The main pages get `text_cg` (05 §5.5.3), and `text_as_cg` where they have
  # American Stories' `text_as` (05 §5.5.4), from the same code as a release.
  docs="$root/fixtures/data/indexes/${index}.jsonl"
  if [ "$template" = pages-index.yaml ] || [ "$template" = congress-index.yaml ]; then
    cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-core --example add_text_cg \
      < "$docs" > "$work/${index}.jsonl"
    docs="$work/${index}.jsonl"
  fi
  curl -sf --max-time 600 -XPOST "$url/api/v1/${index}/ingest?commit=force" \
    --data-binary @"$docs" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${index} rejected documents" >&2; exit 1; }
done
# The same base and delta with their common-word pairs at version 1 (05
# §5.5.3), as the indexes built before #168 have them: the parity test
# searches them with queries parsed for that version.
for index in pages-base-fixture pages-delta-fixture-1; do
  copy="${index}-cg1"
  sed -e "s|\${INDEX_ID}|${copy}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${copy}|" \
    "$root/infra/quickwit/pages-index.yaml" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-core --example add_text_cg -- --common-grams-version 1 \
    < "$root/fixtures/data/indexes/${index}.jsonl" > "$work/${copy}.jsonl"
  curl -sf --max-time 600 -XPOST "$url/api/v1/${copy}/ingest?commit=force" \
    --data-binary @"$work/${copy}.jsonl" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${copy} rejected documents" >&2; exit 1; }
done
# The same base and delta laid out by decade (05 §5.5.5): their pages moved
# over four decades (fixtures/decades.rs), the base partitioned and the
# delta tagged, as a release builds them.
for pair in pages-base-fixture:partitioned pages-delta-fixture-1:tagged; do
  index="${pair%%:*}-decades"
  layout="${pair##*:}"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example decade_fixture -- \
    --template "$layout" < "$root/infra/quickwit/pages-index.yaml" |
    sed -e "s|\${INDEX_ID}|${index}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${index}|" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example decade_fixture -- \
    --docs < "$root/fixtures/data/indexes/${pair%%:*}.jsonl" > "$work/${index}.jsonl"
  curl -sf --max-time 600 -XPOST "$url/api/v1/${index}/ingest?commit=force" \
    --data-binary @"$work/${index}.jsonl" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${index} rejected documents" >&2; exit 1; }
done
# The same base and delta with one searched field for both texts (05
# §5.5.7, #283): the mapping and the `text_all` fields as a release writes
# them.
for from in pages-base-fixture pages-delta-fixture-1; do
  index="${from}-single"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --template < "$root/infra/quickwit/pages-index.yaml" |
    sed -e "s|\${INDEX_ID}|${index}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${index}|" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --docs < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl"
  curl -sf --max-time 600 -XPOST "$url/api/v1/${index}/ingest?commit=force" \
    --data-binary @"$work/${index}.jsonl" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${index} rejected documents" >&2; exit 1; }
done
# The same base and delta with one searched field for all the texts and LoC's
# original text of the pages our OCR replaced it on (05 §5.5.7, #925): the
# layout 3 mapping, `text_loc` on those pages (fixtures/loc_original.rs),
# and `text_all` holding three texts where a page has them.
for from in pages-base-fixture pages-delta-fixture-1; do
  index="${from}-loc"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --template --loc-original < "$root/infra/quickwit/pages-index.yaml" |
    sed -e "s|\${INDEX_ID}|${index}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${index}|" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example single_field_fixture -- \
    --docs --loc-original < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl"
  curl -sf --max-time 600 -XPOST "$url/api/v1/${index}/ingest?commit=force" \
    --data-binary @"$work/${index}.jsonl" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${index} rejected documents" >&2; exit 1; }
done
# The same base and delta with page languages (05 §5.5.8, #289): the two
# fields in the mapping and on every page (fixtures/page_language.rs), as a
# release writes them.
for from in pages-base-fixture pages-delta-fixture-1; do
  index="${from}-page-language"
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example page_language_fixture -- \
    --template < "$root/infra/quickwit/pages-index.yaml" |
    sed -e "s|\${INDEX_ID}|${index}|" -e "s|\${INDEX_URI}|file://${work}/indexes/${index}|" |
    curl -sf -XPOST -H 'content-type: application/yaml' --data-binary @- \
      "$url/api/v1/indexes" > /dev/null
  cargo run -q --manifest-path "$root/Cargo.toml" -p usnm-ingest --example page_language_fixture -- \
    --docs < "$root/fixtures/data/indexes/${from}.jsonl" > "$work/${index}.jsonl"
  curl -sf --max-time 600 -XPOST "$url/api/v1/${index}/ingest?commit=force" \
    --data-binary @"$work/${index}.jsonl" |
    grep -q '"num_rejected_docs": 0' || { echo "ingest of ${index} rejected documents" >&2; exit 1; }
done
stop
start searcher
echo "$url"
