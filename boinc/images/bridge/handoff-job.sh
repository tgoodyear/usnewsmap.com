#!/usr/bin/env bash
# The BOINC hand-off job's command (infra/modules/boinc-handoff-job.bicep, #469): the bridge
# image run in the main Container Apps environment, which reaches Cosmos, the lake and the
# exchange account privately. It never talks to the BOINC server: the hand-off container
# (HANDOFF_URL) sits between them. Every path is scratch in the replica; the dispatch root
# lives in the container under dispatch/.
#
# The job's own settings: HANDOFF_URL COSMOS_ENDPOINT CURATED_URL REFERENCE_URL OUT_URL
# QUEUE_URL AZURE_CLIENT_ID. Each run's (boinc/scripts/start-boinc-bridge.sh --target handoff):
#   HANDOFF_STEP=export   HANDOFF_PAGES=<page key>[,<page key>...] HANDOFF_BATCH=<batch>
#                         HANDOFF_PLAN=<plan id> HANDOFF_MANIFEST=<path under manifests/, as
#                         push-boinc-scan.sh names it: <version>/manifest.parquet>
#                         ENGINE_IMAGE=sha256:<the worker image's digest>
#                         [HANDOFF_SCANS=<relative scan>[,...] HANDOFF_JOBS=<id>[,...]]
#                         bounds transfers to these scans/sidecars, the exact manifest and
#                         previously journaled ids (the batch controller always supplies this)
#                         [HANDOFF_BATCHES=<batch>[,...]] in place of HANDOFF_BATCH: each page's
#                         batch, in HANDOFF_PAGES' order, for one execution over many batches
#                         [EXPORT_TOGETHER=1] with HANDOFF_BATCHES and HANDOFF_CLAIMS=1: one
#                         export run for all the batches first; each on its own if that fails
#                         [HANDOFF_CLAIMS=1] the pages came off the work queues (step claim):
#                         their claims/<doc_id>.json come down too and each job keeps its queue
#                         message and ledger row (usnm-boinc export --claims)
#                         [HANDOFF_SCANS_IN_PLACE=1] with HANDOFF_CLAIMS=1 on the BOINC host: a
#                         listed scan that is not in the staging tree is read from
#                         USNM_KEPT_SCANS' keep/ or buffer/ (#2653)
#                         [HANDOFF_DEADLINE_RETRIES=<id>[,...]] with HANDOFF_CLAIMS=1: dead-lettered
#                         jobs whose page an operator retries with another deadline (step
#                         deadline-retry, #1417): their journals and deadline-retry/ records come
#                         down too, and the page's job takes the recorded deadline
#                         (usnm-boinc export --deadline-retry)
#                         [HANDOFF_LINE_READ=chr] line jobs (#1621) of cohort pages staged on the
#                         BOINC host (HANDOFF_LOCAL_SCANS=1, from usnm-boinc line-stage): each
#                         page's scan, its LoC ALTO (loc-alto/) and the manifest come from the
#                         staging tree (usnm-boinc export --line-read --loc-alto). GHN pages
#                         (#1622, from usnm-boinc line-stage-ghn), named by their wire keys
#                         (ghn<lccn>/...), take the line finder's boxes
#                         (line-boxes/ghn/<doc id>/boxes.jsonl) in place of LoC's ALTO
#                         (usnm-boinc export --line-read --line-boxes); one export is all GHN
#                         pages or none
#                         A Penn State batch (HANDOFF_BATCH=psu_..., #1592, from usnm-boinc
#                         psu-stage) takes its scans and manifest from the staging tree too
#                         [HANDOFF_LINE_WORDS=1] with HANDOFF_LINE_READ: read each word in its
#                         script (#1666; usnm-boinc export --line-words)
#                         [HANDOFF_COLUMN_CUT=1] page jobs that read each page in column strips
#                         cut at its gutters (#2467; usnm-boinc export --column-cut), from a
#                         plan's column_cut; not with HANDOFF_LINE_READ
#                         [HANDOFF_REREAD_LIST_SHA256=<sha256> [HANDOFF_REREAD_PAGES=<page key>[,...]]]
#                         with HANDOFF_COLUMN_CUT=1: the plan's pinned re-read list's sha256
#                         (#2122), which the scheduler checked, on every export of a plan with
#                         a list, and the pages of HANDOFF_PAGES on it, if any; their jobs are
#                         marked as column-cut re-reads, and a page reserved under another
#                         list is refused (usnm-boinc export --reread-pages --reread-list-sha256)
#                         [HANDOFF_TIMEOUT_SECS=<1 to 3600>] the jobs' page deadline (usnm-boinc
#                         export --timeout-secs) in place of export's default: a plan's own
#                         (the controller's page_deadline_secs), or with HANDOFF_LINE_READ a GHN
#                         page exported again after a failure, which takes another one (#1622).
#                         A page the plan journaled already keeps the deadline it has (#1159)
#                         copies scans/ and the manifest down, runs usnm-boinc export (the
#                         ocr-sync lease in Cosmos, the native ledger reservation) and writes
#                         back the journal entries it touched; prints the job ids
#   HANDOFF_STEP=claim    HANDOFF_MANIFEST=<as for export> CLAIM_NONCE=<8 to 64 letters or digits>
#                         [CLAIM_MAX=<1 to 500, default 10>] [CLAIM_QUEUES=ocr-bulk[,ocr-priority]]
#                         [CLAIM_LEASE_HOURS=<1 to 168, default 96>] [CLAIM_LANGUAGES=eng[,...]]
#                         takes usable pages off the work queues, as a second consumer beside
#                         the on-prem nodes (docs/boinc/server/batch-scheduler.md#queue-fed-work):
#                         writes claims/<doc_id>.json, then scheduler/claims.json, which names
#                         the pages and their scans and echoes the nonce. Priority messages it
#                         can't use go back to the queue; bulk ones stay hidden for the lease,
#                         so they don't block the line. The message of a page a plan's
#                         scheduler/held-pages/<plan>.<NNNN>.json lists as settled held is deleted. Only pages on the newest
#                         fetched-scans list for the manifest's version are taken, and with
#                         CLAIM_LANGUAGES only pages in those source languages (#866)
#   HANDOFF_STEP=release  HANDOFF_DOCS=<doc_id>[:<message sha256>[:<claimed_at>]][,...] (up to 100)
#                         gives claimed pages back to their queue, for the nodes (a scan that
#                         wasn't on the scan server after all). An entry that names its claim
#                         leaves another claim of the page alone (#2667)
#   HANDOFF_STEP=renew    HANDOFF_RENEW=<doc_id>:<message sha256>[:<claimed_at>][,...] (up to 500)
#                         CLAIM_LEASE_HOURS=<1 to 168> RENEW_NONCE=<8 to 64 letters or digits>
#                         extends held claims' leases to CLAIM_LEASE_HOURS from now and saves each
#                         claim with its new receipt (usnm-boinc claim renew, #2146); writes
#                         scheduler/renew.json, or scheduler/plans/<plan>/renew.json with the
#                         runner's BATCH_SCOPE, naming the claims renewed and those no longer held
#                         (left as they are), and echoing the nonce
#   HANDOFF_STEP=retire-settled HANDOFF_RETIRE=<doc_id>:<message sha256>:<job id>[,...] (up to 100)
#                         RETIRE_NONCE=<8 to 64 letters or digits> [RETIRE_CONFIRM=1]
#                         [HANDOFF_REREAD=<doc_id>:<message sha256>:<claimed_at>:<job id>[,...]]
#                         checks held claims whose job is published against the ledger (the page
#                         imported after the claim's message was queued) and, only with
#                         RETIRE_CONFIRM=1, writes each one's receipt under claims/retired/
#                         (usnm-boinc claim retire-settled); a dry run without it. With
#                         HANDOFF_REREAD (RETIRE_CONFIRM=1 and QUEUE_URL only), settles each
#                         re-read of a page retired in the same run: checks the claim is that
#                         message (sha256 and claimed_at), records the ledger outcome
#                         already_imported, then deletes the message. HANDOFF_SETTLED (same
#                         form and conditions; HANDOFF_RETIRE may then be unset) settles claims
#                         whose page's work is done for good by the named job (published, or a
#                         reserved first attempt the controller found published in the history
#                         archive) once the ledger's latest outcome for the page is an import:
#                         outcome already_imported, message deleted, claim ended. Writes
#                         scheduler/retire-settled.json, or
#                         scheduler/plans/<plan>/retire-settled.json with the runner's BATCH_SCOPE
#   HANDOFF_STEP=dead-letter JOB_IDS=<id>[,<id>...]
#                         puts claimed pages whose BOINC workunit failed for good on
#                         ocr-deadletter and deletes their messages (#1154)
#   HANDOFF_STEP=dead-letter SOURCE_TRUNCATED_DOCS=<doc_id>:<message sha256>[,...]
#                         the same, unexported, for claimed pages whose JP2 LoC holds cut short
#                         (push-boinc-scan.sh --skip-truncated, #1457); each still the message
#                         claimed, by claim pull's sha256 of it
#   HANDOFF_STEP=dead-letter SUPERSEDES_FAILED_JOB=<id> [CONFIRM_MESSAGE_SHA256=<sha256>]
#                         an operator's only (#1417): the page of that dead-lettered job was
#                         claimed again with a newer message; prints that message's sha256 and
#                         changes nothing, or with its sha256 confirmed dead-letters and deletes it
#                         (docs/boinc/server/batch-scheduler.md#a-retried-page-claimed-after-its-dead-letter)
#   HANDOFF_STEP=deadline-retry SUPERSEDES_FAILED_JOB=<id> TIMEOUT_SECS=<1 to 3600>
#                         [CONFIRM_MESSAGE_SHA256=<sha256>]
#                         an operator's only (#1417): the other choice for that page, retrying the
#                         newer message with another page deadline; prints the message's sha256
#                         and changes nothing, or with its sha256 confirmed records the retry,
#                         which the controller then exports (same section of the doc)
#   HANDOFF_STEP=retry    RETRY_JOB=<failed job id>, or RETRY_JOBS=<id>[,<id>...] (up to 100, all with
#                         the same settings) RETRY_IMAGE=sha256:<released worker> RETRY_APP_VERSION=<n>
#                         RETRY_REASON=slow-class|segfault-once RETRY_REVIEWED=<text> RETRY_NONCE=<32 hex>
#                         [RETRY_TIMEOUT_SECS=<1 to 3600>] (required for slow-class, longer than the
#                         parent's; not for segfault-once) [RETRY_TARGET_HOSTS=<id>[,<id>...]] each
#                         golded for RETRY_IMAGE in gold/trust.json [RETRY_JOURNAL_DIR=/retry-journal]
#                         [RETRY_DRY_RUN=1]. An operator's only (#1938): prepares the retry of a
#                         container usnm_ocr page that failed for good, from the live hand-off and
#                         Cosmos state, with the parent's journal from the hand-off or an archive
#                         or evidence copy (onprem-step.sh mounts it read-only at /retry-journal).
#                         The BOINC database's proof is scheduler/wu-terminal.json, which the
#                         server's wu-terminal step wrote under the same nonce. Prints the child's
#                         id, or for RETRY_JOBS "checked|retried|refused <id> [<child>]" per job and
#                         a count line; nothing is submitted (docs/boinc/server/onprem.md#controller-side-retry-of-a-failed-container-page-1938)
#   HANDOFF_STEP=retry    RETRY_REASON=exact-identity RETRY_JOBS=<id>[,<id>...] (up to 100)
#                         RETRY_IMAGE RETRY_APP_VERSION RETRY_REVIEWED [RETRY_JOURNAL_DIR=/retry-journal]
#                         [RETRY_DRY_RUN=1]. An operator's only (#2600): a legacy-id child for each
#                         exact-only first attempt that failed or was cancelled, proved by its own
#                         journal (failed, with terminal fields), its marker in the hand-off spool,
#                         no output anywhere and a dead-lettered claim; no wu-terminal proof. Prints
#                         "checked|retried|refused <id> [<child>]" per job and a count line
#   HANDOFF_STEP=line-report JOB_IDS=<id>[,<id>...] (up to 100 line jobs, #1621) copies each job's
#                         record, accepted result and line-read/ sidecars down and prints
#                         usnm-boinc line-report on them: a JSON line per collected line job (its
#                         merge counts and rule line-merge-v1's verdict), then a summary. Reads
#                         only; a job not yet collected prints nothing
#   HANDOFF_STEP=collect  JOB_ID [HOST_ID=<the canonical result's host id>], or JOB_IDS=<id>[,<id>...]
#                         (up to 100, one execution for a tick's results, #932) and
#                         [COLLECT_PARALLEL=<1 to 8, default 1>] jobs collected at once (#1447)
#                         [COLLECT_GROUP_JOBS=<1 to 100, default 10>] jobs whose files are on
#                         disk at once
#                         copies the dispatch root, spool/<id>/ and gold/trust.json down, runs
#                         usnm-boinc collect --trust into ocr-out (with JOB_IDS one collect
#                         process for all the jobs, which loads the ledger once; a terminal BOINC failure:
#                         collect without a host or trust list, which marks the job failed and
#                         ends this job with status 10: with JOB_IDS such a job is counted as
#                         handled and the step fails only for other failures, #2518) and
#                         writes back that job's entry; a job that came off the work queues
#                         then has its queue message deleted (a failure there only warns: the
#                         message comes back and the ledger makes the page's second read a no-op).
#                         A page requeued from its OCR bundle (#1059) has only spool/<id>/requeued:
#                         nothing is collected and nothing changes
#   HANDOFF_STEP=texts-export
#                         [HANDOFF_PAGES=<doc_id>[,<doc_id>...]]
#                         [HANDOFF_SAMPLE=<file name under quality-samples/>]
#                         exports texts/<doc_id>.json (and <doc_id>.ours.xml when present) from
#                         CURATED_URL with usnm-boinc quality texts-export, and uploads the
#                         directory to HANDOFF_URL under texts/ (#522)
#
# Only the entries a run touched go back, so runs for different jobs don't undo each other.
# Run one execution at a time all the same (boinc/scripts/start-boinc-bridge.sh refuses to start
# while one runs). If writing an entry back keeps failing, its record is printed to the log
# (USNM-HANDOFF-RECORD lines) so it can be restored by hand: a lost reservation's record
# can't be made again (its queued_at is in the ledger).
set -euo pipefail
# How many staged scans an export on the BOINC host copies at a time (#2387), and how many page
# claims it reads and jobs it writes back at a time.
STAGE_PARALLEL=8
log() { echo "usnm-boinc-handoff: $*" >&2; }
fail() { log "$*"; exit 1; }
for v in HANDOFF_URL COSMOS_ENDPOINT CURATED_URL REFERENCE_URL OUT_URL; do
  [ -n "${!v:-}" ] || fail "$v is not set (the job's own setting)"
done
[[ $HANDOFF_URL =~ ^https://[a-z0-9]{3,24}\.blob\.core\.windows\.net/boinc-handoff$ ||
  ( $HANDOFF_URL = /handoff-state && -d /handoff-state ) ]] ||
  fail "HANDOFF_URL must name the Azure hand-off container or the mounted /handoff-state"
# The steps load the ledger once per job or batch, and it is hundreds of small files, so they keep
# the files for this execution's later loads (usnm_ocr_local::ledger::load). The files are
# create-only and every load lists them, so a load sees what it would see without this. The
# directory goes with the container.
if [ -z "${USNM_LEDGER_CACHE:-}" ]; then
  USNM_LEDGER_CACHE=$(mktemp -d)
  export USNM_LEDGER_CACHE
fi
# Each usnm-boinc process fetched its own access tokens, and a collect runs several, so collects
# at once drew HTTP 429 from the Arc agent's identity endpoint (#1447). The processes share them
# through this directory instead (USNM_TOKEN_CACHE, crates/usnm-store/src/credential.rs): mktemp
# makes it this user's only, this execution's runs of the script below inherit it, and the run
# that made it removes it.
token_cache=""
if [ -z "${USNM_TOKEN_CACHE:-}" ]; then
  token_cache=$(mktemp -d)
  export USNM_TOKEN_CACHE=$token_cache
  trap 'rm -rf "$token_cache"' EXIT
fi
# collect for a tick's jobs in one execution (#932): JOB_IDS. A failed job doesn't stop the rest,
# and the run fails at the end so the controller sees it. Each job has its own work directory
# and dispatch root and writes back only its own entries. JOB_IDS names each job once: a job
# named twice would be fetched twice, and the second copy of its journal, read before the first
# was collected, would go back over the published one. The work is done in three parts:
#   fetch   this script's single-job collect again for each job, up to its usnm-boinc collect:
#           it copies the job's entry and spool down and says how the job is to be collected
#   collect one usnm-boinc collect --jobs for every fetched job. A process per job took about
#           8 s a job, and each loaded the whole ledger and opened its stores to look up one
#           page. One process does that once and leaves each job's status in the job's work
#           directory; its boinc_collect_timing lines say where each job's time went
#   finish  the single-job path again for each job, from where its collect ended: the entry
#           goes back, then the queue message goes, and the job ends with its collect's status
# COLLECT_PARALLEL=<1 to 8, default 1> is how many jobs each part handles at once (#1447); they
# share the ledger and token caches above.
# The three parts are done for COLLECT_GROUP_JOBS=<1 to 100, default 10> jobs at a time, in the
# order of JOB_IDS, and a group's files are deleted before the next group is fetched. A job's
# files can reach about 100 MiB (its ALTO, up to 32 MiB, in its spool and again in the journal's
# accepted or kept copy, and a line job's LoC ALTO, as large), so 100 jobs fetched together
# could need far more than the 2 GiB of scratch the Azure job has. Ten are at most about 1 GiB,
# which leaves room for the ledger cache; each group is one collect process and one ledger load.
if [ "${HANDOFF_STEP:-}" = collect ] && [ -n "${JOB_IDS:-}" ]; then
  [ -z "${JOB_ID:-}" ] && [ -z "${HOST_ID:-}" ] || fail "set JOB_ID (and HOST_ID), or JOB_IDS, not both"
  [[ $JOB_IDS =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] || fail "JOB_IDS is 1 to 100 comma-separated job ids"
  parallel=${COLLECT_PARALLEL:-1}
  [[ $parallel =~ ^[1-8]$ ]] || fail "COLLECT_PARALLEL is 1 to 8 jobs collected at once"
  group_jobs=${COLLECT_GROUP_JOBS:-10}
  [[ $group_jobs =~ ^([1-9][0-9]?|100)$ ]] || fail "COLLECT_GROUP_JOBS is 1 to 100 jobs on disk at once"
  IFS=, read -r -a batch_ids <<< "$JOB_IDS"
  [ "$(printf '%s\n' "${batch_ids[@]}" | sort -u | wc -l)" -eq "${#batch_ids[@]}" ] ||
    fail "JOB_IDS names each job once"
  [ -z "${COLLECT_PHASE:-}" ] || fail "COLLECT_PHASE is this script's own, for one job of JOB_IDS"
  # Job N of JOB_IDS works in $group/N while its group is collected.
  group=$(mktemp -d)
  trap 'rm -rf "$group" ${token_cache:+"$token_cache"}' EXIT
  failed=0 terminal=0 phase="" running=() running_job=() ended=() part=() collected=() next=0
  # A job whose workunit failed for good is handled, not failed (#2518): its collect marked
  # the journal failed, its finish wrote it back and ended with status 10
  # (TERMINAL_RECORDED_EXIT). Any other status but 0 is a collect that could not do its work.
  # phase_one N: job N's part $phase by the single-job path. Returns that path's status.
  phase_one() {
    local rc=0
    [ "$phase" != fetch ] || log "collect ${batch_ids[$1]}"
    JOB_ID=${batch_ids[$1]} JOB_IDS="" COLLECT_PHASE=$phase COLLECT_WORK="$group/$1" \
      bash "${BASH_SOURCE[0]}" || rc=$?
    return "$rc"
  }
  # reap: waits for any running job to end (bash 3.2 has no wait -n) and keeps its status.
  reap() {
    local i rc
    while :; do
      for i in "${!running[@]}"; do
        ! kill -0 "${running[i]}" 2> /dev/null || continue
        rc=0
        wait "${running[i]}" || rc=$?
        ended[${running_job[i]}]=$rc
        unset 'running[i]' 'running_job[i]'
        running=(${running[@]+"${running[@]}"})
        running_job=(${running_job[@]+"${running_job[@]}"})
        return
      done
      sleep 0.1
    done
  }
  # each_job PHASE N...: runs that part for each of those jobs, $parallel at once, starting the
  # next as soon as any ends. Leaves job N's status in ended[N].
  each_job() {
    local n rc
    phase=$1
    shift
    for n in "$@"; do
      [ "${#running[@]}" -lt "$parallel" ] || reap
      if [ "$parallel" -eq 1 ]; then
        rc=0
        phase_one "$n" || rc=$?
        ended[n]=$rc
      else
        phase_one "$n" &
        running+=("$!") running_job+=("$n")
      fi
    done
    while [ "${#running[@]}" -gt 0 ]; do reap; done
  }
  while [ "$next" -lt "${#batch_ids[@]}" ]; do
    part=() collected=()
    while [ "${#part[@]}" -lt "$group_jobs" ] && [ "$next" -lt "${#batch_ids[@]}" ]; do
      mkdir "$group/$next"
      part+=("$next")
      next=$((next + 1))
    done
    each_job fetch "${part[@]}"
    # A job whose fetch failed is not collected and nothing of it goes back, as when the
    # single-job path fails before its collect. A fetched job with no job.json was requeued
    # from its bundle (#1059): nothing to collect, and nothing changes.
    : > "$group/jobs.jsonl"
    for n in "${part[@]}"; do
      if [ "${ended[n]}" -ne 0 ]; then
        log "collect failed for ${batch_ids[n]}"
        failed=$((failed + 1))
      elif [ -f "$group/$n/job.json" ]; then
        cat "$group/$n/job.json" >> "$group/jobs.jsonl"
        collected+=("$n")
      fi
    done
    if [ "${#collected[@]}" -gt 0 ]; then
      # The process ends with a failure when any job did. Each job's own status is in its
      # directory, and a job the process left none for (it died first) counts as failed.
      usnm-boinc collect --jobs "$group/jobs.jsonl" --parallel "$parallel" \
        --curated-url "$CURATED_URL" --out-url "$OUT_URL" || :
      each_job finish "${collected[@]}"
      for n in "${collected[@]}"; do
        case ${ended[n]} in
          0) ;;
          10)
            log "collect recorded a terminal failure for ${batch_ids[n]}"
            terminal=$((terminal + 1)) ;;
          *)
            log "collect failed for ${batch_ids[n]}"
            failed=$((failed + 1)) ;;
        esac
      done
    fi
    # This group's files go before the next group's come down.
    for n in "${part[@]}"; do rm -rf "${group:?}/$n"; done
  done
  [ "$terminal" -eq 0 ] || log "collect recorded $terminal of ${#batch_ids[@]} jobs as failed for good"
  [ "$failed" -eq 0 ] || fail "collect failed for $failed of ${#batch_ids[@]} jobs"
  exit 0
fi
# export for a tick's pages from many base batches in one execution (#1055): HANDOFF_BATCHES
# names each page's batch, in HANDOFF_PAGES' (and HANDOFF_SCANS') order. Each batch runs this
# script's single-batch export again; a failed one doesn't stop the rest, and the run fails at
# the end so the controller sees it.
# EXPORT_TOGETHER=1 (#2387), for queue-fed pages (HANDOFF_CLAIMS=1): one export run takes all
# the pages first, each with its own batch (usnm-boinc export --page-batches). Every run loads
# the whole ledger, about 2 s of a batch's 3.6 s, and requested pages come about 2.5 to a
# batch. One bad page fails that whole run, so if it fails each batch is then
# exported on its own, as without EXPORT_TOGETHER. The failed run reserved nothing (it checks
# every page's ledger row before it marks one job reserved), and a batch's own run builds the
# same job ids again.
if [ "${HANDOFF_STEP:-}" = export ] && [ -n "${HANDOFF_BATCHES:-}" ]; then
  [ -z "${HANDOFF_BATCH:-}" ] || fail "set HANDOFF_BATCH or HANDOFF_BATCHES, not both"
  [ -z "${HANDOFF_LINE_READ:-}" ] || fail "HANDOFF_LINE_READ exports one batch: set HANDOFF_BATCH"
  [[ ${HANDOFF_PAGES:-} =~ ^[A-Za-z0-9/_,-]+$ ]] || fail "HANDOFF_PAGES is a comma-separated list of page keys"
  IFS=, read -r -a all_pages <<< "$HANDOFF_PAGES"
  IFS=, read -r -a all_batches <<< "$HANDOFF_BATCHES"
  IFS=, read -r -a all_scans <<< "${HANDOFF_SCANS:-}"
  [ "${#all_pages[@]}" -le 500 ] || fail "HANDOFF_PAGES is at most 500 pages"
  [ "${#all_batches[@]}" -eq "${#all_pages[@]}" ] && [ "${#all_scans[@]}" -eq "${#all_pages[@]}" ] ||
    fail "HANDOFF_BATCHES and HANDOFF_SCANS name one batch and one scan for each of HANDOFF_PAGES"
  for scan in "${all_scans[@]}"; do
    # Each batch's run must take only its own scans, never the whole container.
    [[ "$scan" =~ ^keep/[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] && [[ "$scan" != *..* ]] ||
      fail "HANDOFF_SCANS must name a cached scan under keep/ for each page"
  done
  order=()
  for b in "${all_batches[@]}"; do
    [[ $b =~ ^[a-z]{2,10}_[A-Za-z0-9_]+$ ]] || fail "HANDOFF_BATCHES names base batches"
    [[ " ${order[*]-} " == *" $b "* ]] || order+=("$b")
  done
  if [ -n "${HANDOFF_REREAD_PAGES:-}${HANDOFF_REREAD_LIST_SHA256:-}" ]; then
    # Checked here as well as in each batch's run, so that no batch is exported without them.
    [ "${HANDOFF_COLUMN_CUT:-}" = 1 ] || fail "HANDOFF_REREAD_LIST_SHA256 goes with HANDOFF_COLUMN_CUT=1"
    [[ ${HANDOFF_REREAD_LIST_SHA256:-} =~ ^[0-9a-f]{64}$ ]] ||
      fail "HANDOFF_REREAD_LIST_SHA256 is the re-read list's sha256, 64 lowercase hex digits"
    if [ -n "${HANDOFF_REREAD_PAGES:-}" ]; then
      IFS=, read -r -a all_rereads <<< "$HANDOFF_REREAD_PAGES"
      for r in "${all_rereads[@]}"; do
        [[ " ${all_pages[*]} " == *" $r "* ]] || fail "HANDOFF_REREAD_PAGES names $r, which HANDOFF_PAGES does not"
      done
    fi
  fi
  # HANDOFF_JOB_PAGES names each of HANDOFF_JOBS' pages: each batch's run then reads only the
  # journals of its own pages. Without it, every run reads them all.
  IFS=, read -r -a all_jobs <<< "${HANDOFF_JOBS:-}"
  IFS=, read -r -a all_job_pages <<< "${HANDOFF_JOB_PAGES:-}"
  [ -z "${HANDOFF_JOB_PAGES:-}" ] || [ "${#all_job_pages[@]}" -eq "${#all_jobs[@]}" ] ||
    fail "HANDOFF_JOB_PAGES names one page for each of HANDOFF_JOBS"
  case "${EXPORT_TOGETHER:-}" in
    "") ;;
    1)
      [ "${HANDOFF_CLAIMS:-}" = 1 ] || fail "EXPORT_TOGETHER is for queue-fed pages: HANDOFF_CLAIMS=1"
      log "export ${#all_pages[@]} pages of ${#order[@]} batches together"
      together=$HANDOFF_BATCHES
      if HANDOFF_PAGE_BATCHES=$together HANDOFF_BATCHES="" EXPORT_TOGETHER="" HANDOFF_JOB_PAGES="" \
        bash "${BASH_SOURCE[0]}"; then
        exit 0
      fi
      log "the export of all batches together failed; exporting each batch on its own" ;;
    *) fail "EXPORT_TOGETHER is 1 or unset" ;;
  esac
  failed=0
  for b in "${order[@]}"; do
    pages=() scans=() jobs=()
    for i in "${!all_pages[@]}"; do
      [ "${all_batches[i]}" = "$b" ] || continue
      pages+=("${all_pages[i]}") scans+=("${all_scans[i]}")
    done
    if [ -n "${HANDOFF_JOB_PAGES:-}" ]; then
      for i in "${!all_jobs[@]}"; do
        [[ " ${pages[*]} " == *" ${all_job_pages[i]} "* ]] && jobs+=("${all_jobs[i]}")
      done
    else
      jobs=(${all_jobs[@]+"${all_jobs[@]}"})
    fi
    # Each batch's run takes the re-read pages among its own pages (#2122), and the list's
    # sha256 whether or not any is: without it the export would take no list at all.
    rereads=()
    if [ -n "${HANDOFF_REREAD_PAGES:-}" ]; then
      IFS=, read -r -a all_rereads <<< "$HANDOFF_REREAD_PAGES"
      for r in "${all_rereads[@]}"; do
        [[ " ${pages[*]} " == *" $r "* ]] && rereads+=("$r")
      done
    fi
    log "export $b (${#pages[@]} pages)"
    EXPORT_TOGETHER="" HANDOFF_PAGE_BATCHES="" HANDOFF_BATCHES="" HANDOFF_BATCH=$b HANDOFF_PAGES=$(IFS=,; echo "${pages[*]}") \
      HANDOFF_SCANS=$(IFS=,; echo "${scans[*]}") HANDOFF_JOBS=$(IFS=,; echo "${jobs[*]-}") \
      HANDOFF_REREAD_PAGES=$(IFS=,; echo "${rereads[*]-}") \
      HANDOFF_REREAD_LIST_SHA256=${HANDOFF_REREAD_LIST_SHA256:-} \
      HANDOFF_JOB_PAGES="" bash "${BASH_SOURCE[0]}" ||
      { log "export failed for $b"; failed=$((failed + 1)); }
  done
  [ "$failed" -eq 0 ] || fail "export failed for $failed of ${#order[@]} batches"
  exit 0
fi
# One job of a group's collect (JOB_IDS above) works in the directory the group made for it,
# which holds what its fetch copied down for its collect and its finish. The group removes it.
case "${COLLECT_PHASE:-}" in
  "")
    work=$(mktemp -d)
    trap 'rm -rf "$work" ${token_cache:+"$token_cache"}' EXIT ;;
  fetch | finish)
    [ "${HANDOFF_STEP:-}" = collect ] && [ -n "${COLLECT_WORK:-}" ] && [ -d "$COLLECT_WORK" ] ||
      fail "COLLECT_PHASE is this script's own, for one job of JOB_IDS"
    work=$COLLECT_WORK ;;
  *) fail "COLLECT_PHASE is this script's own, for one job of JOB_IDS" ;;
esac
root="$work/dispatch"
# log_records DIR...: the records of journal directories (relative to the root), in the log.
log_records() {
  (cd "$root" && find "$@" -name record.json -exec sh -c \
    'for f; do printf "USNM-HANDOFF-RECORD %s %s\n" "$PWD/$f" "$(tr -d "\n" < "$f")"; done' _ {} +)
}
# put_back_one TRIES DIR: writes one journal directory (relative to the root) back. When every try
# failed it puts the directory's record in the log and returns 1.
put_back_one() {
  local try
  [ -d "$root/$2" ] || return 0
  for ((try = 1; try <= $1; try++)); do
    usnm-boinc handoff put --from "$root/$2" --to-url "$HANDOFF_URL" --prefix "dispatch/$2" && return 0
    log "writing dispatch/$2 back failed (attempt $try)"
    [ "$try" -eq "$1" ] || sleep $((try * 10))
  done
  log_records "$2"
  return 1
}
# put_back DIR...: writes each directory back in this order, and stops at the first it cannot write.
put_back() {
  local d
  for d in "$@"; do
    put_back_one 5 "$d" || fail "could not write dispatch/$d back; its record is in this log"
  done
}
# put_back_jobs jobs/ID...: writes an export's jobs back, STAGE_PARALLEL at a time. The export
# holds the hand-off lock meanwhile, and every write is synced: one at a time, 500 jobs took
# 30 s to 3 minutes. A put holds its files in memory, so jobs that keep their scan go one at a time.
# After a write that failed no other is started side by side. The writer that failed first puts the
# records of the jobs not written yet in the log at once: with the store down, the run's time limit
# can end it while the other writers or the tries below still wait. So the log can hold a record of
# a job that was written, by this run or a later one, and a write that failed may still have reached
# the store: docs/boinc/apps/ocr-bundles.md says which records may be restored.
# Each job left is tried again here. Once one has failed all its tries, the rest get one each.
put_back_jobs() {
  local d width=$STAGE_PARALLEL tries=5 left=() unwritten=()
  [ "$#" -gt 0 ] || return 0
  for d in "$@"; do [ ! -e "$root/$d/page" ] || width=1; done
  printf '%s\n' "$@" > "$work/put-all"
  : > "$work/put-done"
  # After a failure the writers not started yet do nothing (put_one_of_many). None returns 255 to
  # stop xargs: with several of those, findutils 4.9 can end before its other writers do, and the
  # tries below would write a job that is still being written. The names go through the
  # environment: xargs replaces every @.
  printf '%s\0' "$@" | PUT_ROOT=$root PUT_WORK=$work xargs -0 -r -P "$width" -I@ \
    bash -c 'root=$PUT_ROOT work=$PUT_WORK; put_one_of_many "$1"' _ @ || true
  while IFS= read -r d; do left+=("$d"); done < <(jobs_to_put)
  for d in ${left[@]+"${left[@]}"}; do
    if put_back_one "$tries" "$d"; then
      log "wrote dispatch/$d back after all"
    else
      unwritten+=("${d#jobs/}")
      tries=1
    fi
  done
  [ "${#unwritten[@]}" -eq 0 ] ||
    fail "could not write ${#unwritten[@]} of $# jobs back; docs/boinc/apps/ocr-bundles.md says which records in this log may be restored: ${unwritten[*]}"
}
# jobs_to_put: the jobs of put_back_jobs that are not written yet.
jobs_to_put() { grep -vxFf "$work/put-done" "$work/put-all" || true; }
# put_one_of_many jobs/ID: one writer of put_back_jobs. The mark comes before the list of jobs left
# is read, and a finished write is listed before the mark is looked for, so no job is missed by both.
put_one_of_many() {
  local left=() d
  [ ! -d "$work/put-failed" ] || return 1
  if usnm-boinc handoff put --from "$root/$1" --to-url "$HANDOFF_URL" --prefix "dispatch/$1"; then
    printf '%s\n' "$1" >> "$work/put-done"
    [ ! -d "$work/put-failed" ] || log "wrote dispatch/$1 back after all"
    return 0
  fi
  if mkdir "$work/put-failed" 2> /dev/null; then
    while IFS= read -r d; do left+=("$d"); done < <(jobs_to_put)
    log_records "${left[@]}" || true
  fi
  return 1
}
export -f log log_records jobs_to_put put_one_of_many
case "${HANDOFF_STEP:-}" in
  export)
    [[ ${HANDOFF_MANIFEST:-} =~ ^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$ ]] &&
      [[ $HANDOFF_MANIFEST != *..* ]] || fail "HANDOFF_MANIFEST is a path under manifests/"
    [[ ${HANDOFF_PAGES:-} =~ ^[A-Za-z0-9/_,-]+$ ]] || fail "HANDOFF_PAGES is a comma-separated list of page keys"
    : "${HANDOFF_PLAN:?set HANDOFF_PLAN}" "${ENGINE_IMAGE:?set ENGINE_IMAGE}"
    # HANDOFF_PAGE_BATCHES is this script's own, from the EXPORT_TOGETHER run above: each of
    # HANDOFF_PAGES' base batch, in place of HANDOFF_BATCH.
    batch_args=()
    if [ -n "${HANDOFF_PAGE_BATCHES:-}" ]; then
      [ -z "${HANDOFF_BATCH:-}" ] && [ "${HANDOFF_CLAIMS:-}" = 1 ] && [ -z "${HANDOFF_LINE_READ:-}" ] ||
        fail "HANDOFF_PAGE_BATCHES is for queue-fed pages, in place of HANDOFF_BATCH"
      # The count is checked apart from the pattern: macOS regex caps a repeat at 255.
      no_commas=${HANDOFF_PAGE_BATCHES//,/}
      [[ $HANDOFF_PAGE_BATCHES =~ ^[a-z]{2,10}_[A-Za-z0-9_]+(,[a-z]{2,10}_[A-Za-z0-9_]+)*$ ]] &&
        [ "$((${#HANDOFF_PAGE_BATCHES} - ${#no_commas}))" -le 499 ] ||
        fail "HANDOFF_PAGE_BATCHES is 1 to 500 comma-separated base batches"
    else
      : "${HANDOFF_BATCH:?set HANDOFF_BATCH}"
      batch_args=(--batch "$HANDOFF_BATCH")
    fi
    if [ -n "${HANDOFF_LINE_READ:-}" ]; then
      # Line jobs (#1621): cohort pages whose scans, ALTO and manifest were staged on this host.
      [ "$HANDOFF_LINE_READ" = chr ] || fail "HANDOFF_LINE_READ is a line route's language: chr"
      [ "${HANDOFF_CLAIMS:-}" != 1 ] || fail "HANDOFF_LINE_READ is for cohort pages, not HANDOFF_CLAIMS"
      [ "${HANDOFF_LOCAL_SCANS:-}" = 1 ] && [ -n "${HANDOFF_SCANS:-}" ] ||
        fail "HANDOFF_LINE_READ reads the pages staged on the BOINC host: HANDOFF_SCANS, on-prem"
    fi
    case "${HANDOFF_LINE_WORDS:-}" in
      "") ;;
      1) [ -n "${HANDOFF_LINE_READ:-}" ] || fail "HANDOFF_LINE_WORDS goes with HANDOFF_LINE_READ" ;;
      *) fail "HANDOFF_LINE_WORDS is 1 or unset" ;;
    esac
    case "${HANDOFF_COLUMN_CUT:-}" in
      "") ;;
      1) [ -z "${HANDOFF_LINE_READ:-}" ] || fail "HANDOFF_COLUMN_CUT is for page jobs, not HANDOFF_LINE_READ" ;;
      *) fail "HANDOFF_COLUMN_CUT is 1 or unset" ;;
    esac
    if [ -n "${HANDOFF_REREAD_LIST_SHA256:-}" ]; then
      # The plan's pinned re-read list (#2122), and the pages of HANDOFF_PAGES on it, if any.
      [ "${HANDOFF_COLUMN_CUT:-}" = 1 ] || fail "HANDOFF_REREAD_LIST_SHA256 goes with HANDOFF_COLUMN_CUT=1"
      [[ $HANDOFF_REREAD_LIST_SHA256 =~ ^[0-9a-f]{64}$ ]] ||
        fail "HANDOFF_REREAD_LIST_SHA256 is the re-read list's sha256, 64 lowercase hex digits"
      [ -z "${HANDOFF_REREAD_PAGES:-}" ] || [[ $HANDOFF_REREAD_PAGES =~ ^[A-Za-z0-9/_,-]+$ ]] ||
        fail "HANDOFF_REREAD_PAGES is a comma-separated list of page keys"
    else
      [ -z "${HANDOFF_REREAD_PAGES:-}" ] || fail "HANDOFF_REREAD_PAGES goes with HANDOFF_REREAD_LIST_SHA256"
    fi
    if [ -n "${HANDOFF_TIMEOUT_SECS:-}" ]; then
      [[ $HANDOFF_TIMEOUT_SECS =~ ^[1-9][0-9]{0,3}$ ]] && [ "$HANDOFF_TIMEOUT_SECS" -le 3600 ] ||
        fail "HANDOFF_TIMEOUT_SECS is the jobs' page deadline, 1 to 3600 seconds"
    fi
    psu=false
    case ${HANDOFF_BATCH:-} in
      psu_?*)
        [ "${HANDOFF_LOCAL_SCANS:-}" = 1 ] && [ -n "${HANDOFF_SCANS:-}" ] ||
          fail "a Penn State batch's pages are staged on the BOINC host: HANDOFF_SCANS, on-prem"
        [[ $HANDOFF_PLAN =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || fail "HANDOFF_PLAN is letters, digits, - and _"
        psu=true ;;
    esac
    # On the BOINC host (#1116) the scans the controller pushed are mounted at /scans: export
    # reads them there, and the jobs' pages (the scans themselves) don't go back up.
    scans_dir="$work/scans"
    local_scans=${USNM_HANDOFF_SCANS_MOUNT:-/scans}
    if [ "${HANDOFF_LOCAL_SCANS:-}" = 1 ]; then
      [ -d "$local_scans/keep" ] || [ "${HANDOFF_SCANS_IN_PLACE:-}" = 1 ] ||
        fail "HANDOFF_LOCAL_SCANS is set but $local_scans/keep isn't mounted"
      scans_dir=$local_scans
    fi
    # The original scans' directories (#2653), when the export reads those: each name, and where
    # it really is.
    kept_roots=() kept_reals=()
    case ${HANDOFF_SCANS_IN_PLACE:-} in
      "") ;;
      1)
        [ "$scans_dir" = "$local_scans" ] && [ "${HANDOFF_CLAIMS:-}" = 1 ] ||
          fail "HANDOFF_SCANS_IN_PLACE is for queue-fed pages on the BOINC host"
        IFS=: read -r -a named <<< "${USNM_KEPT_SCANS:-}"
        for kept_dir in ${named[@]+"${named[@]}"}; do
          # An unmounted cache can leave its empty directory behind: one of the two sets is there
          # in every scan directory, as push-boinc-scan.sh asks too.
          if ! kept_real=$(realpath -e -- "$kept_dir" 2> /dev/null) ||
            { [ ! -d "$kept_real/keep" ] && [ ! -d "$kept_real/buffer" ]; }; then
            # It may hold another copy of a scan, and nothing here could tell. Only staged scans
            # are read then, and a page without one waits.
            log "warning: scan directory $kept_dir is not mounted; no scan is read in place"
            kept_roots=() kept_reals=()
            break
          fi
          kept_roots+=("$kept_dir") kept_reals+=("$kept_real")
        done ;;
      *) fail "HANDOFF_SCANS_IN_PLACE is 1 or unset" ;;
    esac
    # Whether a file of this name is staged, with no link on the way (Stage.has in
    # scripts/ocr-node/stage_scans.py follows none either).
    staged_file() {
      local at=$local_scans part parts
      IFS=/ read -r -a parts <<< "$1"
      for part in "${parts[@]}"; do
        at+=/$part
        [ ! -L "$at" ] || return 1
      done
      [ -f "$at" ]
    }
    # The original of a scan listed as keep/<page>.<ext>, if it is there with its sidecar and both
    # really are in one of those directories, whatever links lead to them. Fails if two of them hold
    # different files under the name: nothing here says which one the push checked.
    original_scan() {
      local set dir real f file side found=""
      for set in keep buffer; do
        for dir in "${kept_roots[@]}"; do
          f=$dir/$set/${1#keep/}
          [ -f "$f" ] && [ ! -L "$f" ] && [ -f "$f.json" ] && [ ! -L "$f.json" ] || continue
          file=$(realpath -e -- "$f") && side=$(realpath -e -- "$f.json") || continue
          for real in "${kept_reals[@]}"; do
            [[ $file == "$real"/* && $side == "$file.json" ]] || continue
            if [ -z "$found" ]; then
              found=$file
            elif [ "$found" != "$file" ]; then
              cmp -s -- "$found" "$file" && cmp -s -- "$found.json" "$side" || return 1
            fi
            break
          done
        done
      done
      echo "$found"
    }
    if [ -n "${HANDOFF_SCANS:-}" ]; then
      IFS=, read -r -a scans <<< "$HANDOFF_SCANS"
      [ "${#scans[@]}" -le 500 ] || fail "HANDOFF_SCANS is at most 500 cached scans"
      scan_copies=() in_place=0
      for scan in "${scans[@]}"; do
        [[ "$scan" =~ ^keep/[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] && [[ "$scan" != *..* ]] ||
          fail "HANDOFF_SCANS must name cached scans under keep/"
        if [ "$scans_dir" = "$local_scans" ]; then
          # Exactly the listed files, copied out of the staging tree: an older scan of the page
          # in another format there must not stand in for the one just pushed.
          # A staged copy comes first: the push stages a page again when it can't vouch for the
          # original, or when an older copy is in the tree. A Penn State page is only ever read
          # from its staged copy: the cached file can change under the same name.
          from=""
          if [ "${#kept_roots[@]}" -gt 0 ] && [[ $scan != keep/psu_* ]] &&
            { ! staged_file "$scan" || ! staged_file "$scan.json"; }; then
            from=$(original_scan "$scan") || fail "the scan directories hold different copies of $scan"
          fi
          if [ -n "$from" ]; then
            # The limits a pushed scan has (scripts/ocr-node/stage_scans.py).
            [ "$(stat -c %s -- "$from")" -le $((64 * 1024 * 1024)) ] &&
              [ "$(stat -c %s -- "$from.json")" -le $((64 * 1024)) ] ||
              fail "the original of $scan or its sidecar is over the size limit"
            mkdir -p "$(dirname "$work/scans/$scan")"
            scan_copies+=("$from" "$work/scans/$scan" "$from.json" "$work/scans/$scan.json")
            in_place=$((in_place + 1))
            continue
          fi
          for suffix in "" .json; do
            staged_file "$scan$suffix" ||
              fail "no $scan$suffix among the scans pushed to this host"
            mkdir -p "$(dirname "$work/scans/$scan")"
            scan_copies+=("$local_scans/$scan$suffix" "$work/scans/$scan$suffix")
          done
          continue
        fi
        for suffix in "" .json; do
          usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "scans/$scan$suffix" \
            --to "$work/scans/$scan$suffix"
        done
      done
      if [ "${#scan_copies[@]}" -gt 0 ]; then
        # Eight copies at a time (#2387). One at a time, 500 scans took about 80 s of a 105 s
        # export: the staging tree read at about 50 MB/s, and at about 350 MB/s eight at a time.
        [ "$in_place" -eq 0 ] || log "reading $in_place of ${#scans[@]} scans in place"
        printf '%s\0' "${scan_copies[@]}" |
          xargs -0 -r -P "$STAGE_PARALLEL" -n 2 cp ||
          fail "copying the staged scans failed"
      fi
      if [ -n "${HANDOFF_JOBS:-}" ]; then
        IFS=, read -r -a jobs <<< "$HANDOFF_JOBS"
        [ "${#jobs[@]}" -le 500 ] || fail "HANDOFF_JOBS is at most 500 existing jobs"
        for id in "${jobs[@]}"; do
          [[ "$id" =~ ^[0-9a-f]{64}$ ]] || fail "HANDOFF_JOBS must be 64 hex job ids"
          usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "dispatch/jobs/$id/record.json" \
            --to "$root/jobs/$id/record.json"
        done
      fi
      # A queue-fed export builds its jobs from the claims, not the manifest (#1115). A line
      # export's manifest was staged with its pages, and so was a Penn State batch's (#1592).
      if [ -n "${HANDOFF_LINE_READ:-}" ] || $psu; then
        staged="$local_scans/manifests/$HANDOFF_MANIFEST"
        [ -f "$staged" ] && [ ! -L "$staged" ] || fail "no manifests/$HANDOFF_MANIFEST among the files staged on this host"
        mkdir -p "$(dirname "$work/manifests/$HANDOFF_MANIFEST")"
        cp "$staged" "$work/manifests/$HANDOFF_MANIFEST"
      elif [ "${HANDOFF_CLAIMS:-}" != 1 ]; then
        usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "manifests/$HANDOFF_MANIFEST" \
          --to "$work/manifests/$HANDOFF_MANIFEST"
      fi
    else
      [ "$scans_dir" != "$local_scans" ] || fail "HANDOFF_LOCAL_SCANS needs HANDOFF_SCANS"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix dispatch --to "$root"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix scans --to "$work/scans"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix manifests --to "$work/manifests"
    fi
    [ "${HANDOFF_CLAIMS:-}" = 1 ] || [ -f "$work/manifests/$HANDOFF_MANIFEST" ] ||
      fail "no manifests/$HANDOFF_MANIFEST in the hand-off container"
    tr ',' '\n' <<< "$HANDOFF_PAGES" > "$work/pages.txt"
    if [ -n "${HANDOFF_PAGE_BATCHES:-}" ]; then
      tr ',' '\n' <<< "$HANDOFF_PAGE_BATCHES" > "$work/batches.txt"
      [ "$(wc -l < "$work/batches.txt")" -eq "$(wc -l < "$work/pages.txt")" ] ||
        fail "HANDOFF_PAGE_BATCHES names one batch for each of HANDOFF_PAGES"
      paste -d ' ' "$work/pages.txt" "$work/batches.txt" > "$work/page-batches.txt"
      batch_args=(--page-batches "$work/page-batches.txt")
    fi
    claim_args=()
    if [ -n "${HANDOFF_LINE_READ:-}" ]; then
      # Each page's LoC ALTO, as usnm-boinc's lines::loc_alto_path names it, or for a GHN page
      # (#1622, its wire key: ghn before its LCCN) its boxes, as lines::boxes::path names them.
      IFS=, read -r -a pages <<< "$HANDOFF_PAGES"
      [ "${#pages[@]}" -le 500 ] || fail "HANDOFF_PAGES is at most 500 pages"
      ghn="" loc=""
      for page in "${pages[@]}"; do
        [[ $page =~ ^([a-z0-9]+)/([0-9]{4})-([0-9]{2})-([0-9]{2})/(ed-[0-9]{1,4})/(seq-[0-9]{1,5})$ ]] ||
          fail "HANDOFF_PAGES has a page key that isn't <lccn>/<yyyy-mm-dd>/ed-<n>/seq-<m>: $page"
        lccn=${BASH_REMATCH[1]}
        staged="loc-alto/$lccn/${BASH_REMATCH[2]}/${BASH_REMATCH[3]}/${BASH_REMATCH[4]}/${BASH_REMATCH[5]}/${BASH_REMATCH[6]}/ocr.xml"
        if [[ $lccn =~ ^ghn([a-z]{1,3}[0-9]+)$ ]]; then
          ghn=1
          rest=${page#*/}
          staged="line-boxes/ghn/${BASH_REMATCH[1]}_${rest//\//_}/boxes.jsonl"
        else
          loc=1
        fi
        [ -f "$local_scans/$staged" ] && [ ! -L "$local_scans/$staged" ] ||
          fail "no $staged among the files staged on this host"
        mkdir -p "$(dirname "$work/$staged")"
        cp "$local_scans/$staged" "$work/$staged"
      done
      [ -z "$ghn" ] || [ -z "$loc" ] || fail "HANDOFF_PAGES mixes GHN and LoC pages: one export is one or the other"
      if [ -n "$ghn" ]; then
        claim_args=(--line-read "$HANDOFF_LINE_READ" --line-boxes "$work/line-boxes")
      else
        claim_args=(--line-read "$HANDOFF_LINE_READ" --loc-alto "$work/loc-alto")
      fi
      [ "${HANDOFF_LINE_WORDS:-}" != 1 ] || claim_args+=(--line-words)
    fi
    if [ "${HANDOFF_CLAIMS:-}" = 1 ]; then
      IFS=, read -r -a pages <<< "$HANDOFF_PAGES"
      [ "${#pages[@]}" -le 500 ] || fail "HANDOFF_PAGES is at most 500 queue-fed pages"
      for page in "${pages[@]}"; do
        # Checked before xargs reads the names: no blank, quote or @.
        [[ $page =~ ^[A-Za-z0-9/_-]+$ ]] || fail "HANDOFF_PAGES is a comma-separated list of page keys"
      done
      printf '%s\0' "${pages[@]//\//_}" |
        CLAIMS_TO="$work/claims" xargs -0 -r -P "$STAGE_PARALLEL" -I@ \
          sh -c 'usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "claims/$1.json" --to "$CLAIMS_TO/$1.json"' _ @ ||
        fail "copying the pages' claims failed"
      claim_args=(--claims "$work/claims")
    fi
    [ -z "${HANDOFF_TIMEOUT_SECS:-}" ] || claim_args+=(--timeout-secs "$HANDOFF_TIMEOUT_SECS")
    [ "${HANDOFF_COLUMN_CUT:-}" != 1 ] || claim_args+=(--column-cut)
    if [ -n "${HANDOFF_REREAD_LIST_SHA256:-}" ]; then
      # Empty when none of the pages is listed: the export still takes the list, so it refuses
      # a page reserved under another one.
      : > "$work/reread.txt"
      [ -z "${HANDOFF_REREAD_PAGES:-}" ] || tr ',' '\n' <<< "$HANDOFF_REREAD_PAGES" > "$work/reread.txt"
      while IFS= read -r r; do
        grep -qxF -- "$r" "$work/pages.txt" || fail "HANDOFF_REREAD_PAGES names $r, which HANDOFF_PAGES does not"
      done < "$work/reread.txt"
      claim_args+=(--reread-pages "$work/reread.txt" --reread-list-sha256 "$HANDOFF_REREAD_LIST_SHA256")
    fi
    if [ -n "${HANDOFF_DEADLINE_RETRIES:-}" ]; then
      [ "${HANDOFF_CLAIMS:-}" = 1 ] || fail "HANDOFF_DEADLINE_RETRIES goes with HANDOFF_CLAIMS=1"
      no_commas=${HANDOFF_DEADLINE_RETRIES//,/}
      [[ $HANDOFF_DEADLINE_RETRIES =~ ^[0-9a-f]{64}(,[0-9a-f]{64})*$ ]] && [ "$((${#HANDOFF_DEADLINE_RETRIES} - ${#no_commas}))" -le 499 ] ||
        fail "HANDOFF_DEADLINE_RETRIES is 1 to 500 comma-separated job ids"
      IFS=, read -r -a retried <<< "$HANDOFF_DEADLINE_RETRIES"
      for id in "${retried[@]}"; do
        # Before the stamp: neither is written back.
        [ -f "$root/jobs/$id/record.json" ] ||
          usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "dispatch/jobs/$id/record.json" \
            --to "$root/jobs/$id/record.json"
        usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix "dispatch/jobs/$id/deadline-retry" \
          --to "$root/jobs/$id/deadline-retry"
        claim_args+=(--deadline-retry "$id")
      done
    fi
    stamp="$work/stamp"
    touch "$stamp"
    sleep 1
    # Its scans stay out of the jobs' directories: they would be deleted again just below.
    if [ "$scans_dir" = "$local_scans" ] && ! $psu; then batch_args+=(--no-page-copy); fi
    rc=0
    usnm-boinc export --manifest "$work/manifests/$HANDOFF_MANIFEST" --pages "$work/pages.txt" \
      "${batch_args[@]}" --scans "$work/scans" --root "$root" --plan "$HANDOFF_PLAN" \
      --image "$ENGINE_IMAGE" --curated-url "$CURATED_URL" --reference-url "$REFERENCE_URL" \
      --cosmos "$COSMOS_ENDPOINT" ${claim_args[@]+"${claim_args[@]}"} || rc=$?
    # Whatever export got to (it journals each entry before it reserves) goes back.
    touched=()
    if [ -d "$root/jobs" ]; then
      while IFS= read -r f; do touched+=("jobs/$(basename "$(dirname "$f")")"); done \
        < <(find "$root/jobs" -mindepth 2 -maxdepth 2 -name record.json -newer "$stamp")
    fi
    if [ "$scans_dir" = "$local_scans" ] && ! $psu; then
      # The page is the pushed scan, which the bridge's submit reads on this host. A Penn State
      # job keeps its own copy: its staged scan may be replaced or pruned before the submit.
      for d in ${touched[@]+"${touched[@]}"}; do rm -f "$root/$d/page"; done
    fi
    if $psu; then
      # A Penn State export run again without HANDOFF_JOBS builds the same job ids with new
      # times. Its first records may be submitted already, so they are never written over.
      # Other settings (a page deadline, an engine image) build another id for the same page,
      # so each page's job is also written down, under psu-pages/<plan>/<page>.
      # A job whose record was archived (archive_history.py --include-penn-state) left its result in
      # accepted/: that page has been read, and its job may be gone from BOINC's database too.
      again=() read_already=()
      IFS=, read -r -a pages <<< "$HANDOFF_PAGES"
      for d in ${touched[@]+"${touched[@]}"}; do
        id=${d#jobs/}
        [[ ,${HANDOFF_JOBS:-}, != *",$id,"* ]] || continue
        doc=""
        for page in "${pages[@]}"; do
          ! grep -qF -- "\"$page\"" "$root/$d/record.json" || doc=${page//\//_}
        done
        [ -n "$doc" ] || fail "job $id is for none of HANDOFF_PAGES; nothing was written back"
        usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix "psu-pages/$HANDOFF_PLAN/$doc" \
          --to "$work/owners/$doc" || fail "looking for the job of $doc failed; nothing was written back"
        if [ -f "$work/owners/$doc/job" ]; then
          owner=$(< "$work/owners/$doc/job")
          [ "$owner" = "$id" ] ||
            fail "plan $HANDOFF_PLAN has job $owner for $doc already, so nothing was written back; run it again with that job's settings"
        fi
        mkdir -p "$work/owned/$doc"
        printf '%s\n' "$id" > "$work/owned/$doc/job"
        usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix "dispatch/jobs/$id" \
          --to "$work/earlier/$id" || fail "looking for an earlier record of job $id failed; nothing was written back"
        if [ -f "$work/earlier/$id/record.json" ]; then
          again+=("$id")
        elif [ -d "$work/earlier/$id/accepted" ]; then
          read_already+=("$id")
        fi
      done
      if [ "${#read_already[@]}" -gt 0 ]; then
        fail "read already and the record archived, so nothing was written back: $(IFS=,; echo "${read_already[*]}"); leave these pages out, or read them again in a new plan with a different HANDOFF_TIMEOUT_SECS (the same settings give the same job id)"
      fi
      if [ "${#again[@]}" -gt 0 ]; then
        fail "exported already, so nothing was written back; to go on, add HANDOFF_JOBS=$(IFS=,; echo "${again[*]}")"
      fi
      # Before the records: an export that stops between the two can only be run again as it was.
      if [ -d "$work/owned" ]; then
        usnm-boinc handoff put --from "$work/owned" --to-url "$HANDOFF_URL" \
          --prefix "psu-pages/$HANDOFF_PLAN" || fail "writing down each page's job failed; run the same export again"
      fi
    fi
    put_back_jobs ${touched[@]+"${touched[@]}"}
    exit "$rc" ;;
  claim)
    [ -n "${QUEUE_URL:-}" ] || fail "QUEUE_URL is not set (the job's own setting)"
    [[ $QUEUE_URL =~ ^https://[a-z0-9]{3,24}\.queue\.core\.windows\.net$ ||
      $QUEUE_URL == postgres://* || $QUEUE_URL == postgresql://* ]] ||
      fail "QUEUE_URL must be an Azure queue endpoint or a PostgreSQL queue location"
    [[ ${HANDOFF_MANIFEST:-} =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/manifest\.parquet$ ]] && [[ $HANDOFF_MANIFEST != *..* ]] ||
      fail "HANDOFF_MANIFEST is <version>/manifest.parquet"
    version=${HANDOFF_MANIFEST%/manifest.parquet}
    [[ ${CLAIM_NONCE:-} =~ ^[A-Za-z0-9]{8,64}$ ]] || fail "CLAIM_NONCE is 8 to 64 letters or digits"
    max=${CLAIM_MAX:-10}
    [[ $max =~ ^[0-9]+$ ]] && [ "$max" -ge 1 ] && [ "$max" -le 500 ] || fail "CLAIM_MAX is 1 to 500"
    hours=${CLAIM_LEASE_HOURS:-96}
    [[ $hours =~ ^[0-9]+$ ]] && [ "$hours" -ge 1 ] && [ "$hours" -le 168 ] || fail "CLAIM_LEASE_HOURS is 1 to 168"
    queue_args=()
    IFS=, read -r -a queues <<< "${CLAIM_QUEUES:-ocr-bulk}"
    for q in "${queues[@]}"; do
      [ "$q" = ocr-bulk ] || [ "$q" = ocr-priority ] || fail "CLAIM_QUEUES is ocr-bulk and/or ocr-priority"
      queue_args+=(--queue "$q")
    done
    if [ -n "${CLAIM_LANGUAGES:-}" ]; then
      IFS=, read -r -a languages <<< "$CLAIM_LANGUAGES"
      for l in "${languages[@]}"; do
        [[ $l =~ ^[a-z]{3}$ ]] || fail "CLAIM_LANGUAGES is a comma-separated list of three-letter codes"
        queue_args+=(--language "$l")
      done
    fi
    mkdir -p "$work/claims" "$work/summary"
    rc=0
    usnm-boinc claim pull --queue-url "$QUEUE_URL" --out-url "$OUT_URL" --curated-url "$CURATED_URL" \
      --reference-url "$REFERENCE_URL" --cosmos "$COSMOS_ENDPOINT" --manifest-version "$version" \
      --max "$max" --lease-hours "$hours" --out "$work/claims" --summary "$work/summary/claims.json" \
      --handoff-url "$HANDOFF_URL" --nonce "$CLAIM_NONCE" "${queue_args[@]}" || rc=$?
    # The claim files first, even after a failure: the messages are hidden now and their pop
    # receipts exist nowhere else. A message whose claim can't be written comes back to the
    # queue when its lease runs out.
    for try in 1 2 3 4 5; do
      usnm-boinc handoff put --from "$work/claims" --to-url "$HANDOFF_URL" --prefix claims && break
      [ "$try" -lt 5 ] || fail "could not write the claims; their messages come back in $hours hours"
      log "writing the claims failed (attempt $try)"
      sleep $((try * 10))
    done
    if [ -f "$work/summary/claims.json" ]; then
      usnm-boinc handoff put --from "$work/summary" --to-url "$HANDOFF_URL" --prefix scheduler
    fi
    exit "$rc" ;;
  release)
    [ -n "${QUEUE_URL:-}" ] || fail "QUEUE_URL is not set (the job's own setting)"
    # The whole value first: `read` stops at a newline, which would drop an entry's claim.
    [[ ${HANDOFF_DOCS:-} =~ ^[A-Za-z0-9_,:.+-]+$ ]] || fail "HANDOFF_DOCS is a comma-separated list of pages"
    IFS=, read -r -a docs <<< "$HANDOFF_DOCS"
    [ "${#docs[@]}" -le 100 ] || fail "HANDOFF_DOCS is at most 100 pages"
    doc_args=()
    for d in "${docs[@]}"; do
      if [[ $d =~ ^[A-Za-z0-9_-]+$ ]]; then
        doc_args+=(--doc-id "$d")
      elif [[ $d =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}(:[0-9TZ:.+-]{10,40})?$ ]]; then
        doc_args+=(--claim "$d")
      else
        fail "HANDOFF_DOCS is <doc_id>[:<message sha256>[:<claimed_at>]][,...]"
      fi
    done
    usnm-boinc claim release --handoff-url "$HANDOFF_URL" --queue-url "$QUEUE_URL" "${doc_args[@]}" ;;
  renew)
    # Held claims' leases extended, so a page the plan still holds doesn't come back for
    # another plan (#2146). The summary goes back even after a failure: the claims renewed
    # before it hold new receipts, saved in their claim files.
    [ -n "${QUEUE_URL:-}" ] || fail "QUEUE_URL is not set (the job's own setting)"
    [[ ${RENEW_NONCE:-} =~ ^[A-Za-z0-9]{8,64}$ ]] || fail "RENEW_NONCE is 8 to 64 letters or digits"
    hours=${CLAIM_LEASE_HOURS:-}
    [[ $hours =~ ^[0-9]+$ ]] && [ "$hours" -ge 1 ] && [ "$hours" -le 168 ] || fail "CLAIM_LEASE_HOURS is 1 to 168"
    [ -n "${HANDOFF_RENEW:-}" ] || fail "HANDOFF_RENEW names the claims to renew"
    IFS=, read -r -a renew_claims <<< "$HANDOFF_RENEW"
    [ "${#renew_claims[@]}" -le 500 ] || fail "HANDOFF_RENEW is at most 500 claims"
    renew_args=()
    for c in "${renew_claims[@]}"; do
      [[ $c =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}(:[0-9TZ:.+-]{10,40})?$ ]] ||
        fail "HANDOFF_RENEW is <doc_id>:<message sha256>[:<claimed_at>][,...]"
      renew_args+=(--claim "$c")
    done
    # BATCH_SCOPE is the runner's (onprem-step.sh), from the plan's PLAN_SCOPE (#1836).
    renew_prefix=scheduler
    if [ -n "${BATCH_SCOPE:-}" ]; then
      [[ $BATCH_SCOPE =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || fail "BATCH_SCOPE is a plan name: lower-case letters, digits and dashes"
      renew_prefix=scheduler/plans/$BATCH_SCOPE
    fi
    mkdir -p "$work/renew"
    rc=0
    usnm-boinc claim renew --handoff-url "$HANDOFF_URL" --queue-url "$QUEUE_URL" --lease-hours "$hours" \
      --summary "$work/renew/renew.json" --nonce "$RENEW_NONCE" "${renew_args[@]}" || rc=$?
    if [ -f "$work/renew/renew.json" ]; then
      usnm-boinc handoff put --from "$work/renew" --to-url "$HANDOFF_URL" --prefix "$renew_prefix"
    fi
    exit "$rc" ;;
  retire-settled)
    # Settled claims retired (stale-claim design, 13 Dec 2026): a dry run unless RETIRE_CONFIRM=1.
    [[ ${RETIRE_NONCE:-} =~ ^[A-Za-z0-9]{8,64}$ ]] || fail "RETIRE_NONCE is 8 to 64 letters or digits"
    [ -n "${HANDOFF_RETIRE:-}${HANDOFF_SETTLED:-}" ] || fail "HANDOFF_RETIRE or HANDOFF_SETTLED names the claims"
    # An empty array is unbound to bash 3.2 under set -u, so the loops below expand it with ${a[@]+...}.
    retire_claims=()
    [ -z "${HANDOFF_RETIRE:-}" ] || IFS=, read -r -a retire_claims <<< "$HANDOFF_RETIRE"
    [ "${#retire_claims[@]}" -le 100 ] || fail "HANDOFF_RETIRE is at most 100 claims"
    retire_args=()
    for c in ${retire_claims[@]+"${retire_claims[@]}"}; do
      [[ $c =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}:[0-9a-f]{64}$ ]] ||
        fail "HANDOFF_RETIRE is <doc_id>:<message sha256>:<job id>[,...]"
      retire_args+=(--claim "$c")
    done
    case ${RETIRE_CONFIRM:-} in
      1) retire_args+=(--confirm) ;;
      "") ;;
      *) fail "RETIRE_CONFIRM is 1 or unset" ;;
    esac
    # Claims settled for good by a journal of their page (published, or an archived run):
    # their already_imported outcome goes in the ledger and their messages are deleted.
    if [ -n "${HANDOFF_SETTLED:-}" ]; then
      [ "${RETIRE_CONFIRM:-}" = 1 ] || fail "HANDOFF_SETTLED needs RETIRE_CONFIRM=1"
      [ -n "${QUEUE_URL:-}" ] || fail "HANDOFF_SETTLED needs QUEUE_URL"
      IFS=, read -r -a retire_settled <<< "$HANDOFF_SETTLED"
      [ "${#retire_settled[@]}" -le 100 ] || fail "HANDOFF_SETTLED is at most 100 claims"
      for r in "${retire_settled[@]}"; do
        [[ $r =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z:[0-9a-f]{64}$ ]] ||
          fail "HANDOFF_SETTLED is <doc_id>:<message sha256>:<claimed_at>:<job id>[,...]"
        retire_args+=(--settled "$r")
      done
    fi
    if [ -n "${HANDOFF_REREAD:-}${HANDOFF_SETTLED:-}" ]; then
      [ "${RETIRE_CONFIRM:-}" = 1 ] || fail "HANDOFF_REREAD needs RETIRE_CONFIRM=1"
      [ -n "${QUEUE_URL:-}" ] || fail "HANDOFF_REREAD and HANDOFF_SETTLED need QUEUE_URL"
      retire_rereads=()
      [ -z "${HANDOFF_REREAD:-}" ] || IFS=, read -r -a retire_rereads <<< "$HANDOFF_REREAD"
      [ "${#retire_rereads[@]}" -le 100 ] || fail "HANDOFF_REREAD is at most 100 re-reads"
      for r in ${retire_rereads[@]+"${retire_rereads[@]}"}; do
        [[ $r =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z:[0-9a-f]{64}$ ]] ||
          fail "HANDOFF_REREAD is <doc_id>:<message sha256>:<claimed_at>:<job id>[,...]"
        retire_args+=(--reread "$r")
      done
      # The ocr-sync lock, as the claim step takes it, while the ledger is read and written.
      retire_args+=(--queue-url "$QUEUE_URL" --cosmos "$COSMOS_ENDPOINT")
    fi
    retire_prefix=scheduler
    if [ -n "${BATCH_SCOPE:-}" ]; then
      [[ $BATCH_SCOPE =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || fail "BATCH_SCOPE is a plan name: lower-case letters, digits and dashes"
      retire_prefix=scheduler/plans/$BATCH_SCOPE
    fi
    mkdir -p "$work/retire"
    rc=0
    usnm-boinc claim retire-settled --handoff-url "$HANDOFF_URL" --curated-url "$CURATED_URL" \
      --summary "$work/retire/retire-settled.json" --nonce "$RETIRE_NONCE" "${retire_args[@]}" || rc=$?
    if [ -f "$work/retire/retire-settled.json" ]; then
      usnm-boinc handoff put --from "$work/retire" --to-url "$HANDOFF_URL" --prefix "$retire_prefix"
    fi
    exit "$rc" ;;
  dead-letter)
    # Pages whose BOINC workunit failed for good (#1154)  dead-letter)
    # Pages whose BOINC workunit failed for good (#1154): to ocr-deadletter, and their messages
    # deleted, so they aren't taken again as the same job.
    [ -n "${QUEUE_URL:-}" ] || fail "QUEUE_URL is not set (the job's own setting)"
    if [ -n "${SUPERSEDES_FAILED_JOB:-}" ]; then
      # The operator's (#1417): a dead-lettered job's page claimed again with a newer message.
      # A dry run unless CONFIRM_MESSAGE_SHA256 names that message.
      [ -z "${JOB_IDS:-}" ] && [ -z "${SOURCE_TRUNCATED_DOCS:-}" ] ||
        fail "SUPERSEDES_FAILED_JOB settles one page; don't give JOB_IDS or SOURCE_TRUNCATED_DOCS too"
      [[ $SUPERSEDES_FAILED_JOB =~ ^[0-9a-f]{64}$ ]] || fail "SUPERSEDES_FAILED_JOB is a job id (64 hex)"
      confirm=()
      if [ -n "${CONFIRM_MESSAGE_SHA256:-}" ]; then
        [[ $CONFIRM_MESSAGE_SHA256 =~ ^[0-9a-f]{64}$ ]] || fail "CONFIRM_MESSAGE_SHA256 is a sha256 (64 hex)"
        confirm=(--confirm-message-sha256 "$CONFIRM_MESSAGE_SHA256")
      fi
      usnm-boinc claim dead-letter --handoff-url "$HANDOFF_URL" --queue-url "$QUEUE_URL" \
        --curated-url "$CURATED_URL" --supersedes-failed-job "$SUPERSEDES_FAILED_JOB" ${confirm[@]+"${confirm[@]}"}
    elif [ -n "${SOURCE_TRUNCATED_DOCS:-}" ]; then
      # Claimed pages whose JP2 LoC holds cut short (#1457): never exported, so no job to name.
      [ -z "${JOB_IDS:-}" ] || fail "SOURCE_TRUNCATED_DOCS names pages that have no job; don't give JOB_IDS too"
      [ -z "${CONFIRM_MESSAGE_SHA256:-}" ] || fail "CONFIRM_MESSAGE_SHA256 goes with SUPERSEDES_FAILED_JOB"
      [[ $SOURCE_TRUNCATED_DOCS =~ ^[A-Za-z0-9_-]+:[0-9a-f]{64}(,[A-Za-z0-9_-]+:[0-9a-f]{64}){0,99}$ ]] ||
        fail "SOURCE_TRUNCATED_DOCS is 1 to 100 comma-separated <doc id>:<message sha256>"
      IFS=, read -r -a docs <<< "$SOURCE_TRUNCATED_DOCS"
      doc_args=()
      for d in "${docs[@]}"; do doc_args+=(--source-truncated "$d"); done
      usnm-boinc claim dead-letter --handoff-url "$HANDOFF_URL" --queue-url "$QUEUE_URL" "${doc_args[@]}"
    else
      [ -z "${CONFIRM_MESSAGE_SHA256:-}" ] || fail "CONFIRM_MESSAGE_SHA256 goes with SUPERSEDES_FAILED_JOB"
      [[ ${JOB_IDS:-} =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] || fail "JOB_IDS is 1 to 100 comma-separated job ids"
      IFS=, read -r -a ids <<< "$JOB_IDS"
      job_args=()
      for id in "${ids[@]}"; do job_args+=(--job "$id"); done
      # Each dead letter says why its workunit failed (the error mask), from the job's journal.
      usnm-boinc claim dead-letter --handoff-url "$HANDOFF_URL" --queue-url "$QUEUE_URL" "${job_args[@]}"
    fi ;;
  deadline-retry)
    # The operator's (#1417): a dead-lettered job's page claimed again with a newer message,
    # retried with another page deadline. A dry run unless CONFIRM_MESSAGE_SHA256 names that
    # message. Nothing but the record changes: the controller takes the claim when it is
    # claimed again.
    [[ ${SUPERSEDES_FAILED_JOB:-} =~ ^[0-9a-f]{64}$ ]] || fail "SUPERSEDES_FAILED_JOB is a job id (64 hex)"
    [[ ${TIMEOUT_SECS:-} =~ ^[1-9][0-9]{0,3}$ ]] && [ "$TIMEOUT_SECS" -le 3600 ] ||
      fail "TIMEOUT_SECS is the retry's page deadline, 1 to 3600 seconds"
    confirm=()
    if [ -n "${CONFIRM_MESSAGE_SHA256:-}" ]; then
      [[ $CONFIRM_MESSAGE_SHA256 =~ ^[0-9a-f]{64}$ ]] || fail "CONFIRM_MESSAGE_SHA256 is a sha256 (64 hex)"
      confirm=(--confirm-message-sha256 "$CONFIRM_MESSAGE_SHA256")
    fi
    usnm-boinc claim deadline-retry --handoff-url "$HANDOFF_URL" --curated-url "$CURATED_URL" \
      --supersedes-failed-job "$SUPERSEDES_FAILED_JOB" --timeout-secs "$TIMEOUT_SECS" ${confirm[@]+"${confirm[@]}"} ;;
  retry)
    # The operator's controller-side retry of a failed container page (#1938).
    [[ ${RETRY_IMAGE:-} =~ ^sha256:[0-9a-f]{64}$ ]] || fail "RETRY_IMAGE is the released worker's digest, sha256:<64 hex>"
    [[ ${RETRY_APP_VERSION:-} =~ ^[1-9][0-9]{0,8}$ ]] || fail "RETRY_APP_VERSION is the released usnm_ocr version_num"
    [ -n "${RETRY_REVIEWED:-}" ] || fail "RETRY_REVIEWED says what was reviewed"
    if [ "${RETRY_REASON:-}" = exact-identity ]; then
      # #2600: exact-only jobs, each proved by its own journal, marker and claim; no
      # nonce, deadline or target hosts. Each job is checked on its own; one refusal stops none.
      [ -z "${RETRY_JOB:-}${RETRY_NONCE:-}${RETRY_TIMEOUT_SECS:-}${RETRY_TARGET_HOSTS:-}" ] ||
        fail "an exact-identity retry takes RETRY_JOBS, not RETRY_JOB, RETRY_NONCE, RETRY_TIMEOUT_SECS or RETRY_TARGET_HOSTS"
      [[ ${RETRY_JOBS:-} =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] ||
        fail "RETRY_JOBS is 1 to 100 comma-separated job ids"
      retry_args=(--image "$RETRY_IMAGE" --app-version-num "$RETRY_APP_VERSION"
        --reason exact-identity --reviewed-reason "$RETRY_REVIEWED")
      if [ -n "${RETRY_JOURNAL_DIR:-}" ]; then
        [ "$RETRY_JOURNAL_DIR" = /retry-journal ] && [ -d /retry-journal ] ||
          fail "RETRY_JOURNAL_DIR is the archive mounted at /retry-journal (onprem-step.sh does it)"
        retry_args+=(--journal-dir /retry-journal)
      fi
      [ "${RETRY_DRY_RUN:-}" != 1 ] || retry_args+=(--dry-run)
      # One process for the whole list: reading the ledger is nearly all of a job's time, and the
      # jobs share it. It prints a line per job and the count, and fails if any was refused.
      usnm-boinc controller-retry --handoff-url "$HANDOFF_URL" --curated-url "$CURATED_URL" \
        --reference-url "$REFERENCE_URL" --out-url "$OUT_URL" --cosmos "$COSMOS_ENDPOINT" \
        --jobs "$RETRY_JOBS" "${retry_args[@]}"
      exit 0
    fi
    if [ -n "${RETRY_JOBS:-}" ]; then
      # One process and one ledger read for the whole list, as above. Each job is checked on its
      # own; one refusal stops none of the others but fails the step.
      [ -z "${RETRY_JOB:-}" ] || fail "give RETRY_JOB or RETRY_JOBS, not both"
      [[ $RETRY_JOBS =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] ||
        fail "RETRY_JOBS is 1 to 100 comma-separated job ids"
      retry_which=(--jobs "$RETRY_JOBS")
    else
      [[ ${RETRY_JOB:-} =~ ^[0-9a-f]{64}$ ]] || fail "RETRY_JOB is a job id (64 hex)"
      retry_which=(--job "$RETRY_JOB")
    fi
    [[ ${RETRY_REASON:-} =~ ^(slow-class|segfault-once)$ ]] || fail "RETRY_REASON is slow-class, segfault-once or exact-identity"
    [[ ${RETRY_NONCE:-} =~ ^[0-9a-f]{32}$ ]] || fail "RETRY_NONCE is the 32 hex the wu-terminal step ran with"
    retry_args=("${retry_which[@]}" --image "$RETRY_IMAGE" --app-version-num "$RETRY_APP_VERSION"
      --reason "$RETRY_REASON" --reviewed-reason "$RETRY_REVIEWED" --nonce "$RETRY_NONCE")
    if [ -n "${RETRY_TIMEOUT_SECS:-}" ]; then
      [[ $RETRY_TIMEOUT_SECS =~ ^[1-9][0-9]{0,3}$ ]] && [ "$RETRY_TIMEOUT_SECS" -le 3600 ] ||
        fail "RETRY_TIMEOUT_SECS is 1 to 3600 seconds"
      retry_args+=(--timeout-secs "$RETRY_TIMEOUT_SECS")
    fi
    if [ -n "${RETRY_TARGET_HOSTS:-}" ]; then
      [[ $RETRY_TARGET_HOSTS =~ ^[1-9][0-9]{0,9}(,[1-9][0-9]{0,9}){0,63}$ ]] ||
        fail "RETRY_TARGET_HOSTS is 1 to 64 comma-separated host ids"
      IFS=, read -r -a retry_hosts <<< "$RETRY_TARGET_HOSTS"
      for h in "${retry_hosts[@]}"; do retry_args+=(--target-host "$h"); done
    fi
    if [ -n "${RETRY_JOURNAL_DIR:-}" ]; then
      [ "$RETRY_JOURNAL_DIR" = /retry-journal ] && [ -d /retry-journal ] ||
        fail "RETRY_JOURNAL_DIR is the archive mounted at /retry-journal (onprem-step.sh does it)"
      retry_args+=(--journal-dir /retry-journal)
    fi
    [ "${RETRY_DRY_RUN:-}" != 1 ] || retry_args+=(--dry-run)
    usnm-boinc controller-retry --handoff-url "$HANDOFF_URL" --curated-url "$CURATED_URL" \
      --reference-url "$REFERENCE_URL" --out-url "$OUT_URL" --cosmos "$COSMOS_ENDPOINT" "${retry_args[@]}" ;;
  line-report)
    [[ ${JOB_IDS:-} =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] || fail "JOB_IDS is 1 to 100 comma-separated job ids"
    IFS=, read -r -a ids <<< "$JOB_IDS"
    for id in "${ids[@]}"; do
      usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "dispatch/jobs/$id/record.json" \
        --to "$root/jobs/$id/record.json"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix "dispatch/jobs/$id/accepted" \
        --to "$root/jobs/$id/accepted"
      usnm-boinc handoff get-line-read --from-url "$HANDOFF_URL" --root "$root" --job "$id"
    done
    usnm-boinc line-report --root "$root" ;;
  collect)
    [[ ${JOB_ID:-} =~ ^[0-9a-f]{64}$ ]] || fail "JOB_ID is a job id (64 hex)"
    # One job of JOB_IDS runs this in two parts around the group's one collect process
    # (COLLECT_PHASE, above): fetch ends where a job alone runs its collect, and leaves the
    # process its line of the --jobs file instead; finish starts with the status that process
    # left for the job.
    phase=${COLLECT_PHASE:-}
    rc=0
    if [ "$phase" != finish ]; then
      usnm-boinc handoff get-file --from-url "$HANDOFF_URL" --path "dispatch/jobs/$JOB_ID/record.json" \
        --to "$root/jobs/$JOB_ID/record.json"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix "dispatch/jobs/$JOB_ID/accepted" \
        --to "$root/jobs/$JOB_ID/accepted"
      # A line job's sidecars (#1621): exactly its LoC ALTO and line-read record, which its
      # import merges the result into. Nothing for a page job.
      usnm-boinc handoff get-line-read --from-url "$HANDOFF_URL" --root "$root" --job "$JOB_ID"
      host=$(usnm-boinc handoff get-spool --from-url "$HANDOFF_URL" --job "$JOB_ID" \
        --spool "$work/spool" --trust-out "$work/trust.json")
      if [ "$host" = requeued ]; then
        # The page failed in its OCR bundle (#1059) and went back to reserved on the server; the
        # next tick submits it alone. Its entry and its queue message stay as they are.
        log "job $JOB_ID was requeued from its bundle; nothing to collect yet"
        exit 0
      fi
      # The paths in a job's line are relative to the --jobs file, which is beside $work.
      here=${work##*/}
      if [ -e "$work/spool/usnm_${JOB_ID}_error" ] || [ -e "$work/spool/usnm_${JOB_ID}_no_output_files" ]; then
        # A terminal BOINC failure has no canonical host; collect marks the job failed and ends
        # with status 10. The journal is written back below, and a write that fails ends this
        # job with status 1 instead, so status 10 always means a journal that is in place.
        if [ -z "$phase" ]; then
          usnm-boinc collect --root "$root" --spool "$work/spool" --job "$JOB_ID" \
            --curated-url "$CURATED_URL" --out-url "$OUT_URL" || rc=$?
        else
          printf '{"job":"%s","root":"%s/dispatch","spool":"%s/spool","status":"%s/collect.status"}\n' \
            "$JOB_ID" "$here" "$here" "$here" > "$work/job.json"
        fi
      else
        if [ -n "${HOST_ID:-}" ]; then
          [[ $HOST_ID =~ ^[0-9]+$ ]] || fail "HOST_ID is a number"
          [ "$host" = unknown ] || [ "$host" = "$HOST_ID" ] || fail "HOST_ID $HOST_ID is not the server's $host"
          host=$HOST_ID
        fi
        [ -f "$work/trust.json" ] || fail "no gold/trust.json in the hand-off container (run spool-out after gold-trust)"
        # With no host id, collect still keeps a held scope's result (#835), which needs none, and
        # refuses any other.
        if [ -z "$phase" ]; then
          host_args=()
          [ "$host" = unknown ] || host_args=(--host-id "$host")
          usnm-boinc collect --root "$root" --spool "$work/spool" --job "$JOB_ID" \
            --curated-url "$CURATED_URL" --out-url "$OUT_URL" --trust "$work/trust.json" ${host_args[@]+"${host_args[@]}"} || rc=$?
          [ "$rc" -eq 0 ] || [ "$host" != unknown ] ||
            log "the server recorded no host id; read it from the ops pages and pass HOST_ID"
        else
          host_field=""
          if [ "$host" = unknown ]; then
            : > "$work/no-host"
          else
            [[ $host =~ ^[0-9]+$ ]] || fail "the server's host id for $JOB_ID is not a number: $host"
            host_field=",\"host_id\":$host"
          fi
          printf '{"job":"%s","root":"%s/dispatch","spool":"%s/spool","status":"%s/collect.status","trust":"%s/trust.json"%s}\n' \
            "$JOB_ID" "$here" "$here" "$here" "$here" "$host_field" > "$work/job.json"
        fi
      fi
      [ "$phase" != fetch ] || exit 0
    else
      # No status, or one that is no number: the group's process ended before this job did.
      rc=1
      [ ! -f "$work/collect.status" ] || rc=$(cat "$work/collect.status")
      [[ $rc =~ ^[0-9]{1,3}$ ]] || rc=1
      [ "$rc" -eq 0 ] || [ ! -e "$work/no-host" ] ||
        log "the server recorded no host id for $JOB_ID; read it from the ops pages and collect it alone with HOST_ID"
    fi
    # The kept result goes up before the journal: a journal marked held (#835) is settled and
    # not collected again, so it must not land without what it kept.
    put_back "quarantine/$JOB_ID" "jobs/$JOB_ID"
    if [ "$rc" -eq 0 ] && [ -n "${QUEUE_URL:-}" ]; then
      # A job from the work queues is done: take its message off. NotQueueFed, NoClaim and
      # Already are all fine; an error only leaves the message to come back.
      usnm-boinc claim finish --root "$root" --job "$JOB_ID" --handoff-url "$HANDOFF_URL" \
        --queue-url "$QUEUE_URL" || log "could not delete the queue message for $JOB_ID; it comes back and is deleted as answered"
    fi
    exit "$rc" ;;
  texts-export)
    [ -n "${HANDOFF_PAGES:-}" ] || [ -n "${HANDOFF_SAMPLE:-}" ] ||
      fail "set HANDOFF_PAGES and/or HANDOFF_SAMPLE"
    doc_args=()
    if [ -n "${HANDOFF_PAGES:-}" ]; then
      [[ $HANDOFF_PAGES =~ ^[A-Za-z0-9_,-]+$ ]] || fail "HANDOFF_PAGES is a comma-separated list of doc ids"
      IFS=, read -r -a docs <<< "$HANDOFF_PAGES"
      for d in "${docs[@]}"; do doc_args+=(--doc-id "$d"); done
    fi
    if [ -n "${HANDOFF_SAMPLE:-}" ]; then
      [[ $HANDOFF_SAMPLE =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] && [[ $HANDOFF_SAMPLE != *..* ]] ||
        fail "HANDOFF_SAMPLE is a file name under quality-samples/"
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix quality-samples --to "$work/samples"
      [ -f "$work/samples/$HANDOFF_SAMPLE" ] || fail "no quality-samples/$HANDOFF_SAMPLE in the hand-off container"
      doc_args+=(--sample "$work/samples/$HANDOFF_SAMPLE")
    fi
    mkdir -p "$work/texts"
    # On-prem (boinc/scripts/texts-export-onprem.sh) the American Stories shards come from the
    # host's local copy of curated: only the ocr-local overlays are read from Azure.
    if [ -n "${AMERICAN_STORIES_ROOT:-}" ]; then
      [ -d "$AMERICAN_STORIES_ROOT/american-stories/pages" ] ||
        fail "AMERICAN_STORIES_ROOT has no american-stories/pages"
      doc_args+=(--american-stories-url "$AMERICAN_STORIES_ROOT")
    fi
    usnm-boinc quality texts-export --curated-url "$CURATED_URL" --out-dir "$work/texts" "${doc_args[@]}"
    usnm-boinc handoff put --from "$work/texts" --to-url "$HANDOFF_URL" --prefix texts ;;
  *) fail "HANDOFF_STEP must be export, claim, renew, retire-settled, release, dead-letter, deadline-retry, retry, collect, line-report or texts-export" ;;
esac
