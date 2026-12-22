#!/usr/bin/env bash
# Build the API and start it in the background on its baked synthetic
# fixtures (logging to api.log), then wait until it's ready.
# It also serves the site from web/dist, as the image does, once
# web-e2e.sh has built it (files are read per request). In CI the build
# was started in the background earlier; cargo waits for it here. The binary
# is read from CARGO_TARGET_DIR when set, as on the on-prem runners.
#
# A search containing "slowsearch" takes 4 s and a visitor waits 1 s, so
# the API answers 202 and the app waits for the result, as for a cold search
# on the real corpus (web/e2e/slow.spec.ts).
#
# USNM_E2E_PORT  port on 127.0.0.1 (default 8080), or `auto` for a free one.
#                With `auto` an API that finds its port taken starts again on
#                another, up to three times. Under GitHub Actions the address
#                goes to later steps as PW_BASE_URL, which web-e2e.sh reads;
#                it is also printed as the last line of output.
set -euo pipefail
cargo build --release --locked -p usnm-api
port="${USNM_E2E_PORT:-8080}"
auto_port=no
[ "$port" = auto ] && auto_port=yes
free_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}
cache="$(mktemp -d)"
for attempt in 1 2 3; do
  [ "$auto_port" = yes ] && port=$(free_port)
  url="http://127.0.0.1:${port}"
  # Anything already answering here would take the requests meant for this API.
  if curl -s --max-time 5 -o /dev/null "$url/readyz"; then
    echo "something already answers at $url"
    [ "$auto_port" = yes ] && continue
    echo "::error::port $port is taken; set USNM_E2E_PORT (\`auto\` picks a free one)"
    exit 1
  fi
  # Exercise publication to a shared response store, as in production.
  USNM_BIND="127.0.0.1:${port}" USNM_RATE_PER_MIN=0 USNM_SITE_DIR=web/dist USNM_RESPONSE_CACHE_URL="$cache" \
    RUST_LOG=info USNM_SEARCH_TIMEOUT_SECS=1 USNM_FIXTURE_SLOW_TERM=slowsearch USNM_FIXTURE_SLOW_MS=4000 \
    "${CARGO_TARGET_DIR:-target}/release/usnm-api" > api.log 2>&1 &
  pid=$!
  for _ in $(seq 1 30); do
    if curl -sf --max-time 5 -o /dev/null "$url/readyz"; then
      # Ready, and it is this run's process that answers: it is running and
      # has logged "listening", which it does only once it has bound the port.
      # Another run's API could have taken the port while this one loaded.
      if grep -q '"listening"' api.log && kill -0 "$pid" 2> /dev/null; then
        [ -z "${GITHUB_ENV:-}" ] || echo "PW_BASE_URL=$url" >> "$GITHUB_ENV"
        echo "$url"
        exit 0
      fi
    fi
    kill -0 "$pid" 2> /dev/null || break
    sleep 1
  done
  if ! kill -0 "$pid" 2> /dev/null && grep -qi 'address already in use' api.log && [ "$auto_port" = yes ]; then
    echo "the API found port $port in use (attempt $attempt)"
    cp api.log "api.port-taken-$attempt.log"
    continue
  fi
  break
done
echo "::error::the API did not become ready (see api.log)"
exit 1
