#!/usr/bin/env bash
# Copies the feedback store's closed day files to the directory that
# usnm-quality-feedback-load.service reads (#2436). Runs where the store is, hourly, from
# usnm-quality-word-feedback-copy.timer, as its own unprivileged user, never as root: it owns
# the copy, may only read the store, and changes no owner. The day files hold browser keys, so
# the copy is 0750 and its files 0640: the loader reads them through the directory's group and
# cannot change them. Each closed day is written to a temporary name and renamed over the old
# copy, and a copy that is already the same is left alone.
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
[ "$(id -u)" != 0 ] || die "runs as its own user, not as root"
[ -n "$STORE" ] && [ -n "$DEST" ] || die "--store and --dest are required"
[ -d "$STORE/days" ] || die "no days/ directory in $STORE"
# Real paths, so that neither the store nor a linked days/ can be reached through the copy.
store=$(realpath "$STORE") days=$(realpath "$STORE/days") dest=$(realpath -m "$DEST")
for under in "$store" "$days"; do
  case $dest/ in "$under"/*) die "--dest is inside the store" ;; esac
done
now=$(date -u -d "${NOW:-now}" +%s) || die "--now: not a time"
# The last closed day: the day before (now - 1 hour), in UTC.
last=$(date -u -d "@$((now - 3600 - 86400))" +%F)
umask 027
mkdir -p "$dest"
chmod 0750 "$dest"
copied=0 same=0
for f in "$days"/*.jsonl; do
  [ -f "$f" ] || continue
  day=$(basename "$f" .jsonl)
  [[ $day =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
  [[ $day > $last ]] && continue
  # Only this user writes the copy, so a plain file there is one it wrote. Anything else is
  # replaced: the rename below replaces a link itself, never its target.
  # A copy with another mode is written again, not changed in place.
  if [ -f "$dest/$day.jsonl" ] && [ ! -L "$dest/$day.jsonl" ] && [ "$(stat -c %a "$dest/$day.jsonl")" = 640 ] &&
    cmp -s "$f" "$dest/$day.jsonl"; then
    same=$((same + 1)); continue
  fi
  tmp=$(mktemp "$dest/.$day.XXXXXX")
  cp "$f" "$tmp" && chmod 0640 "$tmp" && mv -fT "$tmp" "$dest/$day.jsonl" || { rm -f "$tmp"; die "copy of $day failed"; }
  copied=$((copied + 1))
done
printf '{"msg":"word feedback copy","last_closed":"%s","copied":%d,"unchanged":%d}\n' "$last" "$copied" "$same"
