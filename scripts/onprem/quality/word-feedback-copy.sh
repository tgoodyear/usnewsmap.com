#!/usr/bin/env bash
# Copies the feedback store's closed day files to a directory the word-marks loader reads (#2436).
# Runs where the store is, from usnm-quality-word-feedback-copy.timer. It only reads the store:
# each closed day is copied to a temporary name in --dest and renamed over the old copy, and a
# copy that is already the same is left alone.
#
#   word-feedback-copy.sh --store DIR --dest DIR [--now 2026-12-10T01:30:00Z]
#
# A day closes at 01:00 UTC of the next day (the API shuffles it then), so day D is copied once
# the time is past D+1 01:00 UTC. Today's file and yesterday's before 01:00 are left out.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
STORE= DEST= NOW=
while [ $# -gt 0 ]; do
  case $1 in
    --store) STORE=${2:-}; shift 2 ;;
    --dest) DEST=${2:-}; shift 2 ;;
    --now) NOW=${2:-}; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$STORE" ] && [ -n "$DEST" ] || die "--store and --dest are required"
[ -d "$STORE/days" ] || die "no days/ directory in $STORE"
[ "$(realpath "$STORE")" != "$(realpath -m "$DEST")" ] || die "--dest is the store"
now=$(date -u -d "${NOW:-now}" +%s) || die "--now: not a time"
# The last closed day: the day before (now - 1 hour), in UTC.
last=$(date -u -d "@$((now - 3600 - 86400))" +%F)
mkdir -p "$DEST"
copied=0 same=0
for f in "$STORE"/days/*.jsonl; do
  [ -e "$f" ] || continue
  day=$(basename "$f" .jsonl)
  [[ $day =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
  [[ $day > $last ]] && continue
  if cmp -s "$f" "$DEST/$day.jsonl"; then same=$((same + 1)); continue; fi
  tmp=$(mktemp "$DEST/.$day.XXXXXX")
  cp "$f" "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$DEST/$day.jsonl" || { rm -f "$tmp"; die "copy of $day failed"; }
  copied=$((copied + 1))
done
printf '{"msg":"word feedback copy","last_closed":"%s","copied":%d,"unchanged":%d}\n' "$last" "$copied" "$same"
