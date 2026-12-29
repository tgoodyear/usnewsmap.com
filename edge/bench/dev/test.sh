#!/usr/bin/env bash
# Runs the unit tests, then the whole site locally (dev/flow.mjs). Nothing here reads a Cloudflare login.
#   dev/test.sh [--port N] [--keep]     --port: a free one unless given. --keep leaves the site running with the test data until Ctrl-C
set -euo pipefail
PORT="" KEEP=false
while [ $# -gt 0 ]; do case "$1" in --port) PORT=$2; shift 2 ;; --keep) KEEP=true; shift ;; *) echo "unknown argument: $1" >&2; exit 2 ;; esac; done
cd "$(dirname "$0")/.."
node --test score.test.mjs
[ -n "$PORT" ] || PORT=$(node -e 'const s = require("node:net").createServer().listen(0, "127.0.0.1", () => { console.log(s.address().port); s.close(); })')
W=(npx --yes wrangler@4.154.0) STATE=$(mktemp -d) pid=""
trap '[ -z "$pid" ] || kill -- "-$pid" 2>/dev/null || true; rm -rf "$STATE"' EXIT
export WRANGLER_SEND_METRICS=false ADMIN_TOKEN
ADMIN_TOKEN=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
# GitHub is played by dev/flow.mjs on the next port.
export GITHUB_PORT=$((PORT + 1))
(umask 077; printf '%s\n' "ADMIN_TOKEN=$ADMIN_TOKEN" GITHUB_CLIENT_ID=app GITHUB_CLIENT_SECRET=app-secret "GITHUB_WEB=http://127.0.0.1:$GITHUB_PORT" "GITHUB_API=http://127.0.0.1:$GITHUB_PORT" > "$STATE/vars")
"${W[@]}" d1 execute usnm-bench --local --persist-to "$STATE/w" --file schema.sql >/dev/null
setsid "${W[@]}" dev dev/entry.mjs --var RESULTS_SECONDS:0 --var SHOW_PAGES:3 --var TRIAL_READINGS:26 --var TRIAL_BATCH:2 --local --persist-to "$STATE/w" --port "$PORT" --ip 127.0.0.1 --env-file "$STATE/vars" > "$STATE/log" 2>&1 &
pid=$!
for _ in $(seq 60); do curl -fsS -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null && break; sleep 1; done
node dev/flow.mjs --base "http://127.0.0.1:$PORT" || { tail -40 "$STATE/log" >&2; exit 1; }
if $KEEP; then echo "admin token: $ADMIN_TOKEN"; wait "$pid"; fi
