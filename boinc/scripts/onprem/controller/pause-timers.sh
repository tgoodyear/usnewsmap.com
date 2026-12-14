#!/usr/bin/env bash
# Pauses every plan's controller timer and every held-page archive timer on the controller
# host, and later starts exactly the ones it stopped (#2052). On 19 Nov 2026 a cutover stopped
# the controllers and the archive timers, started the plan timers again and left the six
# archive timers stopped: with no archive running the dispatch journals grew toward their cap.
# The list of what was running is kept in one file, so a resume cannot leave a timer out and a
# timer an operator had stopped before the pause stays stopped.
#
#   pause-timers.sh --action pause|resume|show [--file FILE] [--wait-mins N]
#
# pause, in this order:
#   1. Refuses if FILE exists: an earlier pause has not been resumed, and a second list would
#      hold none of the timers the first one stopped.
#   2. Lists the active archive timers (usnm-boinc-held-archive.timer and each plan's
#      usnm-boinc-held-archive@PLAN.timer or older usnm-boinc-held-archive-PLAN.timer), writes
#      them to FILE and stops them.
#   3. Waits for every archive run to end, scheduled or hand-run (usnm-held-archive-*). A run
#      stops main's controller timer and starts it again when it ends, so the controller timers
#      are listed only after this.
#   4. Lists the active controller timers (usnm-boinc-priority-controller@PLAN.timer), adds
#      them to FILE and stops them.
#   5. Waits for every running tick to end.
#   A wait is at most --wait-mins (default 60) for steps 3 and 5 together. If it runs out, or a
#   stop fails, every timer already stopped is started again, FILE is removed and the script
#   fails: nothing is left half paused. If one of those starts fails too, FILE is kept so that
#   resume can start the timer later. An interrupt (INT, TERM, HUP) during a pause is undone
#   the same way, at the latest one poll (10 seconds) after the signal.
#
# pause and resume hold an exclusive lock on FILE.lock from start to end, and fail at once if
# another one holds it: a resume during a pause's wait would start timers the pause then
# reports as stopped.
#
# resume starts each timer in FILE, the controller timers first, then removes FILE. If a start
# fails, FILE is kept and the script fails, so it can be run again. It accepts a list the
# older runbook commands wrote (one unit name a line).
#
# show prints FILE, or nothing when there is no pause on record.
#
# FILE is /root/controller-timers.txt by default, the name the runbooks in
# docs/boinc/server/batch-scheduler.md use. It outlives a reboot. After one, the enabled timers
# are running again whatever FILE says: resume (a start of a running timer changes nothing) or
# remove FILE before the next pause.
#
# Each action ends with one boinc_controller_pause JSON line naming the timers.
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() { echo "error: $*" >&2; exit 1; }

ACTION=""
FILE=/root/controller-timers.txt
WAIT_MINS=60
# Seconds between two looks at a running archive or tick (the variable is for tests).
POLL_SECS=${USNM_PAUSE_TIMERS_POLL_SECS:-10}
ARCHIVE_TIMERS='usnm-boinc-held-archive*.timer'
ARCHIVE_SERVICES=('usnm-boinc-held-archive*.service' 'usnm-held-archive-*.service')
CONTROLLER_TIMERS='usnm-boinc-priority-controller@*.timer'
CONTROLLER_SERVICES='usnm-boinc-priority-controller@*.service'
# A unit name this script may start or stop: one of the two timer families above.
TIMER_NAME='^usnm-boinc-(held-archive[A-Za-z0-9@_.-]*|priority-controller@[A-Za-z0-9_.-]+)\.timer$'
while [ $# -gt 0 ]; do
  case $1 in
    --action) [ $# -ge 2 ] || usage; ACTION=$2; shift 2 ;;
    --file) [ $# -ge 2 ] || usage; FILE=$2; shift 2 ;;
    --wait-mins) [ $# -ge 2 ] || usage; WAIT_MINS=$2; shift 2 ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
[[ $WAIT_MINS =~ ^[0-9]{1,4}$ ]] && [ "$((10#$WAIT_MINS))" -ge 1 ] || die "--wait-mins is 1 to 9999"
[[ $POLL_SECS =~ ^[0-9]{1,3}$ ]] && [ "$POLL_SECS" -ge 1 ] || die "USNM_PAUSE_TIMERS_POLL_SECS is 1 to 999"
# Seconds, for tests: USNM_PAUSE_TIMERS_WAIT_SECS replaces --wait-mins.
WAIT_SECS=${USNM_PAUSE_TIMERS_WAIT_SECS:-$((10#$WAIT_MINS * 60))}
[[ $WAIT_SECS =~ ^[0-9]{1,6}$ ]] || die "USNM_PAUSE_TIMERS_WAIT_SECS is a number of seconds"

# The units matching the patterns in the given states, one a line. A failure to ask systemd
# fails the script: an empty answer must mean that nothing matched.
list_units() {
  local states=$1 listed
  shift
  listed=$(systemctl list-units --all --plain --no-legend --full --no-pager "--state=$states" "$@") ||
    die "systemctl list-units failed"
  awk 'NF { print $1 }' <<< "$listed"
}
# The timers in FILE, one a line, each checked to be a name this script handles.
recorded() {
  local unit
  while IFS= read -r unit || [ -n "$unit" ]; do
    [ -n "$unit" ] || continue
    [[ $unit =~ $TIMER_NAME ]] || die "$FILE: $unit is not a controller or archive timer"
    echo "$unit"
  done < "$FILE"
}
report() {
  local action=$1
  shift
  python3 -c 'import json, sys; print(json.dumps({"event": "boinc_controller_pause", "action": sys.argv[1], "file": sys.argv[2], "timers": sys.argv[3:]}))' \
    "$action" "$FILE" "$@"
}

STOPPED=()
# Undoes a pause that could not finish, then fails.
give_up() {
  local unit failed=()
  trap - INT TERM HUP
  for unit in ${STOPPED[@]+"${STOPPED[@]}"}; do
    systemctl start "$unit" || failed+=("$unit")
  done
  [ ${#failed[@]} -eq 0 ] ||
    die "$* (could not start ${failed[*]} again. $FILE is kept: run --action resume)"
  rm -f "$FILE"
  die "$* (nothing is left paused)"
}
stop_and_record() {
  local unit
  for unit in "$@"; do
    [[ $unit =~ $TIMER_NAME ]] || give_up "systemd listed $unit, which is not a controller or archive timer"
    echo "$unit" >> "$FILE"
    STOPPED+=("$unit")
    systemctl stop "$unit" || give_up "could not stop $unit"
  done
}
# Waits until no unit matching the patterns is running, within what is left of --wait-mins.
# "active" counts: a hand-run archive started as a simple service is active while it runs.
wait_for_end() {
  local what=$1 running
  shift
  while true; do
    running=$(list_units active,activating,deactivating,reloading "$@") || give_up "could not list the running units"
    [ -n "$running" ] || return 0
    [ "$SECONDS" -lt "$WAIT_SECS" ] ||
      give_up "$what still running after $WAIT_MINS minutes: $(tr '\n' ' ' <<< "$running")"
    sleep "$POLL_SECS"
  done
}
# Stops and records every active timer matching the pattern.
stop_active() {
  local listed timers=()
  listed=$(list_units active "$1") || give_up "could not list the active timers"
  [ -z "$listed" ] || mapfile -t timers <<< "$listed"
  stop_and_record ${timers[@]+"${timers[@]}"}
}

# One pause or resume at a time on this FILE. The lock file stays, empty.
take_lock() {
  exec 9>> "$FILE.lock" || die "could not open $FILE.lock"
  flock --nonblock 9 || die "another pause or resume holds $FILE.lock"
}

case $ACTION in
  pause)
    take_lock
    [ ! -e "$FILE" ] || die "$FILE exists: an earlier pause was not resumed. Run --action resume first, or remove the file if the host was rebooted since"
    : > "$FILE" || die "could not write $FILE"
    trap 'give_up "interrupted"' INT TERM HUP
    stop_active "$ARCHIVE_TIMERS"
    wait_for_end "a held-page archive is" "${ARCHIVE_SERVICES[@]}"
    stop_active "$CONTROLLER_TIMERS"
    wait_for_end "a controller tick is" "$CONTROLLER_SERVICES"
    trap - INT TERM HUP
    report paused ${STOPPED[@]+"${STOPPED[@]}"}
    ;;
  resume)
    take_lock
    [ -f "$FILE" ] || die "no $FILE: no pause is on record"
    listed=$(recorded)
    timers=()
    [ -z "$listed" ] || mapfile -t timers <<< "$listed"
    # The controller timers first: an archive run does nothing while main's timer is stopped.
    ordered=()
    for unit in ${timers[@]+"${timers[@]}"}; do
      case $unit in usnm-boinc-priority-controller@*) ordered+=("$unit") ;; esac
    done
    for unit in ${timers[@]+"${timers[@]}"}; do
      case $unit in usnm-boinc-priority-controller@*) ;; *) ordered+=("$unit") ;; esac
    done
    failed=()
    for unit in ${ordered[@]+"${ordered[@]}"}; do
      systemctl start "$unit" || failed+=("$unit")
    done
    [ ${#failed[@]} -eq 0 ] || die "could not start ${failed[*]}. $FILE is kept: run --action resume again"
    rm -f "$FILE"
    report resumed ${ordered[@]+"${ordered[@]}"}
    ;;
  show)
    [ ! -f "$FILE" ] || recorded
    ;;
  *) usage ;;
esac
