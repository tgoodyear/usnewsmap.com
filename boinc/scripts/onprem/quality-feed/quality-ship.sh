#!/usr/bin/env bash
# Ships the quality feeder's chunks from the batch container's host to the BOINC server and submits them (#962).
# Runs on the batch container's host as root (usnm-quality-ship.service, from its timer), over the host trust
# the batch container's host -> the host of the BOINC server container (home-infra scripts/host-ssh-trust.sh).
# No usnm data leaves the LAN.
#
#   quality-ship.sh --campaign NAME --engine-image sha256:<worker digest>
#     [--outbox /var/lib/usnm-quality-feed/outbox] [--server-host HOST] [--server-ct ID]
#     (--server-host: the ssh host that holds the BOINC server container, else SERVER_HOST;
#     --server-ct: that container's id, else SERVER_CT. One of each is required)
#     [--readers loc-hist,as,ours-ndlocr,ours-paddle,ours-surya,ours-tesseract]
#     [--bundle-size 500] [--max-unsent 300] [--max-chunks 1] [--min-free-gb 40] [--what-if]
#     [--submit-chunks 1] (how many staged chunks one hold of the step lock may submit; not for
#     native Qwen)
#     [--qwen-engine-plan /project/.../plan.json --qwen-models /project/.../models]
#     [--qwen-max-ready 1000] (fresh native original replicas, not retry replicas)
#     [--max-unresolved 2000] (native units without a result yet, running ones included, at most
#     10000. Each is two replicas, so a --qwen-max-ready above 4000 needs more than the default)
#     [--qwen-subsets] (explicit frozen subset transactions; existing Temporal owner only)
#     [--min-producer-free-gb N] (with --qwen-subsets only: GiB this host's outbox keeps free)
#     [--step-window-minutes 15] (native publication only; 0, the default, is no window)
#     [--prompt-version 1] [--qwen-root NAME] (native only: the campaign root and the request
#     version chunks are staged into; the default root is --campaign, the outbox stays there)
#     [--qwen-yiddish-root NAME --yiddish-prompt-version 4] (a chunk of only Yiddish pages goes
#     here. With --prompt-version 3 or 4, a chunk that holds Yiddish and has no root to go to
#     stays READY, as does one that mixes Yiddish with anything else)
#     [--qwen-submit-binary usnm-boinc] (native only: submit every request version with this
#     binary, the image's own once it is from #1437 on. Without it, qwen_submit.py submits
#     versions 3 and 4 with its stage binary, #1449)
#     [--qwen-stage-binary PATH] (native only: qwen_submit.py's --stage-binary for every call that
#     admits pages (preflight, prepare and publish, not verify), the binary that stages and
#     checksums the models (--models-only). Without it, qwen_submit.py's
#     sibling usnm-boinc-stage. A Xiaomi-OCR-0 campaign needs one whose weights.lock lists the
#     Xiaomi files: the image's usnm-boinc from #1776 on)
#     [--qwen-crop-rule fixed-600|block-share-60] (native only: qwen stage's crop width rule,
#     #2164; the root records it. block-share-60 for 7 to 8 column papers. Needs a stage binary
#     from #2164 on)
#     [--qwen-crop-res half|full] (native only: the resolution the feed staged the page images
#     at; full with the feed's --full-res. The root records it and collectors tag every reading
#     crop_res. Needs a stage binary from the crop_res change on)
#     [--qwen-reread-half] (with --qwen-crop-res full: a re-read root, which may stage pages that
#     only half-resolution roots hold; pages any full-resolution root holds stay refused)
#     [--qwen-bundle-size N] (native only, 2 to 32: pages per native unit in --qwen-root, which
#     must be a root of its own, #1435. Never the Yiddish root. Without it, one page per unit)
#     [--qwen-page-records /project/usnmocr/qwen/pages] (with --qwen-bundle-size: staging packs
#     each page a page-v1 verdict settled as disagreed into one new bundle, #1435)
#     [--prompt-version 5 [--qwen-allow-english]] (native only: Xiaomi-OCR-0, #1776. Every job
#     is pinned to it and goes to the _x08 classes as batch 108; --qwen-allow-english lets that
#     root take English pages, the English pilot of #1867)
#     [--qwen-before-opening] (native only: submit although every plan class for the units is
#     closed. Only for a set whose range is opened straight after; needs a submit binary and a
#     qwen_submit.py that know --before-opening)
#
# For each READY chunk under <outbox>/<campaign>/, oldest first, at most --max-chunks a run:
#  1. Stops while usnm_quality has more than --max-unsent results ready to send (the public
#     server_status.php?xml=1), or while the BOINC server container's
#     project tree has less than --min-free-gb free. Native Qwen instead preflights strict
#     fresh-pair capacity plus the whole READY reservation before transfer (exit 75 defers),
#     above --min-free-gb or 50 GiB, whichever is more, on the share and on the container host's
#     thin pool. Only this host can read the pool, so each native qwen_submit.py call that admits
#     pages gets its free bytes as --pool-free-bytes.
#     Each native publish is followed by qwen_submit.py --phase verify, outside the step lock: the
#     audit of what was submitted. A file in the outbox, .qwen-verify-<root>.<request version>,
#     says that a root still needs one, and holds the campaign that owes it. It is made before each
#     publish, and a run starts with the verify of each such root, before any admission. Campaigns
#     may share a root, so a run holds the locks of its roots (.qwen-root-<root>.lock) from there
#     to its end, and defers (exit 75) while another has one. All shippers of a root share an outbox.
#     Install order: first the server host's forced-command gate (it must allow --phase verify and
#     --pool-free-bytes on qwen_submit.py, with values of more than 9 digits). Then stop whatever
#     starts this script (a timer or the Temporal worker), let a run that is going end, install
#     qwen_submit.py and this script, and start it again. Go back the same way, with both files
#     together: that qwen_submit.py no longer audits in its publish, so an older shipper would
#     remove chunks that nothing has verified. An older gate or an older qwen_submit.py refuses
#     these calls, and the chunks stay READY.
#  2. Copies the chunk into the BOINC server container's <share>/quality/<campaign>/incoming/<chunk>/ (tar over ssh).
#  3. Runs quality_receive.py there: every file against SHA256SUMS, every page's scan present
#     (so quality-stage never falls back to tile.loc.gov), then files the scans and texts.
#  4. usnm-boinc-step quality-stage with QUALITY_SCANS_DIR, then in the server container
#     `usnm-boinc quality submit --files-only`, which checks the jobs' files and copies them into
#     the download tree with no lock, then `quality submit --files-prechecked` under the step
#     lock, which makes sure nothing changed and creates the jobs. Both take only the units that
#     hold the chunk's pages (--sample), the ones its staging checks and repairs, so a damaged unit
#     of another chunk never stops it. A server image without these flags does it all in one
#     `quality submit` of the whole campaign under the lock, one chunk at a time.
#  5. quality_receive.py --after-submit frees the server's copies it no longer needs (the
#     received scans and texts, the per-page units' images), then the chunk leaves the
#     outbox, so the feeder makes the next one.
# Without --qwen-engine-plan the next chunk is copied and received (2 and 3) while this one
# stages, outside both locks, and that receive ends before this chunk's submit takes the step
# lock, so the lock is held no longer than before. A run goes on while chunks are READY, so
# the timer's interval only matters once the outbox is empty.
# With --submit-chunks N, a staged chunk waits a minute for the step lock while another is READY.
# If the lock stays held, the next chunk is staged too, and one hold then submits them all; with N
# staged, or nothing more to stage, it waits as long as ever. Staged chunks count towards
# --max-unsent, two results for each job --files-only found left to submit (it is given every
# staged chunk's sample, so a job with pages of two chunks counts once). A later chunk that
# fails to be received, staged or copied never holds back the staged ones: they are submitted
# before the run ends with that failure, also when the lock stays held and they wait for the next
# run. If a submission itself fails, the run ends with its status, all its chunks stay READY and
# the next run stages them again first.
# A step that fails leaves the chunk in the outbox for the next run; staging and submitting
# skip what is already done, and staging checks what it staged before against its hashes, so
# a chunk a crash left half-received or half-staged is received and staged again, never
# submitted half-written. Receiving always copies and checks the whole chunk again. quality-stage has its own lock on the host and never waits for
# the controller. Submitting takes the lock the controller's steps take: it waits up to 30
# minutes, then the run exits 75 with the chunk still READY and the timer tries again. It runs
# in the server container because the quality-submit bridge step then walks the whole download
# tree with the lock held, up to 8 minutes over NFS, and that tree's export fixes the owner and
# submit sets each file's mode.
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() { echo "error: $*" >&2; exit 1; }
log() { echo "quality-ship: $*" >&2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ARGS=("$@") SUBSETS=false PRODUCER_FREE=""

CAMPAIGN="" ENGINE="" OUTBOX=/var/lib/usnm-quality-feed/outbox SERVER=${SERVER_HOST:-} CT=${SERVER_CT:-}
READERS=loc-hist,as,ours-ndlocr,ours-paddle,ours-surya,ours-tesseract
BUNDLE=500 MAX_UNSENT=300 MAX_CHUNKS=1 MIN_FREE=40 WHAT_IF=false SUBMIT_CHUNKS=1
SHARE=/srv/usnm-boinc/project STEP=/usr/local/sbin/usnm-boinc-step
QWEN_PLAN="" QWEN_MODELS="" QWEN_MAX_READY=1000 MAX_UNRESOLVED=2000 STEP_WINDOW=0
PROMPT=1 QWEN_ROOT="" YIDDISH_ROOT="" YIDDISH_PROMPT=4 SUBMIT_BINARY="" STAGE_BINARY="" CROP_RULE="" CROP_RES="" REREAD="" OPENING="" QWEN_BUNDLE="" PAGE_RECORDS=""
ENGLISH=()
STATUS_URL="https://boinc.usnewsmap.com/server_status.php?xml=1"
while [ $# -gt 0 ]; do
  case $1 in
    --campaign) CAMPAIGN=${2:-}; shift 2 ;;
    --engine-image) ENGINE=${2:-}; shift 2 ;;
    --outbox) OUTBOX=${2:-}; shift 2 ;;
    --server-host) SERVER=${2:-}; shift 2 ;;
    --server-ct) CT=${2:-}; shift 2 ;;
    --readers) READERS=${2:-}; shift 2 ;;
    --bundle-size) BUNDLE=${2:-}; shift 2 ;;
    --max-unsent) MAX_UNSENT=${2:-}; shift 2 ;;
    --max-chunks) MAX_CHUNKS=${2:-}; shift 2 ;;
    --submit-chunks) SUBMIT_CHUNKS=${2:-}; shift 2 ;;
    --min-free-gb) MIN_FREE=${2:-}; shift 2 ;;
    --what-if) WHAT_IF=true; shift ;;
    --qwen-subsets) SUBSETS=true; shift ;;
    --min-producer-free-gb) # qwen_feed.py --ship-subsets reads it
      [[ ${2:-} =~ ^[1-9][0-9]*$ ]] || die "--min-producer-free-gb: a positive integer"
      PRODUCER_FREE=$2; shift 2 ;;
    --step-window-minutes) STEP_WINDOW=${2:-}; shift 2 ;;
    --qwen-engine-plan) QWEN_PLAN=${2:-}; shift 2 ;;
    --qwen-models) QWEN_MODELS=${2:-}; shift 2 ;;
    --qwen-max-ready)
      [ $# -ge 2 ] || die "--qwen-max-ready: a positive integer"
      QWEN_MAX_READY=$2; shift 2 ;;
    --max-unresolved)
      [ $# -ge 2 ] || die "--max-unresolved: 1 to 10000"
      MAX_UNRESOLVED=$2; shift 2 ;;
    --prompt-version) PROMPT=${2:-}; shift 2 ;;
    --qwen-root) QWEN_ROOT=${2:-}; shift 2 ;;
    --qwen-yiddish-root) YIDDISH_ROOT=${2:-}; shift 2 ;;
    --yiddish-prompt-version) YIDDISH_PROMPT=${2:-}; shift 2 ;;
    --qwen-submit-binary) SUBMIT_BINARY=${2:-}; shift 2 ;;
    --qwen-stage-binary) STAGE_BINARY=${2:-}; shift 2 ;;
    --qwen-crop-rule) CROP_RULE=${2:-}; shift 2 ;;
    --qwen-crop-res) CROP_RES=${2:-}; shift 2 ;;
    --qwen-reread-half) REREAD=1; shift ;;
    --qwen-bundle-size) QWEN_BUNDLE=${2:-}; shift 2 ;;
    --qwen-page-records) PAGE_RECORDS=${2:-}; shift 2 ;;
    --qwen-before-opening) OPENING=1; shift ;;
    --qwen-allow-english) ENGLISH=(--allow-english); shift ;;
    -h | --help) usage ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$SERVER" ] || die "the BOINC server's host is not set: pass --server-host or set SERVER_HOST"
[ -n "$CT" ] || die "the BOINC server container's id is not set: pass --server-ct or set SERVER_CT"
[[ $CAMPAIGN =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || die "--campaign: 1-41 of [a-z0-9-]"
[[ $ENGINE =~ ^sha256:[0-9a-f]{64}$ ]] || die "--engine-image: sha256:<64 hex>"
[[ $READERS =~ ^[a-z0-9_,-]+$ ]] || die "--readers: comma-separated reader names"
[[ $BUNDLE =~ ^[0-9]+$ && $MAX_UNSENT =~ ^[0-9]+$ && $MAX_CHUNKS =~ ^[0-9]+$ && $CT =~ ^[0-9]+$ && $MIN_FREE =~ ^[0-9]+$ ]] ||
  die "--bundle-size, --max-unsent, --max-chunks, --min-free-gb and --server-ct: numbers"
[[ $SUBMIT_CHUNKS =~ ^[1-9][0-9]{0,2}$ ]] || die "--submit-chunks: 1 to 999"
[ "$SUBMIT_CHUNKS" -eq 1 ] || [ -z "$QWEN_PLAN" ] || die "--submit-chunks: not with --qwen-engine-plan"
[[ $SERVER =~ ^[a-z0-9][a-z0-9.-]*$ ]] || die "--server-host: a host name"
[ -z "$PRODUCER_FREE" ] || $SUBSETS || die "--min-producer-free-gb: with --qwen-subsets only"
[[ $QWEN_MAX_READY =~ ^[1-9][0-9]*$ ]] || die "--qwen-max-ready: a positive integer"
[[ $MAX_UNRESOLVED =~ ^[1-9][0-9]{0,4}$ && $MAX_UNRESOLVED -le 10000 ]] || die "--max-unresolved: 1 to 10000"
[[ $STEP_WINDOW =~ ^[0-9]{1,2}$ && $((10#$STEP_WINDOW)) -lt 60 ]] || die "--step-window-minutes: 0 to 59"
STEP_WINDOW=$((10#$STEP_WINDOW))
if [ -n "$QWEN_PLAN$QWEN_MODELS" ]; then
  [[ $QWEN_PLAN =~ ^/project/[a-zA-Z0-9_./-]+$ && $QWEN_MODELS =~ ^/project/[a-zA-Z0-9_./-]+$ ]] ||
    die "--qwen-engine-plan and --qwen-models: absolute /project paths required together"
fi
[[ $PROMPT =~ ^[1-5]$ && $YIDDISH_PROMPT =~ ^[1-4]$ ]] ||
  die "--prompt-version: 1 to 5; --yiddish-prompt-version: 1 to 4"
[ ${#ENGLISH[@]} -eq 0 ] || [ "$PROMPT" = 5 ] || die "--qwen-allow-english: with --prompt-version 5 only"
QWEN_ROOT=${QWEN_ROOT:-$CAMPAIGN}
for root in "$QWEN_ROOT" "$YIDDISH_ROOT"; do
  [[ -z $root || $root =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || die "--qwen-root, --qwen-yiddish-root: 1-41 of [a-z0-9-]"
done
[[ -z $SUBMIT_BINARY || $SUBMIT_BINARY =~ ^(/[A-Za-z0-9._/-]+|[A-Za-z0-9][A-Za-z0-9._-]*)$ ]] ||
  die "--qwen-submit-binary: an absolute path or a command name"
[[ -z $STAGE_BINARY || $STAGE_BINARY =~ ^(/[A-Za-z0-9._/-]+|[A-Za-z0-9][A-Za-z0-9._-]*)$ ]] ||
  die "--qwen-stage-binary: an absolute path or a command name"
[[ -z $CROP_RULE || $CROP_RULE =~ ^(fixed-600|block-share-60)$ ]] || die "--qwen-crop-rule: fixed-600 or block-share-60"
[[ -z $CROP_RES || $CROP_RES =~ ^(half|full)$ ]] || die "--qwen-crop-res: half or full"
[ -z "$REREAD" ] || [ "$CROP_RES" = full ] || die "--qwen-reread-half: a full-resolution re-read, with --qwen-crop-res full"
[[ -z $QWEN_BUNDLE || $QWEN_BUNDLE =~ ^([2-9]|[12][0-9]|3[0-2])$ ]] || die "--qwen-bundle-size: 2 to 32"
[[ -z $PAGE_RECORDS || ( -n $QWEN_BUNDLE && $PAGE_RECORDS =~ ^/project/[a-zA-Z0-9_./-]+$ ) ]] ||
  die "--qwen-page-records: an absolute /project path, with --qwen-bundle-size"
if [ -z "$QWEN_PLAN" ] && { [ "$PROMPT" != 1 ] || [ "$QWEN_ROOT" != "$CAMPAIGN" ] || [ -n "$YIDDISH_ROOT" ] ||
  [ -n "$SUBMIT_BINARY" ] || [ -n "$STAGE_BINARY" ] || [ -n "$CROP_RULE" ] || [ -n "$CROP_RES" ] ||
  [ -n "$QWEN_BUNDLE" ] || [ -n "$OPENING" ]; }; then
  die "--prompt-version, the root flags, --qwen-before-opening, --qwen-submit-binary, --qwen-stage-binary, --qwen-crop-rule, --qwen-crop-res and --qwen-bundle-size need --qwen-engine-plan"
fi
# Another run holds the lock named $1. A subset run says so in JSON, as qwen_feed.py does: its
# caller reads a receipt from every run.
lock_held() {
  log "$1 is held by another run; deferred"
  if $SUBSETS; then
    echo '{"status": "uncertain", "phase": "ship_mutex", "publication_attempted": null, "transferred_pages": 0}'
  fi
  exit 75
}
# Takes ROOT's lock for the rest of the run, unless this run has it already.
ROOTS_HELD=" "
lock_root() {
  local fd
  [[ $ROOTS_HELD != *" $1 "* ]] || return 0
  exec {fd}>"$OUTBOX/.qwen-root-$1.lock"
  flock -n "$fd" || { exec {fd}>&-; return 1; }
  ROOTS_HELD+="$1 "
}
if [ -n "$QWEN_PLAN" ]; then
  # Migration-safe: old inline and new independent ship units cannot copy/clean one chunk concurrently.
  exec 9>"$OUTBOX/.qwen-ship-$CAMPAIGN.lock"
  flock -n 9 || lock_held "the ship lock of $CAMPAIGN"
  # Another campaign's run may publish to the same root. It must not do so between this run's look
  # at what the root owes and its own publication. No run waits for a lock, so none can deadlock.
  for root in "$QWEN_ROOT" ${YIDDISH_ROOT:+"$YIDDISH_ROOT"}; do
    lock_root "$root" || lock_held "the lock of root $root"
  done
fi
# The native floor, in GiB, for the share and the thin pool: never under the server's own default
# of 50. A reservation is counted on top of it, which free_space_for's plain --min-free-gb isn't.
NATIVE_FLOOR=$((10#$MIN_FREE > 50 ? 10#$MIN_FREE : 50))
# The same queue limits and floor go to every admission.
LIMITS=(--max-ready "$QWEN_MAX_READY" --max-unresolved "$MAX_UNRESOLVED" --min-free-gb "$NATIVE_FLOOR")
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=15 "root@$SERVER")
in_ct() {
  local quoted
  printf -v quoted '%q ' "$@"
  "${SSH[@]}" "pct exec $CT -- $quoted"
}
# A preparation runs without the step lock but holds the one that serializes staging, and a
# `podman exec` keeps running on the server after its ssh client dies. So it gets a stdin that
# says `hold` and then stays open for as long as this shipper and its ssh live: qwen_submit.py
# goes no further once that stdin closes. The subshell drops the write end, or ssh would hold its own
# stdin open.
HOLD=
prepare_on_server() {
  if [ -z "$HOLD" ]; then
    exec {HOLD}<> <(:)
    exec {HOLD_READ}< "/dev/fd/$HOLD"
  fi
  echo hold >&"$HOLD"
  (
    exec <&"$HOLD_READ" {HOLD_READ}<&- {HOLD}>&-
    in_ct podman exec -i usnm-boinc-server python3 /project/ops/qwen-feed/qwen_submit.py "$@" --phase prepare
  )
}
# The audit after a native publication: reads every submitted unit of the root, minutes over the
# share, so it takes no step lock. It writes the audit receipt only and needs no admission.
verify_on_server() {
  in_ct podman exec usnm-boinc-server python3 /project/ops/qwen-feed/qwen_submit.py "$@" --phase verify
}
# With --step-window-minutes N, native publication starts only in the first N minutes of an
# hour, which leaves the rest of the hour to the priority controller. Sets LOCK_WAIT to the
# seconds left to take the lock, so a queued step can't start after the window closes.
wait_for_step_window() {
  LOCK_WAIT=900
  [ "$STEP_WINDOW" -gt 0 ] || return 0
  local now minute second waited=false
  while now=$(date +%M:%S) && minute=$((10#${now%:*})) && second=$((10#${now#*:})) &&
    [ "$minute" -ge "$STEP_WINDOW" ]; do
    [ "$waited" = true ] || log "waiting for the next step window"
    waited=true
    sleep 30
  done
  LOCK_WAIT=$((STEP_WINDOW * 60 - minute * 60 - second))
}
# One bridge step, waiting its turn: the step that holds its lock may run for a while, and the
# priority controller's steps come every few minutes. Tries for up to 30 minutes, then defers
# to the next run (status 75) rather than waiting into the service's timeout.
run_step() {
  local i err
  err="$OUTBOX/.step-$CAMPAIGN-$$.err"
  (set -o noclobber; : > "$err") || die "step log already exists"
  for i in $(seq 60); do
    if in_ct "$STEP" --env prod --target bridge "$@" > /dev/null 2> "$err"; then
      rm -f "$err"
      return 0
    fi
    grep -q 'another bridge step is running' "$err" || { cat "$err" >&2; rm -f "$err"; return 1; }
    [ "$i" -eq 1 ] && log "the step lock is held; waiting"
    sleep 30
  done
  rm -f "$err"
  log "$2: the lock stayed held for 30 minutes; READY retained"
  return 75
}

# Copies chunk DIR into the BOINC server container's incoming/ for TARGET and runs quality_receive.py there, which
# prints the sample's path, its languages and its page count.
receive() {
  local dir=$1 target=$2 chunk inc
  chunk=$(basename "$dir")
  inc="$SHARE/quality/$target/incoming"
  # Each step returns its own failure: `receive … || stop` turns errexit off in here.
  in_ct mkdir -p "$inc" || return "$?"
  tar -C "$(dirname "$dir")" -cf - "$chunk" | in_ct tar -x --no-same-owner -C "$inc" || return "$?"
  "${SSH[@]}" pct exec "$CT" -- python3 - --campaign "$target" --chunk "$chunk" \
    < "$HERE/quality_receive.py"
}
# The oldest READY chunk after chunk $1 (after none when empty), or nothing.
next_ready() {
  local d n
  for d in "$OUTBOX/$CAMPAIGN"/c[0-9][0-9][0-9][0-9][0-9]; do
    [ -f "$d/READY" ] || continue
    n=$(basename "$d")
    [[ $n > ${1:-} ]] || continue
    echo "$n"
    return 0
  done
}
# Whether usnm_quality has room for chunk $1: unsent results, with the two per job of the chunks
# staged but not submitted yet, and the BOINC server container's free space. Status 1 is no room,
# 2 that it couldn't be read. Sets UNSENT. Native Qwen has its own checks below.
room_for() {
  UNSENT=$(curl -fsS --max-time 30 -A usnewsmap-quality-ship/1 "$STATUS_URL" |
    python3 -c '
import sys
import xml.etree.ElementTree as ET
root = ET.parse(sys.stdin).getroot()
apps = [app for app in root.findall("./database_file_states/tasks_by_app/app")
        if app.findtext("name") == "usnm_quality"]
if len(apps) != 1:
    raise SystemExit("Expected exactly one usnm_quality application in server status")
count = apps[0].findtext("unsent", "")
if not count.isascii() or not count.isdecimal():
    raise SystemExit("Invalid usnm_quality unsent count in server status")
print(count)
')
  if ! [[ $UNSENT =~ ^[0-9]+$ ]]; then
    log "error: couldn't read usnm_quality's unsent count"
    return 2
  fi
  UNSENT=$((UNSENT + 2 * STAGED_JOBS))
  if [ "$UNSENT" -gt "$MAX_UNSENT" ]; then
    log "usnm_quality has $UNSENT results unsent (over $MAX_UNSENT); $1 waits"
    return 1
  fi
  free_space_for "$1"
}
free_space_for() {
  local free
  free=$(in_ct df --output=avail -B1G "$SHARE" "$SHARE/quality" "$SHARE/usnmocr/download" |
    tail -n +2 | sort -n | head -1 | tr -d ' G')
  if ! [[ $free =~ ^[0-9]+$ ]]; then
    log "error: couldn't read CT $CT's free space"
    return 2
  fi
  if [ "$free" -lt "$MIN_FREE" ]; then
    log "CT $CT has $free GB free (under $MIN_FREE); $1 waits"
    return 1
  fi
}
# Whether the container host's thin pool keeps the floor after 64 MiB for each of $1 pages of $2.
# Sets POOL_FREE, which the next qwen_submit.py call takes as --pool-free-bytes: its admission also
# counts the held pages and the files of every unit a publication would send, which this can't see.
# Only the host can read the pool, and the step lock is taken inside the container, so this is
# never read under the lock here (qwen_shipment.py's locked_transaction does that for subsets).
POOL_FREE=""
pool_room_for() {
  local need
  POOL_FREE=$("${SSH[@]}" lvs --reportformat json --units b --nosuffix -o lv_size,data_percent pve/data |
    python3 -c 'import json,sys; p=json.load(sys.stdin)["report"][0]["lv"][0]; print(int(float(p["lv_size"])*(1-float(p["data_percent"])/100)))') ||
    die "couldn't read the thin pool's free space"
  [[ $POOL_FREE =~ ^[0-9]+$ ]] || die "couldn't read the thin pool's free space"
  need=$((NATIVE_FLOOR * 1024**3 + $1 * 64 * 1024**2))
  if [ "$POOL_FREE" -lt "$need" ]; then
    log "thin pool has $POOL_FREE bytes free, needs $need including per-page reservation; $2 waits"
    return 1
  fi
}
# Waits for the step window, then reads the pool again, as staging or another writer may have
# used it since the transfer. Fails if $1 pages of $2 no longer fit, or if the window closed
# meanwhile. The read counts against LOCK_WAIT.
ready_to_publish() {
  local start
  wait_for_step_window
  start=$SECONDS
  pool_room_for "$1" "$2" || return 1
  LOCK_WAIT=$((LOCK_WAIT - (SECONDS - start)))
  [ "$LOCK_WAIT" -gt 0 ] || { log "the step window closed; $2 waits"; return 1; }
}
# The next chunk's receive, run in the background while the current chunk stages.
AHEAD="" AHEAD_PID="" AHEAD_OUT="$OUTBOX/.receive-$CAMPAIGN-$$"
receive_ahead() {
  AHEAD=$1
  receive "$OUTBOX/$CAMPAIGN/$1" "$CAMPAIGN" > "$AHEAD_OUT" 2> "$AHEAD_OUT.err" &
  AHEAD_PID=$!
}
# Waits for the receive ahead. On failure it is forgotten: its chunk stays READY, and is
# received again in its turn.
receive_ahead_done() {
  local rc=0
  [ -n "$AHEAD_PID" ] || return 0
  wait "$AHEAD_PID" || rc=$?
  AHEAD_PID=""
  if [ -s "$AHEAD_OUT.err" ]; then cat "$AHEAD_OUT.err" >&2; fi
  rm -f "$AHEAD_OUT.err"
  if [ "$rc" -ne 0 ]; then
    log "$AHEAD: receiving ahead failed ($rc); it is received again in its turn"
    AHEAD=""
  fi
}
# A root whose owed verify failed (below) fails the run, also when the rest went well or deferred.
OWED_RC=0 OWED_FAILED=" "
finish() {
  local rc=$?
  receive_ahead_done
  rm -f "$AHEAD_OUT" "$AHEAD_OUT.err"
  [ "$OWED_RC" -eq 0 ] || { [ "$rc" -ne 0 ] && [ "$rc" -ne 75 ]; } || exit "$OWED_RC"
}
trap finish EXIT

# Every publication owes its root a verify. A file says so from before the publication until a
# verify finds the root in order with nothing unsent. While a unit is unsent the file stays: an
# earlier run's publication may still be running on the server, or waiting there for the step lock,
# and may send that unit after the verify listed the units.
# The file names every campaign that published since the last such verify, one a line.
# What remains: that publication, still waiting once the file is gone, could send units that a
# later run staged and then deferred. The root's next verify audits them.
OWED_PREFIX="$OUTBOX/.qwen-verify-"
owe_verify() {
  OWED="$OWED_PREFIX$1.$2" OWED_NEW=true
  [ ! -e "$OWED" ] || OWED_NEW=false
  grep -qxF -- "$CAMPAIGN" "$OWED" 2>/dev/null || echo "$CAMPAIGN" >> "$OWED"
  sync -- "$OWED" "$OUTBOX" # on disk before BOINC has the units, so a crash can't lose it
}
# Keeps the rest of ROOT's chunks and held pages back for this run, which then ends with CODE.
verify_failed() {
  OWED_FAILED+="$1 "
  [ "$OWED_RC" -ne 0 ] || OWED_RC=$2
}
# A publication that deferred submitted nothing, so it owes nothing. An older file stays.
owe_nothing_new() { [ "$OWED_NEW" = false ] || rm -f "$OWED"; }
# verify_root ROOT VERSION [--sample PATH]. It never returns 75: the service takes that for a run
# that only deferred.
verify_root() {
  local out rc=0
  out=$(verify_on_server --campaign "$1" --prompt-version "$2" "${@:3}") || rc=$?
  [ -z "$out" ] || echo "$out"
  [ "$rc" -ne 75 ] || rc=1
  [ "$rc" -eq 0 ] || return "$rc"
  if [[ $out =~ \"unsent_units\":\ 0[,}] ]]; then
    rm -f "$OWED_PREFIX$1.$2"
  else
    log "$1: verified, but not every unit is known to be sent; the next run verifies it again"
  fi
}
# The verifies that earlier runs owe go first, as they need no room and no step window. One that
# fails keeps its root's chunks and held pages back. The chunks of other roots still go. Of the
# roots this run doesn't ship to, it verifies only those its campaign owes (its root flags may have
# changed since), and leaves one that another run is using to the next run.
if [ "$WHAT_IF" = false ] && [ -n "$QWEN_PLAN" ]; then
  for owed in "$OWED_PREFIX"*; do
    [[ ${owed#"$OWED_PREFIX"} =~ ^([a-z0-9][a-z0-9-]{0,40})\.([1-5])$ ]] || continue
    root=${BASH_REMATCH[1]} version=${BASH_REMATCH[2]}
    if [[ $ROOTS_HELD != *" $root "* ]]; then
      { grep -qxF -- "$CAMPAIGN" "$owed" 2>/dev/null && lock_root "$root" && [ -e "$owed" ]; } || continue
    fi
    log "$root: an earlier publication has no verification yet; verifying"
    if verify_root "$root" "$version"; then
      :
    else
      rc=$?
      log "$root: verification failed ($rc); nothing ships to it, and the next run repeats it"
      log "$root: if this root is retired, check its units by hand, then delete $owed"
      verify_failed "$root" "$rc"
    fi
  done
fi
if $SUBSETS; then
  # Subset shipments publish to the same roots, so the owed verifies go first here too.
  [ "$OWED_RC" -eq 0 ] || exit "$OWED_RC"
  # qwen_feed.py goes on with the open locks, so no other run gets in between.
  exec python3 "$HERE/qwen_feed.py" --ship-subsets "${ARGS[@]}" --ship-lock-fd 9
fi

# The chunks staged in this run and not submitted yet, and the most jobs they still have to make.
STAGED=() STAGED_JOBS=0 STAGED_SAMPLES=()
# Submitted chunks (campaign/chunk) whose copies can't be freed yet: a later chunk's damaged bundle
# holds a page of theirs. They stay READY, and are tried again after each later submission.
UNFREED=()
# Checks the files of chunk $chunk's jobs and copies them into the download tree, with no lock held.
# Nothing is submitted, so a run that stops here goes on from what was copied. $1: at most so many
# jobs. Prints how many jobs the chunk and the chunks staged before it have left to submit together:
# a job can hold pages of several of them, and counts once. Those chunks' files aren't copied again.
# Status 64: the server image can't, and copies the files while it submits.
copy_files() {
  local s args=()
  for s in ${STAGED_SAMPLES[@]+"${STAGED_SAMPLES[@]}"} "$sample"; do args+=(--sample "$s"); done
  # shellcheck disable=SC2016  # expanded in the container
  in_ct podman exec usnm-boinc-server timeout --signal=TERM --kill-after=30s 30m sh -c \
    'case "$(usnm-boinc quality submit --help)" in
      *--files-only*) exec usnm-boinc quality submit "$@" --files-only ;;
      *) exit 64 ;;
    esac' sh \
    --root "/project/quality/$target" --project /project/usnmocr --max-units "$1" "${args[@]}"
}
# Submits every staged chunk in one hold of the step lock, waiting up to $1 seconds for it, then
# frees their copies and takes them out of the outbox. Status 75: the lock stayed held.
submit_staged() {
  local c freed rc=0 waiting
  [ "${#STAGED[@]}" -gt 0 ] || return 0
  # The receive ahead ends before the step lock is taken, so it never lengthens a hold, and
  # before a chunk frees its copies, so a page both chunks hold keeps its scan.
  receive_ahead_done
  log "${STAGED[*]}: submission waiting for the step lock"
  # The status page caches its counts for a minute; the controller's next tick reads the queue
  # these units joined, as after the bridge step. --help reads nothing, so asking for it here
  # costs no time and can't disagree with the image that submits. The samples' paths hold no
  # spaces (checked when the chunk was received), so they go as one argument. The count of jobs, the
  # two arguments after it, is from before the lock. It bounds an image that submits the whole
  # campaign; with the samples named, every job of theirs goes, also one staged or repaired since.
  # shellcheck disable=SC2016  # expanded in the container
  in_ct flock -w "$1" -E 75 /run/usnm-boinc-step.lock podman exec usnm-boinc-server \
    timeout --signal=TERM --kill-after=30s 30m sh -c \
    'samples=$1; shift
    case "$(usnm-boinc quality submit --help)" in
      *--files-prechecked*)
        shift 2
        for s in $samples; do set -- "$@" --sample "$s"; done
        set -- "$@" --max-units 1000000 --files-prechecked ;;
    esac
    usnm-boinc quality submit "$@" && rm -f /project/usnmocr/html/cache/f2/server_status.php_job_status' sh \
    "${STAGED_SAMPLES[*]}" --max-units "$STAGED_JOBS" \
    --root "/project/quality/$target" --project /project/usnmocr || rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  waiting=(${UNFREED[@]+"${UNFREED[@]}"} "${STAGED[@]/#/$target/}") UNFREED=()
  for c in "${waiting[@]}"; do
    rc=0
    freed=$("${SSH[@]}" pct exec "$CT" -- python3 - --campaign "${c%/*}" --chunk "${c##*/}" --after-submit \
      < "$HERE/quality_receive.py") || rc=$?
    if [ "$rc" -eq 3 ]; then
      log "${c##*/}: submitted, but a later chunk's bundle holds a page of it; READY retained until that one is submitted"
      UNFREED+=("$c")
      continue
    fi
    [ "$rc" -eq 0 ] || exit "$rc"
    c=${c##*/}
    rm -rf "${OUTBOX:?}/$CAMPAIGN/$c" || exit "$?"
    log "$c: submitted, $freed on the server, and removed from the outbox"
    shipped=$((shipped + 1))
  done
  STAGED=() STAGED_JOBS=0 STAGED_SAMPLES=()
}
# As submit_staged, with the long wait; ends the run if it can't submit. $1: the status to end with
# when the lock stayed held, else 75.
submit_or_exit() {
  local rc=0
  submit_staged 1800 || rc=$?
  if [ "$rc" -eq 75 ]; then
    log "${STAGED[*]}: the lock stayed held for 30 minutes; READY retained"
    rc=${1:-75}
  fi
  [ "$rc" -eq 0 ] || exit "$rc"
}
# Ends the run with status $1 after a chunk failed, once the chunks staged before it are submitted:
# the next run would meet the same failure first, and they would never go out. The service takes 75
# for a success, so a held lock must not hide that failure; a failed submission has its own status.
stop() {
  submit_or_exit "$1"
  exit "$1"
}

shipped=0 last=""
while [ "$((shipped + ${#STAGED[@]}))" -lt "$MAX_CHUNKS" ]; do
  chunk=$(next_ready "$last")
  [ -n "$chunk" ] || break
  last=$chunk dir="$OUTBOX/$CAMPAIGN/$chunk"
  if [ -f "$OUTBOX/.qwen-transactions/$CAMPAIGN/$chunk/parent.json" ]; then
    log "error: $chunk: frozen subset parent exists; resume with --qwen-subsets, never whole-chunk replay"
    stop 1
  fi
  pages=$(cat "$dir/READY")
  target=$CAMPAIGN version=1 bundle="" rc=0
  if [ -n "$QWEN_PLAN" ]; then
    [[ $pages =~ ^[1-9][0-9]*$ && $pages -le 490 ]] || die "$chunk: invalid bounded READY page count"
    target=$QWEN_ROOT version=$PROMPT bundle=$QWEN_BUNDLE
    # The guarded roots read Yiddish at version 4 and everything else at version 3.
    if [ "$PROMPT" -ge 3 ]; then
      route=$(sort -u "$dir/langs.txt" | paste -sd, -)
      if [ "$route" = yid ] && [ -n "$YIDDISH_ROOT" ]; then
        # Single pages: the Yiddish root holds them already, and its strict agreement is low.
        target=$YIDDISH_ROOT version=$YIDDISH_PROMPT bundle=""
      elif [[ ,$route, == *,yid,* || -z $route ]]; then
        log "$chunk: languages '$route' have no root at this request version; READY retained"
        continue
      fi
    fi
    if [[ $OWED_FAILED == *" $target "* ]]; then
      log "$chunk: $target has a verification that failed; READY retained"
      continue
    fi
  fi
  # English is allowed only where the chunk goes at version 5; a Yiddish reroute never takes it.
  eng=()
  [ "$version" != 5 ] || eng=(${ENGLISH[@]+"${ENGLISH[@]}"})
  UNSENT=native-fresh-pair-gated
  if [ -z "$QWEN_PLAN" ]; then
    room_for "$chunk" || rc=$?
  else
    free_space_for "$chunk" || rc=$?
  fi
  [ "$rc" -ne 1 ] || break
  [ "$rc" -eq 0 ] || stop 1
  if [ -n "$QWEN_PLAN" ]; then
    # Ends the run: the held-page pass below would publish what an earlier run staged of this chunk.
    pool_room_for "$pages" "$chunk" ||
      { log "$chunk: native shipment deferred; transferred 0 pages; READY retained"; exit 75; }
    if in_ct podman exec usnm-boinc-server python3 /project/ops/qwen-feed/qwen_submit.py \
      --preflight --campaign "$target" --engine-plan "$QWEN_PLAN" --models "$QWEN_MODELS" \
      --max-pages "$pages" "${LIMITS[@]}" --pool-free-bytes "$POOL_FREE" --prompt-version "$version" \
      ${bundle:+--bundle-size "$bundle"} ${STAGE_BINARY:+--stage-binary "$STAGE_BINARY"} ${CROP_RULE:+--crop-rule "$CROP_RULE"} ${CROP_RES:+--crop-res "$CROP_RES"} ${REREAD:+--reread-half} ${eng[@]+"${eng[@]}"}; then
      :
    else
      rc=$?
      [ "$rc" -ne 75 ] || log "$chunk: preflight deferred; transferred 0 pages; READY retained"
      exit "$rc"
    fi
  fi
  log "$chunk: $pages pages for $target at request version $version, server unsent $UNSENT"
  if $WHAT_IF; then
    log "would copy $dir to CT $CT on $SERVER, stage it and submit it"
    shipped=$((shipped + 1))
    continue
  fi
  receive_ahead_done
  if [ -n "$AHEAD" ] && [ "$AHEAD" = "$chunk" ]; then
    out=$(cat "$AHEAD_OUT")
    AHEAD=""
  else
    out=$(receive "$dir" "$target") || stop "$?"
  fi
  IFS=$'\t' read -r sample langs n <<< "$out"
  if ! [[ $sample =~ ^/project/quality/$target/incoming/$chunk/sample.jsonl$ && $langs =~ ^[a-z,]+$ && $n =~ ^[0-9]+$ ]]; then
    log "error: $chunk: unexpected receive output: $out"
    stop 1
  fi
  log "$chunk: received $n pages ($langs); staging"
  # Receive the next chunk while this one stages: CPU path only, and only with room for it.
  if [ -z "$QWEN_PLAN" ] && [ $((shipped + ${#STAGED[@]} + 1)) -lt "$MAX_CHUNKS" ]; then
    ahead=$(next_ready "$chunk")
    if [ -n "$ahead" ] && free_space_for "$ahead"; then
      log "$ahead: receiving while $chunk stages"
      receive_ahead "$ahead"
    fi
  fi
  run_step --step quality-stage \
    --var "QUALITY_CAMPAIGN=$target" --var "QUALITY_SAMPLE=$sample" --var "QUALITY_GROUP=$target" \
    --var "QUALITY_SCANS_DIR=/project/quality/$target/scans" --var "QUALITY_READERS=$READERS" \
    --var "QUALITY_ENGINE_IMAGE=$ENGINE" --var "QUALITY_LANGS=$langs" \
    --var "QUALITY_BUNDLE_SIZE=$BUNDLE" --var "QUALITY_MAX=$((n + 10))" --wait-mins 45 || stop "$?"
  log "$chunk: staged; submitting"
  if [ -n "$QWEN_PLAN" ]; then
    # Native admission, shared models, scientific identities and DB quorum are checked
    # before cleanup; failures leave the original READY chunk and receipts intact.
    # Admission, staging and the shared models' checksums need no step lock, so they run first
    # (phase prepare); the lock covers only admission again and create_work (phase publish).
    # Each phase gets a pool read of its own, as the transfer and the staging before it use space.
    pool_room_for "$pages" "$chunk" ||
      { log "$chunk: native staging deferred; READY retained; no acknowledgement"; exit 75; }
    log "$chunk: native staging, outside the step lock"
    if prepare_on_server \
      --campaign "$target" --engine-plan "$QWEN_PLAN" --models "$QWEN_MODELS" \
      --sample "$sample" --max-pages "$n" "${LIMITS[@]}" --pool-free-bytes "$POOL_FREE" --prompt-version "$version" \
      ${bundle:+--bundle-size "$bundle"} ${bundle:+${PAGE_RECORDS:+--page-records "$PAGE_RECORDS"}} \
      ${STAGE_BINARY:+--stage-binary "$STAGE_BINARY"} ${CROP_RULE:+--crop-rule "$CROP_RULE"} ${CROP_RES:+--crop-res "$CROP_RES"} ${REREAD:+--reread-half} ${eng[@]+"${eng[@]}"}; then
      :
    else
      rc=$?
      [ "$rc" -ne 75 ] || log "$chunk: native staging deferred; READY retained; no acknowledgement"
      exit "$rc"
    fi
    ready_to_publish "$pages" "$chunk" ||
      { log "$chunk: native publication deferred; READY retained; no acknowledgement"; exit 75; }
    log "$chunk: native submission waiting for normal project mutex"
    owe_verify "$target" "$version"
    if in_ct flock -w "$LOCK_WAIT" -E 75 /run/usnm-boinc-step.lock sh -c \
      'echo "quality-ship: native project mutex acquired" >&2; exec "$@"' sh \
      podman exec usnm-boinc-server python3 /project/ops/qwen-feed/qwen_submit.py \
      --campaign "$target" --engine-plan "$QWEN_PLAN" --models "$QWEN_MODELS" \
      --sample "$sample" --max-pages "$n" "${LIMITS[@]}" --pool-free-bytes "$POOL_FREE" --prompt-version "$version" \
      ${bundle:+--bundle-size "$bundle"} ${bundle:+${PAGE_RECORDS:+--page-records "$PAGE_RECORDS"}} \
      ${SUBMIT_BINARY:+--submit-binary "$SUBMIT_BINARY"} ${STAGE_BINARY:+--stage-binary "$STAGE_BINARY"} ${CROP_RULE:+--crop-rule "$CROP_RULE"} ${CROP_RES:+--crop-res "$CROP_RES"} ${REREAD:+--reread-half} \
      ${eng[@]+"${eng[@]}"} ${OPENING:+--before-opening} --phase publish; then
      :
    else
      rc=$?
      [ "$rc" -ne 75 ] || { owe_nothing_new; log "$chunk: native publication deferred; READY retained; no acknowledgement"; }
      exit "$rc"
    fi
    # A failure here keeps the chunk READY. The next run verifies the root first, then the chunk
    # takes its usual way: nothing is unsent, and this check of its pages runs again. The chunks of
    # other roots still go in this run.
    log "$chunk: native verification, outside the step lock"
    if verify_root "$target" "$version" --sample "$sample"; then
      :
    else
      rc=$?
      log "$chunk: native verification failed ($rc); READY retained"
      verify_failed "$target" "$rc"
      continue
    fi
  fi
  # Packing may split a chunk further than --bundle-size does, so this is only for a submission
  # that no count came before.
  jobs=$((STAGED_JOBS + (n + BUNDLE - 1) / BUNDLE + 5))
  if [ -z "$QWEN_PLAN" ]; then
    log "$chunk: copying its files to the download tree, outside the step lock"
    # Each job holds at least one of the chunk's pages.
    counted=$(copy_files "$((STAGED_JOBS + n))") || rc=$?
    if [ "$rc" -eq 64 ]; then
      # Such an image submits the whole campaign, so no other chunk may be staged before it does.
      log "this server image copies the files while it submits; one chunk a submission"
      SUBMIT_CHUNKS=1
    elif [ "$rc" -ne 0 ]; then
      stop "$rc"
    elif ! [[ $counted =~ ^[0-9]+$ ]]; then
      log "error: $chunk: unexpected count of jobs to submit: $counted"
      stop 1
    else
      jobs=$counted
    fi
  fi
  STAGED+=("$chunk") STAGED_JOBS=$jobs STAGED_SAMPLES+=("$sample")
  if [ "${#STAGED[@]}" -lt "$SUBMIT_CHUNKS" ] && [ $((shipped + ${#STAGED[@]})) -lt "$MAX_CHUNKS" ] &&
    [ -n "$(next_ready "$chunk")" ]; then
    rc=0
    submit_staged 60 || rc=$?
    [ "$rc" -eq 0 ] || [ "$rc" -eq 75 ] || exit "$rc"
    [ "$rc" -ne 75 ] || log "the step lock is held; ${STAGED[*]}: submitted with the next chunk"
  else
    submit_or_exit
  fi
done
submit_or_exit
log "shipped $shipped chunk(s)"
if [ "${#UNFREED[@]}" -gt 0 ]; then
  log "error: ${UNFREED[*]##*/}: pages in another chunk's bundle that isn't submitted; the next run tries again"
  exit 1
fi
# With bundles and no chunk this run, publish held pages whose hold has run out (#1435), so a
# feed that stops sending chunks doesn't leave them waiting. Admission counts every held page.
# Only inside a step window (it never waits for one), and only when a page is held or a staged
# unit was never submitted (a run stopped after packing it).
in_window() {
  [ "$STEP_WINDOW" -gt 0 ] || return 0
  local now; now=$(date +%M:%S)
  [ "$((10#${now%:*}))" -lt "$STEP_WINDOW" ]
}
if [ "$WHAT_IF" = false ] && [ -n "$QWEN_PLAN" ] && [ -n "$QWEN_BUNDLE" ] && [ "$shipped" -eq 0 ] &&
  [[ $OWED_FAILED != *" $QWEN_ROOT "* ]] && in_window &&
  in_ct sh -c 'for d in "$1"/units/*/; do [ -e "$d/qwen.json" ] && [ ! -e "$d/submitted" ] && exit 0; done
    ls "$1"/pages/*/held >/dev/null 2>&1' sh "/srv/usnm-boinc/project/qwen/$QWEN_ROOT"; then
  held_args=(--campaign "$QWEN_ROOT" --engine-plan "$QWEN_PLAN" --models "$QWEN_MODELS"
    --max-pages 1 "${LIMITS[@]}" --prompt-version "$PROMPT"
    --bundle-size "$QWEN_BUNDLE" ${PAGE_RECORDS:+--page-records "$PAGE_RECORDS"}
    ${SUBMIT_BINARY:+--submit-binary "$SUBMIT_BINARY"} ${STAGE_BINARY:+--stage-binary "$STAGE_BINARY"} ${CROP_RULE:+--crop-rule "$CROP_RULE"} ${CROP_RES:+--crop-res "$CROP_RES"} ${REREAD:+--reread-half}
    ${ENGLISH[@]+"${ENGLISH[@]}"} --held-only)
  # One page is only the least a publication can need: admission counts what is really pending.
  pool_room_for 1 "held pages" || { log "held pages: staging deferred"; exit 75; }
  if prepare_on_server "${held_args[@]}" --pool-free-bytes "$POOL_FREE"; then
    :
  else
    rc=$?
    [ "$rc" -ne 75 ] || log "held pages: staging deferred"
    exit "$rc"
  fi
  ready_to_publish 1 "held pages" || { log "held pages: publication deferred"; exit 75; }
  owe_verify "$QWEN_ROOT" "$PROMPT"
  if in_ct flock -w "$LOCK_WAIT" -E 75 /run/usnm-boinc-step.lock \
    podman exec usnm-boinc-server python3 /project/ops/qwen-feed/qwen_submit.py \
    "${held_args[@]}" --pool-free-bytes "$POOL_FREE" ${OPENING:+--before-opening} --phase publish; then
    :
  else
    rc=$?
    [ "$rc" -ne 75 ] || { owe_nothing_new; log "held pages: publication deferred"; }
    exit "$rc"
  fi
  log "held pages: verification, outside the step lock"
  if verify_root "$QWEN_ROOT" "$PROMPT"; then
    :
  else
    rc=$?
    log "held pages: verification failed ($rc); the next run repeats it"
    exit "$rc"
  fi
fi
