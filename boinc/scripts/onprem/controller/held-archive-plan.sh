#!/usr/bin/env bash
# The held-page archive of one plan other than main (#2052), as
# usnm-boinc-held-archive@PLAN.service runs it on the controller host. It works out the plan's
# arguments from its name, as controller-tick.sh does for a tick, and runs ../held-archive.sh
# with them:
#
#   --config            CONFIG_DIR/boinc-priority-controller.PLAN.json
#   --state-dir         STATE_PARENT/usnm-priority-controller.PLAN
#   --check-state-dir   every other plan's state directory that has a state.json: main's
#                       (STATE_PARENT/usnm-priority-controller) and each sibling
#                       usnm-priority-controller.OTHER, so a page another plan has claimed or
#                       selected is never archived (#1713). held-archive.sh's own default only
#                       finds the siblings of main's directory, so a plan's unit names them.
#   --check-state-family  main's directory, so held-archive.sh also checks a plan that writes
#                       its first state.json while the run lets its lock go.
#
#   held-archive-plan.sh --plan PLAN [--config-dir DIR] [--state-parent DIR] [--script FILE]
#                        [--print-command]
#
# The run's other flags are DEFAULT_FLAGS below: the main plan's unit file flags and
# --skip-if-idle, so a plan with nothing to archive pauses nothing (#2131). A plan that needs
# others has them in CONFIG_DIR/boinc-held-archive.PLAN.flags, which replaces the defaults: one
# or more arguments a line, split on spaces, nothing expanded, blank lines and lines starting
# with # skipped. --config, --state-dir, --check-state-dir, --check-state-family and --tool are this script's and are
# refused there.
#
# main is refused: its archive is usnm-boinc-held-archive.service, whose flags are in that unit
# file. --print-command prints the command, one argument a line, and runs nothing. --script is
# the held-archive.sh to run (default: the one in this script's parent directory).
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() {
  printf '{"event": "boinc_held_archive_failure", "error": %s}\n' "$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$*")"
  echo "error: $*" >&2
  exit 1
}

HERE=$(cd "$(dirname "$0")" && pwd)
DEFAULT_FLAGS=(--skip-if-busy --skip-if-idle --pages 2000 --max-batches 10 --gap-mins 10 --max-pause-mins 30
  --max-minutes 55 --lock-wait-mins 30)
PLAN=""
CONFIG_DIR=/etc/usnm
STATE_PARENT=/var/lib
SCRIPT=$(cd "$HERE/.." && pwd)/held-archive.sh
PRINT=false
while [ $# -gt 0 ]; do
  case $1 in
    --plan) [ $# -ge 2 ] || usage; PLAN=$2; shift 2 ;;
    --config-dir) [ $# -ge 2 ] || usage; CONFIG_DIR=$2; shift 2 ;;
    --state-parent) [ $# -ge 2 ] || usage; STATE_PARENT=$2; shift 2 ;;
    --script) [ $# -ge 2 ] || usage; SCRIPT=$2; shift 2 ;;
    --print-command) PRINT=true; shift ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
# The same names controller-tick.sh accepts for a plan (a systemd instance name).
[[ $PLAN =~ ^[a-z0-9][a-z0-9-]{0,63}$ ]] || die "--plan is a plan name: lower-case letters, digits and -"
[ "$PLAN" != main ] || die "main's archive is usnm-boinc-held-archive.service, not an instance of the per-plan unit"
CONFIG=$CONFIG_DIR/boinc-priority-controller.$PLAN.json
STATE_MAIN=$STATE_PARENT/usnm-priority-controller
STATE_DIR=$STATE_MAIN.$PLAN
FLAGS_FILE=$CONFIG_DIR/boinc-held-archive.$PLAN.flags
[ -f "$CONFIG" ] || die "plan $PLAN has no configuration $CONFIG"
[ -d "$STATE_DIR" ] || die "plan $PLAN has no state directory $STATE_DIR"
[ -f "$SCRIPT" ] || die "no $SCRIPT"

FLAGS=("${DEFAULT_FLAGS[@]}")
if [ -e "$FLAGS_FILE" ] || [ -L "$FLAGS_FILE" ]; then
  [ -f "$FLAGS_FILE" ] && [ ! -L "$FLAGS_FILE" ] || die "$FLAGS_FILE is not a regular file"
  FLAGS=()
  while IFS= read -r line || [ -n "$line" ]; do
    case $line in '' | '#'*) continue ;; esac
    # Split on spaces only, with no globbing or expansion.
    IFS=' ' read -ra words <<< "$line"
    for word in ${words[@]+"${words[@]}"}; do
      case $word in
        --config | --config=* | --state-dir | --state-dir=* | --check-state-dir | --check-state-dir=* | --check-state-family | --check-state-family=* | --tool | --tool=*)
          die "$FLAGS_FILE sets ${word%%=*}, which the plan's name decides" ;;
      esac
      FLAGS+=("$word")
    done
  done < "$FLAGS_FILE"
fi

CHECKS=()
for dir in "$STATE_MAIN" "$STATE_MAIN".*; do
  [ "$dir" != "$STATE_DIR" ] || continue
  [ -f "$dir/state.json" ] && CHECKS+=(--check-state-dir "$dir")
done
COMMAND=(/usr/bin/env bash "$SCRIPT" --config "$CONFIG" --state-dir "$STATE_DIR"
  ${CHECKS[@]+"${CHECKS[@]}"} --check-state-family "$STATE_MAIN" ${FLAGS[@]+"${FLAGS[@]}"})
if $PRINT; then
  printf '%s\n' "${COMMAND[@]}"
  exit 0
fi
# exec, so the archive is the unit's main process: on a stop only it gets SIGTERM (KillMode=mixed)
# and it resumes the controller itself.
exec "${COMMAND[@]}"
