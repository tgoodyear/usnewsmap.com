#!/usr/bin/env bash
# The scheduled load of the word marks (#2436), from usnm-quality-word-feedback.timer. Reads the
# closed day files word-feedback-copy.sh keeps (read-only here) and loads with word_feedback.py
# each day whose file changed since its last load. A day given again replaces its rows, so a run
# after a failure is safe. Settings in /etc/usnm/quality-word-feedback.env: DSN, DAYS, ALTO, STATE.
#
#   word-feedback-daily.sh [--list]
#
# --list prints the days that would be loaded and loads nothing.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
LIST=
[ "${1:-}" = --list ] && LIST=1
[ -n "${DAYS:-}" ] && [ -n "${ALTO:-}" ] && [ -n "${STATE:-}" ] || die "DAYS, ALTO and STATE must be set"
[ -n "$LIST" ] || [ -n "${DSN:-}" ] || die "DSN must be set"
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$STATE"
due=()
for f in "$DAYS"/*.jsonl; do
  [ -e "$f" ] || continue
  day=$(basename "$f" .jsonl)
  [[ $day =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
  sum=$(sha256sum < "$f" | cut -d' ' -f1)
  [ "$(cat "$STATE/$day.sha256" 2>/dev/null)" = "$sum" ] || due+=("$day")
done
if [ -n "$LIST" ]; then printf '%s\n' "${due[@]}"; exit 0; fi
[ ${#due[@]} -gt 0 ] || { echo '{"msg":"word feedback: no changed day"}'; exit 0; }
for day in "${due[@]}"; do
  # The hash is taken before the load, so a file replaced during it is loaded again next run.
  sum=$(sha256sum < "$DAYS/$day.jsonl" | cut -d' ' -f1)
  python3 "$here/word_feedback.py" --days "$DAYS" --alto "$ALTO" --day "$day" --dsn "$DSN"
  echo "$sum" > "$STATE/$day.sha256"
done
