#!/usr/bin/env bash
# Installs the on-prem quality feeder (#962) from a checkout: the feeder in the batch
# container and the shipper on the batch container's host itself. Run from the operator's
# machine; it copies only this directory's code, never data. Safe to run again.
#
#   quality-feed-install.sh --campaign NAME --engine-image sha256:<worker digest>
#     --host <laptop-host> --ctid <batch-ct> --scan-server http://<scanfetch-host>:<port>
#     --server-host <onprem-host> --server-ct <onprem-ct>
#     [--chunk-pages 500] [--max-pending 8] [--workers 4]
#     [--max-unsent 300] [--max-chunks 30] [--submit-chunks 1] [--bundle-size 500] [--enable]
#     [--follow [--strata 1] [--pass-pages 2000] [--pass-batches /srv/locstats/bucket-batches.tsv]]
#
# --host is the batch container's host, --ctid the batch container on it, --scan-server the scan fetcher,
# --server-host the host that holds the BOINC server container and --server-ct that container's
# id; all five are required. The last two and --ctid are written to /etc/usnm/quality-ship.env
# as SERVER_HOST, SERVER_CT and CTID, which the shipper and the results loaders read.
#
# Before it: home-infra's scripts/host-ssh-trust.sh from the batch container's host to the host of the
# BOINC server container, and scripts/lab/batch-ct-quality.sh --mounts on the batch container's host (the curated copy at /srv/curated
# and the outbox in the container). In the container it installs python3-venv and
# postgresql-client, a venv at /opt/usnm-quality-feed/venv from requirements.txt (hashes
# required), quality_feed.py, the unit usnm-quality-feed.service and
# /etc/usnm/quality-feed.env, and usnm-quality-agree-load.{service,timer} (enabled once
# the text writer's certificate and /srv/text-agreement are there), and
# usnm-quality-refresh.{service,timer} (the page summary, every 6 hours, as the loader), and
# usnm-ocr-manifest.{service,timer} (OCR's prefetch manifests, hourly, #1055), and
# usnm-quality-locwc-load.{service,timer} (LoC's word confidence, once /srv/locstats is there), and
# word_feedback.py with usnm-quality-feedback-load.{service,timer} (readers' word marks, daily,
# once /srv/word-feedback/days is there, #2294).
# On the host it
# installs quality-ship.sh, quality_receive.py,
# usnm-quality-ship.{service,timer} and /etc/usnm/quality-ship.env, plus
# usnm-quality-results.{service,timer} to collect canonical results into the certificate-
# authenticated quality database every 15 minutes, once the batch container's loader DSN exists.
# The campaign's page list
# (/var/lib/usnm-quality-feed/<campaign>/pages.jsonl in the container, from
# quality_feed.py select) must be there before --enable starts the feeder and the timer.
# --follow runs the piggyback and the full image pass instead: usnm-quality-follow (every
# page the fetcher writes gets a unit, in fetch order, in full chunks; it deletes no scan, since
# 8 November 2026), usnm-quality-build.timer (the pass's next manifest from usnm_quality's
# ranking, --strata issues per title and decade, --pass-pages a manifest, --pass-batches the
# only batches it takes pages from, a path in the container) and the shipper.
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() { echo "error: $*" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)

CAMPAIGN="" ENGINE="" HOST="" CTID="" SCAN_SERVER="" SERVER_HOST="" SERVER_CT=""
CHUNK=500 PENDING=8 WORKERS=4 MAX_UNSENT=300 MAX_CHUNKS=30 SUBMIT_CHUNKS=1 BUNDLE=500 ENABLE=false
FOLLOW=false STRATA=1 PASS_PAGES=2000 PASS_BATCHES=""
while [ $# -gt 0 ]; do
  case $1 in
    --campaign) CAMPAIGN=${2:-}; shift 2 ;;
    --engine-image) ENGINE=${2:-}; shift 2 ;;
    --host) HOST=${2:-}; shift 2 ;;
    --ctid) CTID=${2:-}; shift 2 ;;
    --scan-server) SCAN_SERVER=${2:-}; shift 2 ;;
    --server-host) SERVER_HOST=${2:-}; shift 2 ;;
    --server-ct) SERVER_CT=${2:-}; shift 2 ;;
    --chunk-pages) CHUNK=${2:-}; shift 2 ;;
    --max-pending) PENDING=${2:-}; shift 2 ;;
    --workers) WORKERS=${2:-}; shift 2 ;;
    --max-unsent) MAX_UNSENT=${2:-}; shift 2 ;;
    --max-chunks) MAX_CHUNKS=${2:-}; shift 2 ;;
    --submit-chunks) SUBMIT_CHUNKS=${2:-}; shift 2 ;;
    --bundle-size) BUNDLE=${2:-}; shift 2 ;;
    --enable) ENABLE=true; shift ;;
    --follow) FOLLOW=true; shift ;;
    --strata) STRATA=${2:-}; shift 2 ;;
    --pass-pages) PASS_PAGES=${2:-}; shift 2 ;;
    --pass-batches) PASS_BATCHES=${2:-}; shift 2 ;;
    --keep-bytes) echo "note: --keep-bytes is ignored: the feeder deletes no scan" >&2; shift 2 ;;
    -h | --help) usage ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ $CAMPAIGN =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || die "--campaign: 1-41 of [a-z0-9-]"
[[ $ENGINE =~ ^sha256:[0-9a-f]{64}$ ]] || die "--engine-image: sha256:<64 hex>"
for required in host ctid scan-server server-host server-ct; do
  case $required in
    host) value=$HOST ;; ctid) value=$CTID ;; scan-server) value=$SCAN_SERVER ;;
    server-host) value=$SERVER_HOST ;; server-ct) value=$SERVER_CT ;;
  esac
  [ -n "$value" ] || die "--$required is required"
done
[[ $HOST =~ ^[a-z0-9][a-z0-9.-]*$ ]] || die "--host: a host name"
[[ $SERVER_HOST =~ ^[a-z0-9][a-z0-9.-]*$ ]] || die "--server-host: a host name"
[[ $SCAN_SERVER =~ ^http://[a-z0-9][a-z0-9.-]*:[0-9]+$ ]] || die "--scan-server: http://<host>:<port>"
[[ -z $PASS_BATCHES || $PASS_BATCHES =~ ^/[A-Za-z0-9._/-]+$ ]] || die "--pass-batches: an absolute path in the container"
for n in "$CTID" "$SERVER_CT" "$CHUNK" "$PENDING" "$WORKERS" "$MAX_UNSENT" "$MAX_CHUNKS" "$BUNDLE" "$STRATA" "$PASS_PAGES"; do
  [[ $n =~ ^[0-9]+$ ]] || die "numbers only: $n"
done
[[ $SUBMIT_CHUNKS =~ ^[1-9][0-9]{0,2}$ ]] || die "--submit-chunks: 1 to 999"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=15 "root@$HOST")
stage=/root/usnm-quality-feed-install

# The files, to a root-only directory on the host, then into the container.
"${SSH[@]}" "rm -rf $stage && install -d -m 700 $stage"
scp -q "$HERE/quality_feed.py" "$HERE/scan_quarantine.py" "$HERE/quality_campaign.py" "$HERE/quality_gain.py" "$HERE/requirements.txt" "$HERE/usnm-quality-feed.service" \
  "$HERE/quality-ship.sh" "$HERE/quality_receive.py" "$HERE/usnm-quality-ship.service" \
  "$HERE/quality_results.py" "$HERE/quality_results_partial.py" "$HERE/ct_exec.py" "$HERE/quality-results-pull.sh" \
  "$HERE/usnm-quality-results.service" "$HERE/usnm-quality-results.timer" \
  "$HERE/usnm-quality-inventory.service" "$HERE/usnm-quality-inventory.timer" \
  "$HERE/usnm-quality-ship.timer" "$HERE/../../../../scripts/onprem/quality/load.py" \
  "$HERE/../../../../scripts/onprem/quality/word_feedback.py" \
  "$HERE/usnm-quality-feedback-load.service" "$HERE/usnm-quality-feedback-load.timer" \
  "$HERE/usnm-quality-agree-load.service" "$HERE/usnm-quality-agree-load.timer" \
  "$HERE/usnm-quality-refresh.service" "$HERE/usnm-quality-refresh.timer" \
  "$HERE/../ocr-feed/ocr_manifest.py" "$HERE/../ocr-feed/usnm-ocr-manifest.service" \
  "$HERE/../ocr-feed/usnm-ocr-manifest.timer" "$HERE/usnm-quality-locwc-load.service" \
  "$HERE/usnm-quality-locwc-load.timer" "$HERE/usnm-quality-follow.service" \
  "$HERE/../ocr-feed/usnm-quality-build.service" "$HERE/../ocr-feed/usnm-quality-build.timer" "root@$HOST:$stage/"

"${SSH[@]}" bash -s -- "$CTID" "$stage" "$CAMPAIGN" "$SCAN_SERVER" "$CHUNK" "$PENDING" "$WORKERS" \
  "$ENGINE" "$MAX_UNSENT" "$MAX_CHUNKS" "$BUNDLE" "$ENABLE" "$FOLLOW" "$STRATA" "$PASS_PAGES" "$SERVER_HOST" "$SERVER_CT" "$SUBMIT_CHUNKS" "$PASS_BATCHES" <<'REMOTE'
set -euo pipefail
ct=$1 stage=$2 campaign=$3 scan=$4 chunk=$5 pending=$6 workers=$7 engine=$8 unsent=$9 chunks=${10} bundle=${11} enable=${12}
follow=${13} strata=${14} pass_pages=${15} server_host=${16} server_ct=${17} submit_chunks=${18} pass_batches=${19:-}  # ssh drops an empty last argument
in_ct() { pct exec "$ct" -- "$@"; }
in_ct test -d /srv/curated/pages || { echo "error: no curated copy in CT $ct: run batch-ct-quality.sh --mounts" >&2; exit 1; }
in_ct bash -c 'export DEBIAN_FRONTEND=noninteractive; apt-get install -y -q python3-venv postgresql-client > /dev/null'
in_ct install -d /opt/usnm-quality-feed /etc/usnm /var/lib/usnm-quality-feed
pct push "$ct" "$stage/requirements.txt" /opt/usnm-quality-feed/requirements.txt
pct push "$ct" "$stage/scan_quarantine.py" /opt/usnm-quality-feed/scan_quarantine.py --perms 644
pct push "$ct" "$stage/quality_feed.py" /opt/usnm-quality-feed/quality_feed.py --perms 755
pct push "$ct" "$stage/quality_campaign.py" /opt/usnm-quality-feed/quality_campaign.py --perms 755
pct push "$ct" "$stage/quality_gain.py" /opt/usnm-quality-feed/quality_gain.py --perms 755
pct push "$ct" "$stage/load.py" /opt/usnm-quality-feed/load.py --perms 755
pct push "$ct" "$stage/word_feedback.py" /opt/usnm-quality-feed/word_feedback.py --perms 755
pct push "$ct" "$stage/ocr_manifest.py" /opt/usnm-quality-feed/ocr_manifest.py --perms 755
pct push "$ct" "$stage/usnm-ocr-manifest.service" /etc/systemd/system/usnm-ocr-manifest.service
pct push "$ct" "$stage/usnm-ocr-manifest.timer" /etc/systemd/system/usnm-ocr-manifest.timer
pct push "$ct" "$stage/usnm-quality-locwc-load.service" /etc/systemd/system/usnm-quality-locwc-load.service
pct push "$ct" "$stage/usnm-quality-locwc-load.timer" /etc/systemd/system/usnm-quality-locwc-load.timer
pct push "$ct" "$stage/usnm-quality-feedback-load.service" /etc/systemd/system/usnm-quality-feedback-load.service
pct push "$ct" "$stage/usnm-quality-feedback-load.timer" /etc/systemd/system/usnm-quality-feedback-load.timer
for u in usnm-quality-follow.service usnm-quality-build.service usnm-quality-build.timer; do
  pct push "$ct" "$stage/$u" "/etc/systemd/system/$u"
done
printf 'CAMPAIGN=%s\nSCAN_SERVER=%s\n' "$campaign" "$scan" |
  in_ct sh -c 'cat > /etc/usnm/quality-follow.env'
printf 'STRATA=%s\nMAX_PAGES=%s\nSCAN_SERVER=%s\nBATCHES=%s\n' "$strata" "$pass_pages" "$scan" "$pass_batches" |
  in_ct sh -c 'cat > /etc/usnm/quality-build.env'
pct push "$ct" "$stage/usnm-quality-feed.service" /etc/systemd/system/usnm-quality-feed.service
pct push "$ct" "$stage/usnm-quality-agree-load.service" /etc/systemd/system/usnm-quality-agree-load.service
pct push "$ct" "$stage/usnm-quality-agree-load.timer" /etc/systemd/system/usnm-quality-agree-load.timer
pct push "$ct" "$stage/usnm-quality-refresh.service" /etc/systemd/system/usnm-quality-refresh.service
pct push "$ct" "$stage/usnm-quality-refresh.timer" /etc/systemd/system/usnm-quality-refresh.timer
in_ct bash -c '[ -x /opt/usnm-quality-feed/venv/bin/python ] || python3 -m venv /opt/usnm-quality-feed/venv
  /opt/usnm-quality-feed/venv/bin/pip install -q --require-hashes --no-deps --only-binary :all: -r /opt/usnm-quality-feed/requirements.txt'
printf 'CAMPAIGN=%s\nSCAN_SERVER=%s\nCHUNK_PAGES=%s\nMAX_PENDING=%s\nWORKERS=%s\n' \
  "$campaign" "$scan" "$chunk" "$pending" "$workers" | in_ct sh -c 'cat > /etc/usnm/quality-feed.env'
printf 'SCAN_SERVER=%s\nMAX_PAGES=1000\nREASONS=user,bulk\n' "$scan" | in_ct sh -c 'cat > /etc/usnm/ocr-manifest.env'
in_ct systemctl daemon-reload
# The text agreement's loader, once its certificate is there (queue-ct.sh --issue-client
# --role quality_text_writer, copied into /etc/usnm/quality-text-db/ with a dsn file).
if in_ct test -s /etc/usnm/quality-text-db/dsn && in_ct test -d /srv/text-agreement; then
  in_ct systemctl enable --now usnm-quality-agree-load.timer
fi
# LoC's word confidence, hourly, once the stats are mounted (home-infra locstats).
if in_ct test -d /srv/locstats && in_ct test -s /etc/usnm/quality-db/dsn; then
  in_ct systemctl enable usnm-quality-locwc-load.timer
  in_ct systemctl start usnm-quality-locwc-load.timer
fi
# Readers' word marks, daily, once the read-only copy of the day files is mounted (#2294).
if in_ct test -d /srv/word-feedback/days && in_ct test -s /etc/usnm/quality-db/dsn; then
  in_ct systemctl enable usnm-quality-feedback-load.timer
  in_ct systemctl start usnm-quality-feedback-load.timer
fi
# OCR's prefetch manifests, hourly (#1055).
in_ct systemctl enable usnm-ocr-manifest.timer
in_ct systemctl start usnm-ocr-manifest.timer
# The page summary's refresh, as the loader (its certificate in /etc/usnm/quality-db/).
if in_ct test -s /etc/usnm/quality-db/dsn; then
  in_ct systemctl enable usnm-quality-refresh.timer
  in_ct systemctl start usnm-quality-refresh.timer
fi

install -d /opt/usnm-quality-feed /etc/usnm
install -m 0755 "$stage/quality-ship.sh" /opt/usnm-quality-feed/quality-ship.sh
install -m 0644 "$stage/quality_receive.py" /opt/usnm-quality-feed/quality_receive.py
install -m 0644 "$stage/usnm-quality-ship.service" "$stage/usnm-quality-ship.timer" /etc/systemd/system/
install -m 0755 "$stage/quality_results.py" "$stage/quality_results_partial.py" "$stage/ct_exec.py" \
  "$stage/quality-results-pull.sh" /opt/usnm-quality-feed/
install -m 0644 "$stage/usnm-quality-results.service" "$stage/usnm-quality-results.timer" \
  "$stage/usnm-quality-inventory.service" "$stage/usnm-quality-inventory.timer" /etc/systemd/system/
printf 'CTID=%s\n' "$ct" > /etc/usnm/quality-results.env
printf 'CAMPAIGN=%s\nENGINE_IMAGE=%s\nMAX_UNSENT=%s\nMAX_CHUNKS=%s\nSUBMIT_CHUNKS=%s\nBUNDLE_SIZE=%s\nSERVER_HOST=%s\nSERVER_CT=%s\nCTID=%s\n' \
  "$campaign" "$engine" "$unsent" "$chunks" "$submit_chunks" "$bundle" "$server_host" "$server_ct" "$ct" > /etc/usnm/quality-ship.env
systemctl daemon-reload
if in_ct test -s /etc/usnm/quality-db/dsn; then
  systemctl enable --now usnm-quality-results.timer usnm-quality-inventory.timer
fi
rm -rf "$stage"
if [ "$follow" = true ]; then
  # The piggyback and the image pass: the follow feeder and the pass's manifests, with the
  # shipper; the one-list feeder stays off.
  in_ct systemctl disable --now usnm-quality-feed.service 2> /dev/null || true
  in_ct systemctl enable usnm-quality-follow.service
  in_ct systemctl restart usnm-quality-follow.service  # a running one takes the new code and settings
  in_ct systemctl enable --now usnm-quality-build.timer
  systemctl enable --now usnm-quality-ship.timer
elif [ "$enable" = true ]; then
  # One feeder at a time: the follower and the pass's manifests stop first.
  in_ct systemctl disable --now usnm-quality-follow.service usnm-quality-build.timer 2> /dev/null || true
  in_ct test -s "/var/lib/usnm-quality-feed/$campaign/pages.jsonl" ||
    { echo "error: no page list for $campaign in CT $ct" >&2; exit 1; }
  in_ct systemctl restart usnm-quality-feed.service
  systemctl enable --now usnm-quality-ship.timer
fi
echo "installed: feeder in CT $ct, shipper on $(hostname) (campaign $campaign, enabled: $enable)"
REMOTE
