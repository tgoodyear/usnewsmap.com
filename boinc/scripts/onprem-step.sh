#!/usr/bin/env bash
# Run one BOINC bridge step on the on-prem BOINC host (#942), in place of the Azure bridge job
# that boinc/scripts/start-boinc-bridge.sh starts. Same arguments, so the priority controller's
# step_command can point here:
#
#   onprem-step.sh --env prod --target bridge --step submit --var JOB_ID=<id> --wait-mins 30
#
# The step runs in a container from the bridge image named by SERVER_IMAGE in
# $USNM_BOINC_CONF/server.env (the image the server runs), with the settings in
# $USNM_BOINC_CONF/bridge.env (KEY_VAULT_NAME, DB_HOST, DB_NAME, MASTER_HOST, PROJECT_DIR,
# HANDOFF_DIR and the Arc identity endpoints) plus BRIDGE_STEP and each --var. It mounts the
# project tree, the database's CA and the Arc agent's challenge directory, as the server does.
#
# One step at a time, as the Azure job's start guard allows: a second caller fails while a step
# holds the lock. The host may opt into bounded queuing with
# USNM_BOINC_STEP_LOCK_WAIT_SECS (0..300; default 0). A caller may ask for longer for one step
# with --lock-wait-secs N (0..1200), which replaces that setting for the step. Waiting consumes
# the --wait-mins budget rather than extending it. --what-if prints the settings and runs nothing.
# --target is bridge, publish or handoff.
#
# quality-stage is the exception to that lock (#1415): it takes a lock of its own, so one stage
# runs at a time while the other steps go on. It uses no database, secrets or project files and
# writes only its campaign's tree, where a unit counts once its quality.json is in place and
# later steps wait for that or for `submitted`. It takes about two minutes per 200 pages (#529).
# $CONF/stage-image may name another image for it, as sha256:<image id>, like handoff-image.
#
# qwen-models is another: it reads and checksums the several GiB of a native Qwen or Xiaomi
# target's shared model files and needs no database, so it too takes a lock of its own. A
# qwen-submit for such a target (QWEN_TARGET=native-..., by --var or in bridge.env) runs it first,
# within its own --wait-mins, and only then waits for the step lock; the submission then reads no
# model file that has not changed since. If the check fails, or another one holds its lock for
# longer than the lock wait, nothing is submitted: the files are not read under the step lock
# instead. Only with a server image that has no such step does qwen-submit check them itself under
# the lock, as it did before. A qwen-submit whose plan classes are all closed submits nothing;
# --var QWEN_BEFORE_OPENING=1 sends a set whose range is opened straight after.
#
# The hand-off steps are the other exception: they take a lock of their own, because they touch
# Azure storage, Cosmos and the queues only, and the controller, their one caller, runs one at a
# time, and so do spool-out and batch-inventory, the controller's two bridge steps that create no
# workunits. They read the project and the database and write the hand-off container, and the
# hand-off root's own lock covers the few job records they change. So a long collect doesn't
# keep submits and publishing waiting, and an hour's native publication, which holds the step lock
# for 10 minutes, doesn't fail a tick after the lock wait.
#
# --target handoff --step claim|renew|retire-settled|release|dead-letter|deadline-retry|collect|export|line-report runs the hand-off
# job's command (#967 phase 3),
# boinc/images/bridge/handoff-job.sh from the same bridge image, in place of the
# Azure hand-off job (infra/modules/boinc-handoff-job.bicep). Its settings are the job's own,
# in $CONF/handoff.env: HANDOFF_URL COSMOS_ENDPOINT CURATED_URL REFERENCE_URL OUT_URL
# QUEUE_URL, plus the Arc identity endpoints IDENTITY_ENDPOINT and IMDS_ENDPOINT (the host's
# own Arc machine identity holds the job's grants, boinc-handoff-runner.bicep). $CONF/handoff-image
# may name another image for these steps, as sha256:<image id>, so a hand-off fix needn't wait for a
# server image. It gets
# HANDOFF_STEP and only the step's own inputs, mounts only the Arc agent's challenge
# directory: no project tree, no database, no Key Vault. texts-export still runs in Azure.
#
# --target handoff --step archive-list|archive-read|archive-delete|archive-write (#1367) lists, reads,
# deletes and creates the per-job hand-off objects (dispatch/jobs/<id>/, dispatch/quarantine/<id>/,
# spool/<id>/) in the local root, for the held-page archive and the cross-build fetch on the
# controller host (boinc/scripts/handoff_archive.py, reached through handoff_ssh.py). The two
# reads take no lock. The two changes take the hand-off lock like collect, and the controller's
# LOCK_HOLDER and LOCK_GENERATION fence them.
#
# --target scans --step receive (#1116) reads a tar of scans from stdin, as the controller's push
# sends them over ssh: copies of the scan fetcher's files, named keep/<batch>/<lccn>/<date>/<ed>/
# <seq>.<jp2|jpg> with their .json sidecars. A line export's staging tree (#1621, usnm-boinc
# line-stage) adds each page's LoC ALTO, loc-alto/<lccn>/<yyyy>/<mm>/<dd>/ed-<n>/seq-<m>/ocr.xml,
# and its prefetch manifest, manifests/<name>/manifest.parquet. A GHN line export's tree (#1622,
# usnm-boinc line-stage-ghn) has each page's line boxes, line-boxes/ghn/<doc id>/boxes.jsonl, in
# place of the ALTO. Only that layout is taken
# (regular files, size capped); each is written to $USNM_BOINC_SCAN_STAGE (default
# /srv/usnm-boinc/project/handoff-scans) through a temporary name, and staged files older than 4
# days are pruned, by the first receive of each hour. The hand-off export reads them (mounted read-only as /scans), and the
# bridge's submit takes a job's page from them, so no scan goes through Azure. The BOINC host
# never reads /tank/ocr itself.
#
# --target archive --step bridge --var ARCHIVE_BATCH=<NNNN> (#835) runs archive_history.py's
# bridge step for one batch the controller host's held-page archive dispatched
# (boinc/scripts/onprem/held-archive.sh, over ssh). It reads a tar of that batch's manifest.json
# and receipts/dispatch.json from stdin, and nothing else, into
# $USNM_BOINC_ARCHIVE_ROOT/batches/<NNNN> (default /srv/usnm-boinc/project/archive). A batch
# already there must have the same two files. Then it runs the tool installed there,
# $USNM_BOINC_ARCHIVE_ROOT/archive_history.py, as a dry run and then with --apply. The tool
# holds the bridge step locks itself, so this step takes none of them. A batch whose bridge
# receipt already names the same manifest is done: the step prints that receipt and changes
# nothing. The db step stays an operator's, as root on the host (#1587).
# When $CONF/archive-leave-kept-pages exists (#2508; it does not by default), the apply also gets
# --leave-kept-pages and each directory of $CONF/kept-scans as --kept-root: a job's copy of its
# scan is then removed and not archived when the kept store holds the same bytes. The dry run
# does not look at the kept store. --time-limit-mins tells the tool about --wait-mins, and
# --scan-stage names the staging tree: a file on its filesystem never counts as a kept copy.
# A second --var ARCHIVE_LOCK_WAIT_MINS=<N> is how long the apply waits for those locks (the
# tool's --lock-wait-mins; its default, 30 minutes, without it).
# A last --var ARCHIVE_SLICE_SECS=<N> (held-archive.sh --alongside) runs the apply beside the
# controller's ticks: the tool holds the locks for about N seconds at a time (--slice-secs, with
# the hand-off root as --dispatch-root). There is no dry run then: it reads and hashes every file
# of the batch, as the apply does before it moves anything. An installed tool without the option
# refuses it and changes nothing.
#
# --target archive --step lock-wait [--var ARCHIVE_LOCK_WAIT_MINS=<N>] (#2118) changes nothing: it
# runs the installed tool's bridge-locks step, which waits until the locks the bridge step's
# apply takes are all free at once and lets them go. The controller host's archive asks this
# before it pauses its controller (held-archive.sh --bridge-lock-wait-mins), so a wait for a
# ship or a collect that holds the step lock is not spent with the controller stopped. It
# reads nothing from stdin.
#
# --target publish --step publish --image <appver image or sha256:<id>> publishes an app version (#961), as the
# Azure publish job did: the image's own publish-appver.sh runs with the host's settings and
# mounts and APPVER_REUSE_PROJECT=1 (the only --var it takes, 0 or 1). It is refused over ssh.
#
# Called over ssh with a forced command (the controller's key may run nothing else), use
# --from-ssh: the arguments come from SSH_ORIGINAL_COMMAND, split without a shell.
set -euo pipefail
# On a terminal bash writes the window's height over the first of LINES, the host's settings below.
shopt -u checkwinsize
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
die() { echo "error: $*" >&2; exit 1; }

# Over ssh the controller's key may set only the inputs the controller's bridge steps take
# (boinc/scripts/batch_scheduler.py). Run as root on the host, any step input is allowed, but
# never a variable that steers the shell, the loader or an interpreter in the container.
# JOB_UNITS and BUNDLE_APP_VERSION: OCR bundles (#1059), checked by bridge-job.sh.
# NATIVE_UNITS: native OCR units, each for one host (#1780). The controller picks the host, and
# usnm-boinc submit creates the unit only if the trust list admits that host.
# GIVE_UP_REFUSED: settles only jobs the server's own checks refuse (docs/boinc/server/job-gate.md).
SSH_VARS=" BATCH_NONCE BUNDLE_APP_VERSION GIVE_UP_REFUSED HANDOFF_SPOOL HANDOFF_SPOOLS HANDOFF_URL JOB_ID JOB_IDS JOB_UNITS NATIVE_UNITS "
# The Surya steps of the controller's Surya plan (#968) take their own, and only these.
SSH_SURYA_CROPS_VARS=" SURYA_CAMPAIGN QUALITY_CAMPAIGN SURYA_ENGINE_IMAGE SURYA_ENGINE_LLAMA SURYA_ENGINE_WEIGHTS SURYA_MAX SURYA_TIMEOUT_SECS "
SSH_SURYA_SUBMIT_VARS=" SURYA_CAMPAIGN SURYA_MAX "
# The controller's gold onboarding (#901): issue gold units to untrusted hosts, then admit the
# ones that pass. Never a threshold, a challenge hash, a target host or a spool. GOLD_NATIVE=1
# (#1780) makes it a native campaign for every able host, and names none.
SSH_GOLD_ONBOARD_VARS=" GOLD_CAMPAIGN GOLD_LANGUAGE GOLD_PROFILE GOLD_ENGINE_IMAGE GOLD_ENGINE_BASE GOLD_ENGINE_VERSION GOLD_MAX_HOSTS GOLD_NATIVE "
# Native spot checks (#1863): the controller names the pages and peers; usnm-boinc checks them
# against the trust list and the build list. Never a trust hold's release, which is an operator's.
SSH_NATIVE_SPOT_VARS=" BATCH_NONCE HANDOFF_URL NATIVE_SPOT_SUBMIT NATIVE_SPOT_CHECK "
# Container spot checks (#1934): the same, for usnm_ocr pages, with the hosts that may be peers
# and the step's time budget.
SSH_CONTAINER_SPOT_VARS=" BATCH_NONCE HANDOFF_URL CONTAINER_SPOT_SUBMIT CONTAINER_SPOT_CHECK CONTAINER_SPOT_ACTIVE CONTAINER_SPOT_BUDGET_SECS "
# The hand-off steps take the inputs the controller gives them (batch_scheduler.py's claim,
# renew, release, collect and export), over ssh or not.
HANDOFF_CLAIM_VARS=" HANDOFF_MANIFEST CLAIM_NONCE CLAIM_MAX CLAIM_QUEUES CLAIM_LEASE_HOURS CLAIM_LANGUAGES "
HANDOFF_RELEASE_VARS=" HANDOFF_DOCS "
# Renewing held claims' leases (#2146): the claims, the lease and the summary's nonce.
HANDOFF_RENEW_VARS=" HANDOFF_RENEW CLAIM_LEASE_HOURS RENEW_NONCE "
# Retiring settled claims (stale-claim design, 13 Dec 2026): the claims, the nonce and the
# confirmation (a dry run without RETIRE_CONFIRM), the re-reads to settle with it, and the
# claims a journal of their page settled for good (an archived run's, or another plan's).
HANDOFF_RETIRE_VARS=" HANDOFF_RETIRE RETIRE_NONCE RETIRE_CONFIRM HANDOFF_REREAD HANDOFF_SETTLED "
HANDOFF_DEAD_LETTER_VARS=" JOB_IDS SOURCE_TRUNCATED_DOCS "
# An operator's settlement of a page claimed again after its dead letter (#1417), as root on the
# host only: never the controller's key.
HANDOFF_DEAD_LETTER_OPERATOR_VARS="SUPERSEDES_FAILED_JOB CONFIRM_MESSAGE_SHA256 "
# Its other choice, retrying that page with another page deadline (#1417): root on the host only.
HANDOFF_DEADLINE_RETRY_VARS=" SUPERSEDES_FAILED_JOB TIMEOUT_SECS CONFIRM_MESSAGE_SHA256 "
# A controller-side retry of a failed container page (#1938): root on the host only. The
# journal copy is a host directory, mounted read-only; the container sees /retry-journal.
HANDOFF_RETRY_VARS=" RETRY_JOB RETRY_JOBS RETRY_IMAGE RETRY_APP_VERSION RETRY_REASON RETRY_REVIEWED RETRY_NONCE RETRY_TIMEOUT_SECS RETRY_TARGET_HOSTS RETRY_JOURNAL_DIR RETRY_DRY_RUN "
HANDOFF_COLLECT_VARS=" JOB_ID JOB_IDS HOST_ID COLLECT_PARALLEL COLLECT_GROUP_JOBS "
# The line jobs' check (#1621), as root on the host: it only reads.
HANDOFF_LINE_REPORT_VARS=" JOB_IDS "
HANDOFF_EXPORT_VARS=" HANDOFF_PAGES HANDOFF_BATCH HANDOFF_BATCHES EXPORT_TOGETHER HANDOFF_JOB_PAGES HANDOFF_PLAN HANDOFF_MANIFEST ENGINE_IMAGE HANDOFF_SCANS HANDOFF_SCANS_IN_PLACE HANDOFF_JOBS HANDOFF_CLAIMS HANDOFF_DEADLINE_RETRIES HANDOFF_LINE_READ HANDOFF_LINE_WORDS HANDOFF_TIMEOUT_SECS HANDOFF_COLUMN_CUT HANDOFF_REREAD_PAGES HANDOFF_REREAD_LIST_SHA256 "
# handoff.env must set these, as the Azure job sets them (its AZURE_CLIENT_ID is Container
# Apps' identity; the Arc identity needs none).
HANDOFF_HOST_VARS=" HANDOFF_URL COSMOS_ENDPOINT CURATED_URL REFERENCE_URL OUT_URL QUEUE_URL IDENTITY_ENDPOINT IMDS_ENDPOINT "
# What it may set besides: the exporter build on new records (docs/boinc/server/job-gate.md), and
# the claim steps' writes to the page table (docs/boinc/server/page-table.md).
HANDOFF_HOST_OPTIONAL_VARS=" USNM_RECORD_EXPORTER_BUILD USNM_PAGE_TABLE_WRITE "
CONTROL_VARS='^(BASH.*|ENV|SHELLOPTS|BASHOPTS|PS[0-9]|PROMPT_COMMAND|IFS|PATH|CDPATH|GLOBIGNORE|HOME|TMPDIR|LD_.*|PYTHON.*|PERL.*|RUBY.*|NODE_.*|LANG|LC_.*|TZ|HOSTALIASES|SSL_.*|CURL_.*|HTTPS?_PROXY|NO_PROXY|ALL_PROXY|IDENTITY_.*|IMDS_.*|AZURE_.*|MYSQL.*|RCLONE_.*)$'

CONF=${USNM_BOINC_CONF:-/etc/usnm-boinc}
# Where the step lock and the step's env file go (a scratch directory in the tests).
RUN_DIR=${USNM_BOINC_STEP_RUN:-/run}
LOCK_WAIT_ARG=""
ENV_NAME="" STEP="" WAIT_MINS="" WHAT_IF=false TARGET=bridge FROM_SSH=false NARGS=$# APPVER_IMAGE=""
VARS=()
while [ $# -gt 0 ]; do
  case $1 in
    --from-ssh) FROM_SSH=true; shift ;;
    --env) [ $# -ge 2 ] || usage; ENV_NAME=$2; shift 2 ;;
    --step) [ $# -ge 2 ] || usage; STEP=$2; shift 2 ;;
    --target) [ $# -ge 2 ] || usage; TARGET=$2; shift 2 ;;
    --image) [ $# -ge 2 ] || usage; APPVER_IMAGE=$2; shift 2 ;;
    --var) [ $# -ge 2 ] || usage; VARS+=("$2"); shift 2 ;;
    --wait-mins)
      [ $# -ge 2 ] || usage
      [[ $2 =~ ^[0-9]+$ ]] && [ $((10#$2)) -ge 1 ] || die "--wait-mins is a number of minutes"
      WAIT_MINS=$((10#$2)); shift 2 ;;
    --lock-wait-secs)
      [ $# -ge 2 ] || usage
      [[ $2 =~ ^[0-9]{1,4}$ ]] && [ $((10#$2)) -le 1200 ] || die "--lock-wait-secs is 0..1200"
      LOCK_WAIT_ARG=$((10#$2)); shift 2 ;;
    --what-if) WHAT_IF=true; shift ;;
    -h | --help) usage ;;
    *) die "unknown argument: $1" ;;
  esac
done
if $FROM_SSH; then
  # The forced command is `onprem-step.sh --from-ssh` and nothing else; the real arguments are
  # the client's command, split without a shell, and checked like any others on the re-exec.
  [ "$NARGS" -eq 1 ] && [ -n "${SSH_ORIGINAL_COMMAND:-}" ] || die "--from-ssh takes its arguments from SSH_ORIGINAL_COMMAND"
  args=()
  while IFS= read -r a; do args+=("$a"); done < <(python3 -c 'import shlex, sys; print("\n".join(shlex.split(sys.argv[1])))' "$SSH_ORIGINAL_COMMAND")
  # The controller may send the command name first; drop it.
  case ${args[0]:-} in onprem-step.sh | */onprem-step.sh | usnm-boinc-step) args=("${args[@]:1}") ;; esac
  for a in ${args[@]+"${args[@]}"}; do [ "$a" != --from-ssh ] || die "--from-ssh once only"; done
  USNM_BOINC_STEP_FROM_SSH=1 exec "$0" ${args[@]+"${args[@]}"}
fi
[ -n "$ENV_NAME" ] && [ -n "$STEP" ] || usage
[[ $ENV_NAME =~ ^[a-z][a-z0-9-]{0,30}$ ]] || die "--env is an environment name"
case $TARGET in
  bridge) [ -z "$APPVER_IMAGE" ] || die "--image is for --target publish" ;;
  scans)
    [ "$STEP" = receive ] || die "--target scans takes --step receive"
    [ -z "$APPVER_IMAGE" ] && [ ${#VARS[@]} -eq 0 ] || die "--target scans takes no --image or --var" ;;
  archive)
    [ -z "$APPVER_IMAGE" ] || die "--image is for --target publish"
    # How long the tool waits for the bridge step locks, in minutes (its own default without it).
    ARCHIVE_LOCK_WAIT="" ARCHIVE_SLICE=""
    case $STEP in
      bridge)
        # The optional two in this order, each once and each its own --var: every element is
        # matched whole, as one that holds two settings must not pass.
        next=1
        if [[ ${VARS[next]-} =~ ^ARCHIVE_LOCK_WAIT_MINS=([0-9]{1,4})$ ]]; then
          ARCHIVE_LOCK_WAIT=${BASH_REMATCH[1]} next=$((next + 1))
        fi
        if [[ ${VARS[next]-} =~ ^ARCHIVE_SLICE_SECS=([0-9]{1,2})$ ]]; then
          ARCHIVE_SLICE=${BASH_REMATCH[1]} next=$((next + 1))
        fi
        [[ ${VARS[0]-} =~ ^ARCHIVE_BATCH=[0-9]{4}$ ]] && [ ${#VARS[@]} -eq "$next" ] ||
          die "--target archive --step bridge takes --var ARCHIVE_BATCH=<NNNN>, then at most --var ARCHIVE_LOCK_WAIT_MINS=<N> and --var ARCHIVE_SLICE_SECS=<N>, and nothing else" ;;
      lock-wait)
        [ ${#VARS[@]} -eq 0 ] ||
          { [ ${#VARS[@]} -eq 1 ] && [[ ${VARS[0]} =~ ^ARCHIVE_LOCK_WAIT_MINS=[0-9]{1,4}$ ]]; } ||
          die "--target archive --step lock-wait takes at most --var ARCHIVE_LOCK_WAIT_MINS=<N>"
        [ ${#VARS[@]} -eq 0 ] || ARCHIVE_LOCK_WAIT=${VARS[0]#*=} ;;
      *) die "--target archive takes --step bridge or --step lock-wait" ;;
    esac ;;
  publish)
    [ "${USNM_BOINC_STEP_FROM_SSH:-}" != 1 ] || die "--target publish isn't allowed over ssh"
    [ "$STEP" = publish ] || die "--target publish takes --step publish"
    # A local image ID (sha256:<64 hex>, what boinc-app-release.sh builds and passes), or a reference.
    [[ $APPVER_IMAGE =~ ^sha256:[0-9a-f]{64}$ || $APPVER_IMAGE =~ ^[a-z0-9.-]+(:[0-9]+)?/[a-z0-9/_.-]+(:[A-Za-z0-9_.-]+)?(@sha256:[0-9a-f]{64})?$ ]] ||
      die "--target publish needs --image <appver image>" ;;
  handoff)
    [ -z "$APPVER_IMAGE" ] || die "--image is for --target publish"
    case $STEP in claim | renew | retire-settled | release | dead-letter | deadline-retry | retry | collect | export | line-report | lock-acquire | lock-renew | lock-release | lock-status | read-object | read-journals | write-held-pages | archive-list | archive-read | archive-read-many | archive-delete | archive-write) ;; *) die "--target handoff runs claim, renew, retire-settled, release, dead-letter, deadline-retry, retry, collect, export, line-report, lock-acquire|renew|release|status read-object|read-journals, write-held-pages or archive-list|read|read-many|delete|write on-prem; $STEP stays in Azure" ;; esac
    [ "$STEP" != deadline-retry ] || [ "${USNM_BOINC_STEP_FROM_SSH:-}" != 1 ] ||
      die "--step deadline-retry is an operator's, as root on the host; it isn't allowed over ssh"
    [ "$STEP" != retry ] || [ "${USNM_BOINC_STEP_FROM_SSH:-}" != 1 ] ||
      die "--step retry is an operator's, as root on the host; it isn't allowed over ssh"
    [ "$STEP" != line-report ] || [ "${USNM_BOINC_STEP_FROM_SSH:-}" != 1 ] ||
      die "--step line-report is an operator's, as root on the host; it isn't allowed over ssh" ;;
  *) die "--target $TARGET does not run on-prem; only bridge, publish, handoff, scans and archive steps do" ;;
esac
[[ $STEP =~ ^[a-z][a-z-]{0,40}$ ]] || die "--step is a bridge step name, such as register-apps or submit"

# A plan's scope (#1836): PLAN_SCOPE=<plan> from a controller whose plans tick side by side. It
# is the runner's, never the container's. The controller's hand-off steps, spool-out and
# batch-inventory then share the hand-off lock with the other plans' steps and take a lock of
# their own plan's: one step per plan at a time, any number of plans at once, and a caller
# without a scope (the held-page archive's bridge step, an operator) still waits for them all and
# keeps them all out. batch-inventory, native-spot, container-spot and the hand-off's renew get it as BATCH_SCOPE and
# write their report to scheduler/plans/<plan>/ (bridge-job.sh, handoff-job.sh). Steps on the step lock
# (submit-remote, native-spot, container-spot, gold) keep it: they create workunits and change
# the trust list, which every plan shares.
PLAN_SCOPE=""
if [ "$TARGET" = handoff ] || [ "$TARGET" = bridge ]; then
  unscoped=()
  for v in ${VARS[@]+"${VARS[@]}"}; do
    case $v in
      PLAN_SCOPE=*)
        [ -z "$PLAN_SCOPE" ] || die "PLAN_SCOPE is given twice"
        PLAN_SCOPE=${v#*=}
        [[ $PLAN_SCOPE =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] ||
          die "PLAN_SCOPE is a plan name: lower-case letters, digits and dashes" ;;
      *) unscoped+=("$v") ;;
    esac
  done
  VARS=(${unscoped[@]+"${unscoped[@]}"})
  if [ -n "$PLAN_SCOPE" ]; then
    case $TARGET:$STEP in
      handoff:claim | handoff:renew | handoff:retire-settled | handoff:release | handoff:dead-letter | handoff:collect | handoff:export | \
        handoff:read-journals | handoff:archive-delete | handoff:archive-write | bridge:spool-out | bridge:batch-inventory | bridge:submit-remote | bridge:native-spot | \
        bridge:container-spot) ;;
      *) die "--step $STEP takes no PLAN_SCOPE" ;;
    esac
  fi
fi

# The controller's local expiring lock (#1367, boinc/scripts/handoff_lock.py), kept in the
# hand-off root. lock-* steps run on the host with no container. A mutating hand-off step given
# LOCK_HOLDER and LOCK_GENERATION first checks that the stored record is still that holder's
# unexpired generation (fencing), as do the bridge steps that write the root or dispatch work
# (spool-out, submit-remote, batch-inventory); the two never reach the container. Without them nothing changes.
HANDOFF_LOCK_ROOT=${USNM_BOINC_HANDOFF_ROOT:-/srv/usnm-boinc/handoff-state}
LOCK_TOOL=$(dirname "$(readlink -f "$0")")/handoff_lock.py
if [ "$TARGET" = handoff ] || [ "$TARGET" = bridge ]; then
  fence_holder="" fence_generation="" fence_plan=() kept=() lock_args=()
  for v in ${VARS[@]+"${VARS[@]}"}; do
    case $v in
      LOCK_HOLDER=*) fence_holder=${v#*=} ;;
      LOCK_GENERATION=*) fence_generation=${v#*=} ;;
      LOCK_PLAN=*)
        [[ ${v#*=} =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || die "LOCK_PLAN is a plan name: lower-case letters, digits and dashes"
        fence_plan=(--plan "${v#*=}") ;;
      LOCK_CLEAN=1) [ "$STEP" = lock-release ] && lock_args+=(--clean) || die "LOCK_CLEAN is for --step lock-release" ;;
      LOCK_HOST=*) lock_args+=(--host "${v#*=}") ;;
      LOCK_PID=*) lock_args+=(--pid "${v#*=}") ;;
      LOCK_TTL=*) lock_args+=(--ttl "${v#*=}") ;;
      *) kept+=("$v") ;;
    esac
  done
  case $TARGET/$STEP in
    handoff/lock-*)
      [ ${#kept[@]} -eq 0 ] || die "--step $STEP takes only LOCK_HOLDER, LOCK_GENERATION, LOCK_HOST, LOCK_PID, LOCK_TTL, LOCK_PLAN and LOCK_CLEAN"
      [ -f "$LOCK_TOOL" ] || die "no $LOCK_TOOL: install handoff_lock.py beside this script"
      [ -d "$HANDOFF_LOCK_ROOT" ] && [ ! -L "$HANDOFF_LOCK_ROOT" ] || die "no local hand-off root $HANDOFF_LOCK_ROOT"
      [ -z "$fence_holder" ] || lock_args+=(--holder "$fence_holder")
      [ -z "$fence_generation" ] || lock_args+=(--generation "$fence_generation")
      # A takeover drains the host's step locks before it returns (#1897): a mutator of the
      # old holder that already passed its fence holds its lock until it ends. The wait is this
      # call's --wait-mins less a margin; past it the new generation is released and this fails.
      if [ "$STEP" = lock-acquire ]; then
        drain_wait=$((${WAIT_MINS:-2} * 60 - 10))
        [ "$drain_wait" -ge 0 ] || drain_wait=0
        lock_args+=(--drain-dir "$RUN_DIR" --drain-wait "$drain_wait")
      fi
      $WHAT_IF && { echo "would run $LOCK_TOOL ${STEP#lock-} on $HANDOFF_LOCK_ROOT"; exit 0; }
      exec python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" ${fence_plan[@]+"${fence_plan[@]}"} "${STEP#lock-}" ${lock_args[@]+"${lock_args[@]}"} ;;
    handoff/claim | handoff/renew | handoff/retire-settled | handoff/release | handoff/dead-letter | handoff/collect | handoff/export | \
      handoff/write-held-pages | handoff/archive-delete | handoff/archive-write | \
      bridge/spool-out | bridge/submit-remote | bridge/batch-inventory)
      if [ -n "$fence_holder$fence_generation" ]; then
        [ -n "$fence_holder" ] && [ -n "$fence_generation" ] || die "LOCK_HOLDER and LOCK_GENERATION go together"
        if ! $WHAT_IF; then
          python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" ${fence_plan[@]+"${fence_plan[@]}"} fence --holder "$fence_holder" \
            --generation "$fence_generation" > /dev/null || die "the controller lock is not this controller's; $STEP not run"
        fi
      fi
      VARS=(${kept[@]+"${kept[@]}"}) ;;
    *) [ -z "$fence_holder$fence_generation" ] || die "--step $STEP is not fenced" ;;
  esac
fi

# Read-only steps for a controller on another host (#1367, boinc/scripts/handoff_read.py): one
# hand-off object, or every journal with its digest, from the hand-off root. No container.
READ_TOOL=$(dirname "$(readlink -f "$0")")/handoff_read.py
if [ "$TARGET" = handoff ]; then
  case $STEP in
    read-object | read-journals)
      read_args=() max_args=()
      for v in ${VARS[@]+"${VARS[@]}"}; do
        case $STEP:$v in
          read-object:OBJECT=*) read_args+=(--object "${v#*=}") ;;
          read-object:OBJECT_OPTIONAL=1) read_args+=(--optional) ;;
          # The controller's --max-journals, sent only when it is not the default 10,000.
          *:MAX_JOURNALS=*)
            [[ ${v#*=} =~ ^[1-9][0-9]{0,5}$ ]] || die "MAX_JOURNALS is a count of journals"
            max_args=(--max-journals "${v#*=}") ;;
          # Only the journals written in the last <n> seconds, by this host's clock.
          read-journals:CHANGED_WITHIN=*)
            [[ ${v#*=} =~ ^[1-9][0-9]{0,5}$ ]] || die "CHANGED_WITHIN is a number of seconds"
            read_args+=(--changed-within "${v#*=}") ;;
          *) die "--step $STEP takes only OBJECT=<path> and OBJECT_OPTIONAL=1 (read-object), CHANGED_WITHIN=<secs> (read-journals) and MAX_JOURNALS=<n>, nothing else" ;;
        esac
      done
      [ -f "$READ_TOOL" ] || die "no $READ_TOOL: install handoff_read.py beside this script"
      [ -d "$HANDOFF_LOCK_ROOT" ] && [ ! -L "$HANDOFF_LOCK_ROOT" ] || die "no local hand-off root $HANDOFF_LOCK_ROOT"
      $WHAT_IF && { echo "would run $READ_TOOL $STEP on $HANDOFF_LOCK_ROOT${PLAN_SCOPE:+ for plan $PLAN_SCOPE}"; exit 0; }
      # A plan's read (PLAN_SCOPE, read-journals only) takes other plans' moving journals as read
      # once the first rounds do not settle (handoff_read.py --plan).
      # The caller stops waiting after --wait-mins, but ending its ssh does not end this read, which
      # would then compete for the disk with the caller's next try. So the read ends with it.
      read_limit=()
      [ -z "$WAIT_MINS" ] || read_limit=(timeout --verbose --signal=TERM --kill-after=10 "${WAIT_MINS}m")
      exec ${read_limit[@]+"${read_limit[@]}"} python3 "$READ_TOOL" --root "$HANDOFF_LOCK_ROOT" ${max_args[@]+"${max_args[@]}"} \
        ${PLAN_SCOPE:+--plan "$PLAN_SCOPE"} "$STEP" ${read_args[@]+"${read_args[@]}"} ;;
  esac
fi

# The controller's held-pages parts (#1367, boinc/scripts/handoff_write.py), as JSON on stdin. The
# input is read before the step lock is waited for, and the write runs under that lock after the
# fence is checked again, so it is serialised with the other writers and with a takeover.
WRITE_TOOL=$(dirname "$(readlink -f "$0")")/handoff_write.py
held_stdin="" held_plan=""
if [ "$TARGET:$STEP" = handoff:write-held-pages ]; then
  held_kept=()
  for v in ${VARS[@]+"${VARS[@]}"}; do
    case $v in
      HELD_PLAN=*) held_plan=${v#*=} ;;
      EXPECTED_HANDOFF_URL=*) held_kept+=("$v") ;;
      *) die "--step $STEP takes only HELD_PLAN=<plan>" ;;
    esac
  done
  [ -n "$held_plan" ] || die "--step $STEP needs HELD_PLAN=<plan>"
  VARS=(${held_kept[@]+"${held_kept[@]}"})
  [[ $held_plan =~ ^[A-Za-z0-9-]{1,64}$ ]] || die "HELD_PLAN is a plan name: letters, digits and dashes"
  [ -f "$WRITE_TOOL" ] || die "no $WRITE_TOOL: install handoff_write.py beside this script"
  [ -d "$HANDOFF_LOCK_ROOT" ] && [ ! -L "$HANDOFF_LOCK_ROOT" ] || die "no local hand-off root $HANDOFF_LOCK_ROOT"
  $WHAT_IF && { echo "would run $WRITE_TOOL held-pages --plan=$held_plan on $HANDOFF_LOCK_ROOT"; exit 0; }
  held_stdin=$(mktemp "$RUN_DIR/usnm-boinc-held.XXXXXX")
  trap 'rm -f "$held_stdin"' EXIT
  head -c $((256 * 1024 * 1024 + 1)) > "$held_stdin"
fi

# The per-job hand-off objects for the held-page archive and the cross-build fetch on another host
# (#1367, boinc/scripts/handoff_archive.py), standing where the Azure container's list, get, delete
# and create-only put stood. archive-list, archive-read and archive-read-many (a JSON list of names on
# stdin, one frame each) only read and run at once, like
# read-object. archive-delete and archive-write change the root: their JSON or bytes come on
# stdin, read before the step lock is waited for, and they run under the hand-off lock after the
# controller's fence is checked, as write-held-pages does. Only the per-job prefixes are reachable.
ARCHIVE_TOOL=$(dirname "$(readlink -f "$0")")/handoff_archive.py
archive_stdin="" archive_args=() archive_kept=()
case $TARGET:$STEP in
  handoff:archive-list | handoff:archive-read | handoff:archive-read-many | handoff:archive-delete | handoff:archive-write)
    archive_name=${STEP#archive-}
    for v in ${VARS[@]+"${VARS[@]}"}; do
      case $STEP:$v in
        archive-list:ARCHIVE_PREFIX=*) archive_args+=(--prefix "${v#*=}") ;;
        archive-list:ARCHIVE_SUFFIX=*) archive_args+=(--suffix "${v#*=}") ;;
        archive-list:ARCHIVE_MAX_AGE_SECS=*)
          [[ ${v#*=} =~ ^[0-9]{1,10}$ ]] || die "ARCHIVE_MAX_AGE_SECS is a number of seconds"
          archive_args+=(--max-age-secs "${v#*=}") ;;
        archive-read:ARCHIVE_OBJECT=* | archive-write:ARCHIVE_OBJECT=*) archive_args+=(--object "${v#*=}") ;;
        archive-write:ARCHIVE_MD5=*) archive_args+=(--md5 "${v#*=}") ;;
        archive-delete:EXPECTED_HANDOFF_URL=* | archive-write:EXPECTED_HANDOFF_URL=*) archive_kept+=("$v") ;;
        *) die "--step $STEP takes only its own inputs (ARCHIVE_PREFIX, ARCHIVE_SUFFIX, ARCHIVE_MAX_AGE_SECS, ARCHIVE_OBJECT, ARCHIVE_MD5); not $v" ;;
      esac
    done
    [ -f "$ARCHIVE_TOOL" ] || die "no $ARCHIVE_TOOL: install handoff_archive.py beside this script"
    [ -d "$HANDOFF_LOCK_ROOT" ] && [ ! -L "$HANDOFF_LOCK_ROOT" ] || die "no local hand-off root $HANDOFF_LOCK_ROOT"
    case $STEP in
      archive-list) [ ${#archive_args[@]} -ge 2 ] || die "--step archive-list needs ARCHIVE_PREFIX" ;;
      archive-read) [ ${#archive_args[@]} -eq 2 ] || die "--step archive-read needs ARCHIVE_OBJECT" ;;
      archive-write) [ ${#archive_args[@]} -ge 2 ] || die "--step archive-write needs ARCHIVE_OBJECT" ;;
    esac
    $WHAT_IF && { echo "would run $ARCHIVE_TOOL $archive_name on $HANDOFF_LOCK_ROOT"; exit 0; }
    if [ "$STEP" = archive-list ] && [[ " ${archive_args[*]} " == *" --prefix dispatch/retries/"* ]]; then
      # An operator's retry holds the hand-off lock while it works, and none starts once an archive
      # has the controller's lock (below). So the archive, which has it, sees every retry's files (#2725).
      exec 9> "$RUN_DIR/usnm-boinc-handoff.lock"
      list_wait=$((${WAIT_MINS:-2} * 60 - 10))
      [ "$list_wait" -ge 0 ] || list_wait=0
      flock -s -w "$list_wait" 9 || die "a step still holds the hand-off lock; dispatch/retries/ not listed"
    fi
    case $STEP in
      archive-list | archive-read | archive-read-many)
        exec python3 "$ARCHIVE_TOOL" --root "$HANDOFF_LOCK_ROOT" "$archive_name" ${archive_args[@]+"${archive_args[@]}"} ;;
    esac
    VARS=(${archive_kept[@]+"${archive_kept[@]}"})
    archive_stdin=$(mktemp "$RUN_DIR/usnm-boinc-archive-io.XXXXXX")
    trap 'rm -f "$archive_stdin"' EXIT
    head -c $((128 * 1024 * 1024 + 1)) > "$archive_stdin"
    [ "$(wc -c < "$archive_stdin")" -le $((128 * 1024 * 1024)) ] || die "--step $STEP input is over 128 MiB" ;;
esac

STAGE=${USNM_BOINC_SCAN_STAGE:-/srv/usnm-boinc/project/handoff-scans}
# What a queue-fed export's temporary directory holds besides the scans and the pages (job
# records, manifests, the ledger and token caches), with room to spare.
EXPORT_TMPFS_SPARE_MB=2048
if [ "$TARGET" = scans ]; then
  if $WHAT_IF; then
    echo "would receive scans from stdin into $STAGE"
    exit 0
  fi
  [ -n "$WAIT_MINS" ] || die "--wait-mins is required on-prem"
  mkdir -p "$STAGE"
  # The tar comes on stdin; python3's tarfile reads it as a stream, member by member. One
  # receive at a time (a lock in the run directory, and one in the stage that a copy made on
  # the machine holding the stage takes too), stopped after --wait-mins.
  python3 -c '
import concurrent.futures, fcntl, os, re, signal, sys, tarfile, threading, time
stage, lock_path, wait, stamp_path = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
# The stage is an NFS mount, where each file costs a create, its writes, a commit when it is
# closed and a rename: written one after another, those waits were about 60% of a push (8 Dec
# 2026, 33 MB/s). This many files are written at once instead; the stream is still read in order.
WRITERS = 8
# A staged file this old is needed by no job: a scan is read until its job is submitted, and the
# lease is 36 hours.
KEPT_SECS = 4 * 86400


def store(name, data):
    # The permit goes back however the write ends, a directory that cannot be made included:
    # the reader waits on a permit, and must get one to come round and report the failure.
    try:
        dest = os.path.join(stage, name)
        # A Penn State scan has the same path in every version of its batch, and a job exported
        # from the staged one may still need it: another version waits until
        # the staged one is old enough to prune, whether or not a prune has run since.
        if name.startswith("keep/psu_") and os.path.exists(dest) \
                and os.stat(dest).st_mtime >= time.time() - KEPT_SECS:
            with open(dest, "rb") as staged:
                if staged.read() != data:
                    raise OSError(f"{name} is staged already with other content")
        os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
        tmp = f"{dest}.tmp-{os.getpid()}"
        try:
            with open(tmp, "wb") as out:
                out.write(data)
            if os.path.getsize(tmp) != len(data):
                raise OSError(f"{name} was not all written")
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        finally:
            # A failed write leaves no partial file behind.
            if os.path.exists(tmp):
                os.unlink(tmp)
    finally:
        room.release()


class Member(tarfile.TarInfo):
    # tarfile reads a PAX or GNU long-name record into memory before it yields the member:
    # refuse any but a short one, so a stream cannot make it allocate more.
    def _proc_member(self, tarfile_):
        if self.type in tarfile.GNU_TYPES + (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE) \
                and self.size > 4096:
            raise tarfile.HeaderError(f"a {self.size}-byte tar extension record")
        return super()._proc_member(tarfile_)


signal.alarm(wait * 60)
lock = open(lock_path, "w")
fcntl.flock(lock, fcntl.LOCK_EX)
# The machine that holds the stage can fill and prune it too (stage_scans.py, #2418), and the
# lock above is a file on this one. Both sides also hold a lock on a file in the stage while
# they write and prune. It is a POSIX lock (lockf): an NFS server applies a client POSIX lock
# to its own processes and theirs to the client, which it does not do for flock.
stage_lock = os.open(os.path.join(stage, ".stage-scans.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
fcntl.lockf(stage_lock, fcntl.LOCK_EX)
name_re = re.compile(r"keep/[a-z]{2,10}_[A-Za-z0-9_]+/[A-Za-z0-9_-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{1,4}/[0-9]{1,5}\.(jp2|jpg)(\.json)?")
# A line export (#1621): LoC ALTO for each page, and a prefetch manifest of the pages.
alto_re = re.compile(r"loc-alto/[a-z0-9]{1,16}/[0-9]{4}/[0-9]{2}/[0-9]{2}/ed-[0-9]{1,4}/seq-[0-9]{1,5}/ocr\.xml")
manifest_re = re.compile(r"manifests/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/manifest\.parquet")
# A GHN line export (#1622): the line finder boxes of each page, by its ghn: doc id.
boxes_re = re.compile(r"line-boxes/ghn/[a-z]{1,3}[0-9]{1,12}_[0-9]{4}-[0-9]{2}-[0-9]{2}_ed-[0-9]{1,4}_seq-[0-9]{1,5}/boxes\.jsonl")
count = total = members = 0
# At most this many files are held in memory, read and not yet written: a scan is 64 MiB at most.
room = threading.BoundedSemaphore(2 * WRITERS)
writes = {}
with concurrent.futures.ThreadPoolExecutor(WRITERS) as pool, \
        tarfile.open(fileobj=sys.stdin.buffer, mode="r|", tarinfo=Member) as tar:
    for m in tar:
        # Every header counts, directories too (tarfile keeps each one): a push of 100 pages
        # has about 200 files and a few hundred directories.
        members += 1
        if members > 5000:
            sys.exit("error: more tar entries than a push sends")
        if m.isdir():
            continue
        if m.isreg() and alto_re.fullmatch(m.name):
            cap = 32 * 1024 * 1024
        elif m.isreg() and manifest_re.fullmatch(m.name):
            cap = 16 * 1024 * 1024
        elif m.isreg() and boxes_re.fullmatch(m.name):
            cap = 4 * 1024 * 1024
        elif m.isreg() and name_re.fullmatch(m.name):
            cap = 64 * 1024 if m.name.endswith(".json") else 64 * 1024 * 1024
        else:
            sys.exit(f"error: {m.name!r} is not a staged scan, sidecar, LoC ALTO, line boxes or line manifest")
        count += 1
        total += m.size
        if m.size > cap or count > 1000 or total > 32 * 1024 ** 3:
            sys.exit(f"error: {m.name} is over its size limit")
        # Read whole before any of it is written, so a short or broken stream leaves no partial
        # file behind. A write that failed stops the receive at the next member.
        # The permit is taken before the read: no more than 2 * WRITERS files are in memory.
        room.acquire()
        try:
            data = tar.extractfile(m).read()
            if len(data) != m.size:
                sys.exit(f"error: {m.name} came short")
            for done in [f for f in writes.values() if f.done()]:
                done.result()
            # A name that comes twice is written twice in the order it came: the first write
            # ends before the second starts, and both use the same temporary name.
            if m.name in writes:
                writes[m.name].result()
            writes[m.name] = pool.submit(store, m.name, data)
        except BaseException:
            room.release()
            raise
        del data
    # Every file is in place before the receive reports them (and before the prune below walks
    # the stage). Leaving the pool on an error waits for the writes already handed over too.
    for done in writes.values():
        done.result()
# Prune what no job needs any more (KEPT_SECS).
# At most once an hour (#2387), by the time of a stamp beside the lock: the walk reads the times
# of every staged file, about 10 s for 46,000 files, and a tick sends ten pushes.
now = time.time()
try:
    due = not 0 <= now - os.stat(stamp_path).st_mtime < 3600
except FileNotFoundError:
    due = True
cutoff = now - KEPT_SECS
pruned = 0
unread = []
if due:
    for top in ("keep", "loc-alto", "line-boxes", "manifests"):
        base = os.path.join(stage, top)
        # A tree that no receive has made yet has nothing to prune.
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base, topdown=False, onerror=unread.append):
            for f in files:
                p = os.path.join(root, f)
                if os.lstat(p).st_mtime < cutoff:
                    os.unlink(p)
                    pruned += 1
            if root != base and not os.listdir(root):
                os.rmdir(root)
    # Stamped only when the walk read every directory: os.walk passes over one it cannot list, and
    # a walk that left some out, or failed, is tried again by the next receive. The scans are
    # received either way, so this does not fail the step.
    if unread:
        first = unread[0]
        print(f"warning: the prune could not read {len(unread)} directories, the first {first.filename}: "
              f"{first.strerror}; the next receive prunes again", file=sys.stderr)
    else:
        with open(stamp_path, "w"):
            pass
        os.utime(stamp_path, (now, now))
print(f"received {count} files ({total} bytes), pruned {pruned}")
' "$STAGE" "$RUN_DIR/usnm-boinc-scans.lock" "$WAIT_MINS" "$RUN_DIR/usnm-boinc-scans.pruned" || die "the scans were not all received"
  exit 0
fi

# Where a step's container has its other mounts or its own system files. A kept-scans directory
# there, or above it (/ too), would be a second mount at the same place or hide what the step needs.
# archive_history.py has the same list as STEP_PATHS; a test compares them.
STEP_PATHS='^/((project|handoff-state|retry-journal|scans|lake-state|bin|dev|etc|lib|lib64|proc|run|sbin|sys|usr|var/opt/azcmagent)(/.*)?|tmp|var|var/opt)?$'

# The directories $CONF/kept-scans names, in KEPT_DIRS. The archive's bridge step and the steps
# that mount them read the file by the same rules, so that the archive never relies on a copy in
# a directory that a retry refuses.
read_kept_scans() {
  local dir seen=:
  KEPT_DIRS=()
  while IFS= read -r dir || [ -n "$dir" ]; do
    [ -n "$dir" ] || continue
    [[ $dir =~ ^/[A-Za-z0-9._/-]{1,200}$ && $dir != *..* ]] ||
      die "$CONF/kept-scans: each line is an absolute path of letters, digits, . _ - and /, with no .."
    # One spelling of each path, so no two mounts have the same destination (podman refuses
    # that): no trailing slash, no empty or . part, and each directory once.
    while [[ $dir == */ ]]; do dir=${dir%/}; done
    [[ -n $dir && $dir != *//* && ! $dir =~ (^|/)\.(/|$) ]] ||
      die "$CONF/kept-scans: a path has no empty or . part and is not /"
    [[ ! $dir =~ $STEP_PATHS ]] || die "$CONF/kept-scans: $dir is a place the step's container uses itself"
    [[ $seen != *":$dir:"* ]] || continue
    seen+="$dir:"
    [ "${#KEPT_DIRS[@]}" -lt 8 ] || die "$CONF/kept-scans names more than 8 directories"
    KEPT_DIRS+=("$dir")
  done < "$CONF/kept-scans"
}

# KEPT_REALS: the real path of each of KEPT_DIRS, empty for one that is not there or does not
# answer in time. The directories are on mounts that can hang, and the caller may hold the locks:
# so each is asked by a process of its own, without the lock descriptors or this run's output,
# and one that cannot even be killed is left behind.
find_kept_dirs() {
  local secs=${USNM_BOINC_KEPT_SCANS_SECS:-10} answers i ends pid pids=()
  [[ $secs =~ ^[0-9]{1,3}$ ]] || die "USNM_BOINC_KEPT_SCANS_SECS is a number of seconds"
  KEPT_REALS=()
  answers=$(mktemp -d)
  for i in ${KEPT_DIRS[@]+"${!KEPT_DIRS[@]}"}; do
    bash -c '[ -d "$1" ] && real=$(readlink -f -- "$1") && echo "$real" > "$2.new" && mv "$2.new" "$2"' \
      _ "${KEPT_DIRS[i]}" "$answers/$i" < /dev/null > /dev/null 2>&1 7>&- 8>&- 9>&- &
    pids+=($!)
  done
  ends=$((SECONDS + 10#$secs))
  for pid in ${pids[@]+"${pids[@]}"}; do
    while kill -0 "$pid" 2> /dev/null && [ "$SECONDS" -lt "$ends" ]; do sleep 0.02; done
    if kill -9 "$pid" 2> /dev/null; then
      disown "$pid" 2> /dev/null || true
    else
      wait "$pid" || true
    fi
  done
  for i in ${KEPT_DIRS[@]+"${!KEPT_DIRS[@]}"}; do
    KEPT_REALS[i]=""
    [ ! -f "$answers/$i" ] || KEPT_REALS[i]=$(< "$answers/$i")
  done
  rm -rf "${answers:?}"
}

ARCHIVE_ROOT=${USNM_BOINC_ARCHIVE_ROOT:-/srv/usnm-boinc/project/archive}
if [ "$TARGET" = archive ]; then
  handoff_dir=${USNM_BOINC_ARCHIVE_HANDOFF_DIR:-/srv/usnm-boinc/project/handoff}
  results=${USNM_BOINC_ARCHIVE_RESULTS:-/srv/usnm-boinc/project/usnmocr/results}
  tool=$ARCHIVE_ROOT/archive_history.py
  lock_wait=()
  [ -z "$ARCHIVE_LOCK_WAIT" ] || lock_wait=(--lock-wait-mins "$ARCHIVE_LOCK_WAIT")
  if [ "$STEP" = lock-wait ]; then
    # Read-only (#2118): the tool takes the locks its bridge step's apply takes and lets them go.
    locks=(python3 "$tool" bridge-locks --handoff-dir "$handoff_dir" ${lock_wait[@]+"${lock_wait[@]}"})
    if $WHAT_IF; then
      echo "would wait until the bridge step locks are free: ${locks[*]}"
      exit 0
    fi
    [ -n "$WAIT_MINS" ] || die "--wait-mins is required on-prem"
    [ -f "$tool" ] && [ ! -L "$tool" ] || die "no $tool: install archive_history.py there first (docs/boinc/server/batch-scheduler.md)"
    timeout --signal=TERM "${WAIT_MINS}m" "${locks[@]}" ||
      die "the bridge step locks were not free in time, or the installed archive_history.py has no bridge-locks step"
    exit 0
  fi
  batch=${VARS[0]#ARCHIVE_BATCH=}
  if $WHAT_IF; then
    echo "would receive batch $batch's manifest and dispatch receipt from stdin into $ARCHIVE_ROOT/batches/$batch"
    echo "then: python3 $tool bridge --batch-dir $ARCHIVE_ROOT/batches/$batch --handoff-dir $handoff_dir --results $results [--apply --confirm-controller-paused]"
    exit 0
  fi
  [ -n "$WAIT_MINS" ] || die "--wait-mins is required on-prem"
  [ -f "$tool" ] && [ ! -L "$tool" ] || die "no $tool: install archive_history.py there first (docs/boinc/server/batch-scheduler.md)"
  mkdir -p "$ARCHIVE_ROOT"; [ -d "$ARCHIVE_ROOT/batches" ] || mkdir -m 0700 "$ARCHIVE_ROOT/batches"
  # One archive step at a time (a lock in the run directory). Reads the two files, checks them,
  # and puts them in place; prints "done" when the batch's bridge receipt already names the
  # manifest, else "new" or "same".
  state=$(python3 -c '
import fcntl, hashlib, json, os, signal, sys, tarfile, tempfile
root, batch, lock_path, wait = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
WANTED = {"manifest.json": 256 * 1024 * 1024, "receipts/dispatch.json": 1024 * 1024}


class Member(tarfile.TarInfo):
    # As for the scans: refuse a long PAX or GNU extension record before tarfile reads it.
    def _proc_member(self, tarfile_):
        if self.type in tarfile.GNU_TYPES + (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE) \
                and self.size > 4096:
            raise tarfile.HeaderError(f"a {self.size}-byte tar extension record")
        return super()._proc_member(tarfile_)


signal.alarm(wait * 60)
lock = open(lock_path, "w")
fcntl.flock(lock, fcntl.LOCK_EX)
batches = os.path.join(root, "batches")
got = {}
with tempfile.TemporaryDirectory(dir=batches) as tmp:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|", tarinfo=Member) as tar:
        for index, m in enumerate(tar):
            if index >= 8:
                sys.exit("error: more tar entries than a batch sends")
            name = m.name[2:] if m.name.startswith("./") else m.name
            if m.isdir() and name.rstrip("/") in ("", ".", "receipts"):
                continue
            if not m.isreg() or name not in WANTED or name in got or m.size > WANTED[name]:
                sys.exit(f"error: {m.name!r} is not a batch manifest or dispatch receipt")
            path = os.path.join(tmp, name.replace("/", "_"))
            src = tar.extractfile(m)
            with open(path, "wb") as out:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
            if os.path.getsize(path) != m.size:
                sys.exit(f"error: {m.name} came short")
            got[name] = path
    if set(got) != set(WANTED):
        sys.exit("error: the tar must hold manifest.json and receipts/dispatch.json")
    data = {name: open(path, "rb").read() for name, path in got.items()}
    receipt = json.loads(data["receipts/dispatch.json"])
    sha = hashlib.sha256(data["manifest.json"]).hexdigest()
    if not (isinstance(receipt, dict) and receipt.get("step") == "dispatch" and receipt.get("complete") is True
            and receipt.get("batch") == batch and receipt.get("manifest_sha256") == sha):
        sys.exit(f"error: the dispatch receipt is not batch {batch}'"'"'s complete receipt for this manifest")
    dest = os.path.join(batches, batch)
    if os.path.lexists(dest):
        if os.path.islink(dest) or not os.path.isdir(dest):
            sys.exit(f"error: {dest} is not a directory")
        for name, body in data.items():
            have = os.path.join(dest, name)
            if os.path.islink(have) or not os.path.isfile(have) or open(have, "rb").read() != body:
                sys.exit(f"error: batch {batch} is here with another {name}; stop and reconcile")
        done = os.path.join(dest, "receipts", "bridge.json")
        if os.path.isfile(done) and not os.path.islink(done):
            bridged = json.load(open(done))
            if bridged.get("complete") is True and bridged.get("manifest_sha256") == sha:
                print("done")
                sys.exit(0)
        print("same")
        sys.exit(0)
    staged = os.path.join(tmp, "batch")
    os.makedirs(os.path.join(staged, "receipts"), mode=0o700)
    os.chmod(staged, 0o700)
    for name, body in data.items():
        with open(os.path.join(staged, name), "wb") as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
    os.rename(staged, dest)
    print("new")
' "$ARCHIVE_ROOT" "$batch" "$RUN_DIR/usnm-boinc-archive.lock" "$WAIT_MINS")
  [ -n "$state" ] || die "batch $batch was not received"
  dir=$ARCHIVE_ROOT/batches/$batch
  if [ "$state" = "done" ]; then
    python3 -c '
import json, sys
r = json.load(open(sys.argv[1]))
r["workunits"] = len(r.get("workunits", []))
print(json.dumps({"event": "boinc_archive_bridge", "apply": True, "already": True, **r}, sort_keys=True))
' "$dir/receipts/bridge.json"
    exit 0
  fi
  bridge=(python3 "$tool" bridge --batch-dir "$dir" --handoff-dir "$handoff_dir" --results "$results")
  leave_kept=()
  if [ -e "$CONF/archive-leave-kept-pages" ]; then
    KEPT_DIRS=()
    [ ! -f "$CONF/kept-scans" ] || read_kept_scans
    if [ "${#KEPT_DIRS[@]}" -gt 0 ]; then
      leave_kept=(--leave-kept-pages --time-limit-mins "$WAIT_MINS" --scan-stage "$STAGE")
      for kept_dir in "${KEPT_DIRS[@]}"; do leave_kept+=(--kept-root "$kept_dir"); done
    else
      echo "warning: $CONF/archive-leave-kept-pages is there but $CONF/kept-scans names no directory; every page is archived" >&2
    fi
  fi
  slice=()
  if [ -n "$ARCHIVE_SLICE" ]; then
    slice=(--slice-secs "$ARCHIVE_SLICE" --dispatch-root "$HANDOFF_LOCK_ROOT")
  else
    timeout --signal=TERM "${WAIT_MINS}m" "${bridge[@]}" || die "batch $batch's bridge dry run failed"
  fi
  timeout --signal=TERM "${WAIT_MINS}m" "${bridge[@]}" --apply --confirm-controller-paused \
    ${lock_wait[@]+"${lock_wait[@]}"} ${slice[@]+"${slice[@]}"} ${leave_kept[@]+"${leave_kept[@]}"} ||
    die "batch $batch's bridge step failed; it resumes when run again"
  exit 0
fi

# The host's own settings, which no --var may replace.
[ -r "$CONF/server.env" ] && [ -r "$CONF/bridge.env" ] || die "no $CONF/server.env or $CONF/bridge.env"
SETTINGS=$CONF/bridge.env
if [ "$TARGET" = handoff ]; then
  SETTINGS=$CONF/handoff.env
  [ -r "$SETTINGS" ] || die "no $SETTINGS: the hand-off job's settings, for --target handoff"
fi
IMAGE=$(sed -n 's/^SERVER_IMAGE=\([A-Za-z0-9._/:@-]\{1,200\}\)$/\1/p' "$CONF/server.env")
[ -n "$IMAGE" ] || die "$CONF/server.env names no SERVER_IMAGE"
# The hand-off steps may run a newer image of their own: they share nothing with the server.
if [ "$TARGET" = handoff ] && [ -f "$CONF/handoff-image" ]; then
  IMAGE=$(sed -n 's/^\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$CONF/handoff-image")
  [ -n "$IMAGE" ] || die "$CONF/handoff-image is not sha256:<image id>"
fi
# So may quality-stage, which writes only its campaign's tree: $CONF/stage-image, for a staging fix.
if [ "$TARGET:$STEP" = bridge:quality-stage ] && [ -f "$CONF/stage-image" ]; then
  IMAGE=$(sed -n 's/^\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$CONF/stage-image")
  [ -n "$IMAGE" ] || die "$CONF/stage-image is not sha256:<image id>"
fi
BASE=()
LINES=()
QUEUE_LOCATION=""
HANDOFF_LOCATION=""
# The last line counts even without a newline after it.
while IFS= read -r line || [ -n "$line" ]; do
  case $line in '' | '#'*) continue ;; esac
  [[ $line =~ ^([A-Z][A-Z0-9_]{0,63})=(.*)$ ]] || die "bad line in $SETTINGS"
  BASE+=("${BASH_REMATCH[1]}")
  LINES+=("$line")
  [ "${BASH_REMATCH[1]}" != QUEUE_URL ] || QUEUE_LOCATION=${BASH_REMATCH[2]}
  [ "${BASH_REMATCH[1]}" != HANDOFF_URL ] || HANDOFF_LOCATION=${BASH_REMATCH[2]}
  if [ "$TARGET" = handoff ]; then
    [[ $HANDOFF_HOST_VARS$HANDOFF_HOST_OPTIONAL_VARS == *" ${BASH_REMATCH[1]} "* ]] || die "$SETTINGS sets ${BASH_REMATCH[1]}; it takes only$HANDOFF_HOST_VARS$HANDOFF_HOST_OPTIONAL_VARS"
    [ -n "${BASH_REMATCH[2]}" ] || die "$SETTINGS has an empty ${BASH_REMATCH[1]}"
  fi
done < "$SETTINGS"
LAKE_MOUNTS=()
LAKE_ROOT=${USNM_BOINC_LAKE_ROOT:-/srv/usnm-boinc/lake-state}
# A local lake store is a real directory under a root only the runner can enter.
lake_store() {
  python3 - "$LAKE_ROOT" "$1" <<'PY' || die "invalid local lake store"
import os
from pathlib import Path
import sys

root = Path(sys.argv[1])
store = root / sys.argv[2]
info = root.stat()
if (not root.is_absolute() or root.resolve() != root or info.st_uid != os.geteuid()
        or info.st_mode & 0o777 != 0o700):
    raise SystemExit("local lake root must be canonical, owned by the runner user and mode 0700")
if not store.is_dir() or store.resolve() != store:
    raise SystemExit("local lake store must be an existing directory without symlinks")
PY
}
if [ "$TARGET" = handoff ]; then
  for line in "${LINES[@]}"; do
    case $line in
      CURATED_URL=*) store=curated ;;
      REFERENCE_URL=*) store=reference ;;
      OUT_URL=*) store=ocr-out ;;
      *) continue ;;
    esac
    location=${line#*=}
    case $location in
      https://*) continue ;;
      "/lake-state/$store") ;;
      *) die "local $store must use /lake-state/$store" ;;
    esac
    lake_store "$store"
    LAKE_MOUNTS+=(-v "$LAKE_ROOT/$store:/lake-state/$store")
  done
fi
# A deliberate native retry (#1919) is submitted with COSMOS_ENDPOINT and CURATED_URL, from
# bridge.env or from an operator as root on the host: usnm-boinc submit checks that the retry
# still owns its ledger reservation. With a local curated store the bridge container needs that
# store too, read-only: without it the ledger reads as empty and the submission is refused.
# Never from a variable over ssh, where CURATED_URL is not an input.
if [ "$TARGET" = bridge ] && { [ "$STEP" = submit ] || [ "$STEP" = submit-remote ]; }; then
  retry_stores=(${LINES[@]+"${LINES[@]}"})
  [ "${USNM_BOINC_STEP_FROM_SSH:-}" = 1 ] || retry_stores+=(${VARS[@]+"${VARS[@]}"})
  for v in ${retry_stores[@]+"${retry_stores[@]}"}; do
    case $v in
      CURATED_URL=https://*) ;;
      CURATED_URL=/lake-state/curated)
        lake_store curated
        LAKE_MOUNTS=(-v "$LAKE_ROOT/curated:/lake-state/curated:ro") ;;
      CURATED_URL=*) die "local curated must use /lake-state/curated" ;;
    esac
  done
fi
QUEUE_MOUNTS=()
if [ "$TARGET" = handoff ] && [[ $QUEUE_LOCATION == postgres://* || $QUEUE_LOCATION == postgresql://* ]]; then
  # Certificate paths in the URL are container paths, never caller-selected host mounts.
  for file in client.crt client.key ca.pem; do
    [ -f "$CONF/queue/$file" ] && [ -r "$CONF/queue/$file" ] ||
      die "pgmq requires readable $CONF/queue/$file"
    [ ! -L "$CONF/queue/$file" ] || die "pgmq certificate files must not be symlinks"
    QUEUE_MOUNTS+=(-v "$CONF/queue/$file:/etc/usnm/queue/$file:ro")
  done
fi
if [ "$TARGET" = handoff ]; then
  for v in $HANDOFF_HOST_VARS; do
    [[ " ${BASE[*]} " == *" $v "* ]] || die "$SETTINGS doesn't set $v"
  done
fi
seen=" ${BASE[*]} BRIDGE_STEP HANDOFF_STEP HANDOFF_LOCAL_SCANS USNM_KEPT_SCANS "
REUSE=1
case $STEP in
  surya-stage-crops) SSH_ALLOWED=$SSH_SURYA_CROPS_VARS ;;
  surya-submit) SSH_ALLOWED=$SSH_SURYA_SUBMIT_VARS ;;
  gold-onboard | gold-promote) SSH_ALLOWED=$SSH_GOLD_ONBOARD_VARS ;;
  native-spot) SSH_ALLOWED=$SSH_NATIVE_SPOT_VARS ;;
  container-spot) SSH_ALLOWED=$SSH_CONTAINER_SPOT_VARS ;;
  *) SSH_ALLOWED=$SSH_VARS ;;
esac
if [ "$TARGET" = handoff ]; then
  case $STEP in
    claim) SSH_ALLOWED=$HANDOFF_CLAIM_VARS ;;
    renew) SSH_ALLOWED=$HANDOFF_RENEW_VARS ;;
    retire-settled) SSH_ALLOWED=$HANDOFF_RETIRE_VARS ;;
    release) SSH_ALLOWED=$HANDOFF_RELEASE_VARS ;;
    dead-letter)
      SSH_ALLOWED=$HANDOFF_DEAD_LETTER_VARS
      [ "${USNM_BOINC_STEP_FROM_SSH:-}" = 1 ] || SSH_ALLOWED+=$HANDOFF_DEAD_LETTER_OPERATOR_VARS ;;
    deadline-retry) SSH_ALLOWED=$HANDOFF_DEADLINE_RETRY_VARS ;;
    retry) SSH_ALLOWED=$HANDOFF_RETRY_VARS ;;
    collect) SSH_ALLOWED=$HANDOFF_COLLECT_VARS ;;
    export) SSH_ALLOWED=$HANDOFF_EXPORT_VARS ;;
    line-report) SSH_ALLOWED=$HANDOFF_LINE_REPORT_VARS ;;
  esac
  SSH_ALLOWED+=" EXPECTED_HANDOFF_URL "
fi
EXPECTED_HANDOFF_URL=""
for v in ${VARS[@]+"${VARS[@]}"}; do
  name=${v%%=*}
  [[ $v == *=* ]] && [[ $name =~ ^[A-Z][A-Z0-9_]{0,63}$ ]] || die "--var is NAME=VALUE with an upper-case NAME: $v"
  [[ ${v#*=} != *$'\n'* ]] || die "--var $name has a newline"
  [[ $seen != *" $name "* ]] || die "--var $name is set by the host or given twice"
  [[ ! $name =~ $CONTROL_VARS ]] || die "--var $name would steer the shell or an interpreter; not allowed"
  [ "${USNM_BOINC_STEP_FROM_SSH:-}" != 1 ] || [[ $SSH_ALLOWED == *" $name "* ]] ||
    die "--var $name is not a controller bridge-step input; over ssh $STEP takes only$SSH_ALLOWED"
  [ "$TARGET" != handoff ] || [[ $SSH_ALLOWED == *" $name "* ]] ||
    die "--var $name is not a hand-off $STEP input; it takes only$SSH_ALLOWED"
  if [ "$TARGET" = handoff ] && [ "$name" = EXPECTED_HANDOFF_URL ]; then
    EXPECTED_HANDOFF_URL=${v#*=}
    [ -n "$EXPECTED_HANDOFF_URL" ] || die "EXPECTED_HANDOFF_URL must not be empty"
  fi
  if [ "$TARGET" = publish ]; then
    [[ $v =~ ^APPVER_REUSE_PROJECT=[01]$ ]] || die "--target publish takes only --var APPVER_REUSE_PROJECT=0 or 1"
    REUSE=${v#*=}
  fi
  seen+="$name "
done
if [ "$TARGET" = handoff ]; then
  if [ -n "$EXPECTED_HANDOFF_URL" ]; then
    [ "$EXPECTED_HANDOFF_URL" = "$HANDOFF_LOCATION" ] ||
      die "handoff backend mismatch between controller and host settings"
  elif [ "$HANDOFF_LOCATION" = /handoff-state ]; then
    die "local handoff requires EXPECTED_HANDOFF_URL from the controller"
  fi
fi

# The report steps' scope (#1836), set by the runner after the inputs are checked.
case $TARGET:$STEP in
  bridge:batch-inventory | bridge:native-spot | bridge:container-spot | handoff:renew | handoff:retire-settled)
    [ -z "$PLAN_SCOPE" ] || VARS+=("BATCH_SCOPE=$PLAN_SCOPE") ;;
esac

# An archive or evidence copy of a failed page's journal (#1938): a real directory under one
# of the roots below (colon-separated, USNM_BOINC_RETRY_JOURNAL_ROOTS), mounted read-only.
RETRY_JOURNAL_HOST=""
if [ "$TARGET:$STEP" = handoff:retry ]; then
  retry_vars=()
  for v in ${VARS[@]+"${VARS[@]}"}; do
    if [[ $v == RETRY_JOURNAL_DIR=* ]]; then
      RETRY_JOURNAL_HOST=${v#*=}
      retry_vars+=("RETRY_JOURNAL_DIR=/retry-journal")
    else
      retry_vars+=("$v")
    fi
  done
  VARS=(${retry_vars[@]+"${retry_vars[@]}"})
  if [ -n "$RETRY_JOURNAL_HOST" ]; then
    [[ $RETRY_JOURNAL_HOST == /* && $RETRY_JOURNAL_HOST != *..* ]] || die "RETRY_JOURNAL_DIR is an absolute path with no .."
    [ -d "$RETRY_JOURNAL_HOST" ] && [ ! -L "$RETRY_JOURNAL_HOST" ] || die "RETRY_JOURNAL_DIR $RETRY_JOURNAL_HOST is not a directory"
    RETRY_JOURNAL_HOST=$(readlink -f "$RETRY_JOURNAL_HOST")
    allowed=false
    IFS=: read -r -a journal_roots <<< "${USNM_BOINC_RETRY_JOURNAL_ROOTS:-/var/lib/usnm-priority-controller-evidence:/srv/usnm-boinc/handoff-state}"
    for r in "${journal_roots[@]}"; do
      case $RETRY_JOURNAL_HOST in "$r"/*) allowed=true ;; esac
    done
    $allowed || die "RETRY_JOURNAL_DIR must be under one of: ${USNM_BOINC_RETRY_JOURNAL_ROOTS:-/var/lib/usnm-priority-controller-evidence:/srv/usnm-boinc/handoff-state}"
  fi
fi

# The kept-scans store (#2508), for a step that reads a job's scan after prune-job-pages freed
# its page: a bridge step (the host retry, the spot-check replays) and the controller's retry;
# and for an export that reads the original scans (HANDOFF_SCANS_IN_PLACE=1, #2653).
# $CONF/kept-scans, when the host has one, names its directories, one absolute path a line.
# Each is mounted read-only at its own path, so that a link the cold mover left in one
# directory still leads into another that is listed (list the cold directory too), and the
# step gets the paths as USNM_KEPT_SCANS. A directory that is not there now is named and not
# mounted: the step then says so if it needs it. Without the file nothing changes.
KEPT_MOUNTS=()
KEPT_SCANS=""
KEPT_ALL_THERE=true  # false once a listed directory is not there or does not answer
SCANS_IN_PLACE=false
for v in ${VARS[@]+"${VARS[@]}"}; do
  [[ $TARGET:$STEP:$v != handoff:export:HANDOFF_SCANS_IN_PLACE=?* ]] || SCANS_IN_PLACE=true
done
! $SCANS_IN_PLACE || [ -f "$CONF/kept-scans" ] ||
  die "HANDOFF_SCANS_IN_PLACE needs $CONF/kept-scans, which names the scan directories"
if [ -f "$CONF/kept-scans" ] &&
  { [ "$TARGET" = bridge ] || [ "$TARGET:$STEP" = handoff:retry ] || $SCANS_IN_PLACE; }; then
  kept_mounted=:
  read_kept_scans
  find_kept_dirs
  for kept_i in ${KEPT_DIRS[@]+"${!KEPT_DIRS[@]}"}; do
    kept_dir=${KEPT_DIRS[kept_i]} kept_real=${KEPT_REALS[kept_i]}
    if [ -n "$kept_real" ]; then
      # Its real path as well when the name is a link, so the name works in the container.
      [[ ! $kept_real =~ $STEP_PATHS ]] ||
        die "$CONF/kept-scans: $kept_dir leads to $kept_real, a place the step's container uses itself"
      for kept_to in "$kept_real" "$kept_dir"; do
        [[ $kept_mounted != *":$kept_to:"* ]] || continue
        kept_mounted+="$kept_to:"
        KEPT_MOUNTS+=(-v "$kept_real:$kept_to:ro")
        # In the container both names are plain directories: a reader that stays inside the
        # directories it is given needs both (#2653).
        KEPT_SCANS+="${KEPT_SCANS:+:}$kept_to"
      done
    else
      echo "warning: kept-scans directory $kept_dir is not there or does not answer; not mounted" >&2
      KEPT_ALL_THERE=false
      KEPT_SCANS+="${KEPT_SCANS:+:}$kept_dir"
    fi
  done
fi

# A native Qwen submission's model files are checked before the lock (qwen-models, above).
# This runner's status for a qwen-models step that the server image does not have.
NO_MODELS_STEP=69
models_first=false
if [ "$TARGET:$STEP" = bridge:qwen-submit ]; then
  # In the order the container reads them: the host's settings, then --var; the last one counts.
  for v in ${LINES[@]+"${LINES[@]}"} ${VARS[@]+"${VARS[@]}"}; do
    case $v in
      QWEN_TARGET=native*) models_first=true ;;
      QWEN_TARGET=*) models_first=false ;;
    esac
  done
fi
name="usnm-boinc-step-$(date -u +%Y%m%dT%H%M%SZ)-$STEP"
# Scoped steps of two plans may start in the same second (#1836): the plan and this runner's pid
# keep their container names apart.
[ -z "$PLAN_SCOPE" ] || name+="-$PLAN_SCOPE-$$"
if $WHAT_IF; then
  if [ "$TARGET" = publish ]; then
    echo "would run $APPVER_IMAGE's publish-appver.sh as $name with $CONF/bridge.env and:"
    echo "  APPVER_REUSE_PROJECT=$REUSE"
  elif [ "$TARGET" = handoff ]; then
    echo "would run $IMAGE's handoff-job.sh as $name with $SETTINGS and:"
    echo "  HANDOFF_STEP=$STEP"
    if [ ${#QUEUE_MOUNTS[@]} -gt 0 ]; then
      echo "  pgmq certificates mounted read-only at /etc/usnm/queue"
    fi
    [ -z "$RETRY_JOURNAL_HOST" ] || echo "  $RETRY_JOURNAL_HOST mounted read-only at /retry-journal"
    [ -z "$KEPT_SCANS" ] || echo "  USNM_KEPT_SCANS=$KEPT_SCANS ($((${#KEPT_MOUNTS[@]} / 2)) mounted read-only at the same paths)"
    for v in ${VARS[@]+"${VARS[@]}"}; do echo "  $v"; done
  else
    ! $models_first || echo "would first run the step qwen-models with the same settings, without the step lock"
    echo "would run $IMAGE as $name with $CONF/bridge.env and:"
    echo "  BRIDGE_STEP=$STEP"
    [ -z "$KEPT_SCANS" ] || echo "  USNM_KEPT_SCANS=$KEPT_SCANS ($((${#KEPT_MOUNTS[@]} / 2)) mounted read-only at the same paths)"
    for v in ${VARS[@]+"${VARS[@]}"}; do echo "  $v"; done
  fi
  exit 0
fi

[ -n "$WAIT_MINS" ] || die "--wait-mins is required on-prem"
lock_wait=${USNM_BOINC_STEP_LOCK_WAIT_SECS:-0}
[[ $lock_wait =~ ^[0-9]{1,3}$ ]] || die "USNM_BOINC_STEP_LOCK_WAIT_SECS must be 0..300"
lock_wait=$((10#$lock_wait))
[ "$lock_wait" -le 300 ] || die "USNM_BOINC_STEP_LOCK_WAIT_SECS must be 0..300"
[ -z "$LOCK_WAIT_ARG" ] || lock_wait=$LOCK_WAIT_ARG
step_timeout=$((WAIT_MINS * 60))
[ "$lock_wait" -lt "$step_timeout" ] || die "lock wait must be shorter than --wait-mins"
lock_file=usnm-boinc-step.lock
plan_lock=""
# An operator's step for a failed job: a retry, or a letter that supersedes it. A history archive
# may be taking that job's files out (#2725).
operator_retry=false
case $TARGET:$STEP in
  handoff:retry | handoff:deadline-retry) operator_retry=true ;;
  handoff:dead-letter)
    for v in ${VARS[@]+"${VARS[@]}"}; do
      case $v in SUPERSEDES_FAILED_JOB=?*) operator_retry=true ;; esac
    done ;;
esac
case $TARGET:$STEP in
  bridge:quality-stage) lock_file=usnm-boinc-stage.lock ;;
  bridge:qwen-models) lock_file=usnm-boinc-models.lock ;;
  handoff:* | bridge:spool-out | bridge:batch-inventory)
    lock_file=usnm-boinc-handoff.lock
    # A scoped step (#1836): the hand-off lock shared, then its plan's own lock.
    [ -z "$PLAN_SCOPE" ] || plan_lock=usnm-boinc-handoff.plan-$PLAN_SCOPE.lock
    # renew (#2146) and retire-settled rewrite claim files another plan's claim, collect or
    # release may also rewrite, so they take the hand-off lock alone; their PLAN_SCOPE only
    # names where the report goes.
    case $STEP in renew | retire-settled) [ "$TARGET" != handoff ] || plan_lock="" ;; esac
    # A Penn State export has no claim to keep another plan off its pages: it looks for their
    # job records in every plan and then writes its own, so it takes the hand-off lock alone too.
    if [ "$TARGET:$STEP" = handoff:export ]; then
      for v in ${VARS[@]+"${VARS[@]}"}; do
        case $v in HANDOFF_BATCH=psu_?*) plan_lock="" ;; esac
      done
    fi
    # The archive waits for the hand-off lock before it looks for these (#2725).
    ! $operator_retry || plan_lock="" ;;
esac
if $models_first; then
  models_started=$SECONDS
  models_args=(--env "$ENV_NAME" --target bridge --step qwen-models --wait-mins "$WAIT_MINS" --lock-wait-secs "$lock_wait")
  for v in ${VARS[@]+"${VARS[@]}"}; do models_args+=(--var "$v"); done
  # Its name goes to stderr: this run's caller reads the submission's from stdout.
  models_rc=0
  bash "$0" "${models_args[@]}" < /dev/null >&2 || models_rc=$?
  step_timeout=$((step_timeout - (SECONDS - models_started)))
  [ "$step_timeout" -gt 0 ] || die "step deadline expired while checking the model files; nothing submitted"
  case $models_rc in
    0) VARS+=(QWEN_MODELS_PRECHECKED=1) ;;
    "$NO_MODELS_STEP") echo "warning: this server image cannot check the model files before the step lock; qwen-submit checks them under it" >&2 ;;
    # A busy models lock, a wrong file or a run cut short, as said above. A second check under the
    # step lock would keep every other step waiting, and most likely fail the same way.
    *) die "the model files were not checked; nothing submitted" ;;
  esac
  # What is left of the budget may now be shorter than the lock wait.
  [ "$lock_wait" -lt "$step_timeout" ] || lock_wait=$((step_timeout - 1))
fi
lock_started=$SECONDS
# Who holds a lock, for the failure text: the sidecar files handoff_lock.py note-holder writes.
holders_of() { python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" holders --lock-dir "$RUN_DIR" --lock "$1" 2> /dev/null || echo "$1 holder unknown"; }
# Lock telemetry (host locking design, stage 0): one JSON line per lock taken, refused and let
# go, with the wait and the hold in seconds, to the host journal (`logger -t usnm-boinc-lock`),
# or appended to USNM_BOINC_LOCK_LOG when that is set (tests). USNM_BOINC_LOCK_TELEMETRY=0 turns
# it off. Best effort: a sink that fails never fails the step. It changes no lock.
lock_now() { printf '%s' "${EPOCHREALTIME:-$(date +%s)}"; }
lock_secs() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.3f", b - a }'; }
lock_event() {
  [ "${USNM_BOINC_LOCK_TELEMETRY:-1}" != 0 ] || return 0
  local line
  line=$(printf '{"event": "boinc_lock", "phase": "%s", "lock": "%s", "mode": "%s", "target": "%s", "step": "%s", "plan": "%s", "pid": %s, "secs": %s}' \
    "$1" "$2" "$3" "$TARGET" "$STEP" "${PLAN_SCOPE:-}" "$$" "$4")
  if [ -n "${USNM_BOINC_LOCK_LOG:-}" ]; then
    printf '%s\n' "$line" >> "$USNM_BOINC_LOCK_LOG" 2> /dev/null || true
  else
    # Bounded: a journal socket that blocks must not hold the step, or its locks, up.
    timeout -k 1 2 logger -t usnm-boinc-lock -- "$line" 2> /dev/null || true
  fi
}
# The locks this run holds, for their release events: name, mode and the moment each was taken.
held_locks=()
# lock_released LOCKFILE: the release event of a lock let go before the run ends (the gate).
lock_released() {
  local i entry now mode taken
  now=$(lock_now)
  for i in "${!held_locks[@]}"; do
    entry=${held_locks[i]}
    [ "${entry%% *}" = "$1" ] || continue
    read -r _ mode taken <<< "$entry"
    lock_event released "$1" "$mode" "$(lock_secs "$taken" "$now")"
    unset 'held_locks[i]'
  done
}
# At exit, every lock still held goes with the process. They are let go first (their file
# descriptors closed), so the events' own time is never spent holding them.
locks_released() {
  local entry now name mode taken
  exec 7>&- 8>&- 9>&-
  now=$(lock_now)
  for entry in "${held_locks[@]+"${held_locks[@]}"}"; do
    read -r name mode taken <<< "$entry"
    lock_event released "$name" "$mode" "$(lock_secs "$taken" "$now")"
  done
  held_locks=()
}
# take_lock FD LOCKFILE [FLOCK OPTION]: waits for the lock on FD for what is left of the lock wait.
take_lock() {
  local left mode=exclusive started taken
  [ "${3:-}" != -s ] || mode=shared
  started=$(lock_now)
  if [ "$lock_wait" -eq 0 ]; then
    flock -n ${3:+"$3"} "$1" || {
      lock_event refused "$2" "$mode" "$(lock_secs "$started" "$(lock_now)")"
      die "another bridge step is running on this host - wait for it to end first ($(holders_of "$2"))"
    }
  else
    left=$((lock_wait - (SECONDS - lock_started)))
    [ "$left" -gt 0 ] || left=0
    flock -w "$left" ${3:+"$3"} "$1" || {
      lock_event refused "$2" "$mode" "$(lock_secs "$started" "$(lock_now)")"
      die "another bridge step still holds the lock after ${lock_wait}s ($(holders_of "$2"))"
    }
  fi
  taken=$(lock_now)
  lock_event acquired "$2" "$mode" "$(lock_secs "$started" "$taken")"
  held_locks+=("$2 $mode $taken")
}
# note_holder LOCKFILE [--shared]: records this runner as a holder, removed when it ends.
holder_files=()
note_holder() {
  local lock=$1; shift
  python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" ${PLAN_SCOPE:+--plan "$PLAN_SCOPE"} note-holder --lock-dir "$RUN_DIR" --lock "$lock" \
    --step "$TARGET:$STEP" --pid $$ "$@" 2> /dev/null || return 0
  if [ "${1:-}" = --shared ]; then holder_files+=("$RUN_DIR/$lock.holder.$$"); else holder_files+=("$RUN_DIR/$lock.holder"); fi
}
clear_holders() { [ ${#holder_files[@]} -eq 0 ] || rm -f "${holder_files[@]}"; }
trap 'rm -f "${held_stdin:-}" "${archive_stdin:-}"; clear_holders; locks_released' EXIT
# The hand-off lock goes through its gate (writer preference): an exclusive taker holds the gate
# while it waits, so a stream of shared steps cannot starve it; a shared taker takes the gate
# exclusively too, but only until it holds the hand-off lock. The order is gate, hand-off lock, plan lock.
gate_file=""
[ "$lock_file" != usnm-boinc-handoff.lock ] || gate_file=usnm-boinc-handoff.lock.gate
if [ -n "$gate_file" ]; then
  exec 8> "$RUN_DIR/$gate_file"
  take_lock 8 "$gate_file"
fi
exec 9> "$RUN_DIR/$lock_file"
if [ -n "$plan_lock" ]; then
  take_lock 9 "$lock_file" -s
  # Turnstile: the gate goes at once, before the holder-recording subprocess.
  [ -z "$gate_file" ] || { exec 8>&-; lock_released "$gate_file"; }
  note_holder "$lock_file" --shared
  exec 7> "$RUN_DIR/$plan_lock"
  take_lock 7 "$plan_lock"
  note_holder "$plan_lock"
else
  take_lock 9 "$lock_file"
  note_holder "$lock_file"
  [ -z "$gate_file" ] || { exec 8>&-; lock_released "$gate_file"; }
fi
step_timeout=$((step_timeout - (SECONDS - lock_started)))
[ "$step_timeout" -gt 0 ] || die "step deadline expired while waiting for the bridge lock"
# The wait may have outlasted the controller's lock: check the fence again before launching.
if [ -n "${fence_holder:-}" ]; then
  python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" ${fence_plan[@]+"${fence_plan[@]}"} fence --holder "$fence_holder" \
    --generation "$fence_generation" > /dev/null || die "the controller lock expired while waiting for the step lock; $STEP not run"
fi
# With the hand-off lock in hand: an archive that takes the controller's lock after this waits for
# this step to end before it looks for retries (archive-list, above).
if $operator_retry && [ -d "$HANDOFF_LOCK_ROOT" ]; then
  python3 "$LOCK_TOOL" --root "$HANDOFF_LOCK_ROOT" archive-free > /dev/null ||
    die "a history archive holds the controller lock; run $STEP again when it has ended"
fi
if [ -n "$held_stdin" ]; then
  # Still holding the step lock (fd 9): the write, then out.
  rc=0
  timeout "$step_timeout" python3 "$WRITE_TOOL" --root "$HANDOFF_LOCK_ROOT" held-pages --plan="$held_plan" \
    < "$held_stdin" || rc=$?
  exit "$rc"
fi
if [ -n "$archive_stdin" ]; then
  # Still holding the hand-off lock (fd 9, and the plan's on fd 7): the change, then out.
  rc=0
  timeout "$step_timeout" python3 "$ARCHIVE_TOOL" --root "$HANDOFF_LOCK_ROOT" "${STEP#archive-}" \
    ${archive_args[@]+"${archive_args[@]}"} < "$archive_stdin" || rc=$?
  exit "$rc"
fi
envfile=$(mktemp "$RUN_DIR/usnm-boinc-step.XXXXXX")
trap 'rm -f "${held_stdin:-}" "${archive_stdin:-}" "$envfile"; clear_holders; locks_released' EXIT
# The settings as parsed above, one per line, so a file without a final newline can't run its
# last setting into the step's own.
if [ "$TARGET" = publish ]; then
  { printf '%s\n' ${LINES[@]+"${LINES[@]}"}; echo "APPVER_REUSE_PROJECT=$REUSE"; } > "$envfile"
elif [ "$TARGET" = handoff ]; then
  { printf '%s\n' ${LINES[@]+"${LINES[@]}"}; echo "HANDOFF_STEP=$STEP"; for v in ${VARS[@]+"${VARS[@]}"}; do echo "$v"; done; } > "$envfile"
else
  { printf '%s\n' ${LINES[@]+"${LINES[@]}"}; echo "BRIDGE_STEP=$STEP"; for v in ${VARS[@]+"${VARS[@]}"}; do echo "$v"; done; } > "$envfile"
fi

[ -z "$KEPT_SCANS" ] || echo "USNM_KEPT_SCANS=$KEPT_SCANS" >> "$envfile"
run=(podman run --rm --name "$name" --network host
  --log-driver journald --log-opt tag=usnm-boinc-step --env-file "$envfile"
  -v /var/opt/azcmagent/tokens:/var/opt/azcmagent/tokens:ro)
run+=(${KEPT_MOUNTS[@]+"${KEPT_MOUNTS[@]}"})
run+=(${QUEUE_MOUNTS[@]+"${QUEUE_MOUNTS[@]}"})
run+=(${LAKE_MOUNTS[@]+"${LAKE_MOUNTS[@]}"})
HANDOFF_ROOT=${USNM_BOINC_HANDOFF_ROOT:-/srv/usnm-boinc/handoff-state}
if [ -d "$HANDOFF_ROOT" ]; then
  [ ! -L "$HANDOFF_ROOT" ] || die "local handoff root must not be a symlink"
  python3 - "$HANDOFF_ROOT" <<'PY'
import os
from pathlib import Path
import sys

root = Path(sys.argv[1])
info = root.stat()
if (not root.is_absolute() or root.resolve() != root or info.st_uid != os.geteuid()
        or info.st_mode & 0o777 != 0o700):
    raise SystemExit("local handoff root must be canonical, owned by the runner user and mode 0700")
PY
  run+=(-v "$HANDOFF_ROOT:/handoff-state")
fi
# The hand-off steps touch Azure storage, Cosmos and the queues only: no project tree or database.
[ "$TARGET" = handoff ] || run+=(--add-host usnm-boinc-mysql:127.0.0.1
  -v /srv/usnm-boinc/project:/project
  -v /srv/usnm-boinc/mysql-tls/ca.pem:/usr/local/share/usnm/mysql-ca.pem:ro)
echo "running $STEP as $name for up to $step_timeout seconds after lock acquisition" >&2
rc=0
if [ "$TARGET" = handoff ]; then
  # export takes the scans the controller pushed here (#1116), read-only, instead of the
  # container's copies. Queue-fed exports, and those whose pages and manifest are staged here:
  # line exports (#1621) and Penn State batches (#1592). Any other cohort export's scans still
  # go to the container.
  local_export=false
  queue_export=false
  for v in ${VARS[@]+"${VARS[@]}"}; do
    case $v in HANDOFF_CLAIMS=1 | HANDOFF_LINE_READ=?* | HANDOFF_BATCH=psu_?*) local_export=true ;; esac
    case $v in HANDOFF_CLAIMS=1) queue_export=true ;; esac
  done
  if [ "$STEP" = export ] && [ -d "$STAGE" ] && $local_export; then
    echo "HANDOFF_LOCAL_SCANS=1" >> "$envfile"
    run+=(-v "$STAGE:/scans:ro")
    # The job copies the listed scans into its temporary directory, writes each job's page
    # beside them and deletes both before it ends: on the container's disk that was about 10 GB
    # written for a tick's 1,000 pages, to a disk that is itself a file on NFS here (8 Dec 2026).
    # A queue-fed export keeps them in memory instead, when twice the listed scans and
    # EXPORT_TMPFS_SPARE_MB for everything else the job puts there come to no more than
    # USNM_BOINC_EXPORT_TMPFS_MAX_MB (0 turns this off), and to no more than half the memory this
    # host reports as available: exports of two plans can run at once, each under its own plan
    # lock, and a receive holds up to sixteen scans besides. A larger export, one that names a
    # scan this host cannot size, and one on a host whose available memory cannot be read use
    # the disk as before.
    tmpfs_max=${USNM_BOINC_EXPORT_TMPFS_MAX_MB:-16384}
    [[ $tmpfs_max =~ ^[0-9]{1,7}$ ]] || die "USNM_BOINC_EXPORT_TMPFS_MAX_MB is a number of MiB"
    if $queue_export && [ "$tmpfs_max" -gt 0 ]; then
      originals=""
      # With a directory missing the job reads staged scans only, and so does the sizing: it must
      # not ask a mount that has just failed to answer.
      if $SCANS_IN_PLACE && $KEPT_ALL_THERE; then originals=$KEPT_SCANS; fi
      # The originals are on a mount of their own, which may stop answering while this run holds
      # its locks. The reader gets a few seconds and none of the locks, and one that cannot even
      # be killed is left behind: the export then uses the disk. It has no stderr either, which would
      # keep the caller's ssh session open.
      size_secs=${USNM_BOINC_EXPORT_SIZE_SECS:-20}
      [[ $size_secs =~ ^[0-9]{1,3}$ ]] || die "USNM_BOINC_EXPORT_SIZE_SECS is a number of seconds"
      tmpfs_out=$(mktemp)
      python3 - "$STAGE" "$tmpfs_max" "$EXPORT_TMPFS_SPARE_MB" \
        "${USNM_BOINC_MEMINFO:-/proc/meminfo}" "$originals" ${VARS[@]+"${VARS[@]}"} > "$tmpfs_out" 2> /dev/null 7>&- 8>&- 9>&- <<'PY' &
import os
import sys

stage, most, spare, meminfo = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
try:
    with open(meminfo) as lines:
        available = [int(line.split()[1]) for line in lines if line.startswith("MemAvailable:")]
    # kB to MiB, then half of it.
    most = min(most, available[0] >> 11)
except (OSError, ValueError, IndexError):
    sys.exit(0)
roots = [root for root in sys.argv[5].split(":") if root]
# One that is an empty mountpoint has neither set: the job reads no original then either.
if not all(os.path.isdir(os.path.join(root, "keep")) or os.path.isdir(os.path.join(root, "buffer")) for root in roots):
    roots = []
reals = [os.path.realpath(root) for root in roots]


def staged(name):
    # A file of the staging tree with no link on the way, as staged_file in the job asks.
    at = stage
    for part in name.split("/"):
        at = os.path.join(at, part)
        if os.path.islink(at):
            return False
    return os.path.isfile(at)


def original(path):
    if not all(os.path.isfile(p) and not os.path.islink(p) for p in (path, path + ".json")):
        return False
    real = os.path.realpath(path)
    return any(real.startswith(root + "/") for root in reals)


scans = [name for v in sys.argv[6:] if v.startswith("HANDOFF_SCANS=")
         for name in v.split("=", 1)[1].split(",") if name]
total = 0
try:
    for scan in scans:
        if not scan.startswith("keep/") or ".." in scan.split("/"):
            raise ValueError(scan)
        # The staged copy, else the original, as the job chooses (original_scan there).
        place = os.path.join(stage, scan)
        if not scan.startswith("keep/psu_") and not (staged(scan) and staged(scan + ".json")):
            place = next((p for cache in ("keep", "buffer") for root in roots
                          for p in [os.path.join(root, cache, scan[5:])] if original(p)), place)
        for name in (place, place + ".json"):
            total += os.lstat(name).st_size
except (OSError, ValueError):
    # The job says which scan is missing or misnamed.
    sys.exit(0)
need = (2 * total >> 20) + 1 + spare
if scans and need <= most:
    print(need)
PY
      sizer=$! tmpfs_mb=""
      sizer_ends=$((SECONDS + 10#$size_secs))
      while kill -0 "$sizer" 2> /dev/null && [ "$SECONDS" -lt "$sizer_ends" ]; do sleep 0.05; done
      if kill -9 "$sizer" 2> /dev/null; then
        disown "$sizer" 2> /dev/null || true
        echo "warning: the scans' sizes were not read in time; the export uses the disk" >&2
      elif wait "$sizer"; then
        tmpfs_mb=$(cat "$tmpfs_out")
      fi
      rm -f "$tmpfs_out"
      if [ -n "$tmpfs_mb" ]; then
        # exec, as the container's own /tmp allows; podman's tmpfs default is noexec.
        run+=(--tmpfs "/tmp:rw,exec,nosuid,nodev,mode=1777,size=${tmpfs_mb}m")
        echo "export keeps its temporary files in memory (up to $tmpfs_mb MiB)" >&2
      fi
    fi
  fi
  [ -z "$RETRY_JOURNAL_HOST" ] || run+=(-v "$RETRY_JOURNAL_HOST:/retry-journal:ro")
  "${run[@]}" --timeout "$step_timeout" --entrypoint /usr/local/lib/usnm-boinc/handoff-job.sh "$IMAGE" || rc=$?
elif [ "$TARGET" = publish ]; then
  "${run[@]}" --timeout "$step_timeout" --entrypoint /usr/local/lib/usnm-boinc/publish-appver.sh "$APPVER_IMAGE" || rc=$?
else
  "${run[@]}" --timeout "$step_timeout" "$IMAGE" || rc=$?
fi
# bridge-job.sh ends with 1 when it refuses a step, before it reads any model file; a check that
# failed has a status of its own.
if [ "$TARGET:$STEP:$rc" = bridge:qwen-models:1 ]; then
  echo "error: $name was refused by the server image; its log is in journalctl -t usnm-boinc-step" >&2
  exit "$NO_MODELS_STEP"
fi
[ $rc -eq 0 ] || die "$name ended with status $rc; its log is in journalctl -t usnm-boinc-step"
echo "$name succeeded" >&2
echo "$name"
