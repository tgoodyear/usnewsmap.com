#!/usr/bin/env bash
# Downloads the models that ocr/engines/tesseract/models.lock pins into a directory, for the
# native build (.github/workflows/boinc-ocr-native.yml, on Linux, macOS and Windows runners).
#
#   scripts/ci/fetch-tesseract-models.sh --out DIR
#
# writes DIR/tessdata/<model>.traineddata for each line of the lock. A file is kept only when its
# sha256 is the lock's, whichever address served it. A model with a second address (second_url)
# is fetched from there when the lock's address fails, so one host that is down does not fail the
# build. Runs on macOS's bash 3.2. MODELS_LOCK, SECOND_URLS and ROUND_WAIT are for the test.
set -euo pipefail

usage() { echo "usage: fetch-tesseract-models.sh --out DIR" >&2; exit 2; }
out=
while [ $# -gt 0 ]; do
  case $1 in
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2 ;;
    *) usage ;;
  esac
done
[ -n "$out" ] || usage
lock=${MODELS_LOCK:-$(cd "$(dirname "$0")/../.." && pwd)/ocr/engines/tesseract/models.lock}
rounds=3
wait=${ROUND_WAIT:-60}

# Second addresses, one "name url" a line. frak2021: its author's own server, which has the same
# file as the Zenodo record (same sha256, checked 1 January 2027).
second=${SECOND_URLS:-tessdata/frak2021.traineddata https://ub-backup.bib.uni-mannheim.de/~stweil/tesstrain/frak2021/tessdata_best/frak2021-0.905.traineddata}

second_url() { awk -v name="$1" '$1 == name { print $2 }' <<< "$second"; }

sha256() {
  if command -v sha256sum > /dev/null; then sha256sum < "$1"; else shasum -a 256 < "$1"; fi | cut -d' ' -f1
}

# One address: a few quick retries, then give up so the next address gets its turn.
fetch() { # name url sum
  local got
  if ! curl -fsSL --retry 4 --retry-all-errors --retry-delay 5 --retry-max-time 120 \
    --connect-timeout 30 --max-time 600 -o "$out/$1.part" "$2"; then
    echo "$1: $2 failed" >&2
    return 1
  fi
  got=$(sha256 "$out/$1.part")
  if [ "$got" != "$3" ]; then
    echo "$1: $2 served sha256 $got, the lock has $3" >&2
    return 1
  fi
  mv "$out/$1.part" "$out/$1"
}

fetch_any() { # name url sum
  local round other
  other=$(second_url "$1")
  for ((round = 1; round <= rounds; round++)); do
    [ "$round" -eq 1 ] || sleep "$wait"
    if fetch "$1" "$2" "$3"; then return 0; fi
    if [ -n "$other" ] && fetch "$1" "$other" "$3"; then return 0; fi
  done
  echo "$1: no address served the locked file in $rounds rounds" >&2
  return 1
}

mkdir -p "$out/tessdata"
count=0
while read -r name url sum; do
  case $name in tessdata/*) ;; *) continue ;; esac
  fetch_any "$name" "$url" "$sum" < /dev/null
  count=$((count + 1))
done < "$lock"
[ "$count" -gt 0 ] || { echo "$lock pins no model" >&2; exit 1; }
echo "$count models, each with the lock's sha256"
