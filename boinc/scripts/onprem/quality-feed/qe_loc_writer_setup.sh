#!/bin/bash
# Gives the BOINC server container the quality_text_writer login that qe-text-collect writes
# quality.qe_loc_scores with. Run as root on the batch container's host, where the batch container holds the
# role's client certificate and key (/etc/usnm/quality-text-db: ca.pem, client.crt, client.key,
# dsn). They are copied node to node over the host trust the batch container's host -> the host of the BOINC
# server container into /project/qetext/writer in that container (root only, mode 600), and the
# DSN file's certificate paths are rewritten for the server container. Nothing is printed.
# Usage: qe_loc_writer_setup.sh --src-ct <batch-ct> --dst-host <onprem-host> --dst-ct <onprem-ct>
# All three are required.
set -euo pipefail
src_ct=; dst_host=; dst_ct=
while [ $# -gt 0 ]; do case "$1" in
  --src-ct) src_ct=$2; shift 2;; --dst-host) dst_host=$2; shift 2;; --dst-ct) dst_ct=$2; shift 2;;
  *) echo "unknown $1" >&2; exit 2;; esac; done
[ -n "$src_ct" ] || { echo "error: --src-ct (the batch container's id) is required" >&2; exit 2; }
[ -n "$dst_host" ] || { echo "error: --dst-host (the host of the BOINC server container) is required" >&2; exit 2; }
[ -n "$dst_ct" ] || { echo "error: --dst-ct (the BOINC server container's id) is required" >&2; exit 2; }
dest=/srv/usnm-boinc/project/qetext/writer
pct exec "$src_ct" -- tar -C /etc/usnm/quality-text-db -c . \
  | ssh -o BatchMode=yes "$dst_host" "pct exec $dst_ct -- sh -c 'mkdir -p $dest /srv/usnm-boinc/project/qetext/units && tar -x --no-same-owner -C $dest && chmod 700 $dest && chmod 600 $dest/* && sed -i \"s|/etc/usnm/quality-text-db|/project/qetext/writer|g\" $dest/dsn'"
