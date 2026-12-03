#!/usr/bin/env bash
# Run a command (usually `docker build`) and run it again when it failed
# because a registry rate-limited us (HTTP 429). Any other failure is
# returned at once. Base images stay pinned by digest, so a second attempt
# fetches exactly the same bytes.
#   scripts/ci/registry-retry.sh docker build -f X -t Y .
set -uo pipefail
attempts=${REGISTRY_RETRY_ATTEMPTS:-3}
delay=${REGISTRY_RETRY_DELAY:-30}
[ $# -gt 0 ] || { echo "usage: $0 COMMAND [ARG...]" >&2; exit 2; }
log=$(mktemp)
trap 'rm -f "$log"' EXIT
for ((try = 1; ; try++)); do
  "$@" 2>&1 | tee "$log"
  status=${PIPESTATUS[0]}
  [ "$status" -eq 0 ] && exit 0
  # Registries say it in words ("429 Too Many Requests", "toomanyrequests"); a bare 429
  # would also match BuildKit step timings such as "#7 0.429".
  if ! grep -qiE 'toomanyrequests|too many requests' "$log"; then
    exit "$status"
  fi
  if [ "$try" -ge "$attempts" ]; then
    echo "registry-retry: still rate-limited after $try attempts" >&2
    exit "$status"
  fi
  echo "registry-retry: rate-limited (attempt $try of $attempts); trying again in $((delay * try))s" >&2
  sleep $((delay * try))
done
