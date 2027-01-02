#!/usr/bin/env bash
# The Container Apps Job's command (infra/boinc/modules/bridge-job.bicep). Renders config.xml
# into tmpfs like the server does, then runs one usnm-boinc step against the hand-off root.
#
#   JOB_ID=<id>              the exported job (required for submit and reconcile)
#   BRIDGE_STEP=submit       or: reconcile (then BRIDGE_FOUND=present|absent is required)
#
# The JP2 against IIIF JPEG assessment (#456, docs/notes/2026-10-16-boinc-assessment.md), under
# $PROJECT_DIR/assess/<ASSESS_CAMPAIGN> on the share (one campaign per engine build;
# ASSESS_CAMPAIGN is required, lower-case letters, digits and hyphens):
#   BRIDGE_STEP=assess-stage    ASSESS_MODE=ocr|crash ASSESS_ENGINE_IMAGE=sha256:... (worker image)
#                               ASSESS_ENGINE_BASE=<its TESSERACT_IMAGE> [ASSESS_ENGINE_VERSION=5.5.0]
#                               [ASSESS_MAX=100]
#                               fetches from LoC, one request at a time, 5 s apart
#   BRIDGE_STEP=assess-submit   ASSESS_MODE=ocr|crash [ASSESS_MAX=500]
#   BRIDGE_STEP=assess-collect  ASSESS_SPOOL=<assimilator results directory>; runs score.py
#                               and aggregate.py into <campaign>/out
#
# Trial readings of new Tesseract models (docs/boinc/apps/trial-models.md), for study only, under
# $SHARE_DIR/trial/<TRIAL_CAMPAIGN> (same name rule as ASSESS_CAMPAIGN). `usnm-boinc trial stage`
# writes the campaign first, by hand.
#   BRIDGE_STEP=trial-submit    TRIAL_APP_VERSION_NUM=<a usnm_ocr version that reads trials>
#                               [TRIAL_MAX=24] [TRIAL_TARGET_HOST=<id>] [TRIAL_PRIORITY=0] (at most 0)
#                               [TRIAL_SCANS=<directory>[:<directory>...]] (where the campaign's
#                               scan paths start, default USNM_KEPT_SCANS or
#                               /project/handoff-scans; only read)
#                               [TRIAL_MAX_GB=20] [TRIAL_MIN_FREE_GB=150]
#                               [TRIAL_MAX_UNFINISHED=1200] (stricter limits only)
#                               [TRIAL_ALLOW_MISSING_PLATFORMS=1] (send though the version is not
#                               live on every container platform; needs an approval)
#   BRIDGE_STEP=trial-collect   reads results/7301, the trials' own batch; writes <campaign>/out
#
# The gold check (#462, docs/boinc/server/gold-check.md#gold-check), under $SHARE_DIR/gold/<GOLD_CAMPAIGN> (one
# campaign per bundle and engine build; same name rule as ASSESS_CAMPAIGN). Copy the bundle tar
# to <campaign>/bundle.tar first.
#   BRIDGE_STEP=gold-prepare    fetches the original files the bundle names, one request at a
#                               time, 5 s apart, to record their sizes, md5s and the crops'
#                               reference counts (prepared.json); serves none of them
#   BRIDGE_STEP=gold-submit     GOLD_ENGINE_IMAGE=sha256:... GOLD_ENGINE_BASE=<its TESSERACT_IMAGE>
#                               [GOLD_ENGINE_VERSION=5.5.0] [GOLD_UNITS=20] [GOLD_TARGET_HOST=<id>]
#                               [GOLD_DOCKER_LINES_VERSION=<version_num>] (#1621: pinned to that
#                               docker_lines usnm_gold version, batch 1621)
#   BRIDGE_STEP=gold-onboard    GOLD_ENGINE_IMAGE=sha256:... GOLD_ENGINE_BASE=<its TESSERACT_IMAGE>
#                               [GOLD_ENGINE_VERSION=5.5.0] [GOLD_MAX_HOSTS=10]; one host-trust
#                               onboard pass: a gold unit for each untrusted host without one
#                               outstanding, and a fresh one after a failed unit
#   BRIDGE_STEP=gold-promote    the same settings as gold-onboard; collects the onboarding units
#                               and adds the hosts whose complete native evidence passes the
#                               scope's calibration in gold/trust.json (#901); adds hosts only
#   BRIDGE_STEP=gold-mirror-loc stages only the 18 locked v1 LoC JPEGs; no BLN or work creation
#   BRIDGE_STEP=gold-collect    GOLD_SPOOL=<assimilator results directory>
#                               GOLD_LANGUAGE=<calibration language> GOLD_PROFILE=<model profile>;
#                               records bounded native result metadata and validated reports
#   BRIDGE_STEP=gold-trust      GOLD_MAX_CER=<calibrated threshold> GOLD_MANIFEST_SHA256=<challenge hash>
#                              GOLD_LANGUAGE=<source language> GOLD_PROFILE=<model profile>;
#                               writes $SHARE_DIR/gold/trust.json from this campaign's complete reports
#                               [GOLD_CAMPAIGNS=<campaign>,...] more campaigns' reports in the same build
#                               (one fresh root per targeted host)
#                               [GOLD_LINE_SCOPE=<language>/<profile> GOLD_LINE_EVIDENCE=<one line>]
#                               writes the passing hosts to that line-job scope (#1621) instead,
#                               and changes no other scope of the list
#   BRIDGE_STEP=gold-bundle     builds the bundle v1 from its publishers onto the share, checks it
#                               against the committed lock and writes <campaign>/bundle.tar
#                               (gold-bundle.sh; the gold bundle job, bridge image only)
#
# The retired Surya 2 test (#516), under $SHARE_DIR/surya/<SURYA_CAMPAIGN> (same
# name rule as ASSESS_CAMPAIGN):
#   BRIDGE_STEP=surya-stage     SURYA_PAGES=group:lang:doc_id:batch[+batch...],... (at most
#                               SURYA_MAX, default 20; batches as <name>_ver<NN>), or
#                               SURYA_SAMPLE=<a quality sample.jsonl on the share> with
#                               SURYA_GROUP=<group> (#968: the rows become pages of the group)
#                               SURYA_ENGINE_IMAGE=sha256:... (the usnm_surya worker image)
#                               SURYA_ENGINE_LLAMA=sha256:... SURYA_ENGINE_WEIGHTS=sha256:...
#                               (its USNM_SURYA_LLAMA_IMAGE and USNM_SURYA_WEIGHTS)
#                               gets each page's IIIF JPEG from the scan archive, else from
#                               tile.loc.gov through its batch, one request at a time, 5 s apart
#   BRIDGE_STEP=surya-collect   SURYA_SPOOL=<assimilator results directory> [SURYA_MODES=whole,capped,tiled]
#                               reads the canonical results and writes <campaign>/texts/<doc_id>.surya.json,
#                               the page's text as the ours-surya reader for quality-stage (#968)
#   BRIDGE_STEP=surya-stage-crops QUALITY_CAMPAIGN=<quality campaign> SURYA_ENGINE_IMAGE=...
#                               SURYA_ENGINE_LLAMA=... SURYA_ENGINE_WEIGHTS=... [SURYA_MAX=50 pages]
#                               [SURYA_TIMEOUT_SECS=600]: one unit per crop of every staged
#                               quality page, cut from its page.jpg (#968)
#   BRIDGE_STEP=surya-stage-gold SURYA_GOLD_MANIFEST=<a gold manifest.jsonl on the share>
#                               SURYA_ENGINE_IMAGE=... SURYA_ENGINE_LLAMA=... SURYA_ENGINE_WEIGHTS=...
#                               [SURYA_MAX=50 crops] [SURYA_TIMEOUT_SECS=600]: one unit per
#                               manifest row (docs/ocr/gold-set.md), the box cut from the row's
#                               tile.loc.gov page, one request at a time, 5 s apart, and kept
#                               only if the page matches the row's sha256 (#968)
#   BRIDGE_STEP=surya-gold-hyp  SURYA_SPOOL=<assimilator results directory>: writes
#                               <campaign>/gold/surya.jsonl, one {crop_id, text} per gold crop
#                               with a successful read, for gold.py score --hyp (#968)
#
# assess-stage, surya-stage and quality-stage read the scan archive first when SCAN_ARCHIVE_URL
# is set (https://<scansAccount>.blob.core.windows.net/scans, with the job's identity); none of
# them asks www.loc.gov's item API.
#   BRIDGE_STEP=surya-submit    [SURYA_MAX=20]
#   BRIDGE_STEP=surya-summary   prints the kept results and compared pairs (<project>/surya) as
#                               a Markdown table, and writes it to <campaign>/summary.md
#
# The OCR quality estimate (#522, docs/boinc/apps/quality.md), under $SHARE_DIR/quality/<QUALITY_CAMPAIGN>
# and $SHARE_DIR/qwen/<QWEN_CAMPAIGN> (same name rule as ASSESS_CAMPAIGN):
#   BRIDGE_STEP=quality-stage   [HANDOFF_URL=...] (pulls texts/ into <campaign>/texts)
#                               [QUALITY_LANGS=eng,deu,...] (writes <campaign>/function-words)
#                               [QUALITY_PAGES=group:lang:doc_id:batch[+batch...],...]
#                               [QUALITY_SAMPLE=<path, default <campaign>/sample.jsonl>]
#                               [QUALITY_GROUP=sample] [QUALITY_READERS=loc,as,ours-tesseract]
#                               [SURYA_CAMPAIGN=<surya campaign>] (its texts/ from surya-collect join
#                               each unit as ours-surya when QUALITY_READERS names it, #968)
#                               [QUALITY_PLACES=<campaign>/places.txt]
#                               QUALITY_ENGINE_IMAGE=sha256:... [QUALITY_MAX=100]
#   BRIDGE_STEP=quality-submit  [QUALITY_MAX=500]
#   BRIDGE_STEP=quality-collect QUALITY_SPOOL=<assimilator results directory>
#                               [QWEN_CAMPAIGN=... QWEN_SPOOL=...]
#                               [QWEN_CROP_STATES=<project>/qwen/crop-states] (only the crops an
#                               agreeing crop-consensus-v2 pair vouched for join, #1434)
#                               [SURYA_CAMPAIGN=... SURYA_SPOOL=...] (crop units' texts join
#                               crops.parquet as the reader surya, #968)
#                               [QUALITY_CURATED_URL=...] (uploads, and keeps the tables and their
#                               coverage record in <campaign>/curated-out; else writes <campaign>/out)
#   BRIDGE_STEP=quality-summary writes <campaign>/summary.md from <project>/quality
#   BRIDGE_STEP=qwen-stage      QUALITY_CAMPAIGN=<quality campaign>
#                               QWEN_ENGINE_IMAGE=sha256:... QWEN_ENGINE_LLAMA=sha256:...
#                               QWEN_ENGINE_WEIGHTS=sha256:... [QWEN_MAX=20]
#   BRIDGE_STEP=qwen-models     QWEN_TARGET=native-... stages the target's shared model files,
#                               checksums them and records the check in the campaign; no database
#                               or secrets, and no step lock. Ends with 65 when the check fails
#   BRIDGE_STEP=qwen-submit     [QWEN_MAX=20] [QWEN_TARGET=container]
#                               [QWEN_MODELS_PRECHECKED=1] (a qwen-models step has just run, so
#                               model files that have not changed since are not read again;
#                               onprem-step.sh runs that step before it takes the step lock)
#                               [QWEN_BEFORE_OPENING=1] (send although every plan class for the
#                               target is closed; only for a set whose range is opened next)
#                               [QWEN_LARGE_UNITS=1] (--large-units: also submit units that app
#                               versions up to 1.23 refuse; without it, or with a container
#                               target, such a unit stops the step)
#   BRIDGE_STEP=qwen-summary    writes <campaign>/summary.md from <project>/qwen
#   BRIDGE_STEP=qwen-benchmark-stage QWEN_CROPS=<campaign>/test/crops.jsonl
#                               QWEN_ENGINE=<campaign>/engine.json [QWEN_MAX=20]
#                               [QWEN_DOC_IDS=legacy|sample] (unset: a new QWEN_CAMPAIGN names each
#                               crop by its dataset sample id, and an existing one keeps the
#                               spelling it was staged with, #983)
#                               [QWEN_PROMPT_VERSION=<n>] (--prompt-version; default 1)
#                               [QWEN_MODEL=<engine's one model>] (--model; pins every job to it)
#                               [QWEN_BUNDLE_SIZE=<1-32>] (--bundle-size; default 1, a unit per crop)
#                               [QWEN_CROPS_PER_PAGE=<1-64>] (--crops-per-page; default 1; more
#                               needs QWEN_BUNDLE_SIZE over 1)
#                               [QWEN_UNSCORED=1] (--unscored: crops carry no reference text and
#                               collect writes readings and coverage, no CER/WER; #2309's canary)
#                               Each unset keeps usnm-boinc's default; a campaign keeps the values
#                               it was staged with.
#                               stages public gold crops; references stay on the share
#   BRIDGE_STEP=qwen-benchmark-prepare [QWEN_SELECTION=transcription-audited-20261015]
#                               resolves a committed audit against the converted gold cache,
#                               verifies private references and stages without submitting work
#                               [QWEN_DOC_IDS=legacy|sample] as for qwen-benchmark-stage
#   BRIDGE_STEP=qwen-benchmark-collect QWEN_SPOOL=<canonical assimilator directory>
#                               writes coverage and CER/WER to <campaign>/out
#
# The remote hand-off (#469, docs/boinc/server/scan-cache-handoff.md#one-page-from-the-scan-cache), through the
# hand-off container HANDOFF_URL=https://<account>.blob.core.windows.net/boinc-handoff, read
# and written with this job's identity:
#   BRIDGE_STEP=submit-remote   JOB_ID; copies the exported job from the container's
#                               dispatch/jobs/<id>/ into $HANDOFF_DIR (checking the page's
#                               size and sha256 against the request) and submits it. A job
#                               already past reserved is left. LoC is never asked.
#                               JOB_IDS=<id>[,<id>...] (up to 100) does a tick's jobs in one
#                               execution, stopping at the first failure (#932).
#                               BUNDLE_APP_VERSION=<version_num> with JOB_ID or JOB_IDS pins
#                               a page alone to its plan's worker, as JOB_UNITS pins bundles.
#                               GIVE_UP_REFUSED=1 with JOB_IDS settles a job as failed that the
#                               server's checks refuse again for a lasting reason, and prints
#                               `given-up <id>` after its `refused <id>` (docs/boinc/server/job-gate.md).
#                               A line job (#1621) needs LINE_APP_VERSION=<version_num>, the
#                               docker_lines usnm_ocr version, and takes LINE_TARGET_HOST=<id>
#                               to send it to one calibrated host; it goes in batch 1621.
#                               A Penn State page (#1592) needs LINE_APP_VERSION too: a version
#                               whose worker takes that site's scans.
#                               RETRY_BATCH=1 with JOB_IDS (up to 100 retries, #1869) and
#                               COSMOS_ENDPOINT and CURATED_URL submits them all in one process,
#                               under one lease and one reading of the ledger, up to the first
#                               failure. It takes no units, version, target host or GIVE_UP_REFUSED.
#                               A controller-side retry's child (#1938) takes RETRY_TARGET_HOST=<id>,
#                               one of the hosts its journal names; usnm-boinc checks it against
#                               $SHARE_DIR/gold/trust.json for the child's image.
#                               NATIVE_UNITS=<id>=<host>[,...] (up to 100) submits each job as a
#                               usnm_ocr_native unit (#1780) assigned to that host, only if
#                               $SHARE_DIR/gold/trust.json admits the host for the job's scope and
#                               native digest; stops at the first failure, as JOB_IDS does. One job
#                               alone takes JOB_ID and NATIVE_TARGET_HOST=<host>.
#                               JOB_UNITS=<id>[+<id>...][,...] (up to 256 ids, up to 32 a unit)
#                               submits each +-joined group as one OCR bundle workunit (#1059,
#                               docs/boinc/apps/ocr-bundles.md), pinned to BUNDLE_APP_VERSION (the
#                               usnm_ocr version_num whose worker reads bundles; required). A
#                               group of one, and a page taken out of an earlier bundle, go alone.
#   BRIDGE_STEP=spool-out       JOB_ID HANDOFF_SPOOL=<assimilator results directory under
#                               $PROJ/results>; writes the job's spool files and the canonical
#                               result's host id to spool/<id>/, and $SHARE_DIR/gold/trust.json
#                               (when there) to gold/trust.json. HANDOFF_SPOOLS=<id>=<spool>[,...]
#                               (up to 100) does a tick's results in one execution (#932).
#                               The trust list goes up again after the last job's files (#2738); the
#                               step fails if it can't. With BATCH_NONCE=<32 hex>, a batch whose
#                               list went up says "trust list current <nonce>" on stderr, also when
#                               some of its jobs failed: only then may its results be collected.
#                               A page submitted in an OCR bundle gets its share of the bundle's
#                               result under the single-page names, or, if it failed there, goes
#                               back to reserved (to be submitted alone) with a spool/<id>/requeued
#                               marker (#1059). With USNM_RECORD_ENGINE_FAILURE=1 (a host setting in
#                               bridge.env, #1869) it also reads a failed unit's result row and
#                               writes spool/<id>/failed_result.json; set it only after every
#                               reader of the journal record is deployed (see "How the engine
#                               ended on a failed page" in docs/boinc/server/batch-scheduler.md).
#
# Registering the apps after init (docs/boinc/server/bridge-steps.md#register-the-apps):
#   BRIDGE_STEP=register-apps   copies this image's project.xml into the project and runs
#                               bin/xadd, which adds the apps and platforms the database lacks
#                               and leaves the others (safe to repeat)
#   BRIDGE_STEP=work-volume     writes one JSON line of aggregate workunit, result, active-user
#                               and active-host counts to stdout; safe to repeat
#   BRIDGE_STEP=wu-terminal     WU_NAMES=usnm_<id>[,...] (up to 100) BATCH_NONCE=<32 hex> HANDOFF_URL;
#                               reads the BOINC database, never writes it: each workunit's id,
#                               error_mask, canonical_resultid and assimilate_state, written with the
#                               nonce and the time to scheduler/wu-terminal.json in the hand-off
#                               container, which `usnm-boinc controller-retry` (#1938) takes as proof
#                               that a page failed for good and has no canonical result
#   BRIDGE_STEP=batch-inventory BATCH_NONCE=<32 hex> HANDOFF_URL=<container URL>; writes the
#                               read-only queue/host/journal/spool inventory to scheduler/, or
#                               with BATCH_SCOPE=<plan> to scheduler/plans/<plan>/ (#1836), as
#                               native-spot and container-spot do their reports
#                               Before the inventory it gives a single page that ran past the
#                               Tesseract limit three tries (#2518): single-page-timeouts.py
#                               closes the workunit to further results and lists it in
#                               maintenance/single-page-timeouts.jsonl on the project share
#                               (USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE=0 in bridge.env skips it,
#                               preview only prints, USNM_SINGLE_PAGE_TIMEOUT_TRIES=1 or 2
#                               gives fewer tries)
#                               Then a computer that blocks or has lost an app version's program
#                               gets one task of that version a day (#2891): usnm-boinc
#                               start-failures (USNM_START_FAILURE_LIMIT=1 in bridge.env applies
#                               it, unset or preview only prints, 0 skips it)
#                               After the inventory, usnm-boinc settle-submitting marks the jobs
#                               a stopped submit left uncertain as submitted, if the database has
#                               their workunit (#1698; USNM_SETTLE_SUBMITTING=0 in bridge.env skips it,
#                               preview only prints)
#   BRIDGE_STEP=settle-absent   ABSENT_WORKUNIT=usnm_<job id>|usnm_ocrb_<bundle id>: an uncertain
#                               submit whose workunit a person has checked was never made
#                               (batch-scheduler.md lists the checks). Prints what it would do;
#                               ABSENT_APPLY=1 puts its jobs back to reserved. An operator on the
#                               host runs it, never the controller
#   BRIDGE_STEP=native-spot     BATCH_NONCE HANDOFF_URL, NATIVE_SPOT_SUBMIT and/or NATIVE_SPOT_CHECK
#                               (#1863): usnm-boinc host-trust native-spot creates the native
#                               replays and compares the ones back, holding both hosts in
#                               $SHARE_DIR/gold/trust.json on a mismatch; its report goes to
#                               scheduler/native-spot.json
#   BRIDGE_STEP=container-spot  BATCH_NONCE HANDOFF_URL, CONTAINER_SPOT_SUBMIT (job ids) and/or
#                               CONTAINER_SPOT_CHECK, CONTAINER_SPOT_ACTIVE (host ids, optional),
#                               CONTAINER_SPOT_BUDGET_SECS (#1934): usnm-boinc host-trust
#                               container-spot replays container pages on a second trusted host
#                               and compares them, holding both hosts in
#                               $SHARE_DIR/gold/trust.json on a result outside the pair's limits;
#                               starts no item after the budget; its report goes to
#                               scheduler/container-spot.json
#   BRIDGE_STEP=gate            prints the jobs the server's checks refused, one JSON line each
#                               (docs/boinc/server/job-gate.md). GATE_ACTION=list prints the
#                               pairings; GATE_ACTION=set sets one, with GATE_BUILD, GATE_KIND,
#                               GATE_APP_VERSION and GATE_STATE=open|stopped|trial;
#                               GATE_ACTION=observe reads the results that came back and opens or
#                               stops pairings by them, as each submit does with
#                               USNM_PAIRING_GATE=1. None cancels a workunit
#   BRIDGE_STEP=recall          RECALL_BUILD=<40 hex>|unrecorded RECALL_KIND=<kind>
#                               RECALL_APP_VERSION=<version_num>, each optional: lists the open
#                               usnm_ocr workunits those jobs made. RECALL_APPLY=1 cancels them and
#                               needs all three; RECALL_IN_PROGRESS=1 also takes those a computer
#                               holds. An operator on the host runs it, never the controller
#
# Start a step with boinc/scripts/start-boinc-bridge.sh, which sets these on the job: an
# `az containerapp job start --env-vars` override drops the job's own settings and the share.
#
# The step and its settings (JOB_ID included) are read from the environment. Each run's are
# written into the job's own template by boinc/scripts/start-boinc-bridge.sh, which then starts it
# with no execution override (design.md section 9, question 4). UNVERIFIED against a live job.
set -euo pipefail
# An array that may be empty is expanded as ${arr[@]+"${arr[@]}"}: bash before 4.4 (macOS ships
# 3.2) treats "${arr[@]}" as unbound under set -u.
# shellcheck source=lib.sh disable=SC1091
. /usr/local/lib/usnm-boinc/lib.sh
[ -e "$PROJ/.usnm-initialised" ] || fail "project is not initialised"
step="${BRIDGE_STEP:-submit}"
# A controller report's directory and container prefix (#1836). BATCH_SCOPE, which the step
# runner sets from the controller's PLAN_SCOPE, is the plan the report is for: batch-inventory,
# native-spot and container-spot then write $HANDOFF_DIR/scheduler-plans/<plan>/ and put only that
# directory under scheduler/plans/<plan>/, so plans that tick side by side never read or upload
# each other's report. Without it the report goes to scheduler/ as before.
report_dir() {
  if [ -n "${BATCH_SCOPE:-}" ]; then
    [[ $BATCH_SCOPE =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || fail "BATCH_SCOPE is a plan name: lower-case letters, digits and dashes"
    echo "$HANDOFF_DIR/scheduler-plans/$BATCH_SCOPE"
  else
    echo "$HANDOFF_DIR/scheduler"
  fi
}
report_prefix() {
  if [ -n "${BATCH_SCOPE:-}" ]; then echo "scheduler/plans/$BATCH_SCOPE"; else echo scheduler; fi
}
validate_handoff_location() {
  [[ "${HANDOFF_URL:-}" =~ ^https://[a-z0-9]{3,24}\.blob\.core\.windows\.net/boinc-handoff$ ||
    ( "${HANDOFF_URL:-}" = /handoff-state && -d /handoff-state ) ]] ||
    fail "HANDOFF_URL must name the Azure hand-off container or the mounted /handoff-state"
}
# The last thing a spool-out does (#2738). Each job's put-spool sends the trust list before the
# job's files, so a hold recorded after that would not be in the list the job is collected with.
send_trust() {
  validate_handoff_location
  # Only a list that is known to be missing is none: with a share or a folder that can't be read,
  # collection would go on with the older list in the hand-off store.
  local seen
  # ls, not stat: its options and this message are the same on Linux and macOS.
  if ! seen=$(LC_ALL=C ls -dL -- "$SHARE_DIR/gold/trust.json" 2>&1); then
    # A link whose target is missing gives the same message, but a list was meant to be there.
    [[ "$seen" == *": No such file or directory" ]] && [ ! -L "$SHARE_DIR/gold/trust.json" ] ||
      fail "the trust list can't be read ($seen); the results must not be collected yet"
    log "no gold/trust.json on the share; none sent"; return 0
  fi
  usnm-boinc handoff put-trust --to-url "$HANDOFF_URL" --trust "$SHARE_DIR/gold/trust.json" ||
    fail "the trust list did not go up after the results; they must not be collected yet"
}
# A tick's jobs in one execution (#932): JOB_IDS for submit-remote, HANDOFF_SPOOLS for
# spool-out. Each job runs this script's single-job path again, so every check is the same.
# submit-remote stops at the first failure (the next tick reconciles that job before any other
# submission); spool-out goes on and fails at the end, so one bad result holds back no other.
# The secrets are read from Key Vault once for the whole batch (#958): the per-job runs reuse the
# files in tmpfs (BRIDGE_SECRETS_READY), and fetch them again only if one is missing. Submission
# needs every runtime secret and the rendered config; spool-out only the database password.
# runtime_password: the runtime database password into $SECRETS/db-runtime, reusing the batch's.
runtime_password() {
  if [ "${BRIDGE_SECRETS_READY:-}" = 1 ] && [ -s "$SECRETS/db-runtime" ]; then
    return 0
  fi
  mkdir -p "$SECRETS"; chmod 700 "$SECRETS"
  kv_get mysql-runtime-password "$SECRETS/db-runtime"
}
# The scans the controller pushed to this host (#1116, onprem-step.sh --target scans): a job's
# page comes from there when it is the exported page, so it doesn't travel through Azure.
# How many pages a bundle submit step pulls at once (usnm-boinc handoff pull --parallel). A pull
# holds its page in memory, and a page may be 128 MiB: four at once fit the Azure bridge job's
# 1 GiB. A host with more memory sets USNM_PULL_PARALLEL in its bridge.env (1 to 16).
PULL_PARALLEL=${USNM_PULL_PARALLEL:-4}
[[ $PULL_PARALLEL =~ ^([1-9]|1[0-6])$ ]] || fail "USNM_PULL_PARALLEL is a count from 1 to 16"
# How many bundles a submit step creates at once (usnm-boinc submit-bundle --parallel). A
# bundle's pages are held in memory while it is created, and a bundle may be 512 MiB: one at a
# time fits the Azure bridge job's 1 GiB. A host with more memory sets USNM_SUBMIT_PARALLEL in
# its bridge.env (1 to 16).
SUBMIT_PARALLEL=${USNM_SUBMIT_PARALLEL:-1}
[[ $SUBMIT_PARALLEL =~ ^([1-9]|1[0-6])$ ]] || fail "USNM_SUBMIT_PARALLEL is a count from 1 to 16"
# How many jobs of a spool-out batch run at once. The step holds the hand-off lock for all of
# them, and each is mostly waiting for the disk or the database. A host sets USNM_SPOOL_PARALLEL
# in its bridge.env (1 to 16).
SPOOL_PARALLEL=${USNM_SPOOL_PARALLEL:-4}
[[ $SPOOL_PARALLEL =~ ^([1-9]|1[0-6])$ ]] || fail "USNM_SPOOL_PARALLEL is a count from 1 to 16"
# Whether a pulled job refers to its staged scan instead of copying it (usnm-boinc handoff pull
# --share-scans, #2653, docs/boinc/server/batch-scheduler.md). Off unless the host's bridge.env
# sets USNM_SHARE_SCANS=1. Submit needs no setting: it follows what the pull left.
SHARE_SCANS=${USNM_SHARE_SCANS:-0}
[[ $SHARE_SCANS =~ ^[01]$ ]] || fail "USNM_SHARE_SCANS is 0 or 1"
# Whether a bundle whose pages all read their original in place is submitted without a file of its
# scans: the web server then joins the originals on each download (usnm-boinc submit-bundle
# --bundle-from-originals, docs/boinc/apps/ocr-bundles.md). Off unless the host's bridge.env sets
# USNM_BUNDLE_FROM_ORIGINALS=1, which needs a server image and unit that know how.
BUNDLE_FROM_ORIGINALS=${USNM_BUNDLE_FROM_ORIGINALS:-0}
[[ $BUNDLE_FROM_ORIGINALS =~ ^[01]$ ]] || fail "USNM_BUNDLE_FROM_ORIGINALS is 0 or 1"
scan_args=()
if [ -d /project/handoff-scans/keep ]; then
  scan_args=(--scans /project/handoff-scans)
fi
# With a kept store a job can refer to its original, staging tree or not.
if [ "$SHARE_SCANS" = 1 ] && { [ -d /project/handoff-scans/keep ] || [ -n "${USNM_KEPT_SCANS:-}" ]; }; then
  scan_args+=(--share-scans)
fi
if [ "$step" = submit-remote ] && { [ -n "${JOB_IDS:-}" ] || [ -n "${JOB_UNITS:-}" ] || [ -n "${NATIVE_UNITS:-}" ]; }; then
  fetch_secrets
  render_config
  export BRIDGE_SECRETS_READY=1
elif [ "$step" = spool-out ] && [ -n "${HANDOFF_SPOOLS:-}" ]; then
  runtime_password
  export BRIDGE_SECRETS_READY=1
fi
# With the pairing gate set (docs/boinc/server/job-gate.md), a submit first reads what came back,
# so a pairing whose jobs a worker refuses is closed before this step sends more of them. Once a
# step. If it can't be read the submit goes on with the pairings as they were.
if [ "$step" = submit ] || [ "$step" = submit-remote ]; then
  case "${USNM_PAIRING_GATE:-}" in
    "" | 0) ;;
    1 | preview)
      if [ -z "${PAIRINGS_OBSERVED:-}" ]; then
        BRIDGE_STEP=gate GATE_ACTION=observe "${BASH_SOURCE[0]}" >&2 ||
          log "could not read the pairings' results; submitting with the pairings as they were"
        export PAIRINGS_OBSERVED=1
      fi ;;
    *) fail "USNM_PAIRING_GATE is 1, preview or 0" ;;
  esac
fi
if [ "$step" = submit-remote ] && [ -n "${JOB_IDS:-}" ]; then
  [ -z "${JOB_ID:-}" ] || fail "set JOB_ID or JOB_IDS, not both"
  [[ $JOB_IDS =~ ^[0-9a-f]{64}(,[0-9a-f]{64}){0,99}$ ]] || fail "JOB_IDS is 1 to 100 comma-separated job ids"
  IFS=, read -r -a batch_ids <<< "$JOB_IDS"
  # RETRY_BATCH=1, which only an operator sets: every job is a retry (#1869), and one process
  # submits them all. It takes the ledger's lease and reads the ledger once, where a process a job
  # did both each time, 12 s a job (30 Dec 2026). It stops at the first failure and names it, as
  # the loop below does.
  if [ -n "${RETRY_BATCH:-}" ]; then
    [ "$RETRY_BATCH" = 1 ] || fail "RETRY_BATCH is 1 or unset"
    [ -n "${COSMOS_ENDPOINT:-}" ] && [ -n "${CURATED_URL:-}" ] || fail "RETRY_BATCH needs COSMOS_ENDPOINT and CURATED_URL"
    [ -z "${JOB_UNITS:-}${NATIVE_UNITS:-}${LINE_APP_VERSION:-}${LINE_TARGET_HOST:-}${BUNDLE_APP_VERSION:-}${GIVE_UP_REFUSED:-}${RETRY_TARGET_HOST:-}${NATIVE_TARGET_HOST:-}" ] ||
      fail "RETRY_BATCH takes JOB_IDS alone, with no units, version, target host or GIVE_UP_REFUSED"
    validate_handoff_location
    : "${HANDOFF_DIR:?}"
    umask 0002
    pull_args=()
    for id in "${batch_ids[@]}"; do pull_args+=(--job "$id"); done
    states=$(usnm-boinc handoff pull --from-url "$HANDOFF_URL" --root "$HANDOFF_DIR" --list --parallel "$PULL_PARALLEL" \
      "${pull_args[@]}" ${scan_args[@]+"${scan_args[@]}"}) || fail "the pull failed; none of the jobs was submitted"
    [ "$(grep -c . <<< "$states")" -eq "${#batch_ids[@]}" ] || fail "the pull did not report every job; none was submitted"
    submit_args=()
    while read -r id state; do
      if [ "$state" = reserved ]; then submit_args+=(--job "$id"); else log "job $id is already $state on the server; nothing submitted"; fi
    done <<< "$states"
    [ "${#submit_args[@]}" -gt 0 ] || exit 0
    exec usnm-boinc submit --retry-batch --root "$HANDOFF_DIR" --project "$PROJ" --cosmos "$COSMOS_ENDPOINT" --curated-url "$CURATED_URL" "${submit_args[@]}"
  fi
  for id in "${batch_ids[@]}"; do
    log "submit-remote $id"
    JOB_ID=$id JOB_IDS="" "${BASH_SOURCE[0]}" || fail "submit-remote stopped at $id; the jobs after it were not submitted"
  done
  exit 0
fi
case $step in submit | submit-remote) [ -z "${RETRY_BATCH:-}" ] || fail "RETRY_BATCH needs submit-remote with JOB_IDS" ;; esac
# Native OCR units (#1780): each job of NATIVE_UNITS goes to its one host, through the
# single-job path, so the trust check and every other check are the same as for one job.
if [ "$step" = submit-remote ] && [ -n "${NATIVE_UNITS:-}" ]; then
  [ -z "${JOB_ID:-}" ] && [ -z "${JOB_IDS:-}" ] && [ -z "${JOB_UNITS:-}" ] && [ -z "${NATIVE_TARGET_HOST:-}" ] ||
    fail "set NATIVE_UNITS alone, not with JOB_ID, JOB_IDS, JOB_UNITS or NATIVE_TARGET_HOST"
  [[ $NATIVE_UNITS =~ ^[0-9a-f]{64}=[1-9][0-9]{0,9}(,[0-9a-f]{64}=[1-9][0-9]{0,9}){0,99}$ ]] ||
    fail "NATIVE_UNITS is 1 to 100 comma-separated <job id>=<host id>"
  IFS=, read -r -a native_units <<< "$NATIVE_UNITS"
  for unit in "${native_units[@]}"; do
    id=${unit%%=*} host=${unit#*=}
    log "submit-remote $id as usnm_ocr_native for host $host"
    JOB_ID=$id NATIVE_TARGET_HOST=$host NATIVE_UNITS="" "${BASH_SOURCE[0]}" ||
      fail "submit-remote stopped at $id; the jobs after it were not submitted"
  done
  exit 0
fi
# OCR bundles (#1059): each +-joined group of JOB_UNITS is one workunit. Every page is pulled
# from the container as for a single page; the reserved ones are submitted together.
if [ "$step" = submit-remote ] && [ -n "${JOB_UNITS:-}" ]; then
  [ -z "${JOB_ID:-}" ] && [ -z "${JOB_IDS:-}" ] || fail "set one of JOB_ID, JOB_IDS or JOB_UNITS"
  unit_re='[0-9a-f]{64}(\+[0-9a-f]{64}){0,31}'
  [[ $JOB_UNITS =~ ^$unit_re(,$unit_re)*$ ]] || fail "JOB_UNITS is <id>[+<id>...][,...], up to 32 ids a unit"
  [ "$(tr ',+' '\n' <<< "$JOB_UNITS" | wc -l)" -le 256 ] || fail "JOB_UNITS holds at most 256 ids"
  [[ ${BUNDLE_APP_VERSION:-} =~ ^[1-9][0-9]{0,8}$ ]] || fail "BUNDLE_APP_VERSION is the usnm_ocr version_num whose worker reads bundles"
  validate_handoff_location
  : "${HANDOFF_DIR:?}"
  for template in usnm_ocr_bundle_in usnm_ocr_bundle_out; do
    cp "$TEMPLATES/$template" "$PROJ/templates/$template"
    chmod 0664 "$PROJ/templates/$template"
  done
  IFS=, read -r -a units <<< "$JOB_UNITS"
  # Every page of the step is pulled first, by one process, PULL_PARALLEL at a time (#2387).
  # A process a page, one after another, took 2.2 s of the 3.3 s a ten-page unit cost (8 Dec
  # 2026). If any pull fails, no unit of this step is submitted: the pages that were pulled
  # stay reserved on the server and are pulled again, as the same jobs, by the next submit.
  IFS=,+ read -r -a step_ids <<< "$JOB_UNITS"
  pull_args=()
  for id in "${step_ids[@]}"; do pull_args+=(--job "$id"); done
  states=$(usnm-boinc handoff pull --from-url "$HANDOFF_URL" --root "$HANDOFF_DIR" --list --parallel "$PULL_PARALLEL" \
    "${pull_args[@]}" ${scan_args[@]+"${scan_args[@]}"}) || fail "the step's pull failed; none of its units was submitted"
  # The state the step's pull printed for a job, or nothing. It reads the lines each time: an
  # associative array needs Bash 4, and this script also runs under Bash 3.2.
  pulled_state() {
    local got got_state
    while read -r got got_state; do
      if [ "$got" = "$1" ]; then
        printf '%s\n' "$got_state"
        return 0
      fi
    done <<< "$states"
    return 0
  }
  # The step's units go to one submit-bundle call, SUBMIT_PARALLEL bundles at a time (#2387): a
  # process a unit, one after another, took 1.2 s or more a unit (8 Dec 2026). A unit of pages
  # that are all past reserved is left out. A page the pull printed no state for ends the list:
  # the units ahead of it are submitted and the step then fails.
  unit_args=() missing=""
  for unit in "${units[@]}"; do
    IFS=+ read -r -a members <<< "$unit"
    reserved=()
    for id in "${members[@]}"; do
      state=$(pulled_state "$id")
      if [ -z "$state" ]; then missing=$id; break 2; fi
      if [ "$state" = reserved ]; then reserved+=("$id"); else log "job $id is already $state on the server"; fi
    done
    [ "${#reserved[@]}" -gt 0 ] || continue
    log "submit-remote unit of ${#reserved[@]}"
    unit_args+=(--unit "$(IFS=+; printf '%s' "${reserved[*]}")")
  done
  if [ "${#unit_args[@]}" -gt 0 ]; then
    if [ "$BUNDLE_FROM_ORIGINALS" = 1 ]; then unit_args+=(--bundle-from-originals); fi
    usnm-boinc submit-bundle --root "$HANDOFF_DIR" --project "$PROJ" --app-version-num "$BUNDLE_APP_VERSION" \
      --parallel "$SUBMIT_PARALLEL" "${unit_args[@]}" ||
      fail "submit-remote stopped at the unit the error names; the units printed as created exist, a bundle the error lists as failed beside it may exist in BOINC as the named one may, and no other was started"
  fi
  [ -z "$missing" ] || fail "the pull reported no state for $missing; the units from it on were not submitted"
  exit 0
fi
if [ "$step" = spool-out ] && [ -n "${HANDOFF_SPOOLS:-}" ]; then
  [ -z "${JOB_ID:-}" ] && [ -z "${HANDOFF_SPOOL:-}" ] || fail "set JOB_ID and HANDOFF_SPOOL, or HANDOFF_SPOOLS, not both"
  [[ "${BATCH_NONCE:-}" =~ ^([0-9a-f]{32})?$ ]] || fail "BATCH_NONCE must be 32 hex"
  IFS=, read -r -a batch_spools <<< "$HANDOFF_SPOOLS"
  [ "${#batch_spools[@]}" -le 100 ] || fail "HANDOFF_SPOOLS holds at most 100 jobs"
  seen_jobs=""
  for pair in "${batch_spools[@]}"; do
    [[ $pair =~ ^[0-9a-f]{64}=/[A-Za-z0-9_./-]+$ ]] || fail "HANDOFF_SPOOLS is <job id>=<spool>[,...]"
    # The single-job checks on the folder and the id, here so nothing starts on a bad batch.
    case "${pair#*=}" in "$PROJ"/results/*) ;; *) fail "HANDOFF_SPOOLS: every spool must be under $PROJ/results" ;; esac
    [[ "$pair" != *..* ]] || fail "HANDOFF_SPOOLS: a spool must not contain .."
    [[ " $seen_jobs " != *" ${pair%%=*} "* ]] || fail "HANDOFF_SPOOLS names ${pair%%=*} twice"
    seen_jobs+=" ${pair%%=*}"
  done
  # The jobs share one set of Azure access tokens, as a collect's do (handoff-job.sh, #1447):
  # each fetching its own, side by side, draws HTTP 429 from the Arc agent.
  if [ -z "${USNM_TOKEN_CACHE:-}" ]; then
    token_cache=$(mktemp -d)
    export USNM_TOKEN_CACHE=$token_cache
    trap 'rm -rf "$token_cache"' EXIT
  fi
  spool_one() { # <job id>=<spool>
    log "spool-out ${1%%=*}"
    JOB_ID=${1%%=*} HANDOFF_SPOOL=${1#*=} HANDOFF_SPOOLS="" SPOOL_IN_BATCH=1 "${BASH_SOURCE[0]}"
  }
  # SPOOL_PARALLEL lanes, each taking every SPOOL_PARALLEL-th job in turn. A lane prints a job
  # once it is done, so a job whose lane died counts as failed. The jobs' own output goes to
  # the step's.
  exec 3>&1
  finished=$(
    for ((lane = 0; lane < SPOOL_PARALLEL; lane++)); do
      (
        for ((i = lane; i < ${#batch_spools[@]}; i += SPOOL_PARALLEL)); do
          if spool_one "${batch_spools[i]}" >&3; then echo "${batch_spools[i]%%=*}"; fi
        done
      ) &
    done
    wait
  )
  exec 3>&-
  failed=0
  for pair in "${batch_spools[@]}"; do
    [[ $'\n'$finished$'\n' != *$'\n'"${pair%%=*}"$'\n'* ]] || continue
    # A page that failed in its bundle is requeued under the state directory's lock, which
    # put-spool waits for only a short time. So a job that failed beside others is tried once
    # more on its own.
    if [ "$SPOOL_PARALLEL" -gt 1 ] && spool_one "$pair"; then continue; fi
    log "spool-out failed for ${pair%%=*}"
    failed=$((failed + 1))
  done
  send_trust
  # The controller collects a batch with a failed job only when it reads this line. The nonce
  # keeps a job's own output, which can quote a volunteer's, from passing for it.
  [ -z "${BATCH_NONCE:-}" ] || log "trust list current $BATCH_NONCE"
  [ "$failed" -eq 0 ] || fail "spool-out failed for $failed of ${#batch_spools[@]} jobs"
  exit 0
fi
# End of the batch modes (#932).
ASSESS=""
if [[ "$step" == assess-* ]]; then
  [[ "${ASSESS_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "ASSESS_CAMPAIGN must be 1-41 of [a-z0-9-]"
  ASSESS="$SHARE_DIR/assess/$ASSESS_CAMPAIGN"
fi
TRIAL=""
if [[ "$step" == trial-* ]]; then
  [[ "${TRIAL_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "TRIAL_CAMPAIGN must be 1-41 of [a-z0-9-]"
  TRIAL="$SHARE_DIR/trial/$TRIAL_CAMPAIGN"
fi
SURYA=""
if [[ "$step" == surya-* ]]; then
  [[ "${SURYA_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "SURYA_CAMPAIGN must be 1-41 of [a-z0-9-]"
  SURYA="$SHARE_DIR/surya/$SURYA_CAMPAIGN"
fi
QUALITY=""
if [[ "$step" == quality-* ]]; then
  [[ "${QUALITY_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "QUALITY_CAMPAIGN must be 1-41 of [a-z0-9-]"
  QUALITY="$SHARE_DIR/quality/$QUALITY_CAMPAIGN"
fi
QWEN=""
if [[ "$step" == qwen-* ]]; then
  [[ "${QWEN_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "QWEN_CAMPAIGN must be 1-41 of [a-z0-9-]"
  QWEN="$SHARE_DIR/qwen/$QWEN_CAMPAIGN"
fi
# QWEN_DOC_IDS picks how benchmark staging spells each crop's doc_id (#983). Unset adds no
# argument: usnm-boinc then writes sample ids (ADR-0026) for a new campaign and keeps an existing
# campaign's own spelling.
doc_ids_args=()
qwen_doc_ids_args() {
  case "${QWEN_DOC_IDS:-}" in
    "") ;;
    legacy|sample) doc_ids_args=(--doc-ids "$QWEN_DOC_IDS") ;;
    *) fail "QWEN_DOC_IDS must be legacy or sample" ;;
  esac
}
GOLD=""
if [[ "$step" == gold-* ]]; then
  [[ "${GOLD_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "GOLD_CAMPAIGN must be 1-41 of [a-z0-9-]"
  GOLD="$SHARE_DIR/gold/$GOLD_CAMPAIGN"
fi
assess_mode() {
  case "${ASSESS_MODE:-}" in ocr|crash) ;; *) fail "ASSESS_MODE must be ocr or crash" ;; esac
}
case "$step" in
  assess-stage)
    # No database or secrets: this step only reads the scan archive and LoC and writes the share.
    assess_mode
    exec usnm-boinc assess stage --sample "$ASSESS/sample-$ASSESS_MODE.jsonl" --root "$ASSESS" \
      --mode "$ASSESS_MODE" --engine-image "${ASSESS_ENGINE_IMAGE:?set ASSESS_ENGINE_IMAGE}" \
      --engine-base "${ASSESS_ENGINE_BASE:?set ASSESS_ENGINE_BASE}" \
      --engine-version "${ASSESS_ENGINE_VERSION:-5.5.0}" \
      --max-pages "${ASSESS_MAX:-100}" --batch-cache "$ASSESS/batch-cache" \
      ${SCAN_ARCHIVE_URL:+--scan-archive "$SCAN_ARCHIVE_URL"} ;;
  assess-collect)
    usnm-boinc assess collect --root "$ASSESS" --spool "${ASSESS_SPOOL:?set ASSESS_SPOOL}" --out "$ASSESS/out"
    python3 /usr/local/lib/usnm-boinc/assess/score.py --sample "$ASSESS/out/sample.jsonl" \
      --dir "$ASSESS/out" --results "$ASSESS/out/results.jsonl" --out "$ASSESS/out/scores.jsonl"
    python3 /usr/local/lib/usnm-boinc/assess/aggregate.py --scores "$ASSESS/out/scores.jsonl" \
      --results "$ASSESS/out/results.jsonl" --crash "$ASSESS/out/crash.jsonl" > "$ASSESS/out/tables.md"
    exit 0 ;;
  trial-collect)
    exec usnm-boinc trial collect --root "$TRIAL" --project "$PROJ" --out "$TRIAL/out" ;;
  surya-benchmark-stage)
    [[ "${SURYA_BENCHMARK_SHA256:-}" =~ ^[a-f0-9]{64}$ ]] || fail "SURYA_BENCHMARK_SHA256 must pin inputs.json"
    exec usnm-boinc surya benchmark-stage --manifest "$SHARE_DIR/surya-inputs/$SURYA_CAMPAIGN/inputs.json" \
      --manifest-sha256 "$SURYA_BENCHMARK_SHA256" --root "$SURYA" \
      --engine-image "${SURYA_ENGINE_IMAGE:?set SURYA_ENGINE_IMAGE}" \
      --engine-llama "${SURYA_ENGINE_LLAMA:?set SURYA_ENGINE_LLAMA}" \
      --engine-weights "${SURYA_ENGINE_WEIGHTS:?set SURYA_ENGINE_WEIGHTS}" ;;
  surya-stage)
    # No database or secrets: this step only reads the scan archive and LoC and writes the share.
    page_args=()
    if [ -n "${SURYA_PAGES:-}" ]; then
      [[ "$SURYA_PAGES" =~ ^[a-z0-9:_,+-]+$ ]] || fail "SURYA_PAGES must be group:lang:doc_id:batch[+batch...],..."
      IFS=, read -r -a pages <<< "$SURYA_PAGES"
      for p in "${pages[@]}"; do page_args+=(--page "$p"); done
    fi
    if [ -n "${SURYA_SAMPLE:-}" ]; then
      [[ "$SURYA_SAMPLE" == "$SHARE_DIR"/* && -f "$SURYA_SAMPLE" ]] || fail "SURYA_SAMPLE must be a file under $SHARE_DIR"
      [[ "${SURYA_GROUP:-}" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || fail "SURYA_GROUP must be 1-32 of [a-z0-9-]"
      page_args+=(--sample "$SURYA_SAMPLE" --group "$SURYA_GROUP")
    fi
    [ "${#page_args[@]}" -gt 0 ] || fail "set SURYA_PAGES or SURYA_SAMPLE"
    exec usnm-boinc surya stage "${page_args[@]}" --root "$SURYA" \
      --engine-image "${SURYA_ENGINE_IMAGE:?set SURYA_ENGINE_IMAGE}" \
      --engine-llama "${SURYA_ENGINE_LLAMA:?set SURYA_ENGINE_LLAMA}" \
      --engine-weights "${SURYA_ENGINE_WEIGHTS:?set SURYA_ENGINE_WEIGHTS}" \
      --max-pages "${SURYA_MAX:-20}" --batch-cache "$SURYA/batch-cache" \
      ${SCAN_ARCHIVE_URL:+--scan-archive "$SCAN_ARCHIVE_URL"} ;;
  surya-stage-crops)
    # No database, secrets or network: cuts the staged quality pages' crops on the share.
    [[ "${QUALITY_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "QUALITY_CAMPAIGN must be 1-41 of [a-z0-9-]"
    [[ "${SURYA_TIMEOUT_SECS:-600}" =~ ^[0-9]{2,5}$ ]] || fail "SURYA_TIMEOUT_SECS must be seconds"
    exec usnm-boinc surya stage-crops --quality-root "$SHARE_DIR/quality/$QUALITY_CAMPAIGN" --root "$SURYA" \
      --engine-image "${SURYA_ENGINE_IMAGE:?set SURYA_ENGINE_IMAGE}" \
      --engine-llama "${SURYA_ENGINE_LLAMA:?set SURYA_ENGINE_LLAMA}" \
      --engine-weights "${SURYA_ENGINE_WEIGHTS:?set SURYA_ENGINE_WEIGHTS}" \
      --timeout-secs "${SURYA_TIMEOUT_SECS:-600}" --max-pages "${SURYA_MAX:-50}" ;;
  surya-stage-gold)
    # No database or secrets: this step only reads LoC and writes the share.
    [[ "${SURYA_GOLD_MANIFEST:-}" == "$SHARE_DIR"/* && -f "$SURYA_GOLD_MANIFEST" ]] || fail "SURYA_GOLD_MANIFEST must be a file under $SHARE_DIR"
    [[ "${SURYA_TIMEOUT_SECS:-600}" =~ ^[0-9]{2,5}$ ]] || fail "SURYA_TIMEOUT_SECS must be seconds"
    [[ "${SURYA_MAX:-50}" =~ ^[0-9]{1,4}$ ]] || fail "SURYA_MAX must be a number"
    exec usnm-boinc surya stage-gold --manifest "$SURYA_GOLD_MANIFEST" --root "$SURYA" \
      --engine-image "${SURYA_ENGINE_IMAGE:?set SURYA_ENGINE_IMAGE}" \
      --engine-llama "${SURYA_ENGINE_LLAMA:?set SURYA_ENGINE_LLAMA}" \
      --engine-weights "${SURYA_ENGINE_WEIGHTS:?set SURYA_ENGINE_WEIGHTS}" \
      --timeout-secs "${SURYA_TIMEOUT_SECS:-600}" --max-crops "${SURYA_MAX:-50}" ;;
  surya-gold-hyp)
    # No database or secrets: reads the assimilated results and writes the share.
    exec usnm-boinc surya gold-hyp --root "$SURYA" --spool "${SURYA_SPOOL:?set SURYA_SPOOL}" \
      --out "$SURYA/gold/surya.jsonl" ;;
  surya-collect)
    # No database or secrets: reads the assimilated results and writes the share.
    [[ "${SURYA_MODES:-whole,capped,tiled}" =~ ^[a-z,]+$ ]] || fail "SURYA_MODES must be comma-separated modes"
    exec usnm-boinc surya collect --root "$SURYA" --spool "${SURYA_SPOOL:?set SURYA_SPOOL}" \
      --texts-dir "$SURYA/texts" --modes "${SURYA_MODES:-whole,capped,tiled}" ;;
  surya-summary)
    # No database or secrets: reads what the validator kept and writes the campaign's summary.
    usnm-boinc surya summary --root "$SURYA" --seen "$PROJ/surya/seen" --pairs "$PROJ/surya/pairs.jsonl" \
      | tee "$SURYA/summary.md"
    exit 0 ;;
  quality-stage)
    # No database or secrets: reads the hand-off texts, scan archive and LoC, writes the share.
    mkdir -p "$QUALITY/texts" "$QUALITY/function-words"
    if [ -n "${HANDOFF_URL:-}" ]; then
      validate_handoff_location
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix texts --to "$QUALITY/texts"
    fi
    if [ -n "${QUALITY_LANGS:-}" ]; then
      [[ "$QUALITY_LANGS" =~ ^[a-z,]+$ ]] || fail "QUALITY_LANGS must be comma-separated ISO 639-3 codes"
      lang_args=()
      IFS=, read -r -a langs <<< "$QUALITY_LANGS"
      for l in "${langs[@]}"; do lang_args+=(--lang "$l"); done
      usnm-boinc quality function-words "${lang_args[@]}" --out-dir "$QUALITY/function-words"
    fi
    page_args=()
    if [ -n "${QUALITY_PAGES:-}" ]; then
      [[ "$QUALITY_PAGES" =~ ^[a-z0-9:_,+-]+$ ]] || fail "QUALITY_PAGES must be group:lang:doc_id:batch[+batch...],..."
      IFS=, read -r -a pages <<< "$QUALITY_PAGES"
      for p in "${pages[@]}"; do page_args+=(--page "$p"); done
    fi
    sample="${QUALITY_SAMPLE:-}"
    if [ -n "$sample" ] && [[ "$sample" != /* ]] && [ ! -f "$sample" ] && [ -n "${HANDOFF_URL:-}" ]; then
      usnm-boinc handoff get --from-url "$HANDOFF_URL" --prefix quality-samples --to "$QUALITY/samples"
      if [ -f "$QUALITY/samples/$sample" ]; then
        sample="$QUALITY/samples/$sample"
      fi
      if [ ! -f "${QUALITY_PLACES:-$QUALITY/places.txt}" ] && [ -f "$QUALITY/samples/places.txt" ]; then
        cp "$QUALITY/samples/places.txt" "$QUALITY/places.txt"
      fi
    fi
    if [ -z "$sample" ] && [ -f "$QUALITY/sample.jsonl" ]; then
      sample="$QUALITY/sample.jsonl"
    fi
    if [ -n "$sample" ]; then
      [[ "${QUALITY_GROUP:-sample}" =~ ^[a-z0-9_-]+$ ]] || fail "QUALITY_GROUP must be [a-z0-9_-]+"
      page_args+=(--sample "$sample" --group "${QUALITY_GROUP:-sample}")
    fi
    [ "${#page_args[@]}" -gt 0 ] || fail "set QUALITY_PAGES or QUALITY_SAMPLE (or place $QUALITY/sample.jsonl)"
    [[ "${QUALITY_READERS:-loc,as,ours-tesseract}" =~ ^[a-z0-9_,-]+$ ]] ||
      fail "QUALITY_READERS must be comma-separated reader names"
    [[ "${QUALITY_BUNDLE_SIZE:-300}" =~ ^[1-9][0-9]*$ ]] || fail "QUALITY_BUNDLE_SIZE must be a positive integer"
    surya_args=()
    if [ -n "${SURYA_CAMPAIGN:-}" ]; then
      [[ "$SURYA_CAMPAIGN" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "SURYA_CAMPAIGN must be 1-41 of [a-z0-9-]"
      surya_args=(--surya-texts "$SHARE_DIR/surya/$SURYA_CAMPAIGN/texts")
    fi
    exec usnm-boinc quality stage "${page_args[@]}" --root "$QUALITY" \
      --texts-dir "$QUALITY/texts" --scans-dir "${QUALITY_SCANS_DIR:-$QUALITY/texts}" ${surya_args[@]+"${surya_args[@]}"} \
      --places "${QUALITY_PLACES:-$QUALITY/places.txt}" \
      --function-words-dir "$QUALITY/function-words" \
      --readers "${QUALITY_READERS:-loc,as,ours-tesseract}" \
      --engine-image "${QUALITY_ENGINE_IMAGE:?set QUALITY_ENGINE_IMAGE}" \
      --max-pages "${QUALITY_MAX:-100}" --bundle-size "${QUALITY_BUNDLE_SIZE:-300}" \
      --batch-cache "$QUALITY/batch-cache" \
      ${SCAN_ARCHIVE_URL:+--scan-archive "$SCAN_ARCHIVE_URL"} ;;
  quality-collect)
    qwen_root="$QUALITY/no-qwen"
    qwen_spool="${QWEN_SPOOL:-$QUALITY/no-qwen}"
    if [ -n "${QWEN_CAMPAIGN:-}" ]; then
      [[ "$QWEN_CAMPAIGN" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "QWEN_CAMPAIGN must be 1-41 of [a-z0-9-]"
      qwen_root="$SHARE_DIR/qwen/$QWEN_CAMPAIGN"
      qwen_spool="${QWEN_SPOOL:?set QWEN_SPOOL}"
    fi
    surya_args=()
    if [ -n "${SURYA_CAMPAIGN:-}" ]; then
      [[ "$SURYA_CAMPAIGN" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "SURYA_CAMPAIGN must be 1-41 of [a-z0-9-]"
      surya_args=(--surya-root "$SHARE_DIR/surya/$SURYA_CAMPAIGN" --surya-spool "${SURYA_SPOOL:?set SURYA_SPOOL}")
    fi
    out_args=(--out-dir "$QUALITY/out")
    [ -n "${QUALITY_CURATED_URL:-}" ] && out_args=(--curated-url "$QUALITY_CURATED_URL" --out-dir "$QUALITY/curated-out")
    exec usnm-boinc quality collect --campaign "$QUALITY_CAMPAIGN" --root "$QUALITY" \
      --spool "${QUALITY_SPOOL:?set QUALITY_SPOOL}" --qwen-root "$qwen_root" --qwen-spool "$qwen_spool" \
      ${QWEN_CROP_STATES:+--qwen-crop-states "$QWEN_CROP_STATES"} \
      ${surya_args[@]+"${surya_args[@]}"} "${out_args[@]}" ;;
  quality-summary)
    usnm-boinc quality summary --root "$QUALITY" --seen "$PROJ/quality/seen" --pairs "$PROJ/quality/pairs.jsonl" \
      | tee "$QUALITY/summary.md"
    exit 0 ;;
  qwen-stage)
    [[ "${QUALITY_CAMPAIGN:-}" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || fail "QUALITY_CAMPAIGN must be 1-41 of [a-z0-9-]"
    [[ "${QWEN_BUNDLE_SIZE:-16}" =~ ^[1-9][0-9]*$ ]] || fail "QWEN_BUNDLE_SIZE must be a positive integer"
    exec usnm-boinc qwen stage --quality-root "$SHARE_DIR/quality/$QUALITY_CAMPAIGN" --root "$QWEN" \
      --engine-image "${QWEN_ENGINE_IMAGE:?set QWEN_ENGINE_IMAGE}" \
      --engine-llama "${QWEN_ENGINE_LLAMA:?set QWEN_ENGINE_LLAMA}" \
      --engine-weights "${QWEN_ENGINE_WEIGHTS:?set QWEN_ENGINE_WEIGHTS}" \
      --max-pages "${QWEN_MAX:-20}" --bundle-size "${QWEN_BUNDLE_SIZE:-16}" ;;
  qwen-models)
    # No database or secrets: writes only files that are published whole under names that carry
    # their digests, and the campaign's record of the check. onprem-step.sh takes status 1 for a
    # step this script refused, as an older image does, so a check that failed ends with 65.
    # dir_hier_path reads config.xml, which a fresh container lacks: as for gold-mirror-loc, one
    # with the hierarchy settings alone.
    python3 "$TEMPLATES/gold-mirror-config.py" --project "$PROJ" \
      --config "$SECRETS/config.xml" --template "$TEMPLATES/config.xml.template" ||
      { log "the model check could not set up config.xml"; exit 65; }
    usnm-boinc qwen submit --root "$QWEN" --project "$PROJ" --target "${QWEN_TARGET:-container}" \
      --models-only || { log "the model check failed with status $?"; exit 65; }
    exit 0 ;;
  qwen-benchmark-prepare)
    qwen_doc_ids_args
    selection="${QWEN_SELECTION:-transcription-audited-20261015}"
    [[ "$selection" =~ ^[a-z0-9][a-z0-9-]{0,60}$ ]] || fail "invalid reviewed selection name"
    python3 /usr/local/lib/usnm-boinc/gold/scripts/ocr-survey/transcription.py \
      --selection "/usr/local/lib/usnm-boinc/gold/selections/$selection.json" \
      --cache "$SHARE_DIR/gold/build-v1/out" --out "$QWEN"
    exec usnm-boinc qwen benchmark-stage --root "$QWEN" \
      --crops "$QWEN/test/crops.jsonl" --engine "$QWEN/engine.json" --max-crops "${QWEN_MAX:-20}" \
      ${doc_ids_args[@]+"${doc_ids_args[@]}"} ;;
  qwen-benchmark-stage)
    qwen_doc_ids_args
    # Optional reader settings (#2309); each unset adds nothing to the command line.
    reader_args=()
    if [ -n "${QWEN_PROMPT_VERSION:-}" ]; then
      [[ "$QWEN_PROMPT_VERSION" =~ ^[1-9][0-9]{0,2}$ ]] || fail "QWEN_PROMPT_VERSION must be a positive integer"
      reader_args+=(--prompt-version "$QWEN_PROMPT_VERSION")
    fi
    if [ -n "${QWEN_MODEL:-}" ]; then
      [[ "$QWEN_MODEL" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || fail "QWEN_MODEL must be 1-32 of [a-z0-9-]"
      reader_args+=(--model "$QWEN_MODEL")
    fi
    if [ -n "${QWEN_BUNDLE_SIZE:-}" ]; then
      [[ "$QWEN_BUNDLE_SIZE" =~ ^[1-9][0-9]?$ ]] && [ "$QWEN_BUNDLE_SIZE" -le 32 ] ||
        fail "QWEN_BUNDLE_SIZE must be 1 to 32"
      reader_args+=(--bundle-size "$QWEN_BUNDLE_SIZE")
    fi
    if [ -n "${QWEN_CROPS_PER_PAGE:-}" ]; then
      [[ "$QWEN_CROPS_PER_PAGE" =~ ^[1-9][0-9]?$ ]] && [ "$QWEN_CROPS_PER_PAGE" -le 64 ] ||
        fail "QWEN_CROPS_PER_PAGE must be 1 to 64"
      reader_args+=(--crops-per-page "$QWEN_CROPS_PER_PAGE")
    fi
    case "${QWEN_UNSCORED:-0}" in
      0) ;;
      1) reader_args+=(--unscored) ;;
      *) fail "QWEN_UNSCORED must be 0 or 1" ;;
    esac
    exec usnm-boinc qwen benchmark-stage --root "$QWEN" \
      --crops "${QWEN_CROPS:-$QWEN/test/crops.jsonl}" \
      --engine "${QWEN_ENGINE:-$QWEN/engine.json}" --max-crops "${QWEN_MAX:-20}" \
      ${doc_ids_args[@]+"${doc_ids_args[@]}"} ${reader_args[@]+"${reader_args[@]}"} ;;
  qwen-benchmark-collect)
    exec usnm-boinc qwen benchmark-collect --root "$QWEN" \
      --spool "${QWEN_SPOOL:?set QWEN_SPOOL}" --out "$QWEN/out" ;;
  qwen-summary)
    usnm-boinc qwen summary --root "$QWEN" --seen "$PROJ/qwen/seen" --pairs "$PROJ/qwen/pairs.jsonl" \
      | tee "$QWEN/summary.md"
    exit 0 ;;
  gold-prepare)
    # No database or secrets: this step only talks to the publishers and writes the share.
    exec usnm-boinc gold prepare --bundle "$GOLD/bundle.tar" --root "$GOLD" ;;
  gold-mirror-loc)
    # No database, secrets, publisher fetches, bundle or BLN600 reads.
    python3 "$TEMPLATES/gold-mirror-config.py" --project "$PROJ" \
      --config "$SECRETS/config.xml" --template "$TEMPLATES/config.xml.template"
    exec usnm-boinc gold mirror-loc --root "$GOLD" --project "$PROJ" ;;
  gold-bundle)
    # No database or secrets: this step only talks to the datasets' publishers and writes the share.
    [ -f /usr/local/lib/usnm-boinc/gold-bundle.sh ] || fail "gold-bundle needs the bridge image"
    exec bash /usr/local/lib/usnm-boinc/gold-bundle.sh --share "$SHARE_DIR" --campaign "$GOLD_CAMPAIGN" ;;
  gold-trust)
    # No database or secrets: reads this campaign's reports and writes the share's trust list.
    evidence=(--reports "$GOLD/out/reports.jsonl" --outcomes "$GOLD/out/native-outcomes.jsonl")
    if [ -n "${GOLD_CAMPAIGNS:-}" ]; then
      [[ $GOLD_CAMPAIGNS =~ ^[a-z0-9][a-z0-9-]{0,40}(,[a-z0-9][a-z0-9-]{0,40}){0,31}$ ]] ||
        fail "GOLD_CAMPAIGNS is 1 to 32 comma-separated campaigns, each 1-41 of [a-z0-9-]"
      IFS=, read -r -a more <<< "$GOLD_CAMPAIGNS"
      for c in "${more[@]}"; do
        [ "$c" != "$GOLD_CAMPAIGN" ] || fail "GOLD_CAMPAIGNS repeats GOLD_CAMPAIGN"
        evidence+=(--reports "$SHARE_DIR/gold/$c/out/reports.jsonl"
          --outcomes "$SHARE_DIR/gold/$c/out/native-outcomes.jsonl")
      done
    fi
    line=()
    if [ -n "${GOLD_LINE_SCOPE:-}" ]; then
      [[ $GOLD_LINE_SCOPE =~ ^[a-z]{3}/[A-Za-z0-9_+-]{1,64}$ ]] || fail "GOLD_LINE_SCOPE is <language>/<profile>"
      [ -n "${GOLD_LINE_EVIDENCE:-}" ] || fail "GOLD_LINE_SCOPE needs GOLD_LINE_EVIDENCE"
      line=(--line-scope "$GOLD_LINE_SCOPE" --line-evidence "$GOLD_LINE_EVIDENCE")
    else
      [ -z "${GOLD_LINE_EVIDENCE:-}" ] || fail "GOLD_LINE_EVIDENCE goes with GOLD_LINE_SCOPE"
    fi
    exec usnm-boinc gold trust "${evidence[@]}" ${line[@]+"${line[@]}"} \
      --max-cer "${GOLD_MAX_CER:?set GOLD_MAX_CER from campaign calibration}" \
      --manifest-sha256 "${GOLD_MANIFEST_SHA256:?set GOLD_MANIFEST_SHA256 to the calibrated challenge}" \
      --language "${GOLD_LANGUAGE:?set GOLD_LANGUAGE to the calibrated source language}" \
      --profile "${GOLD_PROFILE:?set GOLD_PROFILE to the calibrated model profile}" \
      --out "$SHARE_DIR/gold/trust.json" ;;
esac
if [ "$step" != assess-submit ] && [ "$step" != trial-submit ] && [ "$step" != gold-submit ] && [ "$step" != surya-submit ] &&
  [ "$step" != quality-submit ] && [ "$step" != qwen-submit ] &&
  [ "$step" != register-apps ] && [ "$step" != work-volume ] && [ "$step" != batch-inventory ] &&
  [ "$step" != wu-terminal ] && [ "$step" != host-eligibility ] && [ "$step" != app-version-outcomes ] &&
  [ "$step" != gold-onboard ] && [ "$step" != gold-promote ] && [ "$step" != gold-collect ] &&
  [ "$step" != native-spot ] && [ "$step" != container-spot ] &&
  [ "$step" != gate ] && [ "$step" != recall ] && [ "$step" != settle-absent ]; then
  : "${JOB_ID:?set JOB_ID}" "${HANDOFF_DIR:?}"
  [[ "$JOB_ID" =~ ^[A-Za-z0-9_-]+$ ]] || fail "JOB_ID has characters outside [A-Za-z0-9_-]"
fi
if [ "$step" = submit-remote ] || [ "$step" = spool-out ]; then
  validate_handoff_location
fi
if [ "$step" = spool-out ]; then
  # Reads the spool and, for the host id, the database; writes only the hand-off container.
  spool="${HANDOFF_SPOOL:?set HANDOFF_SPOOL}"
  case "$spool" in "$PROJ"/results/*) ;; *) fail "HANDOFF_SPOOL must be under $PROJ/results" ;; esac
  [[ "$spool" != *..* ]] || fail "HANDOFF_SPOOL must not contain .."
  host_args=()
  mkdir -p "$SECRETS"; chmod 700 "$SECRETS"
  # Its own file: a batch runs several jobs at once, and each removes its file when it ends.
  mycnf=$(mktemp "$SECRETS/mysql-runtime.XXXXXX")
  trap 'rm -f "$mycnf"' EXIT
  runtime_password
  (umask 077; { echo '[client]'; echo "host=$DB_HOST"; echo "user=$DB_RUNTIME_USER"; echo "password=$(cat "$SECRETS/db-runtime")"; } > "$mycnf")
  # The workunit the job ran in: its own, or its OCR bundle's (#1059).
  wu=$(usnm-boinc handoff workunit --root "$HANDOFF_DIR" --job "$JOB_ID")
  [[ "$wu" =~ ^usnm_(ocrb_)?[0-9a-f]{64}$ ]] || fail "unexpected workunit name for $JOB_ID"
  # The canonical result's host (BOINC's result.hostid); $wu is checked just above.
  # UNVERIFIED against a live database.
  if host=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
      --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
      -e "SELECT r.hostid FROM workunit w JOIN result r ON r.id = w.canonical_resultid WHERE w.name = '$wu'"); then
    if [[ "$host" =~ ^[0-9]+$ ]]; then host_args=(--host-id "$host"); else log "no canonical result host for $wu yet"; fi
  else
    log "could not read the canonical result's host id; the node must find it another way"
  fi
  trust_args=()
  [ -f "$SHARE_DIR/gold/trust.json" ] && trust_args=(--trust "$SHARE_DIR/gold/trust.json")
  # How a unit that failed for good ended (#1869): its result's exit status and stderr, read
  # from the database into a private file that put-spool reads and this step removes. Only
  # with USNM_RECORD_ENGINE_FAILURE=1 in bridge.env, which is set once the hand-off job, the
  # bridge and the data catalog all read the record fields this adds
  # (docs/boinc/server/batch-scheduler.md). Only for a page's own unit: a page that failed in a
  # bundle is requeued. Nothing here fails the step: a query that fails leaves the file empty.
  failed_args=()
  if [ "${USNM_RECORD_ENGINE_FAILURE:-}" = 1 ] && [ "$wu" = "usnm_$JOB_ID" ]; then
    failed_query=
    if [ -e "$spool/${wu}_error" ]; then
      # No canonical result: the result a client reported as failed last (outcome 3).
      failed_query="SELECT r.exit_status, HEX(r.stderr_out) FROM workunit w JOIN result r ON r.workunitid = w.id WHERE w.name = '$wu' AND r.outcome = 3 ORDER BY r.received_time DESC, r.id DESC LIMIT 1"
    elif [ -e "$spool/${wu}_no_output_files" ]; then
      # The canonical result returned no files; its class is the server's, so no stderr.
      failed_query="SELECT r.exit_status, '' FROM workunit w JOIN result r ON r.id = w.canonical_resultid WHERE w.name = '$wu'"
    fi
    if [ -n "$failed_query" ] && failed_row=$(mktemp "$SECRETS/failed-result.XXXXXX"); then
      trap 'rm -f "$mycnf" "$failed_row"' EXIT
      # CI runs both queries on MySQL 8.4 with BOINC's column types (test_boinc_scripts.py).
      # UNVERIFIED against the production database.
      mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
          --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
          -e "$failed_query" > "$failed_row" ||
        { log "could not read the failed result of $wu; going on without it"; : > "$failed_row"; }
      failed_args=(--failed-result "$failed_row")
    elif [ -n "$failed_query" ]; then
      log "could not make a file for the failed result of $wu; going on without it"
    fi
  fi
  usnm-boinc handoff put-spool --to-url "$HANDOFF_URL" --root "$HANDOFF_DIR" --spool "$spool" --job "$JOB_ID" \
    ${host_args[@]+"${host_args[@]}"} ${trust_args[@]+"${trust_args[@]}"} ${failed_args[@]+"${failed_args[@]}"}
  # A batch sends it once, after its last job.
  [ "${SPOOL_IN_BATCH:-}" = 1 ] || send_trust
  exit 0
fi
# share_readable <stamp> <dir>...: makes files a step created since <stamp> readable by the
# server's boincadm group. Skipped on SMB/CIFS: the share's mount options fix the owner, group
# and modes, so chgrp/chmod change nothing there, and walking its download tree takes minutes.
# The download tree is searched from its top level only (#2387): BOINC's dir_hier_path puts a
# file in the top level or one directory down, and creating a file changes its directory's
# time, so the top level's times name every directory to search; each of those is searched
# whole. Walking the whole tree read the times of 340,000 files over NFS, on the step lock:
# 17 s with the times cached and 5 to 10 minutes without (native-spot, 8 Dec 2026), and it grew
# with the queue. A file rewritten in place, or created two directories down in a directory
# that already existed, is not found this way: it keeps the group and mode it had. The other
# trees are small and are walked whole.
share_readable() {
  local stamp=$1 d
  shift
  for d in "$@"; do
    [ -d "$d" ] || continue
    case "$(stat -f -c %T "$d" 2>/dev/null)" in smb2 | cifs) continue ;; esac
    if [ "$d" = "$PROJ/download" ]; then
      { find "$d" -maxdepth 0 -newer "$stamp" -exec chgrp boincadm {} + -exec chmod g+rX,o+rX {} +
        find "$d" -mindepth 1 -maxdepth 1 -newer "$stamp" -print0 |
          xargs -0 -r -I@ find @ -newer "$stamp" -exec chgrp boincadm {} + -exec chmod g+rX,o+rX {} +
      } 2>/dev/null || true
    else
      find "$d" -newer "$stamp" -exec chgrp boincadm {} + -exec chmod g+rX,o+rX {} + 2>/dev/null || true
    fi
  done
}
# A private MySQL defaults file for the runtime database user, removed on exit.
write_mycnf() {
  mkdir -p "$SECRETS"; chmod 700 "$SECRETS"
  mycnf="$SECRETS/mysql-runtime.cnf"
  # In a batch the password file is the batch's, kept for the jobs after this one.
  if [ "${BRIDGE_SECRETS_READY:-}" = 1 ]; then trap 'rm -f "$mycnf"' EXIT; else trap 'rm -f "$mycnf" "$SECRETS/db-runtime"' EXIT; fi
  runtime_password
  (umask 077; python3 - "$mycnf" "$SECRETS/db-runtime" <<'PY'
import os
import sys
from pathlib import Path

def quote(value):
    for before, after in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        value = value.replace(before, after)
    return '"' + value + '"'

values = {"host": os.environ["DB_HOST"], "user": os.environ["DB_RUNTIME_USER"],
          "password": Path(sys.argv[2]).read_bytes().decode("utf-8").removesuffix("\n")}
Path(sys.argv[1]).write_text("[client]\n" + "".join(f"{key}={quote(value)}\n" for key, value in values.items()))
PY
  )
}
if [ "$step" = gate ]; then
  case "${GATE_ACTION:-refused}" in
    refused | list) exec usnm-boinc gate "${GATE_ACTION:-refused}" --root "${HANDOFF_DIR:?}" ;;
    set)
      [[ "${GATE_BUILD:-}" =~ ^([0-9a-f]{40}|unrecorded)$ ]] || fail "GATE_BUILD is a full commit, or unrecorded"
      [[ "${GATE_KIND:-}" =~ ^[a-z][a-z-]{0,63}$ ]] || fail "GATE_KIND is a job kind"
      [[ "${GATE_APP_VERSION:-}" =~ ^[1-9][0-9]{0,8}$ ]] || fail "GATE_APP_VERSION is a usnm_ocr version_num"
      [[ "${GATE_STATE:-}" =~ ^(open|stopped|trial)$ ]] || fail "GATE_STATE is open, stopped or trial"
      exec usnm-boinc gate set --root "${HANDOFF_DIR:?}" --build "$GATE_BUILD" --kind "$GATE_KIND" \
        --app-version-num "$GATE_APP_VERSION" --state "$GATE_STATE" ;;
    observe)
      write_mycnf
      usnm-boinc gate observe --root "${HANDOFF_DIR:?}" --mysql-defaults-file "$mycnf" \
        --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database "$DB_NAME"
      exit 0 ;;
    *) fail "GATE_ACTION is refused, list, set or observe" ;;
  esac
fi
if [ "$step" = work-volume ] || [ "$step" = batch-inventory ] || [ "$step" = wu-terminal ] ||
  [ "$step" = host-eligibility ] || [ "$step" = app-version-outcomes ] || [ "$step" = recall ] ||
  [ "$step" = settle-absent ]; then
  write_mycnf
  if [ "$step" = wu-terminal ]; then
    validate_handoff_location
    [[ "${BATCH_NONCE:-}" =~ ^[0-9a-f]{32}$ ]] || fail "BATCH_NONCE must be 32 hex"
    [[ "${WU_NAMES:-}" =~ ^usnm_[0-9a-f]{64}(,usnm_[0-9a-f]{64}){0,99}$ ]] ||
      fail "WU_NAMES is 1 to 100 comma-separated usnm_<job id> workunit names"
    # The names are checked just above: only hex, underscores and commas reach the query.
    in_list=$(printf "'%s'," ${WU_NAMES//,/ })
    in_list=${in_list%,}
    rows=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
      --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
      -e "SELECT name, id, error_mask, canonical_resultid, assimilate_state FROM workunit WHERE name IN ($in_list) ORDER BY name") ||
      fail "could not read the workunits"
    proof_dir=$(mktemp -d)
    ROWS="$rows" python3 - "$proof_dir/wu-terminal.json" "$BATCH_NONCE" <<'PY'
import json, os, re, sys, time

row = re.compile(r"(usnm_[0-9a-f]{64})\t([0-9]+)\t([0-9]+)\t([0-9]+)\t([0-9]+)")
units = []
for line in os.environ["ROWS"].splitlines():
    m = row.fullmatch(line)
    if not m:
        sys.exit("unexpected workunit row")
    units.append({"name": m[1], "id": int(m[2]), "error_mask": int(m[3]),
                  "canonical_resultid": int(m[4]), "assimilate_state": int(m[5])})
doc = {"v": 1, "nonce": sys.argv[2], "workunits": units,
       "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
with open(sys.argv[1], "w") as out:
    json.dump(doc, out)
PY
    usnm-boinc handoff put --from "$proof_dir" --to-url "$HANDOFF_URL" --prefix scheduler
    rm -rf "$proof_dir"
  elif [ "$step" = batch-inventory ]; then
    validate_handoff_location
    [[ "${BATCH_NONCE:-}" =~ ^[0-9a-f]{32}$ ]] || fail "BATCH_NONCE must be 32 hex"
    out=$(report_dir)
    mkdir -p "$out"
    # The hosts the trust list admits for native OCR (#1780), by build and language, as
    # submission checks them. If they can't be read the inventory leaves them out, and a native
    # plan with "native_hosts": "trusted" sends nothing; the other plans carry on.
    trusted=$(mktemp)
    trusted_args=(--native-trusted "$trusted")
    usnm-boinc host-trust native-trusted --trust "$SHARE_DIR/gold/trust.json" > "$trusted" || {
      log "could not list the native trusted hosts; the inventory leaves them out"
      trusted_args=()
    }
    # Three tries for a single page that runs past the Tesseract limit (#2518): then its unit is
    # closed to further results and listed in a journal, before the inventory counts the queue.
    # USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE in bridge.env: unset or 1 applies, preview only prints
    # what it would do, 0 skips the step. USNM_SINGLE_PAGE_TIMEOUT_TRIES is the number of tries,
    # 1 to 3, unset is 3. Any other value of either is logged and skips the step. A failure
    # here never stops the inventory.
    set_aside=${USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE-1}
    case "$set_aside" in
      1) set_aside_args=(--apply) ;;
      preview) set_aside_args=() ;;
      0) set_aside=skip ;;
      *) log "USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE must be 1, preview or 0; the step is skipped"
         set_aside=skip ;;
    esac
    tries=${USNM_SINGLE_PAGE_TIMEOUT_TRIES-3}
    case "$tries" in
      1|2|3) ;;
      *) log "USNM_SINGLE_PAGE_TIMEOUT_TRIES must be 1, 2 or 3; the step is skipped"
         set_aside=skip ;;
    esac
    if [ "$set_aside" != skip ]; then
      # The step stops itself after 120 s. The outer limit is for a step that cannot.
      timeout 180 python3 "$TEMPLATES/single-page-timeouts.py" settle \
        --mysql-defaults-file "$mycnf" --database "$DB_NAME" --handoff "$HANDOFF_DIR" \
        --deadline-secs 120 --tries "$tries" \
        --journal "$SHARE_DIR/maintenance/single-page-timeouts.jsonl" \
        ${set_aside_args[@]+"${set_aside_args[@]}"} >&2 ||
        log "could not set aside the timed out single pages; the inventory carries on"
    fi
    # A computer that blocks or has lost an app version's program gets one task of it a day
    # (#2891). USNM_START_FAILURE_LIMIT in bridge.env: 1 applies, unset or preview only prints
    # what it would do, 0 skips the step. Any other value is logged and skips the step. A failure
    # here never stops the inventory.
    limit=${USNM_START_FAILURE_LIMIT-preview}
    case "$limit" in
      1) limit_args=(--apply) ;;
      preview) limit_args=() ;;
      0) ;;
      *) log "USNM_START_FAILURE_LIMIT must be 1, preview or 0; the step is skipped"
         limit=0 ;;
    esac
    if [ "$limit" != 0 ]; then
      # The command starts nothing after 90 s and the server ends what it started. The outer limit
      # is for a command that cannot stop.
      timeout 120 usnm-boinc start-failures --mysql-defaults-file "$mycnf" \
        --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database "$DB_NAME" \
        ${limit_args[@]+"${limit_args[@]}"} >&2 ||
        log "could not limit the computers that cannot start a program; the inventory carries on"
    fi
    python3 "$TEMPLATES/batch-inventory.py" --mysql-defaults-file "$mycnf" --database "$DB_NAME" \
      --root "$HANDOFF_DIR" --results "$PROJ/results" --nonce "$BATCH_NONCE" \
      --out "$out/inventory.json" ${trusted_args[@]+"${trusted_args[@]}"}
    rm -f "$trusted"
    # A submit that stopped part way leaves its jobs `submitting`, and no plan takes new work
    # until that is settled (#1698). The inventory just written names them. Those whose workunit
    # the database has become submitted, which the next inventory then has; the others are left
    # for a person (settle-absent). USNM_SETTLE_SUBMITTING in bridge.env: unset or 1 applies,
    # preview only prints what it would do, 0 skips the step. Any other value is logged and skips
    # the step. A failure here never stops the inventory.
    settle=${USNM_SETTLE_SUBMITTING-1}
    case "$settle" in
      1) settle_args=(--apply) ;;
      preview) settle_args=() ;;
      0) settle=skip ;;
      *) log "USNM_SETTLE_SUBMITTING must be 1, preview or 0; the step is skipped"
         settle=skip ;;
    esac
    if [ "$settle" != skip ]; then
      timeout 120 usnm-boinc settle-submitting --root "$HANDOFF_DIR" --inventory "$out/inventory.json" \
        --mysql-defaults-file "$mycnf" --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem \
        --database "$DB_NAME" ${settle_args[@]+"${settle_args[@]}"} >&2 ||
        log "could not settle the uncertain submits; the inventory carries on"
    fi
    usnm-boinc handoff put --from "$out" --to-url "$HANDOFF_URL" --prefix "$(report_prefix)"
  elif [ "$step" = settle-absent ]; then
    [[ "${ABSENT_WORKUNIT:-}" =~ ^usnm_(ocrb_)?[0-9a-f]{64}$ ]] ||
      fail "ABSENT_WORKUNIT is usnm_<job id> or usnm_ocrb_<bundle id>"
    absent_args=()
    case "${ABSENT_APPLY:-0}" in
      0) ;; 1) absent_args+=(--apply) ;; *) fail "ABSENT_APPLY is 0 or 1" ;;
    esac
    # An inventory of its own, so output that came in since the last one counts.
    absent_dir=$(mktemp -d)
    python3 "$TEMPLATES/batch-inventory.py" --mysql-defaults-file "$mycnf" --database "$DB_NAME" \
      --root "${HANDOFF_DIR:?}" --results "$PROJ/results" \
      --nonce "$(python3 -c 'import secrets; print(secrets.token_hex(16))')" --out "$absent_dir/inventory.json"
    usnm-boinc settle-submitting --root "$HANDOFF_DIR" --inventory "$absent_dir/inventory.json" \
      --mysql-defaults-file "$mycnf" --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem \
      --database "$DB_NAME" --absent "$ABSENT_WORKUNIT" ${absent_args[@]+"${absent_args[@]}"}
    rm -rf "$absent_dir"
  elif [ "$step" = host-eligibility ]; then
    # Read-only (app-release.md, "Held versions"): which recently seen hosts could be sent each of
    # ELIGIBILITY_APP's versions (default usnm_qwen), over ELIGIBILITY_DAYS (default 7).
    [[ "${ELIGIBILITY_APP:-usnm_qwen}" =~ ^[a-z][a-z0-9_]{0,63}$ ]] || fail "ELIGIBILITY_APP is an app name"
    [[ "${ELIGIBILITY_DAYS:-7}" =~ ^[0-9]{1,2}$ ]] || fail "ELIGIBILITY_DAYS is 1 to 30"
    python3 "$TEMPLATES/host-eligibility.py" --mysql-defaults-file "$mycnf" --database "$DB_NAME" \
      --plan-class-spec "$PROJ/plan_class_spec.xml" --app "${ELIGIBILITY_APP:-usnm_qwen}" \
      --days "${ELIGIBILITY_DAYS:-7}"
  elif [ "$step" = app-version-outcomes ]; then
    # Read-only: APP_VERSION_ID's reported results since SINCE_UNIX, by outcome and validate state,
    # for the release window (boinc/scripts/onprem/release-window.py).
    [[ "${APP_VERSION_ID:-}" =~ ^[1-9][0-9]{0,9}$ ]] || fail "APP_VERSION_ID is an app_version id"
    [[ "${SINCE_UNIX:-}" =~ ^[0-9]{1,12}$ ]] || fail "SINCE_UNIX is a Unix time"
    python3 "$TEMPLATES/app-version-outcomes.py" --mysql-defaults-file "$mycnf" --database "$DB_NAME" \
      --app-version-id "$APP_VERSION_ID" --since "$SINCE_UNIX"
  elif [ "$step" = recall ]; then
    recall_args=()
    if [ -n "${RECALL_BUILD:-}" ]; then
      [[ "$RECALL_BUILD" =~ ^([0-9a-f]{40}|unrecorded)$ ]] || fail "RECALL_BUILD is a full commit, or unrecorded"
      recall_args+=(--build "$RECALL_BUILD")
    fi
    if [ -n "${RECALL_KIND:-}" ]; then
      [[ "$RECALL_KIND" =~ ^[a-z][a-z-]{0,63}$ ]] || fail "RECALL_KIND is a job kind"
      recall_args+=(--kind "$RECALL_KIND")
    fi
    if [ -n "${RECALL_APP_VERSION:-}" ]; then
      [[ "$RECALL_APP_VERSION" =~ ^[1-9][0-9]{0,8}$ ]] || fail "RECALL_APP_VERSION is a usnm_ocr version_num"
      recall_args+=(--app-version-num "$RECALL_APP_VERSION")
    fi
    case "${RECALL_IN_PROGRESS:-0}" in
      0) ;; 1) recall_args+=(--in-progress) ;; *) fail "RECALL_IN_PROGRESS is 0 or 1" ;;
    esac
    # usnm-boinc refuses --apply without all three filters.
    case "${RECALL_APPLY:-0}" in
      0) ;; 1) recall_args+=(--apply) ;; *) fail "RECALL_APPLY is 0 or 1" ;;
    esac
    usnm-boinc recall --root "${HANDOFF_DIR:?}" --mysql-defaults-file "$mycnf" \
      --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database "$DB_NAME" \
      ${recall_args[@]+"${recall_args[@]}"}
  else
    python3 "$TEMPLATES/work-volume.py" --mysql-defaults-file "$mycnf" --database "$DB_NAME"
  fi
  exit 0
fi
if [ "${BRIDGE_SECRETS_READY:-}" = 1 ] && secrets_present; then
  log "reusing this batch's secrets"
else
  fetch_secrets
fi
render_config
umask 0002
submit_ocr_job() {
  local native_args=() store_args=()
  if [ -n "${COSMOS_ENDPOINT:-}${CURATED_URL:-}" ]; then
    [ -n "${COSMOS_ENDPOINT:-}" ] && [ -n "${CURATED_URL:-}" ] || fail "retry native stores require COSMOS_ENDPOINT and CURATED_URL"
    native_args=(--cosmos "$COSMOS_ENDPOINT" --curated-url "$CURATED_URL")
    store_args=("${native_args[@]}")
  fi
  # A line job (#1621) is pinned to LINE_APP_VERSION, a docker_lines usnm_ocr version, and may
  # be targeted at one calibrated host with LINE_TARGET_HOST; usnm-boinc puts it in batch 1621.
  # A Penn State page's job (#1592) is pinned the same way, without the target or the batch.
  if [ -n "${LINE_APP_VERSION:-}" ]; then
    [[ $LINE_APP_VERSION =~ ^[1-9][0-9]{0,8}$ ]] || fail "LINE_APP_VERSION is a usnm_ocr version_num"
    native_args+=(--app-version-num "$LINE_APP_VERSION")
  elif [ -n "${BUNDLE_APP_VERSION:-}" ] && [ -z "${RETRY_TARGET_HOST:-}${NATIVE_TARGET_HOST:-}" ]; then
    # A page alone from a plan that sends bundles goes to the same worker version as they do.
    [[ $BUNDLE_APP_VERSION =~ ^[1-9][0-9]{0,8}$ ]] || fail "BUNDLE_APP_VERSION is a usnm_ocr version_num"
    native_args+=(--page-app-version-num "$BUNDLE_APP_VERSION")
  fi
  if [ -n "${GIVE_UP_REFUSED:-}" ]; then
    [ "$GIVE_UP_REFUSED" = 1 ] && [ -z "${RETRY_TARGET_HOST:-}${NATIVE_TARGET_HOST:-}" ] ||
      fail "GIVE_UP_REFUSED is 1, for container jobs that go to any host"
    native_args+=(--give-up-refused)
  fi
  if [ -n "${LINE_TARGET_HOST:-}" ]; then
    [ -n "${LINE_APP_VERSION:-}" ] || fail "LINE_TARGET_HOST goes with LINE_APP_VERSION"
    [[ $LINE_TARGET_HOST =~ ^[1-9][0-9]*$ ]] || fail "LINE_TARGET_HOST must be positive"
    native_args+=(--target-host "$LINE_TARGET_HOST")
  fi
  # A controller-side retry's child (#1938) may be for one host its journal names. usnm-boinc
  # creates it targeted only when the trust list admits that host for the child's image, and
  # refuses a child whose journal names hosts when none is given.
  if [ -n "${RETRY_TARGET_HOST:-}" ]; then
    [ -z "${LINE_APP_VERSION:-}${LINE_TARGET_HOST:-}${NATIVE_TARGET_HOST:-}" ] ||
      fail "RETRY_TARGET_HOST takes no LINE_APP_VERSION, LINE_TARGET_HOST or NATIVE_TARGET_HOST"
    [[ $RETRY_TARGET_HOST =~ ^[1-9][0-9]{0,9}$ ]] || fail "RETRY_TARGET_HOST must be positive"
    [ -f "$SHARE_DIR/gold/trust.json" ] || fail "a targeted retry needs the trust list $SHARE_DIR/gold/trust.json"
    native_args+=(--target-host "$RETRY_TARGET_HOST" --trust "$SHARE_DIR/gold/trust.json")
  fi
  # A native unit (#1780) is always assigned to one host, and usnm-boinc creates it only when the
  # trust list admits that host for the job's scope and native digest.
  if [ -n "${NATIVE_TARGET_HOST:-}" ]; then
    [ -z "${LINE_APP_VERSION:-}${LINE_TARGET_HOST:-}" ] ||
      fail "a native unit takes no LINE_APP_VERSION or LINE_TARGET_HOST"
    [[ $NATIVE_TARGET_HOST =~ ^[1-9][0-9]{0,9}$ ]] || fail "NATIVE_TARGET_HOST must be positive"
    [ -f "$SHARE_DIR/gold/trust.json" ] || fail "a native unit needs the trust list $SHARE_DIR/gold/trust.json"
    # The native versions the feeder loads, as stock sched_shmem.cpp picks them (and
    # served_versions in batch_scheduler.py): not deprecated, and every one at or above the app's
    # min_version when it is set, otherwise only the highest of its platform and plan class.
    # usnm-boinc pins the unit to the newest of them that packages its build, so a directory a
    # failed publication left, a held version or an outranked one is never chosen.
    write_mycnf
    versions=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
      --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
      -e "SELECT COALESCE(GROUP_CONCAT(v.version_num ORDER BY v.version_num), '') FROM app_version v JOIN app a ON a.id = v.appid WHERE a.name = 'usnm_ocr_native' AND v.deprecated = 0 AND ((a.min_version > 0 AND v.version_num >= a.min_version) OR (a.min_version = 0 AND v.version_num = (SELECT MAX(w.version_num) FROM app_version w WHERE w.appid = v.appid AND w.platformid = v.platformid AND w.plan_class = v.plan_class AND w.deprecated = 0)))") ||
      fail "could not read the usnm_ocr_native versions"
    rm -f "$mycnf"
    [[ $versions =~ ^[1-9][0-9]{0,8}(,[1-9][0-9]{0,8})*$ ]] || fail "no loaded usnm_ocr_native version is registered"
    # In place of the arguments above. The retry stores go with it: a native retry's child (#1919)
    # revalidates its reservation under the lease, and a first attempt ignores them.
    native_args=(--app usnm_ocr_native --target-host "$NATIVE_TARGET_HOST" --trust "$SHARE_DIR/gold/trust.json"
      --native-versions "$versions" ${store_args[@]+"${store_args[@]}"})
  fi
  # A native unit and a targeted retry's child are never reissued, so their first error must fail
  # the workunit for good. Stock create_work refuses --max_error_results 0, so usnm-boinc creates
  # them with 1 and this sets the row to 0 (#1919); the unit is still unsent or just sent, so no
  # result has failed yet.
  # An exact-only job (#2600) gets no workunit: submit settles it and prints `exact-only <id>`,
  # and there is no row to edit. Nor is there for `refused <id>` (docs/boinc/server/job-gate.md).
  if [ -n "${NATIVE_TARGET_HOST:-}${RETRY_TARGET_HOST:-}" ]; then
    local submitted
    submitted=$(usnm-boinc submit --root "$HANDOFF_DIR" --project "$PROJ" --job "$JOB_ID" ${native_args[@]+"${native_args[@]}"}) || return $?
    [ -z "$submitted" ] || printf '%s\n' "$submitted"
    case "$submitted" in "exact-only $JOB_ID" | "refused $JOB_ID"*) return 0 ;; esac
    set_fail_for_good "usnm_$JOB_ID"
    return $?
  fi
  exec usnm-boinc submit --root "$HANDOFF_DIR" --project "$PROJ" --job "$JOB_ID" ${native_args[@]+"${native_args[@]}"}
}
# Sets max_error_results to 0 on workunit $1 so its first failed result fails it for good, and
# checks that one row now has it. Stock create_work cannot create a unit with 0 (#1919).
set_fail_for_good() {
  local wu=$1 rows
  [[ $wu =~ ^usnm_[0-9a-f]{64}$ ]] || fail "not a workunit name: $wu"
  write_mycnf
  rows=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
    --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
    -e "UPDATE workunit SET max_error_results=0 WHERE name='$wu'; SELECT COUNT(*) FROM workunit WHERE name='$wu' AND max_error_results=0") ||
    fail "workunit $wu was created but its max_error_results could not be set to 0; set it by hand before it can fail"
  rm -f "$mycnf"
  [ "$rows" = 1 ] || fail "workunit $wu was created but does not have max_error_results 0 (found $rows rows)"
}
# Fails unless usnm_ocr version $1 is live: with $2 "every", on every platform that has a live
# container version; with "any", on one of them at least, since else no computer could run the units. A
# computer whose platform lacks the version a trial is pinned to can get no usnm_ocr work at all
# while such units wait (docs/boinc/apps/trial-models.md#platforms). "Live" is what the feeder
# loads, as for the native versions in submit_ocr_job.
trial_platforms() {
  local num=$1 need=$2 rows missing
  [[ $num =~ ^[1-9][0-9]{0,8}$ ]] || fail "not a version number: $num"
  write_mycnf
  rows=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
    --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
    -e "SELECT MAX(v.version_num = $num), p.name FROM app_version v JOIN app a ON a.id = v.appid JOIN platform p ON p.id = v.platformid WHERE a.name = 'usnm_ocr' AND v.plan_class = 'docker' AND v.deprecated = 0 AND ((a.min_version > 0 AND v.version_num >= a.min_version) OR (a.min_version = 0 AND v.version_num = (SELECT MAX(w.version_num) FROM app_version w WHERE w.appid = v.appid AND w.platformid = v.platformid AND w.plan_class = v.plan_class AND w.deprecated = 0))) GROUP BY p.name ORDER BY p.name") ||
    fail "could not read the usnm_ocr versions"
  rm -f "$mycnf"
  grep -q '^1[[:space:]]' <<<"$rows" || fail "usnm_ocr version $num is live on no platform"
  [ "$need" = every ] || return 0
  missing=$(sed -n 's/^0[[:space:]]*//p' <<<"$rows" | paste -sd, -)
  [ -z "$missing" ] ||
    fail "usnm_ocr version $num is not live on $missing, whose computers could get no usnm_ocr work while these units wait: release it there, or send to one computer with TRIAL_TARGET_HOST"
}
case "$step" in
  assess-submit)
    assess_mode
    stamp="$(mktemp)"
    rc=0
    usnm-boinc assess submit --root "$ASSESS" --project "$PROJ" --mode "$ASSESS_MODE" \
      --max-units "${ASSESS_MAX:-500}" || rc=$?
    share_readable "$stamp" "$PROJ/download"
    rm -f "$stamp"
    exit "$rc" ;;
  trial-submit)
    [[ "${TRIAL_APP_VERSION_NUM:-}" =~ ^[1-9][0-9]{0,8}$ ]] || fail "TRIAL_APP_VERSION_NUM is a usnm_ocr version_num"
    limit_args=()
    for limit in TRIAL_MAX_GB:--max-trial-gb TRIAL_MIN_FREE_GB:--min-free-gb TRIAL_MAX_UNFINISHED:--max-unfinished; do
      name="${limit%%:*}"
      value="${!name:-}"
      [ -n "$value" ] || continue
      [[ "$value" =~ ^[0-9]{1,9}$ ]] || fail "$name must be a whole number"
      limit_args+=("${limit#*:}" "$value")
    done
    target_args=()
    if [ -n "${TRIAL_TARGET_HOST:-}" ]; then
      [[ "$TRIAL_TARGET_HOST" =~ ^[1-9][0-9]*$ ]] || fail "TRIAL_TARGET_HOST must be positive"
      target_args=(--target-host "$TRIAL_TARGET_HOST")
    fi
    case "${TRIAL_ALLOW_MISSING_PLATFORMS:-0}" in
      0) need=every ;;
      1) need=any
         [ -z "${TRIAL_TARGET_HOST:-}" ] || fail "TRIAL_ALLOW_MISSING_PLATFORMS takes no TRIAL_TARGET_HOST" ;;
      *) fail "TRIAL_ALLOW_MISSING_PLATFORMS must be 0 or 1" ;;
    esac
    # Units for one computer are offered to no other, so the other platforms don't matter.
    [ -z "${TRIAL_TARGET_HOST:-}" ] || need=any
    trial_platforms "$TRIAL_APP_VERSION_NUM" "$need"
    stamp="$(mktemp)"
    rc=0
    usnm-boinc trial submit --root "$TRIAL" --project "$PROJ" \
      --scans "${TRIAL_SCANS:-${USNM_KEPT_SCANS:-/project/handoff-scans}}" \
      --app-version-num "$TRIAL_APP_VERSION_NUM" --max-units "${TRIAL_MAX:-24}" \
      --priority "${TRIAL_PRIORITY:-0}" ${limit_args[@]+"${limit_args[@]}"} \
      ${target_args[@]+"${target_args[@]}"} || rc=$?
    share_readable "$stamp" "$PROJ/download" "$PROJ/templates"
    rm -f "$stamp" "$PROJ/html/cache/f2/server_status.php_job_status" 2>/dev/null || true
    exit "$rc" ;;
  surya-submit)
    stamp="$(mktemp)"
    rc=0
    target_args=()
    if [ -n "${SURYA_TARGET_HOST:-}" ]; then
      [[ "$SURYA_TARGET_HOST" =~ ^[1-9][0-9]*$ ]] || fail "SURYA_TARGET_HOST must be positive"
      target_args=(--target-host "$SURYA_TARGET_HOST")
      case "${SURYA_GPU_PROBE:-0}" in
        0) ;;
        1) target_args+=(--gpu-probe) ;;
        *) fail "SURYA_GPU_PROBE must be 0 or 1" ;;
      esac
    elif [ "${SURYA_GPU_PROBE:-0}" != 0 ]; then
      fail "SURYA_GPU_PROBE requires SURYA_TARGET_HOST"
    fi
    usnm-boinc surya submit --root "$SURYA" --project "$PROJ" --max-units "${SURYA_MAX:-20}" ${target_args[@]+"${target_args[@]}"} || rc=$?
    share_readable "$stamp" "$PROJ/download" "$PROJ/templates"
    # The status page caches its counts for a minute; the controller's next tick reads the
    # queue these units joined (as quality-submit and qwen-submit do).
    rm -f "$stamp" "$PROJ/html/cache/f2/server_status.php_job_status" 2>/dev/null || true
    exit "$rc" ;;
  quality-submit)
    stamp="$(mktemp)"
    rc=0
    usnm-boinc quality submit --root "$QUALITY" --project "$PROJ" --max-units "${QUALITY_MAX:-500}" || rc=$?
    share_readable "$stamp" "$PROJ/download" "$PROJ/templates"
    rm -f "$stamp" "$PROJ/html/cache/f2/server_status.php_job_status" 2>/dev/null || true
    exit "$rc" ;;
  qwen-submit)
    submit_args=()
    case "${QWEN_MODELS_PRECHECKED:-0}" in
      0) ;;
      1) submit_args+=(--models-prechecked) ;;
      *) fail "QWEN_MODELS_PRECHECKED must be 0 or 1" ;;
    esac
    case "${QWEN_BEFORE_OPENING:-0}" in
      0) ;;
      1) submit_args+=(--before-opening) ;;
      *) fail "QWEN_BEFORE_OPENING must be 0 or 1" ;;
    esac
    case "${QWEN_LARGE_UNITS:-0}" in
      0) ;;
      1) submit_args+=(--large-units) ;;
      *) fail "QWEN_LARGE_UNITS must be 0 or 1" ;;
    esac
    stamp="$(mktemp)"
    rc=0
    usnm-boinc qwen submit --root "$QWEN" --project "$PROJ" --target "${QWEN_TARGET:-container}" \
      --max-units "${QWEN_MAX:-20}" ${submit_args[@]+"${submit_args[@]}"} || rc=$?
    # Not the download tree: a unit's files, the models and new directories there are readable by
    # everybody before their names are visible, as for submit below. Walking it held the step
    # lock for longer the more was queued.
    share_readable "$stamp" "$PROJ/templates"
    rm -f "$stamp" "$PROJ/html/cache/f2/server_status.php_job_status" 2>/dev/null || true
    exit "$rc" ;;
  gold-collect)
    write_mycnf
    usnm-boinc gold collect --root "$GOLD" --project "$PROJ" \
      --spool "${GOLD_SPOOL:?set GOLD_SPOOL}" --out "$GOLD/out" \
      --mysql-defaults-file "$mycnf" --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem \
      --database "$DB_NAME" --language "${GOLD_LANGUAGE:?set GOLD_LANGUAGE to the calibrated source language}" \
      --profile "${GOLD_PROFILE:?set GOLD_PROFILE to the calibrated model profile}"
    exit 0 ;;
  gold-submit)
    stamp="$(mktemp)"
    rc=0
    target_args=()
    if [ -n "${GOLD_TARGET_HOST:-}" ]; then
      [[ "$GOLD_TARGET_HOST" =~ ^[1-9][0-9]*$ ]] || fail "GOLD_TARGET_HOST must be positive"
      target_args=(--target-host "$GOLD_TARGET_HOST")
    fi
    # Gold for the line worker (#1621): pinned to a docker_lines usnm_gold version, batch 1621,
    # so its results are in results/1621 (GOLD_SPOOL for gold-collect).
    if [ -n "${GOLD_DOCKER_LINES_VERSION:-}" ]; then
      [[ "$GOLD_DOCKER_LINES_VERSION" =~ ^[1-9][0-9]{0,8}$ ]] || fail "GOLD_DOCKER_LINES_VERSION is a docker_lines usnm_gold version_num"
      target_args+=(--docker-lines-version "$GOLD_DOCKER_LINES_VERSION")
    fi
    usnm-boinc gold submit --root "$GOLD" --project "$PROJ" \
      --engine-image "${GOLD_ENGINE_IMAGE:?set GOLD_ENGINE_IMAGE}" \
      --engine-base "${GOLD_ENGINE_BASE:?set GOLD_ENGINE_BASE}" \
      --engine-version "${GOLD_ENGINE_VERSION:-5.5.0}" --units "${GOLD_UNITS:-20}" \
      ${target_args[@]+"${target_args[@]}"} || rc=$?
    share_readable "$stamp" "$PROJ/download" "$PROJ/templates" "$PROJ/gold"
    rm -f "$stamp"
    exit "$rc" ;;
  native-spot)
    # Native spot checks (#1863, docs/boinc/apps/native-ocr.md): the controller names the pages
    # and the peers; usnm-boinc checks every peer against the trust list and the build list.
    [[ "${BATCH_NONCE:-}" =~ ^[0-9a-f]{32}$ ]] || fail "BATCH_NONCE must be 32 hex"
    item='[0-9a-f]{64}=[1-9][0-9]{0,9}:[1-9][0-9]{0,9}:[0-9a-f]{64}'
    [[ "${NATIVE_SPOT_SUBMIT:-}" =~ ^($item(,$item){0,99})?$ ]] || fail "NATIVE_SPOT_SUBMIT is up to 100 <job>=<source>:<target>:<image hex>"
    # A third reading's check ends in the host of the page's first replay.
    check="$item:$PROJ/results/[A-Za-z0-9_./-]+(:[1-9][0-9]{0,9})?"
    [[ "${NATIVE_SPOT_CHECK:-}" =~ ^($check(,$check){0,99})?$ ]] && [[ "${NATIVE_SPOT_CHECK:-}" != *..* ]] ||
      fail "NATIVE_SPOT_CHECK is up to 100 <job>=<source>:<target>:<image hex>:<spool under $PROJ/results>[:<first host>]"
    [ -n "${NATIVE_SPOT_SUBMIT:-}${NATIVE_SPOT_CHECK:-}" ] || fail "set NATIVE_SPOT_SUBMIT or NATIVE_SPOT_CHECK"
    [ -f "$SHARE_DIR/gold/trust.json" ] || fail "native spot checks need the trust list $SHARE_DIR/gold/trust.json"
    validate_handoff_location
    write_mycnf
    # The native versions the feeder loads, as for a native unit in submit-remote.
    versions=$(mysql --defaults-extra-file="$mycnf" --ssl --ssl-verify-server-cert \
      --ssl-ca=/usr/local/share/usnm/mysql-ca.pem --batch --skip-column-names "$DB_NAME" \
      -e "SELECT COALESCE(GROUP_CONCAT(v.version_num ORDER BY v.version_num), '') FROM app_version v JOIN app a ON a.id = v.appid WHERE a.name = 'usnm_ocr_native' AND v.deprecated = 0 AND ((a.min_version > 0 AND v.version_num >= a.min_version) OR (a.min_version = 0 AND v.version_num = (SELECT MAX(w.version_num) FROM app_version w WHERE w.appid = v.appid AND w.platformid = v.platformid AND w.plan_class = v.plan_class AND w.deprecated = 0)))") ||
      fail "could not read the usnm_ocr_native versions"
    out=$(report_dir)
    mkdir -p "$out"
    stamp="$(mktemp)"
    rc=0
    usnm-boinc host-trust native-spot --root "$SHARE_DIR/host-trust" --project "$PROJ" \
      --jobs-root "$HANDOFF_DIR" --trust "$SHARE_DIR/gold/trust.json" --spool "$PROJ/results/0" \
      --mysql-defaults "$mycnf" --mysql-ca /usr/local/share/usnm/mysql-ca.pem --database "$DB_NAME" \
      --native-versions "$versions" --submit "${NATIVE_SPOT_SUBMIT:-}" --check "${NATIVE_SPOT_CHECK:-}" \
      --out "$out/native-spot.json" --nonce "$BATCH_NONCE" --execute || rc=$?
    share_readable "$stamp" "$PROJ/download"
    rm -f "$stamp"
    [ "$rc" -eq 0 ] || exit "$rc"
    usnm-boinc handoff put --from "$out" --to-url "$HANDOFF_URL" --prefix "$(report_prefix)"
    exit 0 ;;
  container-spot)
    # Container spot checks (#1934, docs/boinc/server/batch-scheduler.md): the controller names
    # the pages and the replays to compare; usnm-boinc finds each page's host and the peer, and
    # checks both against the trust list.
    [[ "${BATCH_NONCE:-}" =~ ^[0-9a-f]{32}$ ]] || fail "BATCH_NONCE must be 32 hex"
    job='[0-9a-f]{64}'
    [[ "${CONTAINER_SPOT_SUBMIT:-}" =~ ^($job(,$job){0,99})?$ ]] || fail "CONTAINER_SPOT_SUBMIT is up to 100 job ids"
    check="$job=[1-9][0-9]{0,9}:[1-9][0-9]{0,9}:$PROJ/results/[A-Za-z0-9_./-]+"
    [[ "${CONTAINER_SPOT_CHECK:-}" =~ ^($check(,$check){0,99})?$ ]] && [[ "${CONTAINER_SPOT_CHECK:-}" != *..* ]] ||
      fail "CONTAINER_SPOT_CHECK is up to 100 <job>=<source>:<target>:<spool under $PROJ/results>"
    host='[1-9][0-9]{0,9}'
    # The count is checked apart from the pattern: macOS regex caps a repeat at 255.
    active=${CONTAINER_SPOT_ACTIVE:-0}
    no_commas=${active//,/}
    [[ $active =~ ^($host(,$host)*|0)$ ]] && [ "$((${#active} - ${#no_commas}))" -le 999 ] ||
      fail "CONTAINER_SPOT_ACTIVE is up to 1000 host ids"
    [[ "${CONTAINER_SPOT_BUDGET_SECS:-60}" =~ ^[1-9][0-9]{0,2}$ ]] && [ "${CONTAINER_SPOT_BUDGET_SECS:-60}" -le 600 ] ||
      fail "CONTAINER_SPOT_BUDGET_SECS is 1 to 600"
    [ -n "${CONTAINER_SPOT_SUBMIT:-}${CONTAINER_SPOT_CHECK:-}" ] || fail "set CONTAINER_SPOT_SUBMIT or CONTAINER_SPOT_CHECK"
    [ -f "$SHARE_DIR/gold/trust.json" ] || fail "container spot checks need the trust list $SHARE_DIR/gold/trust.json"
    validate_handoff_location
    write_mycnf
    out=$(report_dir)
    mkdir -p "$out"
    stamp="$(mktemp)"
    rc=0
    active_args=()
    [ -z "${CONTAINER_SPOT_ACTIVE:-}" ] || active_args=(--active "$CONTAINER_SPOT_ACTIVE")
    usnm-boinc host-trust container-spot --root "$SHARE_DIR/host-trust" --project "$PROJ" \
      --jobs-root "$HANDOFF_DIR" --trust "$SHARE_DIR/gold/trust.json" --spool "$PROJ/results/0" \
      --mysql-defaults "$mycnf" --mysql-ca /usr/local/share/usnm/mysql-ca.pem --database "$DB_NAME" \
      --submit "${CONTAINER_SPOT_SUBMIT:-}" --check "${CONTAINER_SPOT_CHECK:-}" \
      ${active_args[@]+"${active_args[@]}"} --budget-secs "${CONTAINER_SPOT_BUDGET_SECS:-60}" \
      --out "$out/container-spot.json" --nonce "$BATCH_NONCE" --execute || rc=$?
    share_readable "$stamp" "$PROJ/download"
    rm -f "$stamp"
    [ "$rc" -eq 0 ] || exit "$rc"
    usnm-boinc handoff put --from "$out" --to-url "$HANDOFF_URL" --prefix "$(report_prefix)"
    exit 0 ;;
  gold-onboard | gold-promote)
    # gold-onboard: one bounded host-trust onboard pass, a targeted gold unit for each untrusted
    # host without one outstanding, including hosts whose last unit failed
    # (docs/notes/2026-10-16-boinc-host-trust-followups.md). It skips hosts the scheduler can't
    # send any version of the gold app to, by platform, plan class and the scheduler's reviewed
    # engine bindings (#1418). gold-promote: collect those units
    # and admit the hosts whose complete native evidence passes the scope's existing
    # calibration in gold/trust.json (#901); it adds hosts only and never sets a threshold.
    # GOLD_MAX_HOSTS=0 (#1780) is a native cleanup-only pass, for a controller whose gold cap is
    # full: gold-onboard issues nothing and only retires unreachable and superseded-build units.
    if [ "${GOLD_MAX_HOSTS:-}" = 0 ]; then
      [ "$step" = gold-onboard ] && [ "${GOLD_NATIVE:-}" = 1 ] || fail "GOLD_MAX_HOSTS=0 is for a GOLD_NATIVE=1 gold-onboard"
    else
      [[ "${GOLD_MAX_HOSTS:-10}" =~ ^[1-9][0-9]?$|^100$ ]] || fail "GOLD_MAX_HOSTS must be 1 to 100"
    fi
    # A native campaign (docs/boinc/apps/native-ocr.md) names its hosts. Not settable over the
    # controller's ssh: a person chooses them.
    [[ "${GOLD_NATIVE_HOSTS:-}" =~ ^([1-9][0-9]*(,[1-9][0-9]*)*)?$ ]] || fail "GOLD_NATIVE_HOSTS must be a comma-separated list of host ids"
    # GOLD_NATIVE=1 (#1780), which a native plan's controller sets: a native campaign for every
    # host BOINC saw lately that a live usnm_gold_native version of this build could be sent to
    # and that isn't trusted for it. It names no host; trust stays the gate (gold-promote).
    [[ "${GOLD_NATIVE:-}" =~ ^1?$ ]] || fail "GOLD_NATIVE is 1 or unset"
    [ -z "${GOLD_NATIVE:-}" ] || [ -z "${GOLD_NATIVE_HOSTS:-}" ] || fail "GOLD_NATIVE takes no GOLD_NATIVE_HOSTS"
    write_mycnf
    controller="$SECRETS/host-trust.json"
    trap 'rm -f "$mycnf" "$SECRETS/db-runtime" "$controller"' EXIT
    (umask 077; jq -n --arg root "$SHARE_DIR/host-trust" --arg project "$PROJ" \
      --arg jobs "$HANDOFF_DIR" --arg mycnf "$mycnf" --arg ca /usr/local/share/usnm/mysql-ca.pem \
      --arg db "$DB_NAME" --arg trust "$SHARE_DIR/gold/trust.json" --arg prepared "$GOLD" \
      --arg language "${GOLD_LANGUAGE:?set GOLD_LANGUAGE to the calibrated source language}" \
      --arg profile "${GOLD_PROFILE:?set GOLD_PROFILE to the calibrated model profile}" \
      --arg image "${GOLD_ENGINE_IMAGE:?set GOLD_ENGINE_IMAGE}" \
      --arg base "${GOLD_ENGINE_BASE:?set GOLD_ENGINE_BASE}" \
      --arg version "${GOLD_ENGINE_VERSION:-5.5.0}" --argjson max "${GOLD_MAX_HOSTS:-10}" \
      --argjson native "[${GOLD_NATIVE_HOSTS:-}]" --argjson native_auto "$([ "${GOLD_NATIVE:-}" = 1 ] && echo true || echo false)" \
      --arg platforms /usr/local/lib/usnm-boinc/gold-engine-platforms.json \
      '{root:$root, project:$project, jobs_root:$jobs, mysql_defaults:$mycnf, mysql_ca:$ca,
        database:$db, trust:$trust, prepared:$prepared,
        scope:{language:$language, profile:$profile, psm:3, dpi:300},
        engine:{base:$base, dpi:300, image:$image, psm:3, timeout_secs:300, version:$version},
        native_hosts:$native, native_auto:$native_auto, engine_platforms:$platforms, max_hosts:$max, max_spots:1,
        sample_every:1}' > "$controller")
    if [ "$step" = gold-promote ]; then
      # The gold units' batch is 0, so their canonical results are in results/0. Not exec:
      # the trap removes the database credentials afterwards.
      rc=0
      usnm-boinc host-trust promote --config "$controller" --spool "$PROJ/results/0" --execute || rc=$?
      exit "$rc"
    fi
    stamp="$(mktemp)"
    rc=0
    issued=$(usnm-boinc host-trust onboard --config "$controller" --execute) || rc=$?
    printf '%s\n' "$issued"
    # The walk finds every file newer than the stamp under the whole download tree, which took
    # ~11 minutes over NFS on 10 Nov. A pass that issued no unit (it prints the hosts it issued
    # to: []) wrote nothing there to share.
    if [ "$rc" -ne 0 ] || [ "$issued" != "[]" ]; then
      share_readable "$stamp" "$PROJ/download" "$PROJ/templates" "$PROJ/gold"
    fi
    rm -f "$stamp"
    exit "$rc" ;;
  register-apps)
    # BOINC's tools/xadd looks up each <platform> and <app> of project.xml by name: it inserts
    # the ones the database lacks, updates a changed user_friendly_name or min_version, and
    # leaves the rest; it never deletes. So a rerun changes nothing (BOINC 22bbebe, tools/xadd).
    # xadd gives a new app weight 1, so register-apps.php then sets the weight project.xml
    # declares on each app with no app version yet, and leaves the others' weights alone.
    cp "$TEMPLATES/project.xml" "$PROJ/project.xml"
    cd "$PROJ"
    exec php "$TEMPLATES/register-apps.php" ;;
  submit-remote)
    # The page comes from the hand-off container, which the scan fetcher filled; never from
    # LoC. Submission then runs as for submit, which checks the page again.
    state=$(usnm-boinc handoff pull --from-url "$HANDOFF_URL" --root "$HANDOFF_DIR" --job "$JOB_ID" ${scan_args[@]+"${scan_args[@]}"})
    if [ "$state" != reserved ]; then
      log "job $JOB_ID is already $state on the server; nothing submitted"
      exit 0
    fi
    submit_ocr_job ;;
  submit)
    # Submission publishes readable download inputs before create_work. The
    # hand-off journal stays private; no permission repair happens afterwards.
    submit_ocr_job ;;
  reconcile)
    case "${BRIDGE_FOUND:-}" in present|absent) ;; *) fail "BRIDGE_FOUND must be present or absent" ;; esac
    exec usnm-boinc reconcile --root "$HANDOFF_DIR" --job "$JOB_ID" --found "$BRIDGE_FOUND" ;;
  *) fail "BRIDGE_STEP must be submit, submit-remote, spool-out, reconcile, register-apps, work-volume, host-eligibility, app-version-outcomes, assess-stage, assess-submit, assess-collect, trial-submit, trial-collect, surya-stage, surya-stage-crops, surya-stage-gold, surya-submit, surya-collect, surya-gold-hyp, surya-summary, quality-stage, quality-submit, quality-collect, quality-summary, qwen-stage, qwen-models, qwen-submit, qwen-summary, qwen-benchmark-prepare, qwen-benchmark-stage, qwen-benchmark-collect, gold-prepare, gold-submit, gold-onboard, gold-promote, gold-collect, gold-trust, gold-bundle, gold-mirror-loc, native-spot, container-spot, gate, recall or settle-absent" ;;
esac
