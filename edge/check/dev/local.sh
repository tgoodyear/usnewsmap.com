#!/usr/bin/env bash
# Runs the check site on this machine with Cloudflare's Turnstile test keys, loads a small Serbian fixture,
# and (with --smoke) answers one word in headless Chromium. README.md, "Running the site locally".
#
#   edge/check/dev/local.sh [--port N] [--state DIR] [--font FILE] [--smoke] [--keep]
#
# --state: where the local D1 and R2 live (default: a new temporary folder, removed on exit unless --keep).
#          A folder used again keeps its answers, and each run adds two new words to it.
# --font: a TrueType font with Cyrillic, passed to dev/fixture.py. Without it the fixture looks for DejaVu Sans
#         in two usual places and stops if neither exists.
# --smoke: run dev/smoke.mjs against the local site, then stop. Without it the site stays up until Ctrl-C.
#
# Everything is local: `wrangler dev --local` simulates D1, R2 and the rate limiter, and nothing here reads
# a Cloudflare login or the production secrets. The Turnstile keys are Cloudflare's published test keys
# (an invisible widget that always passes, and a secret that accepts its dummy token), so a headless browser
# gets a session. They are never set on the deployed Worker: wrangler.jsonc holds the real site key and
# TURNSTILE_SECRET is a Worker secret (README.md, "Secrets").
set -euo pipefail
PORT=8787 STATE="" FONT="" SMOKE=false KEEP=false
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT=$2; shift 2 ;;
    --state) STATE=$2; shift 2 ;;
    --font) FONT=$2; shift 2 ;;
    --smoke) SMOKE=true; shift ;;
    --keep) KEEP=true; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "--port takes a number" >&2; exit 2; }

# A relative --font is relative to where the script was run, and the script changes directory below.
if [ -n "$FONT" ] && [ "${FONT#/}" = "$FONT" ]; then FONT=$PWD/$FONT; fi

here=$(cd "$(dirname "$0")/.." && pwd)
PY=${PYTHON:-python3}
WRANGLER=(npx --yes wrangler@4.154.0)
SITE_KEY=1x00000000000000000000BB             # test key: invisible, always passes
SECRET=1x0000000000000000000000000000000AA    # test secret: accepts the test widget's token

# The Worker is always stopped on exit. Only a temporary state folder is removed, and --keep leaves it.
TEMP=false
if [ -z "$STATE" ]; then STATE=$(mktemp -d); TEMP=true; else mkdir -p "$STATE"; fi
cleanup() {
  # wrangler runs under npx and starts workerd, so stop its whole process group, not just npx.
  if [ -n "${pid:-}" ]; then kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true; fi
  if $TEMP && ! $KEEP; then rm -rf "$STATE"; fi
}
trap cleanup EXIT
STATE=$(cd "$STATE" && pwd)
admin=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
(umask 077; printf 'TURNSTILE_SECRET=%s\nSESSION_KEY=%s\nADMIN_TOKEN=%s\n' "$SECRET" \
  "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" "$admin" > "$STATE/dev.vars")

cd "$here"
"${WRANGLER[@]}" d1 execute usnm-check --local --persist-to "$STATE/wrangler" --file schema.sql >/dev/null
SETSID=(); if command -v setsid >/dev/null; then SETSID=(setsid); fi   # its own process group, for cleanup
${SETSID[@]+"${SETSID[@]}"} "${WRANGLER[@]}" dev dev/entry.mjs --local --persist-to "$STATE/wrangler" --port "$PORT" --ip 127.0.0.1 \
  --env-file "$STATE/dev.vars" --var "TURNSTILE_SITE_KEY:$SITE_KEY" >"$STATE/wrangler.log" 2>&1 &
pid=$!
BASE=http://127.0.0.1:$PORT
for _ in $(seq 60); do curl -fsS -o /dev/null "$BASE/api/languages" 2>/dev/null && break; sleep 1; done
curl -fsS -o /dev/null "$BASE/api/languages" || { echo "the local Worker didn't start; see $STATE/wrangler.log" >&2; tail -20 "$STATE/wrangler.log" >&2; exit 1; }

# The fixture: one printed line drawn here, run through the real task builder.
FONTARGS=(); if [ -n "$FONT" ]; then FONTARGS=(--font "$FONT"); fi
"$PY" dev/fixture.py --out "$STATE/fixture" ${FONTARGS[@]+"${FONTARGS[@]}"} >/dev/null
# A set of its own for each run: with --state DIR the earlier runs' words stay, and each settles after three
# answers, so one fixed set would leave --smoke nothing to answer from its seventh run on.
SET="local-$(date -u +%Y%m%dt%H%M%S)-$$"
"$PY" tools/build_tasks.py --lines "$STATE/fixture/lines.jsonl" --images "$STATE/fixture" --lang sr --set "$SET" \
  --a-is loc --b-is tesseract --language-config languages/sr.json --out-dir "$STATE/fixture/out" >/dev/null
auth=(-H "authorization: Bearer $admin")
( cd "$STATE/fixture/out"
  find clips -type f -name '*.jpg' -print0 | while IFS= read -r -d '' f; do
    curl -fsS -X PUT "${auth[@]}" -H "content-type: image/jpeg" --data-binary "@$f" "$BASE/admin/clips/${f#clips/}" >/dev/null
  done
  curl -fsS -X PUT "${auth[@]}" -H "content-type: application/json" --data-binary @language.json "$BASE/admin/languages/sr" >/dev/null
  curl -fsS -X POST "${auth[@]}" --data-binary @tasks.jsonl "$BASE/admin/tasks"; echo )

if $SMOKE; then
  node dev/smoke.mjs "$BASE"
  if $KEEP; then echo "State kept: $STATE"; fi
else
  echo "The check site is at $BASE/sr (Ctrl-C stops it). State: $STATE"
  wait "$pid"
fi
