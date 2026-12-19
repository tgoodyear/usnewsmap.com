#!/usr/bin/env bash
# The fetch half of the daily page provenance run (#1956). In the batch container, as root, from
# usnm-quality-provenance-fetch.timer: runs boinc/scripts/provenance-export.py inside the BOINC
# server container (read-only, the server's own database login), over the batch container's ssh
# access to the BOINC server's host, and keeps its output in the outbox, where
# provenance-export-unpack.sh reads it. Nothing passes through a workstation.
#
#   provenance-export-fetch.sh [--script /opt/usnm-quality-feed/provenance-export.py]
#     [--dest /var/lib/usnm-quality-feed/outbox/provenance] [--boinc-host HOST] [--boinc-ct ID]
#
# --boinc-host is the ssh host that holds the BOINC server container (else SERVER_HOST);
# --boinc-ct is that container's id (else SERVER_CT). Both are required.
#
# The new file replaces export.tar.gz only after it unpacks cleanly and holds wu.tsv and av.tsv,
# so a failed run leaves yesterday's export (which provenance-export-unpack.sh then ages out).
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
SCRIPT=/opt/usnm-quality-feed/provenance-export.py
DEST=/var/lib/usnm-quality-feed/outbox/provenance
HOST=${SERVER_HOST:-} CT=${SERVER_CT:-}
while [ $# -gt 0 ]; do
  case $1 in
    --script) SCRIPT=${2:-}; shift 2 ;;
    --dest) DEST=${2:-}; shift 2 ;;
    --boinc-host) HOST=${2:-}; shift 2 ;;
    --boinc-ct) CT=${2:-}; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$HOST" ] || die "the BOINC server's host is not set: pass --boinc-host or set SERVER_HOST"
[ -n "$CT" ] || die "the BOINC server container's id is not set: pass --boinc-ct or set SERVER_CT"
[[ $CT =~ ^[0-9]+$ ]] || die "--boinc-ct: a number"
[ -r "$SCRIPT" ] || die "no export script at $SCRIPT"
install -d -m 0750 -o 0 -g 0 "$DEST"
tmp=$(mktemp "$DEST/.export.XXXXXX")
trap 'rm -f "$tmp"' EXIT
ssh -o BatchMode=yes "$HOST" "pct exec $CT -- podman exec -i usnm-boinc-server python3 - export" < "$SCRIPT" > "$tmp"
names=$(tar -tzf "$tmp")
grep -qx wu.tsv <<< "$names" && grep -qx av.tsv <<< "$names" || die "the export holds no wu.tsv or av.tsv"
chown 0:0 "$tmp"; chmod 0640 "$tmp"
mv -f "$tmp" "$DEST/export.tar.gz"
trap - EXIT
echo "BOINC export kept: $(stat -c %s "$DEST/export.tar.gz") bytes, $(grep -c '^bundles/.' <<< "$names") bundle files"
