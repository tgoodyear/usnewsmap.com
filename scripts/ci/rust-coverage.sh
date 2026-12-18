#!/usr/bin/env bash
# Measure test coverage of the Rust workspace with cargo-llvm-cov.
#
# It runs the same tests as the rust job's workspace test step in
# .github/workflows/ci.yml (`cargo test --workspace --locked`), instrumented, and prints a
# per-file summary. It is for people to run; no workflow calls it.
#
#   rust-coverage.sh [--json-out PATH] [--html-out DIR] [--package NAME]...
#
# --json-out PATH   also write the full llvm-cov JSON export to PATH
# --html-out DIR    also write an HTML report to DIR
# --package NAME    measure only this crate (repeatable); the default is the whole workspace
#
# Install the tool once with:
#   rustup component add llvm-tools-preview
#   cargo install --locked cargo-llvm-cov
# Instrumented builds are large: point CARGO_TARGET_DIR at a disk with room.
set -euo pipefail

usage() { echo "usage: rust-coverage.sh [--json-out PATH] [--html-out DIR] [--package NAME]..." >&2; exit 2; }

json_out=""
html_out=""
packages=()
while [ $# -gt 0 ]; do
  case "$1" in
    --json-out) json_out=${2:-}; [ -n "$json_out" ] || usage; shift 2 ;;
    --html-out) html_out=${2:-}; [ -n "$html_out" ] || usage; shift 2 ;;
    --package) [ -n "${2:-}" ] || usage; packages+=(--package "$2"); shift 2 ;;
    -h|--help) usage ;;
    *) echo "error: unknown option $1" >&2; usage ;;
  esac
done

if ! cargo llvm-cov --version >/dev/null 2>&1; then
  echo "error: cargo-llvm-cov is not installed. Install it with:" >&2
  echo "  rustup component add llvm-tools-preview" >&2
  echo "  cargo install --locked cargo-llvm-cov" >&2
  exit 1
fi

cd "$(dirname "$0")/../.."

# Build and run the tests once, keep the profile data, then report from it.
if [ ${#packages[@]} -eq 0 ]; then
  scope=(--workspace)
else
  scope=("${packages[@]}")
fi
# `--no-report` keeps what an earlier run left, so clear the workspace's profile data and
# instrumented builds first: the report is then for the tests this run ran, and no others.
cargo llvm-cov clean --workspace
cargo llvm-cov --no-report "${scope[@]}" --locked
cargo llvm-cov report
if [ -n "$json_out" ]; then
  cargo llvm-cov report --json --output-path "$json_out"
  echo "wrote $json_out"
fi
if [ -n "$html_out" ]; then
  cargo llvm-cov report --html --output-dir "$html_out"
  echo "wrote $html_out"
fi
