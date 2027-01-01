#!/usr/bin/env bash
# The daily held-page archive (#835) on the controller host, as
# usnm-boinc-held-archive.timer runs it. While a trust scope is held, its pages' journals, claims
# and bridge journals pile up toward the controller's caps (10,000 each); this moves them out,
# as docs/boinc/server/batch-scheduler.md "Archive held pages (#835)" does by hand:
#
#   1. Stops the main plan's timer, usnm-boinc-priority-controller@main.timer (#1690), and
#      waits for a running tick to end. If the timer is already stopped, an operator has paused
#      the controller: the run does nothing. If the old shared unit
#      (usnm-boinc-priority-controller.timer) still runs instead, the run fails: the host hasn't
#      moved to the per-plan units, so set USNM_CONTROLLER_UNIT to the old name or migrate.
#   2. Bridges any batch dispatched earlier whose bridge receipt isn't here yet (a run that
#      stopped between the two steps).
#   3. Runs archive_history.py dispatch --include-held --apply, one batch at a time, under the
#      controller's own identity (its custom role deletes blobs in boinc-handoff, nothing else),
#      and after each batch sends its manifest and dispatch receipt to the BOINC host over the
#      controller's ssh step command, where `usnm-boinc-step --target archive --step bridge`
#      runs the bridge step under the bridge step locks. The bridge receipt it answers with is
#      kept as receipts/bridge.json. It stops when no page is eligible, or after --max-batches.
#   4. Starts the timer again, and a tick at once, whatever happened.
#
# On-prem hand-off (#1367): when the plan's flags file beside --config has --ssh-reads, the tool
# reads and changes the hand-off root on the BOINC host through its step runner, under the
# controller's local lock, not the Azure container (archive_history.py --handoff auto; see
# docs/boinc/server/batch-scheduler.md "On-prem hand-off"). Nothing here changes.
#
# No db step (#1587). The receipts are in <archive dir>/batches/<NNNN>/receipts/. Each run ends
# with one `boinc_held_archive` JSON line: the batches, pages and held pages it archived, and the
# journal and state counts after. A failure exits non-zero, so the unit fails; the controller's
# feed source reads this unit too (--maintenance-unit) and reports that as a controller failure.
#
#   held-archive.sh [--config FILE] [--state-dir DIR] [--archive-dir DIR] [--pages N]
#                   [--min-age-hours N] [--max-batches N] [--wait-mins N] [--tool FILE]
#                   [--check-state-dir DIR]... [--check-state-family DIR] [--tick-lock FILE] [--gap-mins N]
#                   [--max-minutes N] [--batch-mins N] [--pre-batch-tick] [--lock-wait-mins N]
#                   [--max-pause-mins N] [--bridge-lock-wait-mins N]
#                   [--skip-if-busy] [--skip-if-idle] [--alongside] [--short-pause] [--copy-beside-bridge]
#                   [--yield-backlog N --yield-journals-under N]
#                   [--gold-wait-hours N [--gold-wait-pages N] [--gold-wait-journals-under N]]
#
# --pages is 1 to 20000; above 5000 it needs --alongside and --wait-mins 120 or more.
#
# --alongside (default off) pauses the controller only while a batch is dispatched. The bridge step
# was about two thirds of a batch's time (0.6 of 0.9 s a page, 29 Nov 2026), all of it with the
# main plan's timer stopped, so the archive's pages per hour and the refill's came out of the same
# hour. With the flag, once a batch has its dispatch receipt the run lets the tick lock and the
# archive lock go (with the gap file, as --gap-mins does), starts the controller, and bridges the
# batch while it ticks. The BOINC host's step then takes its locks for up to about 90 seconds at a time
# (ARCHIVE_SLICE_SECS), so ticks' own host steps run between two slices. A batch left unbridged by
# an earlier run is bridged first, before anything is paused. The next batch pauses the controller
# again only once the tick started after the last pause has ended, so at least one tick runs between
# two batches; --gap-mins adds nothing, and --max-pause-mins sizes a batch by its dispatch alone (kept
# apart from the other runs' size, in held-archive.alongside.pages). The controller ticks through the
# closing dry run too. If its timer is stopped while the run has nothing paused, an operator has done
# that: the run bridges what it dispatched, pauses nothing more and leaves the timer as it is. The run
# lock is held throughout. A tick or a pause that uses the --max-minutes budget up ends the run at once.
# Only for a plan whose hand-off is on-prem (--ssh-reads and --local-lock in its flags file, below):
# a plan on the Azure container is refused before anything is paused. The run writes each pause of
# the controller to <lock>.pauses.d/<invocation ID>, so monitoring counts that and not the bridge
# step as a pause. Before setting it: the BOINC host needs the step script and archive tool that
# know ARCHIVE_SLICE_SECS, and its steps must wait for a held lock for longer than a slice
# (USNM_BOINC_STEP_LOCK_WAIT_SECS, 0 by default). Not with --bridge-lock-wait-mins, whose wait
# is for a bridge step under the pause.
#
# --short-pause (default off; only with --alongside) takes most of the dispatch step's copying and
# checking out of the pause. A batch of 48,909 blobs (6 GB) held the controller for 1,042 s on
# 26 Dec 2026: about 100 s planning, 410 s copying and 510 s of deletes and closing checks. With
# the flag, just before each pause and with the controller ticking, `archive_history.py dispatch --pre-copy`
# copies the blobs the next batch will probably hold to <archive dir>/staging. Under the pause
# `dispatch --apply --short-pause` plans again from the live state, takes each staged copy that is
# still the planned blob and matches its sha256, copies the rest, and deletes. The controller is then
# started, and `dispatch --finish` checks the whole batch and writes its receipt before the
# bridge step. A pre-copy that fails or runs out of time is a warning: the batch copies
# everything itself. A finish that fails fails the run with the controller running, and the next
# run finishes that batch before anything else. The pre-copy stays within --max-minutes, less the
# time a batch is expected to take.
#
# --copy-beside-bridge (default off; only with --short-pause) also runs a pre-copy while a batch's
# bridge step runs. The bridge step works on the BOINC host's journals of a batch whose dispatch has
# its receipt, and the pre-copy on the hand-off blobs of the next one, so neither needs the other's
# result. The pre-copy before the next pause, in this run or the next, then only copies what is new.
# On 27 Dec 2026 the pre-copies of two batches took 795 s and 1,445 s with nothing beside them.
#
# --yield-backlog N with --yield-journals-under N (both or neither; default off; only with --alongside)
# starts no batch while collection is behind and the journals have room. The bridge step and the
# controller's collection take the same hand-off lock on the BOINC host: on 26 Dec 2026 100 pages took
# about 150 s to collect beside a batch and 30 s without one, and the results waiting (24,127) filled
# the plan's --max-global-pending, so nothing was submitted. A batch waits while the plan's state.json
# has at least --yield-backlog results held and counts fewer than --yield-journals-under journals. The
# run then ends with nothing paused, and the next scheduled run looks again. At or above
# --yield-journals-under it archives whatever the backlog, so the journals never reach the soft cap for
# this: set it below --journal-low-mark by at least what the plan can add in one batch and one timer
# interval. A state file that is missing, unreadable, without a count or not written for three hours
# never holds a batch back. A batch under way is not stopped.
#
# --include-failed (#2725; default off) also archives the plan's pages whose job failed for good and
# was dead-lettered. Without it their records never leave the BOINC server. The page can then not be
# retried (#1328, #1417), so only jobs that failed at least --failed-min-age-hours N ago (default 168)
# are taken; --min-age-hours does not count for them. Not with --alongside: the controller would run
# during the bridge step, when neither the hand-off nor a finished batch shows such a job, and could
# export its page again under the same id. Run it by itself, with the controller paused. Install the archive tool and the
# batch_scheduler.py beside it that know the flag, on the controller host, before setting it.
#
# --include-penn-state (#1592; default off) also archives the Penn State pages whose checked result is
# kept, whichever plan exported them. Their accepted/ files stay in the hand-off. Install the bridge
# image whose export knows such a page, and the archive tool on both hosts, before setting it.
#
# --gold-wait-hours N (default 0, off) leaves a held page whose BOINC host only lacked a gold report on
# the hand-off for N hours. Once the host has a report its page can be published from there; an archived
# page needs an operator's restore first. At most --gold-wait-pages of them stay (default 20000), the
# newest, and older ones are archived as before. They count as journals: keep the number well below
# what --yield-journals-under leaves free under --journal-low-mark. With --gold-wait-journals-under N
# (default 0, off) none of them stays while the hand-off has N journals or more, so they can't stop the
# refill: set it below --journal-low-mark. With --short-pause, a run whose pre-copy finds no page to take
# ends without pausing the controller. Install the archive tool that knows the flags before setting them.
#
# --bridge-lock-wait-mins N (#2118; default 0, off; 1 to 30) moves the wait for the BOINC host's
# bridge step locks out of the pause. The bridge step takes the host's step lock, which a Qwen
# ship or a quality collect holds for minutes, and waits for it for up to 30 minutes
# (archive_history.py bridge --lock-wait-mins) with the controller's timer stopped: on 23 Nov
# 2026 the main plan's timer was off that way from 01:48 UTC until the run was stopped at 02:07.
# With N set, each
# time the run is about to pause a ticking controller (at its start and after each --gap-mins
# gap) it first asks the BOINC host, with the controller still ticking, to wait until those
# locks are free: `usnm-boinc-step --target archive --step lock-wait`, for up to 30 minutes, or
# what is left of --wait-mins and --max-minutes if that is less (the wait counts toward
# --max-minutes; whole minutes are asked for, and with under a minute left the host tries the
# locks once without waiting). A wait that uses the budget up ends the run well with the
# controller running. Only then does it pause, and each bridge step under the pause waits at most N
# minutes for the locks (ARCHIVE_LOCK_WAIT_MINS=N). Without --gap-mins only the first pause has
# such a wait before it. The locks are free only at the moment the host answers: a batch's
# dispatch runs between that and its bridge step, so a ship can still take the step lock first,
# and N is the most the pause then waits for it. A bridge step refused after N minutes fails the
# run as any failed bridge does: the controller is started again and the next run bridges that
# batch first, right after its own wait outside the pause. If the host's locks stay held for
# the whole wait outside the pause, or the host's step script or installed archive tool does not
# know the step, the run fails before anything is paused: update the BOINC host's step script
# and archive tool before setting this.
#
# --lock-wait-mins N (#2052; default 30, 0 = fail at once) is how long the run waits for another
# archive's locks before it gives up. Six archive units (the main plan's and the native plans')
# share the two locks, so one starting while another runs queues behind it instead of failing and
# losing its slot: it logs boinc_held_archive_lock_wait when it starts waiting and again when it
# has the locks, and fails ("another held-page archive is running") only on the timeout. The
# --max-minutes budget starts once the locks are held, so a run that waited keeps its whole budget.
#
# --skip-if-busy (default off) is for units whose timers are staggered (RandomizedDelaySec with
# FixedRandomDelay, so each plan has its own slot in the cycle): if another archive holds the run
# lock when this one starts, it logs boinc_held_archive_busy ("busy, next slot") and exits 0
# without waiting, as the other archive's run is the lock's only holder. It skips at most one slot
# in a row: the skip leaves held-archive.skipped in --state-dir, and the next run waits as without
# the flag (and removes it once it holds the lock), so no plan can be starved. A wait for the archive
# lock that follows (a controller tick holds it too) still fails on --lock-wait-mins: a tick that
# holds it that long is a real problem.
#
# --skip-if-idle (#2131; default off) asks, before anything is paused, whether the run has work.
# On 24 Nov 2026 three native plans' runs each held the pause for most of an hour and archived
# nothing (eligible_left 0), and every other native plan skipped its ticks meanwhile. With the
# flag, once the run lock is held, the run does the dispatch step's dry run (read-only, no lock
# and no lease, as archive-report.sh does daily) with the controller still ticking; while it does,
# the run counts as queued, so other plans' ticks don't skip for it. If no batch is waiting for
# its bridge step and the dry run reports no eligible page and no planned batch to resume, the
# run ends there with a boinc_held_archive line ("skipped": "nothing to archive") and exit 0:
# no timer is stopped and no lock that a tick waits on is taken. Anything else goes on as without
# the flag: eligible pages, a batch to resume or bridge, or a dry run that failed, printed no
# result, or took longer than 10 minutes. A dry run beside a running tick can read the state and
# the journals a moment apart, so its answer is only trusted when it is "nothing".
#
# --gap-mins N (#2012; default 0, off) lets the controller tick between batches. The pause, the
# tick lock and the archive lock (/run/usnm-boinc-held-archive.lock, which other plans' ticks
# skip on) are needed only while a batch is dispatched and bridged: the controller's lease, its
# state and the journals must not change under it. With N set, the run lets all three go after
# each batch that another follows, starts the timer and a tick, waits up to N minutes for that
# tick to end (not at all if none starts within a minute), and pauses again for the next batch.
# Every batch still runs in the full pause, with the same checks. The archive's own run lock,
# /run/usnm-boinc-held-archive.lock.run, is held throughout, so two archives never overlap. A
# plan's tick sees /run/usnm-boinc-held-archive.lock.gap meanwhile and no longer skips for the
# archive's unit being active. Pair it with a small --pages, so a batch is short (a batch of
# 1,000 pages was 35 minutes on native-feed-4, 15 Nov 2026).
#
# Two waits that pause no other plan let the archive lock go with the gap file written, so other
# plans' ticks run (#2012): the closing dry run, which only reads, and, with --tick-lock and plans
# side by side (the side-by-side file beside --config, #1836), the wait for this plan's own tick
# to end before each pause. That wait keeps the lock otherwise: without a tick lock nothing would
# drain a tick started meanwhile, and ticks that take the tick lock exclusively would only queue.
# On 24 Dec 2026 the native-feed plans skipped much of each run of the main plan's archive while
# that wait and the dry run held the lock, and the native app had no unsent work for hours. A
# failed closing dry run (a tick changed a journal it read) only leaves the summary's counts out.
#
# --max-pause-mins N (#2156; default 0, off; needs --gap-mins) bounds how long the controller stays
# paused for one batch. The gap ticks the controller only between batches, and a batch runs in the
# full pause: a 1,000-page batch is 30-40 minutes, so on 26 Nov 2026 the main plan (whose timer
# the run stops) collected and refilled nothing for most of each hour and BOINC ran dry. With N
# set, each batch asks for the pages it can archive in N minutes at the pace measured so far:
# the last batch's pages times N minutes over the seconds it took (dispatch and bridge), at most
# --pages, at least MIN_BATCH_PAGES, and at most twice the last batch's. The first batch of a run
# takes the size the previous run settled on (<archive dir>/held-archive.pages), or
# FIRST_BATCH_PAGES when there is none. A batch that takes longer than N is never cut short; the
# next one is only smaller. The pages per hour stay about the same: more, shorter batches.
#
# --max-minutes N (default 0, no limit) is a budget for the whole run. No further batch starts
# once the run is N minutes old, or when what is left cannot cover a typical batch: the longest
# batch this run has taken, or --batch-mins N (default 10) until it has run one. A wait on the
# controller's tick or the tick lock is capped to what is left of the budget (at least 1 minute)
# instead of --wait-mins; one that runs out fails the run, which resumes on the next. The first
# batch is held to the same test, so a run whose pause, recovery bridges or tick used the budget
# archives nothing. The bridge step's own --wait-mins is not reduced: it is also the step's
# execution allowance. A batch under way is finished: it is never cut short.
#
# --pre-batch-tick (default off) runs one normal tick of the plan's controller unit before each
# batch takes the pause, so the cohort is refilled to its high watermark first and the BOINC
# host's buffer is full when the exclusive section starts. Before the first batch the run lets
# the archive lock and the tick lock go (as --gap-mins does) and runs `systemctl start
# UNIT.service`, the command the plan's timer runs, to its end, then takes the locks back and
# pauses. Before a later batch it is the gap's own tick (the one already running is joined, not
# doubled), or, without --gap-mins, the same release-and-tick as the first. The tick waits at most
# --wait-mins. A tick that fails, or finds the tick lock busy, is logged
# (boinc_held_archive_pre_batch_tick) and the batch goes on; one still running when the wait ends
# fails the run (the exit trap starts the timer at once). Every archive check is unchanged.
#
# --tick-lock (or USNM_HELD_ARCHIVE_TICK_LOCK) names a flock file that every plan's tick runs
# under (controller/controller-tick.sh; usnm-boinc-held-archive.service sets it). Once the
# controller tick it waited for has ended, the run takes that lock and holds it until its last
# batch is bridged (the closing dry run lets it go), so another plan's tick that was already
# queued on the lock can't take the controller's lease mid-run (the scan-fetch container, 11 Nov
# 2026: "the controller lease is leased" at dispatch). Without it, nothing changes, except that
# --alongside is refused.
#
# Other plans' state directories are passed to the dispatch step as --check-state-dir, so a page
# another plan has claimed or selected is never archived (#1713). Without --check-state-dir, every
# sibling `<state dir>.*` with a state.json is used (the drain plans, e.g.
# /var/lib/usnm-priority-controller.queue-feed-11). --check-state-family DIR adds DIR and every
# DIR.* with a state.json, other than --state-dir (held-archive-plan.sh passes main's). Both are
# looked for again before each dispatch, so a plan that writes its first state.json while the
# lock is let go is checked from the next batch on.
#
# --tool is the archive_history.py to run (default: the one beside this script's parent, which
# imports the controller's own batch_scheduler.py beside it).
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() {
  printf '{"event": "boinc_held_archive_failure", "error": %s}\n' "$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$*")"
  echo "error: $*" >&2
  exit 1
}

HERE=$(cd "$(dirname "$0")/.." && pwd)
TOOL=$HERE/archive_history.py
CONFIG=/etc/usnm/boinc-priority-controller.json
STATE_DIR=/var/lib/usnm-priority-controller
ARCHIVE=/srv/usnm-archive
# The largest batch the serial bridge step takes, and the least --wait-mins for a larger one.
SERIAL_PAGES=5000 BIG_BATCH_WAIT_MINS=120
PAGES=1000 MIN_AGE=1 MAX_BATCHES=10 WAIT_MINS=60 GAP_MINS=0 MAX_MINUTES=0
PRE_TICK=false BATCH_MINS=10 LOCK_WAIT_MINS=30 SKIP_IF_BUSY=false MAX_PAUSE_MINS=0
SKIP_IF_IDLE=false BRIDGE_LOCK_WAIT_MINS=0 ALONGSIDE=false SHORT_PAUSE=false COPY_BESIDE=false
YIELD_BACKLOG=0 YIELD_JOURNALS=0
INCLUDE_FAILED=false FAILED_MIN_AGE=168 INCLUDE_PENN_STATE=false
GOLD_WAIT_HOURS=0 GOLD_WAIT_PAGES=20000 GOLD_WAIT_JOURNALS=0
# How old the state file's counts may be, in seconds, to hold a batch back.
YIELD_STATE_SECS=10800
# --alongside: how long the BOINC host's bridge step holds its locks at a time.
SLICE_SECS=90
# The most a wait outside the pause for the BOINC host's bridge step locks may take, in minutes
# (--bridge-lock-wait-mins): the archive tool's own default for the bridge step.
HOST_LOCK_WAIT_MAX_MINS=30
# The most the --skip-if-idle dry run may take, in seconds (the variable is for tests).
IDLE_CHECK_SECS=${USNM_HELD_ARCHIVE_IDLE_CHECK_SECS:-600}
MIN_BATCH_PAGES=25 FIRST_BATCH_PAGES=100
UNIT=${USNM_CONTROLLER_UNIT:-usnm-boinc-priority-controller@main}
# The shared unit every plan ticked in before #1690.
LEGACY_UNIT=usnm-boinc-priority-controller
LOCK=${USNM_HELD_ARCHIVE_LOCK:-/run/usnm-boinc-held-archive.lock}
TICK_LOCK=${USNM_HELD_ARCHIVE_TICK_LOCK:-}
CHECK_DIRS=()
CHECK_FAMILY=
while [ $# -gt 0 ]; do
  case $1 in
    --config) [ $# -ge 2 ] || usage; CONFIG=$2; shift 2 ;;
    --state-dir) [ $# -ge 2 ] || usage; STATE_DIR=$2; shift 2 ;;
    --archive-dir) [ $# -ge 2 ] || usage; ARCHIVE=$2; shift 2 ;;
    --pages) [ $# -ge 2 ] || usage; PAGES=$2; shift 2 ;;
    --min-age-hours) [ $# -ge 2 ] || usage; MIN_AGE=$2; shift 2 ;;
    --include-failed) INCLUDE_FAILED=true; shift ;;
    --include-penn-state) INCLUDE_PENN_STATE=true; shift ;;
    --failed-min-age-hours) [ $# -ge 2 ] || usage; FAILED_MIN_AGE=$2; shift 2 ;;
    --gold-wait-hours) [ $# -ge 2 ] || usage; GOLD_WAIT_HOURS=$2; shift 2 ;;
    --gold-wait-pages) [ $# -ge 2 ] || usage; GOLD_WAIT_PAGES=$2; shift 2 ;;
    --gold-wait-journals-under) [ $# -ge 2 ] || usage; GOLD_WAIT_JOURNALS=$2; shift 2 ;;
    --max-batches) [ $# -ge 2 ] || usage; MAX_BATCHES=$2; shift 2 ;;
    --wait-mins) [ $# -ge 2 ] || usage; WAIT_MINS=$2; shift 2 ;;
    --tool) [ $# -ge 2 ] || usage; TOOL=$2; shift 2 ;;
    --check-state-dir) [ $# -ge 2 ] || usage; CHECK_DIRS+=("$2"); shift 2 ;;
    --check-state-family) [ $# -ge 2 ] || usage; CHECK_FAMILY=$2; shift 2 ;;
    --tick-lock) [ $# -ge 2 ] || usage; TICK_LOCK=$2; shift 2 ;;
    --gap-mins) [ $# -ge 2 ] || usage; GAP_MINS=$2; shift 2 ;;
    --max-minutes) [ $# -ge 2 ] || usage; MAX_MINUTES=$2; shift 2 ;;
    --pre-batch-tick) PRE_TICK=true; shift ;;
    --batch-mins) [ $# -ge 2 ] || usage; BATCH_MINS=$2; shift 2 ;;
    --skip-if-busy) SKIP_IF_BUSY=true; shift ;;
    --skip-if-idle) SKIP_IF_IDLE=true; shift ;;
    --alongside) ALONGSIDE=true; shift ;;
    --short-pause) SHORT_PAUSE=true; shift ;;
    --copy-beside-bridge) COPY_BESIDE=true; shift ;;
    --lock-wait-mins) [ $# -ge 2 ] || usage; LOCK_WAIT_MINS=$2; shift 2 ;;
    --max-pause-mins) [ $# -ge 2 ] || usage; MAX_PAUSE_MINS=$2; shift 2 ;;
    --bridge-lock-wait-mins) [ $# -ge 2 ] || usage; BRIDGE_LOCK_WAIT_MINS=$2; shift 2 ;;
    --yield-backlog) [ $# -ge 2 ] || usage; YIELD_BACKLOG=$2; shift 2 ;;
    --yield-journals-under) [ $# -ge 2 ] || usage; YIELD_JOURNALS=$2; shift 2 ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
# Without trailing slashes, so "$STATE_DIR".* names siblings, not entries inside it.
while [ "${STATE_DIR%/}" != "$STATE_DIR" ] && [ "$STATE_DIR" != / ]; do STATE_DIR=${STATE_DIR%/}; done
while [ "${CHECK_FAMILY%/}" != "$CHECK_FAMILY" ] && [ "$CHECK_FAMILY" != / ]; do CHECK_FAMILY=${CHECK_FAMILY%/}; done
# Discovered again before each dispatch (refresh_checks), as the lock is let go between batches
# and a plan can write its first state.json meanwhile: the siblings when no --check-state-dir is
# given, and the --check-state-family directories in any case.
DISCOVER_CHECKS=false
[ ${#CHECK_DIRS[@]} -ne 0 ] || DISCOVER_CHECKS=true
GIVEN_DIRS=(${CHECK_DIRS[@]+"${CHECK_DIRS[@]}"})
refresh_checks() {
  local dir seen found=()
  if $DISCOVER_CHECKS; then
    for dir in "$STATE_DIR".*; do
      [ -f "$dir/state.json" ] && found+=("$dir")
    done
  fi
  if [ -n "$CHECK_FAMILY" ]; then
    for dir in "$CHECK_FAMILY" "$CHECK_FAMILY".*; do
      [ "$dir" != "$STATE_DIR" ] && [ -f "$dir/state.json" ] && found+=("$dir")
    done
  fi
  CHECK_DIRS=(${GIVEN_DIRS[@]+"${GIVEN_DIRS[@]}"})
  for dir in ${found[@]+"${found[@]}"}; do
    for seen in ${CHECK_DIRS[@]+"${CHECK_DIRS[@]}"}; do [ "$seen" != "$dir" ] || continue 2; done
    CHECK_DIRS+=("$dir")
  done
  CHECKS=()
  for dir in ${CHECK_DIRS[@]+"${CHECK_DIRS[@]}"}; do CHECKS+=(--check-state-dir "$dir"); done
}
refresh_checks
for n in "$PAGES" "$MIN_AGE" "$MAX_BATCHES" "$WAIT_MINS" "$GAP_MINS" "$MAX_MINUTES" "$BATCH_MINS" "$LOCK_WAIT_MINS" "$MAX_PAUSE_MINS" "$BRIDGE_LOCK_WAIT_MINS" "$FAILED_MIN_AGE" "$GOLD_WAIT_HOURS" "$GOLD_WAIT_PAGES"; do
  [[ $n =~ ^[0-9]{1,5}$ ]] || die "--pages, --min-age-hours, --max-batches, --wait-mins, --gap-mins, --max-minutes, --batch-mins, --lock-wait-mins, --max-pause-mins, --bridge-lock-wait-mins, --failed-min-age-hours, --gold-wait-hours and --gold-wait-pages are numbers"
done
# What every dispatch call gets, dry runs and pre-copies included.
[[ $GOLD_WAIT_JOURNALS =~ ^(0|[1-9][0-9]{0,6})$ ]] || die "--gold-wait-journals-under is a number"
HELD_ARGS=(--include-held) GOLD_WAIT=false
if $INCLUDE_PENN_STATE; then HELD_ARGS+=(--include-penn-state); fi
if [ "$((10#$GOLD_WAIT_HOURS))" -gt 0 ]; then
  GOLD_WAIT=true
  HELD_ARGS+=(--gold-wait-hours "$GOLD_WAIT_HOURS" --gold-wait-pages "$GOLD_WAIT_PAGES"
    --gold-wait-journals-under "$GOLD_WAIT_JOURNALS")
fi
# What every dispatch call but the pre-copy gets besides (the two don't go together).
FAILED_ARGS=()
if $INCLUDE_FAILED; then FAILED_ARGS=(--include-failed --failed-min-age-hours "$FAILED_MIN_AGE"); fi
for n in "$YIELD_BACKLOG" "$YIELD_JOURNALS"; do
  [[ $n =~ ^(0|[1-9][0-9]{0,6})$ ]] || die "--yield-backlog and --yield-journals-under are numbers"
done
[ $((YIELD_BACKLOG > 0)) -eq $((YIELD_JOURNALS > 0)) ] || die "--yield-backlog and --yield-journals-under go together"
[ "$YIELD_BACKLOG" -eq 0 ] || $ALONGSIDE || die "--yield-backlog needs --alongside"
! $INCLUDE_FAILED || ! $ALONGSIDE || die "--include-failed does not go with --alongside"
! $SHORT_PAUSE || $ALONGSIDE || die "--short-pause needs --alongside"
! $COPY_BESIDE || $SHORT_PAUSE || die "--copy-beside-bridge needs --short-pause"
# Base 10, so a leading zero is not read as octal.
BRIDGE_LOCK_WAIT_MINS=$((10#$BRIDGE_LOCK_WAIT_MINS))
[ "$BRIDGE_LOCK_WAIT_MINS" -le "$HOST_LOCK_WAIT_MAX_MINS" ] || die "--bridge-lock-wait-mins is at most $HOST_LOCK_WAIT_MAX_MINS"
# Without a gap the controller stays paused from one batch to the next, so a shorter batch frees nothing.
[ "$MAX_PAUSE_MINS" -eq 0 ] || [ "$GAP_MINS" -ge 1 ] || $ALONGSIDE || die "--max-pause-mins needs --gap-mins"
! $ALONGSIDE || [ "$BRIDGE_LOCK_WAIT_MINS" -eq 0 ] || die "--alongside does not go with --bridge-lock-wait-mins"
# The archive lock is let go for the bridge step, so other plans tick then. Only the tick lock keeps the
# next batch's dispatch from starting beside one of those ticks.
! $ALONGSIDE || [ -n "$TICK_LOCK" ] || die "--alongside needs --tick-lock (or USNM_HELD_ARCHIVE_TICK_LOCK), the lock every plan's tick runs under"
# The same test the archive tool makes (--handoff auto): a config with no such flags file is on Azure.
! $ALONGSIDE || python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
import handoff_ssh
sys.exit(not handoff_ssh.detect(sys.argv[2])[0])
' "$HERE" "$CONFIG" || die "--alongside needs the on-prem hand-off: --ssh-reads and --local-lock in the flags file beside $CONFIG"
[ "$MAX_BATCHES" -ge 1 ] && [ "$WAIT_MINS" -ge 1 ] || die "--max-batches and --wait-mins are at least 1"
# Without --alongside the bridge step moves one page at a time (about 0.6 s each), with the controller
# paused: more than 5,000 pages would run past the step's 60 minutes.
[ "$PAGES" -le "$SERIAL_PAGES" ] || { $ALONGSIDE && [ "$WAIT_MINS" -ge "$BIG_BATCH_WAIT_MINS" ]; } ||
  die "--pages above $SERIAL_PAGES needs --alongside and --wait-mins $BIG_BATCH_WAIT_MINS or more"
[ -f "$TOOL" ] || die "no $TOOL"
[ -d "$ARCHIVE/batches" ] || die "no $ARCHIVE/batches: the archive's own dataset isn't mounted"

# The run lock keeps two archives from overlapping for the whole run; the archive lock (fd 9)
# is what other plans' ticks skip on, and --gap-mins lets it go between batches.
GAP_FILE=$LOCK.gap
# Whether the wait for this plan's own tick lets the archive lock go (pause_controller). Only with
# a tick lock that plans take shared (side by side, #1836, the same file controller-tick.sh reads
# beside the configs): the tick lock then drains any tick that started meanwhile before a batch.
# Without a tick lock nothing would; with plans taking it exclusively, they would only queue
# behind this plan's tick (and fail as lock_busy after a long one) instead of skipping.
SIDE_BY_SIDE_FILE=${USNM_HELD_ARCHIVE_SIDE_BY_SIDE_FILE:-$(dirname "$CONFIG")/boinc-priority-controller.side-by-side}
OWN_TICK_LETS_GO=false
# And only when the checks are looked for again (refresh_checks): with a fixed --check-state-dir
# list and no --check-state-family, a plan that writes its first state.json in the wait would not
# be checked.
if [ -n "$TICK_LOCK" ] && [ -f "$SIDE_BY_SIDE_FILE" ] && [ ! -L "$SIDE_BY_SIDE_FILE" ] &&
  { $DISCOVER_CHECKS || [ -n "$CHECK_FAMILY" ]; }; then OWN_TICK_LETS_GO=true; fi
# Takes the lock open on fd $1, waiting up to what is left of --lock-wait-mins (#2052). flock
# runs as a waited-for child, so a stop during the wait is not deferred.
LOCK_WAIT_START=$SECONDS
# Seconds, for tests: USNM_HELD_ARCHIVE_LOCK_WAIT_SECS replaces --lock-wait-mins.
LOCK_WAIT_SECS=${USNM_HELD_ARCHIVE_LOCK_WAIT_SECS:-$((LOCK_WAIT_MINS * 60))}
LOCK_WAITED=false
LOCK_WAITER=""
IDLE_OUT=""
# A stop while waiting (SIGTERM to this script only, KillMode=mixed) ends the waiter too: bash would
# otherwise die at once and leave the flock child waiting on, holding the lock's file and the output.
# Nothing is paused or held yet, so there is nothing to resume.
on_lock_wait_stop() {
  [ -z "$LOCK_WAITER" ] || kill -TERM "$LOCK_WAITER" 2> /dev/null || true
  [ -z "$LOCK_WAITER" ] || wait "$LOCK_WAITER" 2> /dev/null || true
  [ -z "$IDLE_OUT" ] || rm -f "$IDLE_OUT"
  unmark_queued
  exit 143
}
trap on_lock_wait_stop TERM INT
# While the run waits, <lock>.queued.d/<invocation ID> tells the plans' ticks (controller-tick.sh)
# that this unit is only queued, so they don't skip for it (#2131). The ID is systemd's for this
# run, so a marker left by a run that was killed never matches a later one.
QUEUED_DIR=$LOCK.queued.d
QUEUED_MARKER=""
mark_queued() {
  [[ ${INVOCATION_ID:-} =~ ^[0-9a-f]{32}$ ]] || return 0
  mkdir -p "$QUEUED_DIR" && touch "$QUEUED_DIR/$INVOCATION_ID" && QUEUED_MARKER=$QUEUED_DIR/$INVOCATION_ID ||
    echo "warning: could not mark this run queued in $QUEUED_DIR; other plans skip while it waits" >&2
}
unmark_queued() {
  [ -z "$QUEUED_MARKER" ] || rm -f "$QUEUED_MARKER"
  QUEUED_MARKER=""
}
# A run that ends at "nothing to archive" names its invocation in <lock>.no-pause.d, so monitoring
# (feed_collect.archive_runs) doesn't count it as a pause however long the dry run took. systemd
# keeps a unit's latest run until the next, so the marker stays; ones over a day old are removed.
NO_PAUSE_DIR=$LOCK.no-pause.d
mark_no_pause() {
  [[ ${INVOCATION_ID:-} =~ ^[0-9a-f]{32}$ ]] || return 0
  mkdir -p "$NO_PAUSE_DIR" && touch "$NO_PAUSE_DIR/$INVOCATION_ID" ||
    echo "warning: could not mark this run in $NO_PAUSE_DIR; monitoring counts it as a pause" >&2
  find "$NO_PAUSE_DIR" -maxdepth 1 -type f -mmin +1440 -delete 2> /dev/null || true
}
# --alongside: this run's pauses of the controller, for the same reader, in
# <lock>.pauses.d/<invocation ID>, one a line: "<start> <end>" in Unix seconds, "<start>" while the
# last one lasts, and an empty file until the first. The rest of the run (its bridge steps) pauses
# nothing. PAUSES holds the lines of the ended ones, PAUSE_START the start of the one under way.
# A record that can't be brought up to date is removed: the reader then counts the whole run, where
# an old one would say that a pause under way isn't one. The next update writes all lines again.
PAUSES_DIR=$LOCK.pauses.d
PAUSES="" PAUSE_START=""
record_pauses() {
  $ALONGSIDE && [[ ${INVOCATION_ID:-} =~ ^[0-9a-f]{32}$ ]] || return 0
  # Renamed into place, so a reader never sees half a line.
  { mkdir -p "$PAUSES_DIR" && printf '%s' "$PAUSES${PAUSE_START:+$PAUSE_START$'\n'}" > "$PAUSES_DIR/.$INVOCATION_ID.tmp" &&
    mv -f "$PAUSES_DIR/.$INVOCATION_ID.tmp" "$PAUSES_DIR/$INVOCATION_ID"; } && return 0
  rm -f "$PAUSES_DIR/.$INVOCATION_ID.tmp" "$PAUSES_DIR/$INVOCATION_ID" ||
    echo "warning: could not remove the old record of this run's pauses in $PAUSES_DIR either" >&2
  echo "warning: could not record this run's pauses in $PAUSES_DIR; monitoring counts the whole run as one" >&2
}
record_pauses
! $ALONGSIDE || find "$PAUSES_DIR" -maxdepth 1 -type f -mmin +1440 -delete 2> /dev/null || true
take_lock() {
  flock -n "$1" && return 0
  local left=$((LOCK_WAIT_SECS - (SECONDS - LOCK_WAIT_START))) waiter
  if [ "$left" -gt 0 ]; then
    if ! $LOCK_WAITED; then
      printf '{"event": "boinc_held_archive_lock_wait", "waiting": true, "wait_mins": %s}\n' "$LOCK_WAIT_MINS"
      LOCK_WAITED=true
      mark_queued
    fi
    flock -w "$left" "$1" &
    LOCK_WAITER=$!
    waiter=$LOCK_WAITER
    wait "$waiter" && { LOCK_WAITER=""; return 0; }
    LOCK_WAITER=""
  fi
  unmark_queued
  die "another held-page archive is running (waited $((SECONDS - LOCK_WAIT_START)) s, --lock-wait-mins $LOCK_WAIT_MINS)"
}
exec 6> "$LOCK.run"
# The run lock is held only by archives, so a busy one means another archive is running: skip this
# slot instead of queueing (#2052), as the staggered timers give the next run its own. A plan skips
# at most one slot in a row: the marker makes its next run wait for the lock as without the flag, so
# a plan whose slot always lands in a longer one's run can't be starved while every run exits 0.
SKIP_MARKER=$STATE_DIR/held-archive.skipped
if $SKIP_IF_BUSY && [ ! -e "$SKIP_MARKER" ] && ! flock -n 6; then
  touch "$SKIP_MARKER" || die "could not write $SKIP_MARKER"
  printf '{"event": "boinc_held_archive_busy", "skipped": true, "reason": "busy, next slot"}\n'
  echo "held-page archive busy, next slot"
  exit 0
fi
take_lock 6
rm -f "$SKIP_MARKER"
# --skip-if-idle (#2131): with only the run lock held, a dry run says whether there is anything to
# do. A stop reaches it through on_lock_wait_stop, as it does a lock waiter.
if $SKIP_IF_IDLE; then
  idle=true
  for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do
    # A batch dispatched earlier and not bridged: the run has that to finish.
    if [ -f "$dir/receipts/dispatch.json" ] && [ ! -f "$dir/receipts/bridge.json" ]; then idle=false; fi
  done
  if $idle; then
    [ -n "$QUEUED_MARKER" ] || mark_queued
    IDLE_OUT=$(mktemp)
    timeout "$IDLE_CHECK_SECS" python3 "$TOOL" dispatch "${HELD_ARGS[@]}" --min-age-hours "$MIN_AGE" --pages "$PAGES" \
      ${FAILED_ARGS[@]+"${FAILED_ARGS[@]}"} --config "$CONFIG" --state-dir "$STATE_DIR" --archive-dir "$ARCHIVE" --controller-unit "$UNIT" \
      ${CHECKS[@]+"${CHECKS[@]}"} > "$IDLE_OUT" &
    LOCK_WAITER=$!
    wait "$LOCK_WAITER" || idle=false
    LOCK_WAITER=""
    # Only a complete answer of "nothing" ends the run: exactly 0 eligible pages, no batch planned,
    # and the journals and the state in agreement (what dispatch --apply refuses is not idle: the
    # run goes on, pauses, and fails there as without the flag).
    if $idle && python3 -c '
import json, sys
lines = [l for l in open(sys.argv[1]) if l.startswith("{")]
d = json.loads(lines[-1]) if lines else {}
eligible = (d.get("pages") or {}).get("eligible") if isinstance(d.get("pages"), dict) else None
check = d.get("outstanding_pages") if isinstance(d.get("outstanding_pages"), dict) else {}
if (d.get("event") != "boinc_archive_dispatch" or d.get("apply") is not False or d.get("resume") is not None
        or type(eligible) is not int or eligible != 0
        or check.get("unchanged") is not True or check.get("error", "") is not None):
    sys.exit(1)
print(json.dumps({"event": "boinc_held_archive", "batches": [], "pages": 0, "held": 0,
                  "skipped": "nothing to archive", "journals": d.get("journals"),
                  "journal_cap": d.get("journal_cap"), "eligible_left": 0}, sort_keys=True))
' "$IDLE_OUT"; then
      rm -f "$IDLE_OUT"
      # Before the queued marker goes, so monitoring never sees this run without one of the two.
      mark_no_pause
      unmark_queued
      exit 0
    fi
    rm -f "$IDLE_OUT"
    IDLE_OUT=""
    $idle || echo "warning: the --skip-if-idle dry run failed or timed out; running as without it" >&2
  fi
fi
# The controller's step command (ssh to the BOINC host with its forced command) and environment.
mapfile -t STEP < <(python3 -c '
import json, sys
c = json.load(open(sys.argv[1]))
print(c["env"])
for a in c["step_command"]:
    print(a)
' "$CONFIG") || die "no env or step_command in $CONFIG"
ENV_NAME=${STEP[0]:-}
STEP=("${STEP[@]:1}")
[ -n "$ENV_NAME" ] && [ ${#STEP[@]} -ge 1 ] || die "no env or step_command in $CONFIG"

# The most a wait may take, in seconds: --wait-mins, or under --max-minutes what is left of the
# run's budget (never negative: once it is spent, nothing is waited for). $1 is the budget's clock
# when that is not SECONDS yet (before the locks are held, when a queued run's time still counts).
wait_secs() {
  local left=$((WAIT_MINS * 60))
  if [ "$MAX_MINUTES" -ne 0 ]; then
    local budget=$((MAX_MINUTES * 60 - ${1:-$SECONDS}))
    [ "$budget" -ge 0 ] || budget=0
    [ "$budget" -ge "$left" ] || left=$budget
  fi
  echo "$left"
}
# --bridge-lock-wait-mins (#2118): asks the BOINC host to wait until the locks its bridge step
# takes are free, with the controller still running; the caller pauses right after. $1 is the most
# the wait may take, in seconds: whole minutes are used, at most 30, and under a minute is one try
# with no wait (0 minutes), so the wait never outlasts what is left of the budget. The step's own
# allowance is a minute more, so a wait that runs out is the tool's refusal, not a kill. In the
# background, so a stop reaches it: on_lock_wait_stop (before the first pause) and on_stop (later)
# both end it. HOST_LOCK_WAITED is how long the last one took, in seconds.
child=""
HOST_LOCK_WAITED=0
host_lock_wait() {
  [ "$BRIDGE_LOCK_WAIT_MINS" -ne 0 ] || return 0
  local mins=$(($1 / 60)) status=0 started=$SECONDS
  [ "$mins" -le "$HOST_LOCK_WAIT_MAX_MINS" ] || mins=$HOST_LOCK_WAIT_MAX_MINS
  "${STEP[@]}" --env "$ENV_NAME" --target archive --step lock-wait --var "ARCHIVE_LOCK_WAIT_MINS=$mins" \
    --wait-mins $((mins + 1)) < /dev/null > /dev/null &
  LOCK_WAITER=$!
  child=$LOCK_WAITER
  wait "$child" || status=$?
  LOCK_WAITER=""
  child=""
  HOST_LOCK_WAITED=$((SECONDS - started))
  printf '{"event": "boinc_held_archive_bridge_lock_wait", "free": %s, "waited_seconds": %s, "wait_mins": %s}\n' \
    "$([ "$status" -eq 0 ] && echo true || echo false)" "$HOST_LOCK_WAITED" "$mins"
  [ "$status" -eq 0 ] ||
    die "the BOINC host's bridge step locks were not free within $mins minutes (or its step script or archive tool has no lock-wait step); nothing was paused for it"
}
# Before the first pause. The run is only queued meanwhile, so other plans' ticks don't skip for
# it. Not when an operator has paused the controller: the run then ends below without a batch.
if [ "$BRIDGE_LOCK_WAIT_MINS" -ne 0 ] && [ "$(systemctl is-active "$UNIT.timer" || true)" = active ]; then
  [ -n "$QUEUED_MARKER" ] || mark_queued
  # The budget's clock so far: a run that queued on the run lock has used none of it (below, its
  # budget starts at LOCK_WAIT_START), so the queue's time does not shorten this wait.
  budget_clock=$SECONDS
  if $LOCK_WAITED; then budget_clock=$LOCK_WAIT_START; fi
  host_lock_wait "$(wait_secs "$budget_clock")"
  # Not part of --lock-wait-mins: the archive lock keeps its whole wait. It stays in the
  # --max-minutes budget.
  LOCK_WAIT_START=$((LOCK_WAIT_START + HOST_LOCK_WAITED))
  # The wait used the budget up: no batch would follow, and a pause now could wait for nothing
  # (wait_secs is 0), so the run ends here with nothing paused.
  if [ "$MAX_MINUTES" -ne 0 ] && [ $((budget_clock + HOST_LOCK_WAITED)) -ge $((MAX_MINUTES * 60)) ]; then
    printf '{"event": "boinc_held_archive", "batches": [], "pages": 0, "held": 0, "budget_ended": true, "skipped": "%s"}\n' \
      "the wait for the BOINC host's bridge step locks used up --max-minutes"
    mark_no_pause
    unmark_queued
    exit 0
  fi
fi
exec 9> "$LOCK"
take_lock 9
# A batch keeps the size it was planned with: a run that finishes one above 5,000 pages needs the same
# options as the run that began it, whatever its own --pages says. Under the archive lock, so none is added now.
if ! $ALONGSIDE || [ "$WAIT_MINS" -lt "$BIG_BATCH_WAIT_MINS" ]; then
  for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do
    [ -f "$dir/manifest.json" ] && [ ! -f "$dir/receipts/bridge.json" ] || continue
    unfinished_pages=$(python3 -c 'import json, sys
print(len(json.load(open(sys.argv[1])).get("pages") or []))' "$dir/manifest.json") ||
      die "cannot read the manifest of batch $(basename "$dir")"
    [ "$unfinished_pages" -le "$SERIAL_PAGES" ] ||
      die "batch $(basename "$dir") has $unfinished_pages pages and is not finished: it needs --alongside and --wait-mins $BIG_BATCH_WAIT_MINS or more"
  done
fi
unmark_queued
trap - TERM INT
rm -f "$GAP_FILE"
if $LOCK_WAITED; then
  printf '{"event": "boinc_held_archive_lock_wait", "waiting": false, "waited_seconds": %s}\n' "$((SECONDS - LOCK_WAIT_START))"
fi
# The --max-minutes budget counts from here: time queued behind another archive is not the run's.
if $LOCK_WAITED; then SECONDS=$LOCK_WAIT_START; fi

timer=$(systemctl is-active "$UNIT.timer" || true)
if [ "$timer" != active ] && [ "$UNIT" != "$LEGACY_UNIT" ] &&
  [ "$(systemctl is-active "$LEGACY_UNIT.timer" || true)" = active ]; then
  # Not a pause: the controller still ticks in the shared unit, and skipping would let the
  # journals grow to the cap unnoticed.
  die "$UNIT.timer is $timer but the shared $LEGACY_UNIT.timer is active: migrate to the per-plan units (#1690) or set USNM_CONTROLLER_UNIT=$LEGACY_UNIT"
fi
if [ "$timer" != active ]; then
  printf '{"event": "boinc_held_archive", "skipped": "the controller timer is %s: an operator has paused the controller"}\n' "$timer"
  exit 0
fi
# Starts the timer and a tick (so the feed source sees one soon after the pause). Returns
# non-zero when either fails.
start_controller() {
  local failed=false
  systemctl start "$UNIT.timer" || { echo "error: could not start $UNIT.timer again; start it by hand" >&2; failed=true; }
  systemctl start --no-block "$UNIT.service" || { echo "error: could not start a $UNIT tick" >&2; failed=true; }
  if $failed; then return 1; fi
  # The end of a pause, once: resume() and gap() start a controller that already runs again too.
  if [ -n "$PAUSE_START" ]; then
    # In one command, so a stop between two can't end the same pause twice.
    PAUSES+="$PAUSE_START $(date +%s)"$'\n' PAUSE_START=""
    record_pauses
  fi
}
# --copy-beside-bridge: the pre-copy running beside a bridge step (copy_beside), if any. It is ended
# with the run, however that ends: it has its own on_stop, which stops the tool it waits for.
copier=""
stop_copier() {
  [ -n "$copier" ] || return 0
  kill -TERM "$copier" 2> /dev/null || true
  wait "$copier" 2> /dev/null || true
  copier=""
}
# Either failing fails the run, whatever its status was, so the alert sees a controller left stopped.
# An --alongside run that has nothing paused starts nothing: a timer that is stopped then was stopped
# by an operator.
resume() {
  local status=${1:-$?}
  stop_copier
  rm -f "$GAP_FILE"
  if $ALONGSIDE && [ -z "$PAUSE_START" ]; then exit "$status"; fi
  if ! start_controller; then
    echo '{"event": "boinc_held_archive_failure", "error": "the controller was not started again"}'
    exit 1
  fi
  exit "$status"
}
# On a stop (systemd sends SIGTERM to this script only, KillMode=mixed), the archive tool gets
# SIGTERM, raised in it as KeyboardInterrupt, and is waited for: it then leaves its step resumable and releases the controller's
# blob lease (archive_history.py's leased()) before the controller starts again.
on_stop() {
  [ -z "$copier" ] || kill -TERM "$copier" 2> /dev/null || true
  if [ -n "$child" ]; then
    # The job and what it runs (the tool's wrapper, or the bridge's tar and ssh).
    pkill -TERM -P "$child" 2> /dev/null || true
    kill -TERM "$child" 2> /dev/null || true
    wait "$child" 2> /dev/null || true
  fi
  # Already signalled above: a second signal would cut its closing work short.
  [ -z "$copier" ] || wait "$copier" 2> /dev/null || true
  copier=""
  exit 143
}
trap resume EXIT
trap on_stop TERM INT
# Stops the timer, waits for a running tick, then takes the archive lock and the tick lock (when
# there is one). Held until the batch is done; the closing dry run lets both go, and resume()
# starts the controller again after it. flock runs as a
# waited-for child so a stop during the wait reaches on_stop at once (bash defers traps until a
# foreground command ends); the lock belongs to fd 8's open file, so it stays held after the
# child exits.
#
# While this plan's own tick ends, which can take many minutes (a slow collect), nothing of the
# other plans is paused yet, so with plans side by side and a tick lock (OWN_TICK_LETS_GO) the
# archive lock is let go and the gap file says so: their ticks run (controller-tick.sh's
# skip_reason). They skip from the moment the lock is taken back, before
# the tick lock is waited for, so a batch still starts with no tick of any plan running (#2012).
# Without this, every plan other than main skipped for the whole wait, at each pause of each of
# the archive units, which all share the archive lock.
pause_controller() {
  PAUSE_START=$(date +%s)
  record_pauses
  systemctl stop "$UNIT.timer"
  local allowed
  allowed=$(wait_secs)
  deadline=$((SECONDS + allowed))
  if $OWN_TICK_LETS_GO; then
    : > "$GAP_FILE"
    flock -u 9
  else
    # After a gap or a tick before the batch the lock is free: take it back before the wait, so
    # other plans skip through a tick that outlasts the gap.
    flock -w 60 9 || die "the archive lock is held by another process after the gap"
    rm -f "$GAP_FILE"
  fi
  until state=$(systemctl is-active "$UNIT.service" || true); [ "$state" = inactive ] || [ "$state" = failed ]; do
    [ $SECONDS -lt $deadline ] || die "a controller tick is still running after $allowed seconds"
    sleep $((deadline - SECONDS < 5 ? deadline - SECONDS : 5))
  done
  # Already held without OWN_TICK_LETS_GO; taking it again is a no-op then.
  flock -w 60 9 || die "the archive lock is held by another process after the plan's tick"
  rm -f "$GAP_FILE"
  if [ -n "$TICK_LOCK" ]; then
    exec 8> "$TICK_LOCK"
    flock -w $((deadline > SECONDS ? deadline - SECONDS : 0)) 8 &
    child=$!
    wait "$child" || die "another tick still holds $TICK_LOCK after $allowed seconds"
    child=""
  fi
}
# Lets the archive lock and the tick lock go, with the gap file for the other plans' ticks.
let_locks_go() {
  : > "$GAP_FILE"
  flock -u 9
  if [ -n "$TICK_LOCK" ]; then { flock -u 8; } 2> /dev/null || true; exec 8>&-; fi
}
# --alongside pauses after the bridge steps an earlier run left (below).
if $ALONGSIDE; then let_locks_go; else pause_controller; fi

# Between two batches (--gap-mins): lets the controller tick, then pauses it again. The archive
# lock and the tick lock are let go first, and the controller is started with its lock free, so
# its tick, and any other plan's, runs for real.
TICK_START_SECS=${USNM_HELD_ARCHIVE_TICK_START_SECS:-60}
# The gap's length in seconds: --gap-mins, or under --max-minutes what is left of it if that is less.
gap_secs() {
  local left=$((GAP_MINS * 60))
  if [ "$MAX_MINUTES" -ne 0 ]; then
    local budget=$((MAX_MINUTES * 60 - SECONDS))
    [ "$budget" -ge 0 ] || budget=0
    [ "$budget" -ge "$left" ] || left=$budget
  fi
  echo "$left"
}
# --pre-batch-tick: one tick of the plan's unit, run to its end (at most wait_secs), with the
# archive and tick locks already let go. Starting the unit joins a tick that is already running.
# A tick that fails is logged and the batch goes on. One that is still running when the wait ends
# (the unit has no start timeout) fails the run instead: it would only get a second wait in
# pause_controller, and the exit trap starts the timer again at once without killing the tick.
# With --alongside the wait also ends when an operator stops the timer, which ends the run (the
# caller asks operator_paused); the tick itself goes on.
pre_batch_tick() {
  local status=0 allowed
  allowed=$(wait_secs)
  if [ "$allowed" -le 0 ]; then
    printf '{"event": "boinc_held_archive_pre_batch_tick", "ok": false, "skipped": "no time is left in --max-minutes"}\n'
    return
  fi
  timeout "$allowed" systemctl start "$UNIT.service" &
  child=$!
  while $ALONGSIDE && kill -0 "$child" 2> /dev/null; do
    if operator_paused; then
      kill -TERM "$child" 2> /dev/null || true
      wait "$child" || true
      child=""
      return 0
    fi
    sleep 1
  done
  wait "$child" || status=$?
  child=""
  if [ "$status" -eq 0 ]; then
    printf '{"event": "boinc_held_archive_pre_batch_tick", "ok": true}\n'
  elif [ "$status" -eq 124 ]; then
    printf '{"event": "boinc_held_archive_pre_batch_tick", "ok": false, "status": 124, "timed_out": true}\n'
    die "the tick before the batch was still running after $allowed seconds"
  else
    printf '{"event": "boinc_held_archive_pre_batch_tick", "ok": false, "status": %s}\n' "$status"
    echo "warning: the tick before the batch failed (status $status); the batch goes on" >&2
  fi
}
# --alongside: waits, with the controller running and its locks let go, until the tick that
# start_controller queued after the last pause has ended, so the next pause can't cancel or outrun it.
# Its systemd job is there from the moment it is queued, also before the unit shows as activating.
# Returns early once the budget can't cover another batch, or once an operator has stopped the
# timer (the caller then ends the run). The budget is asked again when the wait is over: it can end
# the wait, and it can run out while systemd answers, after the first look at it.
join_started_tick() {
  local allowed until job first=""
  allowed=$(wait_secs)
  until=$((SECONDS + allowed))
  while :; do
    job=$(systemctl show -p Job --value "$UNIT.service") || die "could not ask systemd about the $UNIT tick"
    if [ -z "$job" ] || [ "$job" = 0 ]; then break; fi
    # Another job is a later tick, so the one first seen has ended.
    [ "$job" = "${first:=$job}" ] || break
    if over_budget || operator_paused; then return 0; fi
    if [ $SECONDS -ge $until ]; then
      if over_budget; then return 0; fi
      die "the tick started after the last batch is still running after $allowed seconds"
    fi
    sleep 1
  done
  if [ "$(systemctl is-active "$UNIT.service" || true)" = failed ]; then
    echo '{"event": "boinc_held_archive_pre_batch_tick", "ok": false, "gap_tick": true}'
    echo "warning: the tick beside the bridge step failed; the batch goes on" >&2
  fi
}
# --alongside, with nothing paused: whether an operator has stopped the controller's timer meanwhile.
operator_paused() { [ "$(systemctl is-active "$UNIT.timer" || true)" != active ]; }
# Before a batch that does not follow a gap: lets the controller's locks go as gap() does, ticks,
# and pauses again.
tick_before_batch() {
  : > "$GAP_FILE"
  flock -u 9
  if [ -n "$TICK_LOCK" ]; then flock -u 8; exec 8>&-; fi
  pre_batch_tick
  # pause_controller takes the archive lock back and clears the gap file.
  pause_controller
}
gap() {
  : > "$GAP_FILE"
  flock -u 9
  if [ -n "$TICK_LOCK" ]; then flock -u 8; exec 8>&-; fi
  start_controller || die "the controller did not start between batches"
  local started=$SECONDS limit seen=false ticked=false st
  limit=$((SECONDS + $(gap_secs)))
  while [ $SECONDS -lt $limit ]; do
    st=$(systemctl is-active "$UNIT.service" || true)
    case $st in
      active | activating | reloading) seen=true ;;
      *)
        if $seen; then
          ticked=true
          # The tick the gap began is the one before the batch, so a failed one is logged here.
          if [ "$st" = failed ]; then
            echo '{"event": "boinc_held_archive_pre_batch_tick", "ok": false, "gap_tick": true}'
            echo "warning: the tick in the gap failed; the batch goes on" >&2
          fi
          break
        fi ;;
    esac
    # No tick started: it was skipped or is not due; the next pause won't wait for one either.
    $seen || [ $((SECONDS - started)) -lt "$TICK_START_SECS" ] || break
    sleep 1
  done
  # The budget ran out in the gap (a tick can fill it): no batch follows, so the run ends here with
  # the controller left running, not paused again (that wait is capped to nothing and would fail
  # the run), and the closing dry run, which needs the pause, is skipped.
  if over_budget; then BUDGET_ENDED=true; return 0; fi
  # The tick start_controller began is the one before the batch when it ended in the gap; one
  # still running, or none, is joined or run by pre_batch_tick (a second would be a whole extra run).
  ! $PRE_TICK || $ticked || pre_batch_tick
  # --bridge-lock-wait-mins: the controller is running here, so the host's locks are waited for now.
  # The tick before it and the wait itself can use the budget up: the run then ends as above, with
  # the controller left running.
  if [ "$BRIDGE_LOCK_WAIT_MINS" -ne 0 ]; then
    if over_budget; then BUDGET_ENDED=true; return 0; fi
    host_lock_wait "$(wait_secs)"
    if over_budget; then BUDGET_ENDED=true; return 0; fi
  fi
  # pause_controller takes the archive lock back and clears the gap file.
  pause_controller
}

sha256() { sha256sum "$1" | cut -d' ' -f1; }
# The last JSON line of a step's output, with the field asked for (or "" when it lacks it).
field() {
  python3 -c '
import json, sys
lines = [l for l in open(sys.argv[1]) if l.startswith("{")]
d = json.loads(lines[-1]) if lines else {}
v = d
for k in sys.argv[2].split("."):
    v = v.get(k) if isinstance(v, dict) else None
print("null" if v is None else json.dumps(v) if not isinstance(v, str) else v)
' "$1" "$2"
}

# Sends one dispatched batch to the BOINC host's bridge step and keeps its receipt.
bridge() {
  local n=$1 dir=$ARCHIVE/batches/$1 out
  local status=0
  out=$(mktemp)
  # --bridge-lock-wait-mins: under the pause the step waits this long for its locks, not the
  # tool's 30 minutes. Without it the step's arguments are what they always were.
  local lock_wait=()
  [ "$BRIDGE_LOCK_WAIT_MINS" -eq 0 ] || lock_wait=(--var "ARCHIVE_LOCK_WAIT_MINS=$BRIDGE_LOCK_WAIT_MINS")
  ! $ALONGSIDE || lock_wait=(--var "ARCHIVE_SLICE_SECS=$SLICE_SECS")
  # In the background too, so a stop ends the ssh at once (the BOINC host's bridge step
  # resumes on the next run) and the controller is started again within the stop grace.
  {
    tar -C "$dir" -cf - manifest.json receipts/dispatch.json |
      "${STEP[@]}" --env "$ENV_NAME" --target archive --step bridge --var "ARCHIVE_BATCH=$n" \
        ${lock_wait[@]+"${lock_wait[@]}"} --wait-mins "$WAIT_MINS" > "$out"
  } &
  child=$!
  wait "$child" || status=$?
  child=""
  [ "$status" -eq 0 ] || { cat "$out"; rm -f "$out"; die "batch $n's bridge step failed"; }
  cat "$out"
  [ "$(field "$out" event)" = boinc_archive_bridge ] && [ "$(field "$out" complete)" = true ] &&
    [ "$(field "$out" manifest_sha256)" = "$(sha256 "$dir/manifest.json")" ] ||
    { rm -f "$out"; die "batch $n's bridge step gave no complete receipt for its manifest"; }
  tail -n 1 "$out" > "$dir/receipts/.bridge.json.tmp"
  mv -f "$dir/receipts/.bridge.json.tmp" "$dir/receipts/bridge.json"
  rm -f "$out"
}

# Runs one mode of the archive tool's dispatch step, its output in $2, for at most $1 seconds
# (0: no limit). The other arguments go to the tool.
# In the background, so a stop can reach it. A background job starts with SIGINT ignored,
# so the wrapper turns SIGTERM into KeyboardInterrupt: the tool's finally blocks then run.
dispatch_tool() {
  local limit=() secs=$1 to=$2 status=0
  shift 2
  [ "$secs" -eq 0 ] || limit=(timeout -k 60 "$secs")
  ${limit[@]+"${limit[@]}"} python3 -c '
import runpy, signal, sys
def stop(*_):
    # Once: on_stop signals both timeout and this, and timeout passes its own on.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
' "$TOOL" dispatch --config "$CONFIG" --state-dir "$STATE_DIR" --archive-dir "$ARCHIVE" \
    --controller-unit "$UNIT" "$@" > "$to" &
  child=$!
  wait "$child" || status=$?
  child=""
  return "$status"
}

# --short-pause: checks a batch whose blobs are all archived and deleted, and writes its dispatch
# receipt, with nothing paused. $1 is the batch.
finish_batch() {
  local to status=0
  to=$(mktemp)
  dispatch_tool 0 "$to" --finish || status=$?
  cat "$to"
  [ "$status" -eq 0 ] && [ "$(field "$to" complete)" = true ] && [ "$(field "$to" batch)" = "$1" ] ||
    { rm -f "$to"; die "batch $1's closing checks failed; the next run does them again before anything else"; }
  rm -f "$to"
}
# A batch of --include-failed pages an earlier run left between its steps: the controller has to stay
# paused until its bridge step has ended, whatever this run's own flags are (#2725).
FAILED_BATCH=""
for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do
  [ -f "$dir/manifest.json" ] && [ ! -f "$dir/receipts/bridge.json" ] || continue
  has_failed=$(python3 -c 'import json, sys
print(any(page.get("failed") for page in json.load(open(sys.argv[1])).get("pages") or []))' "$dir/manifest.json") ||
    die "cannot read the manifest of batch $(basename "$dir")"
  [ "$has_failed" = False ] || FAILED_BATCH=$(basename "$dir")
done
! $ALONGSIDE || [ -z "$FAILED_BATCH" ] ||
  die "batch $FAILED_BATCH has failed pages and is not finished: run once without --alongside first"
# A batch an earlier run left at that point. Any run finishes it, with or without the flag:
# the next batch can't start before it. Without --alongside the dispatch step does so itself.
if $ALONGSIDE; then
  newest=""
  for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do [ -d "$dir" ] && newest=$dir; done
  if [ -n "$newest" ] && [ -f "$newest/dispatch-drained.json" ] && [ ! -f "$newest/receipts/dispatch.json" ]; then
    finish_batch "$(basename "$newest")"
  fi
fi

# Batches dispatched but not bridged yet (a run that stopped between the steps).
for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do
  [ -f "$dir/receipts/dispatch.json" ] && [ ! -f "$dir/receipts/bridge.json" ] || continue
  bridge "$(basename "$dir")"
done

# True once no batch should start: the budget is spent, or what is left can't cover a typical batch.
# --batch-mins is the estimate until a batch has run; then it is the longest measured one.
LONGEST=$((BATCH_MINS * 60)) MEASURED=false BUDGET_ENDED=false OPERATOR_PAUSED=false YIELDED=false
over_budget() {
  [ "$MAX_MINUTES" -ne 0 ] || return 1
  # Spent whatever the estimate (even 0), or the rest cannot cover it.
  [ "$SECONDS" -lt $((MAX_MINUTES * 60)) ] || return 0
  [ $((SECONDS + LONGEST)) -gt $((MAX_MINUTES * 60)) ]
}

# Whether the newest batch is planned with no dispatch receipt (archive_history.py's open_batch):
# the next dispatch resumes it.
open_batch() {
  local dir newest=""
  for dir in "$ARCHIVE"/batches/[0-9][0-9][0-9][0-9]; do [ -d "$dir" ] && newest=$dir; done
  [ -n "$newest" ] && [ -f "$newest/manifest.json" ] && [ ! -f "$newest/receipts/dispatch.json" ]
}

# --short-pause, before each pause: copies the next batch's blobs to the archive's staging directory
# while the controller ticks. Whatever goes wrong only makes the pause longer, so nothing here ends
# the run. Not for a batch to resume, whose plan and copies are already there. It may take what
# is left of the run's time after a batch's expected share and PRE_COPY_RESERVE: the 60 s that
# dispatch_tool gives a stopped tool before it is killed, and some for starting and ending it.
PRE_COPY_RESERVE=75
# --gold-wait-hours: whether the last pre-copy found no page to take, with the journals and the state
# in agreement. A pause would find none either. Without that agreement the dispatch runs and reports it.
NOTHING_TO_TAKE=false
nothing_to_take() {
  python3 -c '
import json, sys
lines = [l for l in open(sys.argv[1]) if l.startswith("{")]
d = json.loads(lines[-1]) if lines else {}
check = d.get("outstanding_pages") if isinstance(d.get("outstanding_pages"), dict) else {}
sys.exit(type(d.get("pages")) is not int or d["pages"] != 0
         or check.get("unchanged") is not True or check.get("error", "") is not None)
' "$1"
}
pre_copy() {
  NOTHING_TO_TAKE=false
  $SHORT_PAUSE || return 0
  ! open_batch || return 0
  local allowed left to status=0 started
  refresh_checks
  started=$SECONDS
  allowed=$(wait_secs)
  if [ "$MAX_MINUTES" -ne 0 ]; then
    left=$((MAX_MINUTES * 60 - SECONDS - ${1:-$LONGEST} - PRE_COPY_RESERVE))
    [ "$left" -ge "$allowed" ] || allowed=$left
  fi
  [ "$allowed" -gt 0 ] || return 0
  to=$(mktemp) || { echo "warning: no temporary file for the pre-copy; the batch copies everything itself" >&2; return 0; }
  dispatch_tool "$allowed" "$to" "${HELD_ARGS[@]}" --min-age-hours "$MIN_AGE" --pages "$BATCH_PAGES" \
    ${CHECKS[@]+"${CHECKS[@]}"} --pre-copy || status=$?
  cat "$to"
  if $GOLD_WAIT && [ "$status" -eq 0 ] && nothing_to_take "$to"; then NOTHING_TO_TAKE=true; fi
  rm -f "$to"
  [ "$status" -eq 0 ] ||
    echo "warning: the pre-copy failed (status $status, $((SECONDS - started)) s); the batch copies what is missing itself" >&2
}

# --copy-beside-bridge: a pre-copy in the background while this batch's bridge step runs. The next
# pre-copy, in this run or the next one, then only copies what is new. It keeps no time back for the
# next batch: join_copier does that. Only one of the two uses the archive's staging at a time, so
# join_copier waits for this one first.
copy_beside() {
  $COPY_BESIDE || return 0
  (
    child="" copier=""
    trap on_stop TERM INT
    pre_copy 0
  ) &
  copier=$!
}
# After a batch, with whether this run may start another. If it may and the time allows one, the copy
# is ended once waiting longer would cost that batch its place in --max-minutes. What it copied stays
# staged, and the batch copies the rest itself.
join_copier() {
  [ -n "$copier" ] || return 0
  if $1 && [ "$MAX_MINUTES" -ne 0 ] && ! over_budget; then
    local until=$((MAX_MINUTES * 60 - LONGEST - PRE_COPY_RESERVE))
    while kill -0 "$copier" 2> /dev/null; do
      if [ "$SECONDS" -ge "$until" ]; then
        echo "warning: the pre-copy beside the bridge step was ended to leave time for the next batch" >&2
        stop_copier
        return 0
      fi
      sleep 1
    done
  fi
  wait "$copier" || true
  copier=""
}

# --yield-backlog: whether the plan's last counts say to leave the locks to its collection. Any
# doubt about them means no: the journals' cap stops the plan too. A batch left half dispatched never
# waits: its removed claims can stop the plan's ticks, and with them the collection it would wait for.
yields_to_collect() {
  [ "$YIELD_BACKLOG" -ne 0 ] || return 1
  ! open_batch || return 1
  python3 -c '
import json, os, sys, time
path, backlog, under, age = sys.argv[1], *map(int, sys.argv[2:])
try:
    with open(path) as f:
        written = os.fstat(f.fileno()).st_mtime
        state = json.load(f)
    held, journals = len(state["held_since"]), state["journal_count"]
    if type(journals) is not int:
        raise ValueError("journal_count is not a number")
except (OSError, ValueError, KeyError, TypeError) as e:
    print(f"warning: no counts to hold a batch back by in {path}: {e!r}", file=sys.stderr)
    sys.exit(1)
if time.time() - written > age or held < backlog or journals >= under:
    sys.exit(1)
print(json.dumps({"event": "boinc_held_archive_yield", "collection_held": held, "journals": journals,
                  "yield_backlog": backlog, "yield_journals_under": under}))
' "$STATE_DIR/state.json" "$YIELD_BACKLOG" "$YIELD_JOURNALS" "$YIELD_STATE_SECS"
}

# --max-pause-mins: the pages the next batch asks for. Without it, always --pages.
# An --alongside batch's pause is its dispatch alone, so its size is no estimate for the other mode.
PAGES_FILE=$ARCHIVE/held-archive.pages
if $ALONGSIDE; then PAGES_FILE=$ARCHIVE/held-archive.alongside.pages; fi
# Seconds, for tests: USNM_HELD_ARCHIVE_MAX_PAUSE_SECS replaces --max-pause-mins' minutes.
MAX_PAUSE_SECS=${USNM_HELD_ARCHIVE_MAX_PAUSE_SECS:-$((MAX_PAUSE_MINS * 60))}
BATCH_PAGES=$PAGES
if [ "$MAX_PAUSE_MINS" -ne 0 ]; then
  BATCH_PAGES=$FIRST_BATCH_PAGES
  if [ -f "$PAGES_FILE" ]; then
    stored=$(cat "$PAGES_FILE" 2> /dev/null || true)
    [[ $stored =~ ^[0-9]{1,6}$ ]] && [ "$stored" -ge 1 ] && BATCH_PAGES=$stored
  fi
  [ "$BATCH_PAGES" -le "$PAGES" ] || BATCH_PAGES=$PAGES
  [ "$BATCH_PAGES" -ge "$MIN_BATCH_PAGES" ] || BATCH_PAGES=$MIN_BATCH_PAGES
  [ "$BATCH_PAGES" -le "$PAGES" ] || BATCH_PAGES=$PAGES
fi
# After a batch of $1 pages that took $2 seconds: the next batch's pages, kept for the next run too.
size_next_batch() {
  [ "$MAX_PAUSE_MINS" -ne 0 ] || return 0
  local done_pages=$1 secs=$2 next
  [ "$done_pages" -ge 1 ] || return 0
  [ "$secs" -ge 1 ] || secs=1
  next=$((done_pages * MAX_PAUSE_SECS / secs))
  [ "$next" -le $((done_pages * 2)) ] || next=$((done_pages * 2))
  [ "$next" -le "$PAGES" ] || next=$PAGES
  [ "$next" -ge "$MIN_BATCH_PAGES" ] || next=$MIN_BATCH_PAGES
  [ "$next" -le "$PAGES" ] || next=$PAGES
  BATCH_PAGES=$next
  printf '%s\n' "$next" > "$PAGES_FILE.tmp" && mv -f "$PAGES_FILE.tmp" "$PAGES_FILE" ||
    echo "warning: could not keep the batch size in $PAGES_FILE" >&2
  printf '{"event": "boinc_held_archive_batch_size", "pages": %s, "seconds": %s, "next_pages": %s, "max_pause_mins": %s}\n' \
    "$done_pages" "$secs" "$next" "$MAX_PAUSE_MINS"
}

size_after_batch() {
  if $resumed; then
    printf '{"event": "boinc_held_archive_batch_size", "pages": %s, "resumed": true, "next_pages": %s}\n' "$batch_pages" "$BATCH_PAGES"
  else
    size_next_batch "$batch_pages" "$paused_secs"
  fi
}

batches=() pages=0 held=0
out=$(mktemp)
# shellcheck disable=SC2154 # st is set in the trap itself
trap 'st=$?; rm -f "$out"; resume "$st"' EXIT
for i in $(seq 1 "$MAX_BATCHES"); do
  if [ "$i" -eq 1 ]; then
    # Held to the same test as the later batches: the pause, recovery bridges and the tick before
    # it can use the budget up.
    if $ALONGSIDE; then
      # Nothing is paused yet: a run whose recovery bridges used the budget up pauses nothing.
      # So does one whose tick did, and one whose pause did (its wait for a running tick) ends at
      # once, without the closing dry run: the controller starts again sooner.
      if over_budget; then BUDGET_ENDED=true; break; fi
      if operator_paused; then OPERATOR_PAUSED=true; break; fi
      ! $PRE_TICK || pre_batch_tick
      if over_budget; then BUDGET_ENDED=true; break; fi
      if operator_paused; then OPERATOR_PAUSED=true; break; fi
      if yields_to_collect; then YIELDED=true; break; fi
      if $SHORT_PAUSE; then
        pre_copy
        # It can take minutes, so everything is asked again.
        if over_budget; then BUDGET_ENDED=true; break; fi
        if operator_paused; then OPERATOR_PAUSED=true; break; fi
        if yields_to_collect; then YIELDED=true; break; fi
        ! $NOTHING_TO_TAKE || break
      fi
      pause_controller
      if over_budget; then BUDGET_ENDED=true; break; fi
    fi
    # An unfinished batch of failed pages is resumed whatever the budget: the controller starts
    # again when this run ends, and must not find it half done.
    { [ -n "$FAILED_BATCH" ] && open_batch; } || { over_budget && break; }
    # No tick before a batch of failed pages is resumed: its claims and journals may be half gone.
    if $PRE_TICK && ! $ALONGSIDE && [ -z "$FAILED_BATCH" ]; then
      tick_before_batch
      over_budget && break
    fi
  else
    # A batch under way is never cut short; the budget only keeps another from starting. It is
    # read again after the gap, which can itself take its --gap-mins and a tick's end.
    # --alongside: the controller runs, so the run ends without the closing dry run.
    if $ALONGSIDE && over_budget; then BUDGET_ENDED=true; break; fi
    over_budget && break
    if $ALONGSIDE; then
      # The controller has ticked beside the bridge step: that was the gap. The tick started
      # after the last pause is waited out with nothing paused; a later one, in pause_controller.
      join_started_tick
      if over_budget; then BUDGET_ENDED=true; break; fi
      if operator_paused; then OPERATOR_PAUSED=true; break; fi
      if yields_to_collect; then YIELDED=true; break; fi
      if $SHORT_PAUSE; then
        pre_copy
        # It can take minutes, so everything is asked again.
        if over_budget; then BUDGET_ENDED=true; break; fi
        if operator_paused; then OPERATOR_PAUSED=true; break; fi
        if yields_to_collect; then YIELDED=true; break; fi
        ! $NOTHING_TO_TAKE || break
      fi
      pause_controller
      if over_budget; then BUDGET_ENDED=true; break; fi
    elif [ "$GAP_MINS" -ne 0 ]; then
      gap
      over_budget && break
    elif $PRE_TICK; then
      tick_before_batch
      over_budget && break
    fi
  fi
  batch_start=$SECONDS
  # A dispatch that resumes the newest batch reports the whole manifest's pages but times only what was left, so its pace would
  # look too fast: it doesn't resize the next batch (#2156).
  resumed=false
  if open_batch; then resumed=true; fi
  refresh_checks
  mode=(--apply --confirm-controller-paused)
  ! $SHORT_PAUSE || mode+=(--short-pause)
  status=0
  dispatch_tool 0 "$out" "${HELD_ARGS[@]}" --min-age-hours "$MIN_AGE" --pages "$BATCH_PAGES" \
    ${FAILED_ARGS[@]+"${FAILED_ARGS[@]}"} ${CHECKS[@]+"${CHECKS[@]}"} "${mode[@]}" || status=$?
  [ "$status" -eq 0 ] || { cat "$out"; die "the dispatch step failed; it resumes when run again"; }
  cat "$out"
  n=$(field "$out" batch)
  [ "$n" != null ] || break
  [[ $n =~ ^[0-9]{4}$ ]] && { [ "$(field "$out" complete)" = true ] || { $SHORT_PAUSE && [ "$(field "$out" drained)" = true ]; }; } ||
    die "the dispatch step gave no complete receipt"
  # --short-pause: every blob is archived and deleted; the closing checks follow the pause.
  drained=false
  if [ "$(field "$out" complete)" != true ]; then drained=true; fi
  batch_pages=$(field "$out" pages)
  pages=$((pages + batch_pages))
  held=$((held + $(python3 -c '
import json, sys
print(sum(1 for p in json.load(open(sys.argv[1]))["pages"] if p.get("held")))
' "$ARCHIVE/batches/$n/manifest.json")))
  batches+=("$n")
  paused_secs=$((SECONDS - batch_start))
  if $ALONGSIDE; then
    let_locks_go
    start_controller || die "the controller did not start after batch $n's dispatch"
  fi
  ! $drained || finish_batch "$n"
  # Sized before the bridge step where the pause is already over: a pre-copy beside it copies as
  # many pages as the next batch takes.
  ! $ALONGSIDE || size_after_batch
  copy_beside
  bridge "$n"
  $ALONGSIDE || paused_secs=$((SECONDS - batch_start))
  # The longest batch so far is what the next one is expected to take.
  if ! $MEASURED || [ $((SECONDS - batch_start)) -gt "$LONGEST" ]; then LONGEST=$((SECONDS - batch_start)); fi
  MEASURED=true
  $ALONGSIDE || size_after_batch
  if [ "$i" -lt "$MAX_BATCHES" ]; then join_copier true; else join_copier false; fi
done
# After the last batch too, and when the budget ended the loop: with no pause of this run's own open,
# a stopped timer is an operator's.
if $ALONGSIDE && [ -z "$PAUSE_START" ] && operator_paused; then OPERATOR_PAUSED=true; fi
if $BUDGET_ENDED || $OPERATOR_PAUSED || $YIELDED; then
  ended=budget_ended
  ! $YIELDED || ended=yielded_to_collect
  ! $OPERATOR_PAUSED || ended=operator_paused
  printf '{"event": "boinc_held_archive", "batches": %s, "pages": %s, "held": %s, "%s": true, "closing_dry_run": "skipped"}\n' \
    "$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1].split()))' "${batches[*]:-}")" "$pages" "$held" "$ended"
  exit 0
fi
# The counts after: a dry run for the journals and what is left, and the state file.
# In the background as well, so a stop doesn't wait for it. It only reads, like the --skip-if-idle
# dry run, which runs with nothing paused: the archive lock and the tick lock are let go first, so
# the other plans tick while it reads (it can take minutes). This plan's timer stays stopped until
# the run ends, but not with --alongside, which pauses only for a dispatch: a last one that found no
# batch has its pause ended here. The run lock stays held, so no other archive starts. As a tick can change a
# journal while the dry run reads it (which the tool refuses), a failed dry run only leaves the
# counts out: every batch is already dispatched and bridged.
let_locks_go
if $ALONGSIDE && [ -n "$PAUSE_START" ]; then
  start_controller || die "the controller did not start before the closing dry run"
fi
python3 "$TOOL" dispatch "${HELD_ARGS[@]}" --min-age-hours "$MIN_AGE" --pages "$PAGES" \
  ${FAILED_ARGS[@]+"${FAILED_ARGS[@]}"} --config "$CONFIG" --state-dir "$STATE_DIR" --archive-dir "$ARCHIVE" --controller-unit "$UNIT" \
  ${CHECKS[@]+"${CHECKS[@]}"} > "$out" &
child=$!
status=0
wait "$child" || status=$?
child=""
if [ "$status" -ne 0 ]; then
  echo "warning: the closing dry run failed (status $status); the summary has no counts" >&2
  : > "$out"
fi
python3 -c '
import json, sys
lines = [json.loads(l) for l in open(sys.argv[1]) if l.startswith("{")]
d = lines[-1] if lines else {}
state = json.load(open(sys.argv[2]))
batches = sys.argv[3].split()
summary = {"event": "boinc_held_archive", "batches": batches, "pages": int(sys.argv[4]),
           "held": int(sys.argv[5]), "journals": d.get("journals"), "journal_cap": d.get("journal_cap"),
           "eligible_left": (d.get("pages") or {}).get("eligible"),
           "held_for_a_gold_report": ((d.get("pages") or {}).get("skipped") or {}).get("held_for_a_gold_report"),
           "state": {k: len(state.get(k) or {}) for k in ("claims", "selected", "held_since", "archived_held")}}
if not lines:
    summary["closing_dry_run"] = "failed"
print(json.dumps(summary, sort_keys=True))
' "$out" "$STATE_DIR/state.json" "${batches[*]:-}" "$pages" "$held"
