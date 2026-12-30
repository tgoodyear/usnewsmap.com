#!/usr/bin/env bash
# Fail on any RFC 1918 private IPv4 address (the 10/8, 172.16/12 and
# 192.168/16 blocks) written out in a tracked file: code, scripts, Bicep,
# docs, READMEs and tests alike; on a literal container or VM number; and on
# a private host name or domain. Code reads all of these from an environment
# variable or a key-value store, and prose names the machine by what it does.
# Tests use the RFC 5737 documentation ranges, or build a private address
# from its parts at run time. A standalone package pin in pip-freeze.txt is
# treated as a version, not an address.
#
#   USNM_PRIVATE_NAMES="host-a internal.example" no-private-addresses.sh [--repo DIR]
#
# --repo: the git checkout to scan (default: the one this script is in).
# USNM_PRIVATE_NAMES: the private names, separated by commas or white space.
# They can't be listed here, because this file is public: CI passes a
# repository secret. Every match prints as file and line number only, since
# the log is public too, and one line can hold several kinds. Without the variable (a fork's pull request, a local
# run) names aren't checked, and the last line says so.
# Container and VM numbers from 900 up are free for tests and examples.
# Binary files are skipped. Exits 1 listing every match.
set -euo pipefail
usage() { echo "usage: no-private-addresses.sh [--repo DIR]" >&2; exit 2; }

REPO=""
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO=${2:-}; shift 2 || usage ;;
    -h|--help) usage ;;
    *) echo "error: unknown option $1" >&2; usage ;;
  esac
done
[ -n "$REPO" ] || REPO=$(cd "$(dirname "$0")" && git rev-parse --show-toplevel)

# A dotted quad (octets 0-255) in one of the three ranges, CIDR blocks
# included, but not inside a longer run of digits and dots (a version like
# 1.10.0.0.4).
o='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
quad="10\\.$o\\.$o\\.$o|172\\.(1[6-9]|2[0-9]|3[01])\\.$o\\.$o|192\\.168\\.$o\\.$o"
pattern="(^|[^0-9.])($quad)([^0-9.]|\\.([^0-9]|$)|$)"

# git grep exits 1 for no match; anything above that (no repository, an
# unreadable file) fails the check rather than passing it unscanned.
rc=0
found=$(git -C "$REPO" grep -I -n -E "$pattern") || rc=$?
[ "$rc" -le 1 ] || { echo "error: git grep failed ($rc) in $REPO; nothing was scanned" >&2; exit 2; }
if [ -n "$found" ]; then
  # Do not suppress URLs, comments, or any other text on a matching line.
  rc=0
  found=$(printf '%s\n' "$found" | grep -Ev '(^|/)pip-freeze\.txt:[0-9]+:[A-Za-z0-9][A-Za-z0-9._-]*==[0-9]+(\.[0-9]+){3}$') || rc=$?
  [ "$rc" -le 1 ] || { echo "error: could not filter package pins ($rc)" >&2; exit 2; }
fi
bad=false
if [ -n "$found" ]; then
  echo "Private (RFC 1918) addresses in tracked files. Use an environment variable or a key-value lookup instead:"
  cut -d: -f1,2 <<< "$found"
  bad=true
fi

# A container or VM number: "CT 9xx" in prose, the number given to a Proxmox
# command, or the value of a setting, flag or key whose name ends in ct,
# ctid or vmid, quoted or not. yidj2's provenance record is a published release asset
# that package_yidj2.py verifies by sha256, so it stays as released.
number='[1-8][0-9]{2}([^0-9A-Za-z]|$)'
verbs='exec|enter|push|pull|start|stop|shutdown|reboot|reset|suspend|resume|set|config|pending|status|create|clone|restore|template|destroy|mount|unmount|migrate|resize|unlock|fstrim|fsck|df|snapshot|listsnapshot|delsnapshot|rollback|move[-_]volume|move[-_]disk|disk|guest|agent|terminal|importdisk'
q="[\"', ]+"  # between words: a space, or the quotes and comma of an argument list
setting="([0-9A-Za-z]+[_-])*([Cc][Tt]([Ii][Dd])?|[Vv][Mm][Ii][Dd])[\"', =:]+"
guests="(^|[^0-9A-Za-z])((CT|VM|LXC)[ -]?|(pct|qm)$q($verbs)$q|$setting)$number"
rc=0
found=$(git -C "$REPO" grep -I -n -E "$guests" -- . ':(exclude,top)ocr/models/yidj2/provenance.json') || rc=$?
[ "$rc" -le 1 ] || { echo "error: git grep failed ($rc) in $REPO; guest numbers were not scanned" >&2; exit 2; }
if [ -n "$found" ]; then
  echo "Container or VM numbers in tracked files. Read the number from an environment variable, or say what the machine does:"
  cut -d: -f1,2 <<< "$found"
  bad=true
fi

names=()
read -r -d '' -a names <<< "$(tr ',' ' ' <<< "${USNM_PRIVATE_NAMES:-}")" || true
if [ "${#names[@]}" -gt 0 ]; then
  patterns=""
  for name in "${names[@]}"; do
    [[ $name =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] ||
      { echo "error: USNM_PRIVATE_NAMES holds something that isn't a host name or domain" >&2; exit 2; }
    patterns+="(^|[^0-9A-Za-z])${name//./\\.}([^0-9A-Za-z]|\$)"$'\n'
  done
  rc=0
  # The patterns go in on a file descriptor, so they aren't in the process list.
  found=$(git -C "$REPO" grep -I -n -i -E -f <(printf '%s' "$patterns")) || rc=$?
  [ "$rc" -le 1 ] || { echo "error: git grep failed ($rc) in $REPO; private names were not scanned" >&2; exit 2; }
  if [ -n "$found" ]; then
    echo "Private host names or domains in tracked files (the text isn't shown, because this log is public). Read the name from an environment variable, or say what the machine does:"
    cut -d: -f1,2 <<< "$found"
    bad=true
  fi
fi
if $bad; then exit 1; fi
if [ "${#names[@]}" -gt 0 ]; then
  echo "no private addresses, guest numbers or host names"
else
  echo "no private addresses or guest numbers; host names not checked (USNM_PRIVATE_NAMES is not set)"
fi
