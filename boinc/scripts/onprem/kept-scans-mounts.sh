#!/usr/bin/env bash
# Writes KEPT_SCANS_MOUNTS for usnm-boinc-server.service: one read-only podman mount for each
# directory of kept-scans that answers (docs/boinc/apps/ocr-bundles.md, "Bundles from the
# originals"). The directories are on network mounts, and podman would wait for one that hangs, or
# refuse to start without one that is missing. So a directory that is not there or does not answer
# in time is left out: only the bundles that need it then get 503. So is one without keep/ or
# buffer/ (crates/usnm-boinc/src/kept.rs): its store is not mounted yet.
#
#   kept-scans-mounts.sh --out FILE [--conf /etc/usnm-boinc/kept-scans] [--wait-secs 10]
set -euo pipefail

CONF=/etc/usnm-boinc/kept-scans OUT="" WAIT=10
while [ $# -gt 0 ]; do
  case $1 in
    --out) OUT=${2:?}; shift 2 ;;
    --conf) CONF=${2:?}; shift 2 ;;
    --wait-secs) WAIT=${2:?}; shift 2 ;;
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$OUT" ] || { echo "--out is required" >&2; exit 2; }
[[ $WAIT =~ ^[0-9]{1,3}$ ]] || { echo "--wait-secs is a number of seconds" >&2; exit 2; }

# Nothing from an earlier start stays, whatever happens below.
rm -f "$OUT"
[ -f "$CONF" ] || exit 0

# The container's own places (onprem-step.sh has the same list as STEP_PATHS).
OWN='^/((project|handoff-state|retry-journal|scans|lake-state|bin|dev|etc|lib|lib64|proc|run|sbin|sys|usr|var/opt/azcmagent)(/.*)?|tmp|var|var/opt)?$'
answers=$(mktemp -d)
dirs=() mounts="" seen=: mounted=:
while IFS= read -r dir || [ -n "$dir" ]; do
  while [[ $dir == */ ]]; do dir=${dir%/}; done
  [ -n "$dir" ] || continue
  if [[ ! $dir =~ ^/[A-Za-z0-9._/-]{1,200}$ || $dir == *..* || $dir == *//* ||
        $dir =~ (^|/)\.(/|$) || $dir =~ $OWN ]]; then
    echo "warning: $CONF: $dir is not a directory that can be mounted; left out" >&2
    continue
  fi
  [[ $seen != *":$dir:"* ]] || continue
  seen+="$dir:"
  # Each is asked by a process of its own, which is left behind if it hangs.
  bash -c '{ [ -d "$1/keep" ] || [ -d "$1/buffer" ]; } && ls -U -- "$1" > /dev/null && real=$(readlink -f -- "$1") && echo "$real" > "$2.new" && mv "$2.new" "$2"' \
    _ "$dir" "$answers/${#dirs[@]}" < /dev/null > /dev/null 2>&1 &
  dirs+=("$dir")
done < "$CONF"

ends=$((SECONDS + 10#$WAIT))
for i in ${dirs[@]+"${!dirs[@]}"}; do
  while [ ! -f "$answers/$i" ] && [ "$SECONDS" -lt "$ends" ] && [ -n "$(jobs -r)" ]; do sleep 0.02; done
  if [ ! -f "$answers/$i" ]; then
    echo "warning: kept-scans directory ${dirs[i]} is not there, is empty or does not answer; not mounted" >&2
    continue
  fi
  real=$(< "$answers/$i")
  if [[ ! $real =~ ^/[A-Za-z0-9._/-]+$ || $real =~ $OWN ]]; then
    echo "warning: kept-scans directory ${dirs[i]} leads to a place that cannot be mounted" >&2
    continue
  fi
  # A recipe may name either, when the name in kept-scans is a link.
  for to in "$real" "${dirs[i]}"; do
    [[ $mounted != *":$to:"* ]] || continue
    mounted+="$to:"
    mounts+="${mounts:+ }-v $real:$to:ro"
  done
done
jobs -p | xargs -r kill -9 2> /dev/null || true
rm -rf "${answers:?}"
echo "KEPT_SCANS_MOUNTS=$mounts" > "$OUT.new"
mv "$OUT.new" "$OUT"
