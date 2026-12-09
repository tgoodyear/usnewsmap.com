#!/usr/bin/env bash
# Copies the feedback store's closed day files to the directory that
# usnm-quality-feedback-load.service reads (#2436). Runs where the store is, hourly, from
# usnm-quality-word-feedback-copy.timer. The day files hold browser keys, so the copy is private
# (directory 0700, files 0600, owned by --owner when given). It only reads the store:
# each closed day is copied to a temporary name in --dest and renamed over the old copy, and a
# copy that is already the same is left alone.
#
#   word-feedback-copy.sh --store DIR --dest DIR [--owner UID:GID] [--now 2026-12-10T01:30:00Z]
#
# A day closes at 01:00 UTC of the next day (the API shuffles it then), so day D is copied once
# the time is past D+1 01:00 UTC. Today's file and yesterday's before 01:00 are left out.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
STORE= DEST= NOW= OWNER=
while [ $# -gt 0 ]; do
  case $1 in
    --store) STORE=${2:-}; shift 2 ;;
    --dest) DEST=${2:-}; shift 2 ;;
    --now) NOW=${2:-}; shift 2 ;;
    --owner) OWNER=${2:-}; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$STORE" ] && [ -n "$DEST" ] || die "--store and --dest are required"
[ -d "$STORE/days" ] || die "no days/ directory in $STORE"
store=$(realpath "$STORE") dest=$(realpath -m "$DEST")
case $dest/ in "$store"/*) die "--dest is inside the store" ;; esac
now=$(date -u -d "${NOW:-now}" +%s) || die "--now: not a time"
# The last closed day: the day before (now - 1 hour), in UTC.
last=$(date -u -d "@$((now - 3600 - 86400))" +%F)
umask 077
mkdir -p "$DEST"
chmod 0700 "$DEST"
[ -z "$OWNER" ] || chown "$OWNER" "$DEST"
copied=0 same=0
for f in "$STORE"/days/*.jsonl; do
  [ -e "$f" ] || continue
  day=$(basename "$f" .jsonl)
  [[ $day =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
  [[ $day > $last ]] && continue
  # A link in the copy could point into the store, and the mode and owner below would then
  # change the store's file. Unlinking it leaves its target as it was, and a fresh copy follows.
  if [ -L "$DEST/$day.jsonl" ] || { [ -e "$DEST/$day.jsonl" ] && [ "$(stat -c %h "$DEST/$day.jsonl")" -gt 1 ]; }; then
    echo "warning: $DEST/$day.jsonl was a link; replaced with a copy" >&2
    rm -f "$DEST/$day.jsonl"
  fi
  if cmp -s "$f" "$DEST/$day.jsonl"; then
    # An earlier copy may have other modes or another owner: set them on every run.
    chmod 0600 "$DEST/$day.jsonl"
    [ -z "$OWNER" ] || chown "$OWNER" "$DEST/$day.jsonl"
    same=$((same + 1)); continue
  fi
  tmp=$(mktemp "$DEST/.$day.XXXXXX")
  cp "$f" "$tmp" && chmod 0600 "$tmp" && { [ -z "$OWNER" ] || chown "$OWNER" "$tmp"; } && mv -f "$tmp" "$DEST/$day.jsonl" || { rm -f "$tmp"; die "copy of $day failed"; }
  copied=$((copied + 1))
done
printf '{"msg":"word feedback copy","last_closed":"%s","copied":%d,"unchanged":%d}\n' "$last" "$copied" "$same"
