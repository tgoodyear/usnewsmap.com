# BOINC server on-prem

The BOINC server, its database and the bridge steps moved from Azure Container Apps to an on-prem
container host on 21 October 2026 (#942, part of #917), and the hand-off steps followed when the Azure hand-off job was retired on 6 November 2026 (#308). This page covers what runs there and the cutover order.
The scripts are in `boinc/scripts/onprem/`, and the step runner is `boinc/scripts/onprem-step.sh`.

## Reviewed resumable release pipeline (#551)

`bootstrap_pipeline.py --onprem-host HOST --onprem-ct CT` selects the local Podman
lifecycle; omitting these arguments retains the Azure-only lifecycle. It never uses the
environment's historical Azure image pins as on-prem deployment or signing identities.
This is an **operator-invoked release**, not permission to run it: a production run
needs the maintainer's approval, goes through the session that owns production and must not
overlap another production step. Code review/CI do not authorize a live restart, signing, dispatch or acceptance.

Prerequisites: the existing on-prem MySQL/project setup, configured `server.env` and
`bridge.env`, server unit, Podman, Python 3 and installed `usnm-boinc-step`; root SSH to
the Proxmox host/CT; an already unlocked reachable isolated signing host; GitHub workflow
and reviewed-PR permissions; and independent, dedicated existing-client acceptance inputs
from #548. The pipeline does not install a runtime, initialize/reset a database, unlock a
key, copy private keys, or change topology. A missing prerequisite fails explicitly.

Place the operator configuration and #548 existing-client configuration below ignored
`target/` in a clean checkout of reviewed main. Container configuration:

```json
{
  "env": "dev",
  "app": "usnm_ocr",
  "version": "1.0",
  "platform": "x86_64-pc-linux-gnu",
  "plan_class": "docker",
  "signing_host": "signing.example",
  "acceptance_config": "existing-client.json"
}
```

A `usnm_ocr` release signs with `--hold` by default (#1687): the version is published deprecated, so release it with `app-version-hold.php --action release` ([app-release.md](../apps/app-release.md#held-versions)) before the acceptance phase, which needs it sent. `"release_mode": "outrank-pinned"`, the one optional field, publishes it live instead; it is accepted only for `usnm_ocr` and `usnm_gold`.

For a native Linux x86_64 release, add `"kind": "native"`, `"binary": "worker"`,
`"binary_sha256": "<64 lowercase hex>"`, and `"binary_source": "<40 hex source commit>"`.
Supported native identities are `usnm_quality` with empty `plan_class`, or `usnm_qwen`
with `mt`, `nvidia_cuda_2b`, `nvidia_cuda_8b`, `intel_vulkan_8b`,
`nvidia_vulkan_8b`, `nvidia_vulkan_6gb_8b`, `nvidia_vulkan_2b`, or `amd_vulkan_8b`. Supply an already built binary; additional
platforms are not claimed. A native release reviews the
binary checksum/source instead of dispatching a container worker workflow. Native
auxiliary payloads use `"extra_files": {"llama-server": {"path": "llama-server",
"sha256": "<64 hex>", "source_commit": "<40 hex>"}}`; every payload checksum/source
is included in the reviewed manifest and checked before signing. Existing native
plan-specific required-file checks still apply. Container
support remains OCR `docker` and Qwen `docker_mt_2b` / `docker_nvidia_cuda_8b`; do not
select a deprecated production plan just to exercise the lifecycle.

Offline parser check (no SSH, builds, signing, installation or publication):

```sh
python3 boinc/scripts/bootstrap_pipeline.py --config target/release/config.json \
  --state-dir target/release/state --onprem-host <onprem-host> --onprem-ct <onprem-ct> --dry-run
```

Only in a separately authorized serialized window, invoke/resume the same command:

```sh
python3 boinc/scripts/bootstrap_pipeline.py --config target/release/config.json \
  --state-dir target/release/state --onprem-host <onprem-host> --onprem-ct <onprem-ct> \
  --authorize-runtime-install
```

The explicit install flag authorizes installation of the **reviewed** `SERVER_IMAGE`
pin and a server-unit restart. The runner shares the installed bridge runner's exclusive
lock. Existing runtime prerequisites are read first; base/server/bridge-bin/bridge are
built locally from an archived reviewed source, using the existing Containerfiles.
Like the installed step runner, these online builds use the CT's host network; they
do not require `/dev/net/tun` or an additional nested network stack inside an LXC.
This does not change the separate, network-disabled signing operation.
Each local image's immutable ID and source label is read back. Partial builds retain
private per-stage image-ID receipts on the CT and reuse only source-verified IDs.
An independent per-operation supervisor inherits that lock and passes it to child
commands, so a lost SSH/helper cannot release exclusion while an operation continues.
Installation waits for the expected container to be running. A submitted systemd job
must finish before the supervisor releases its lock; if systemd cannot confirm this,
exclusion remains held for operator reconciliation rather than permitting overlap.
The rollback receipt and replacement env pin are file- and directory-fsynced before
restart submission; a failed artifact/source check cannot modify the privileged config.
The staging directory in the container is removed when the run completes. See
[bootstrap-pipeline.md](bootstrap-pipeline.md#on-prem-staging-directory-publication-retry-and-the-builds-lock-2470)
for that, for a publication blocked at the step lock, and for the lock the build holds.

**The cohort controller's pin (#551).** The Qwen cohort controller stops its window when
`config.xml` no longer matches `CONFIG_SHA256` in `/etc/usnm-boinc/qwen-cohort-auto.env`
([boinc-intel-gpu.md](../apps/intel-gpu.md)). The restart renders `config.xml` again, and
the container's host name in it can change. Installation reads the file before and after
the restart, under the step lock that the controller and the window renewer also take, so
neither runs in between. The share keeps the previous container's file until the entrypoint
has rendered it again, so the second read waits, for 3 minutes at most, until `supervisord`
has replaced the entrypoint. Installation moves the pin only when both of these hold:

- the pin named the file as it was before the restart;
- the two files differ only in the host name, in `<host>` and in the log directory named
  after it.

The previous env file is kept as `qwen-cohort-auto.env.pre-repin`. The pin of
`usnm-qwen-window-renew` covers `CONFIG_SHA256`, so it moves too, if it named the settings
as they were. Any other difference leaves both pins alone. The controller then stops its
window, as before, until someone has read the difference and pinned the new hash by hand.

systemd reads the controller's env file when it starts the unit, before `flock` runs. A
start that read the old pin just before the rewrite would otherwise run with it once the
lock is free. So after the rewrite the installer keeps the lock until
`usnm-qwen-cohort-auto.service` is no longer `activating`, for 1 minute at most. Such a
start finds the lock held and exits 75.

The pipeline's state and its final result carry the outcome as `cohort_pin`:

| `cohort_pin`                | Meaning                                                                                                                                           |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `absent`                    | The server has no controller env file.                                                                                                            |
| `unchanged`                 | The pin named the file, and the restart rendered the same file.                                                                                   |
| `updated`                   | Only the host name differed, and the pin moved.                                                                                                   |
| `updated-renew-pin-left`    | The pin moved, but the renewer's pin could not be written. Pin the settings by hand.                                                              |
| `updated-controller-unseen` | The pin moved, but the controller's unit was not seen idle before the lock was released. A start that read the old pin can still stop the window. |
| `left-pin-mismatch`         | The env file did not have exactly one `CONFIG_SHA256` line naming the file as it was.                                                             |
| `left-config-differs`       | The file changed beyond the host name, or one of the two files does not name its host once in `<host>` and once in the log directory.             |
| `left-unread`               | `config.xml` could not be read before the restart, the server was not seen serving after it, or a file could not be read.                         |
| `left-write-failed`         | The env file could not be rewritten.                                                                                                              |
| `unknown`                   | The installer reported none of these, as an installer from an older source commit does.                                                           |

For every value after `updated`, the pipeline prints one line and goes on to the `sign`
phase. The hand re-pin is in boinc-intel-gpu.md. A runtime phase that was interrupted and
retried reads the file only at the retry, so it reports `left-pin-mismatch` when the first
attempt's restart had already changed the file.

Two independent review checkpoints remain mandatory:

1. A version-1 manifest at
   `boinc/infra/boinc/releases/ENV-onprem-APP-PLAN.json` (`default` for an empty
   plan) records target host/CT, environment, exact release, source commit, local
   `base`/`bin`/`server`/`bridge` IDs, and the public worker digest with successful
   run/attempt/model/source receipt provenance (or native checksum/source).
   Only this manifest may change. The pipeline opens a PR and stops. A maintainer
   must review and merge it with successful CI and no unresolved findings.
   The pipeline never approves or merges its own candidate.
2. After reviewing the first manifest, installation writes `images.bridge` (the bridge
   contains both server and bridge tools) into `/etc/usnm-boinc/server.env`, preserving
   other host settings and a private old-pin rollback receipt. Both the server unit
   and installed step runner consume that file. The running image is checked, not
   just a tag. Signing transfers only this public image to the isolated signing host;
   no Azure pull/pin fallback is allowed. `boinc-app-release.sh --prepare-only
--onprem-manifest PATH --artifact-receipt FILE` emits a versioned signed local
   appver-ID receipt. Its source and runtime must match the candidate.
   A second manifest-only PR adds `images.appver` and `signing_source`.
   Publication waits for its reviewed merge and successful CI too.

Publication uses the installed `usnm-boinc-step --target publish --step publish
--image sha256:...`, never a moving tag. Runtime/env/source identities are rechecked
before publication and acceptance. The pipeline binds #1246's root-local acceptance
transport to the reviewed running bridge ID and the staged reviewed adapter source;
the operator's existing-client command and expected outputs are retained. The final
durable #548 receipt must prove canonical acceptance **and cleanup**, and is checksummed
on subsequent resumes. Fake tests are not live #548/#551 closure evidence.

Exit 3 means a workflow/review checkpoint is pending; rerun the identical command
after it completes. Exit 3 also means another step held the production step lock when
a build, installation or verification was due to start. Nothing ran, so rerun the
identical command later. Publication waits up to five minutes for that lock
(`USNM_BOINC_STEP_LOCK_WAIT_SECS=300`), because the verification before it has just
released the lock and queued steps take it first. If the lock is still held,
publication fails like any other phase. Interrupted/failed phases persist an ambiguous intent and require
operator reconciliation followed by `--approve-retry PHASE`. Completed phases never
repeat automatically. A crash after `server.env` replacement can be reconciled by the
runtime retry, which restarts and reads back the already-reviewed pin. There is no
automatic rollback, key unlock or destructive recovery. Do not delete state to evade
an ambiguous publication or acceptance reservation.
Finish or drop a run that was started before release manifests stopped naming their
`host` and `ct` with the checkout it was started from: the two formats don't mix, and
each refuses the other's manifest.
Native binary/auxiliary inputs are rehashed after copying into private staging;
only those verified copies are transferred for signing and appver construction.

## Deliberate terminal OCR retry (#1159)

`usnm-boinc retry` prepares **one explicitly reviewed single-page retry**, not an
automatic recovery loop. Attempt 0 keeps its existing v1 JSON and job/workunit ID.
Retry contract v2 binds a new attempt to its parent ID. Never edit an old request,
signed app version, journal, assimilator marker or accepted result to force a replay.

Before activation, deploy the reviewed reader to **every** strict journal consumer
(controller, server, bridge, native sync and seeder), and sign/install a matching `usnm_ocr` worker
supporting contract v2. Old workers reject v2; a new CLI alone is insufficient.
Record the supporting BOINC worker's full released image digest (not its separate
Tesseract base image digest) and
BOINC app version number. Existing trust, routing, source budgets and validation
still apply. Do not retry a bundle or bypass its reconciliation.
Submission verifies its registered Dockerfile signature, requires an unambiguous
active app/version/platform/plan mapping, and compares the signed Dockerfile's
immutable worker `FROM` digest against `Job.engine.image`. No Podman socket or
host image store is required. Missing registration or signature proof refuses
submission before its uncertain state.

After confirming BOINC's actual terminal disposition and that native sync has
settled the exact previous native row as a permanent failure:

```sh
usnm-boinc retry --root /private/jobs --spool /private/assimilated \
  --job PARENT_JOB_ID --expected-error-mask 2 \
  --image sha256:SUPPORTING_WORKER_DIGEST --app-version-num SUPPORTING_APP_VERSION \
  --reviewed-reason 'Reviewed terminal 0x2; supporting worker release recorded' \
  --handoff-url /private/handoff \
  --state-file /private/state.json \
  --curated-url /private/curated --reference-url /private/reference
```

A page that ran out of time on every host fails again with the same deadline:
add `--timeout-secs <1 to 3600>` to give the child a longer one (`engine.timeout_secs`,
part of its identity). The parent keeps its own. Without it the child keeps the
parent's, and a resumed retry must give the same value.

Use `--expected-no-output-files` instead of `--expected-error-mask` only for an
actual `_no_output_files` marker. Unknown and zero masks are refused, not treated
as missing output. An error mask is decimal on the CLI (`2` reviews `0x2`).
Accepted/canonical/partial output, changed terminal proof, nonterminal work and a
newer native reservation all require reconciliation, not retry.
Historical imports always veto retry, even if a later dead letter became the
latest outcome. Legacy journals without terminal proof require collection of
the unchanged actual marker; a later collect cannot overwrite the first proof.
The permanent outcome must carry the exact parent message digest; historical
unbound outcomes cannot authorize retry. For queue-fed parents, the exact handoff
claim must be conclusively `dead_lettered`, not lease-lost or still outstanding.

The command prints the new child ID and reserves it without submission. It
preserves the original scan, failed journal and request-day quota attribution.
An identical invocation resumes its durable prepared/reserved child; it never
creates another workunit for that parent. Submit that child through the existing
single-page `submit` path, which pins `--app_version_num` from the retry journal.
Pass `--curated-url` and exactly one of `--state-file` or `--cosmos` again on
submission. For both `submit` and `submit-remote`, the on-prem bridge forwards
host-owned `COSMOS_ENDPOINT` and `CURATED_URL` from `bridge.env`; configure its
existing identity with the native lock/ledger permissions before activation.
An operator running the step as root on the host may pass the two with `--var`
instead. When the curated store is the local one (`/lake-state/curated`), the
step mounts it read-only for `submit` and `submit-remote`; without the mount the
ledger reads as empty and the submission stops with `retry submission no longer
owns the exact outstanding reservation`, before any workunit is created.
`RETRY_BATCH=1` with `JOB_IDS` and the two stores submits up to 100 reserved children in one
process, and takes no units, version, target-host or `GIVE_UP_REFUSED` setting. It takes the lease and reads the
ledger once for all of them, checks each job's worker, refuses a first attempt, and stops at the
first failure.
Submission holds the native lease while revalidating the exact outstanding
child, verifying the signed worker, and crossing the write-ahead/create-work
boundary. A replaced or settled child is refused without submission.
Uncertain submission still requires authoritative BOINC lookup and explicit
`reconcile`; never delete its journal and repeat. A retry of a failed child needs
a fresh terminal review naming that child.
Preparation validates settlement under the native lease before persisting the
child timestamp, scan and journal, then writes its reservation. An unreserved
prepared child may refresh its timestamp after later settlement; a reserved
replay must still match the exact outstanding native row. The controller retains
the parent/child chain but never automatically exports or submits manual retries.

If that child fails, the existing handoff `claim dead-letter` step publishes the
child's terminal mask and new message timestamp without touching the old claim.
Its private durable payload/sent receipt makes a completed repeat a no-op; lost
send acknowledgement retains at-least-once delivery. Native sync fences duplicate
old-attempt events from subsequent retries.

First acceptance is one reviewed failed-page canary: preserve its original real
mask through collect/journal/dead letter, verify the one new workunit and supporting
app version, collect/import via ordinary validation, verify native settlement,
and record all identities. Code tests or a merged PR do not prove this live gate.

### A native page that is too slow (#1919)

A `usnm_ocr_native` page whose workunit failed is retried as a native unit on the same build. Any client error fails the workunit for good (`max_error_results` 0). Only a CPU-limit failure (`exit_status` 117, `too slow: SIGXCPU at timeout_secs N` in the task's stderr) gets a larger deadline; read the cause from the result before choosing. Any other failure (for example -226 or an exit 1) is retried at the same deadline, once. The steps are those above, with these differences:

```sh
usnm-boinc retry --native-host <host id> --root /private/jobs --spool /private/assimilated \
  --job PARENT_JOB_ID --expected-error-mask 2 \
  --image <the parent's engine.image> --app-version-num <the native version that packages it> \
  --timeout-secs 3600 --reviewed-reason 'Reviewed: SIGXCPU at 1800 s' \
  --handoff-url /private/handoff --state-file /private/state.json \
  --curated-url /private/curated --reference-url /private/reference
```

- `--native-host` is the host the child is for. The journal keeps it with the parent's build and deadline, so submission refuses another host, a changed build or a shorter deadline, and the spot-check draw reads the host from it. `retry` refuses a retry that changes the build (`--image` must be the parent's) or shortens the deadline. `--timeout-secs` (up to 3600) is for a CPU-limit failure; leave it out for any other, which is retried at the parent's deadline only when the parent is a first attempt. A second failure at the same deadline, or one at 3600 s, is refused and logged as `boinc_page_retries_exhausted`: the page stays dead-lettered on that list.
- Submit the child with the bridge's `NATIVE_UNITS=<child id>=<that host id>` step (`usnm-boinc submit --app usnm_ocr_native`, which takes the retry stores for a retry's child). Trust is checked as for any native unit: the host must be admitted for the job's scope and native digest, and the build must have a passing challenge. The unit is pinned to the native version that packages the build, and the retry's `--app-version-num` must be that version.
- Validation is unchanged: one result, then the same spot-check draw. There is no trust or validation shortcut.
- The controller still never exports or submits a manual retry.

A page that fails at 3600 s is also logged by `collect` as `boinc_page_at_deadline_cap`.

A native page that failed on another platform's build (a Windows host that never produced a result, #1919) is read again on a trusted build with `--parent-platform <platform of the parent, e.g. windows_x86_64>` as well as `--native-host`: `--image` is then the trusted build (not the parent's), the deadline is the parent's (leave out `--timeout-secs`), and the child's journal carries `retry_of`, `parent_image` (the parent's build), `parent_platform` and the reason `platform-reroute`. `collect` publishes them with the page in the ALTO's `sourceImageInformation` as `usnm_retry_of`, `usnm_parent_image`, `usnm_parent_platform` and `usnm_retry_reason`. Submission and validation are those of any native retry: the host must be trusted for the child's build, and the same spot-check draw applies.

Workunits created before this change have `max_error_results` 3 and no replacement result, so a failed one stays open with no error mask and the page has no result. List them (read-only), on the BOINC server:

```sql
SELECT w.id, w.name, r.id AS result, r.exit_status
FROM workunit w JOIN app a ON a.id = w.appid JOIN result r ON r.workunitid = w.id
WHERE a.name = 'usnm_ocr_native' AND w.error_mask = 0 AND w.canonical_resultid = 0
  AND w.transitioner_flags = 2 AND r.outcome = 3 AND r.server_state = 5;
```

To make one fail for good the way new units do, set its `max_error_results` to 0 and its `transition_time` to now. BOINC's transitioner then sets the error mask itself, the assimilator writes the marker and the steps above apply. Don't set `error_mask` by hand. Do it for a single workunit first and check that its `_error` marker appears in the spool before doing the rest. The release PR does not run this.

## Controller-side retry of a failed container page (#1938)

`usnm-boinc retry` needs the BOINC host's own `--root` of journals and `--spool` of markers. A
page that failed for good under the controller (a slow-class timeout, a SIGSEGV) often has
neither: its journal is gone from the live hand-off and survives only in an archive or an
evidence copy, and its live state is the hand-off container, the lake and Cosmos. The hand-off
step `retry` prepares the child from there, with managed identity only (no SAS, no keys, no
local `--root` or spool). It is an operator's, as root on the host, never over ssh, and it
submits nothing: it reserves the child's native row and writes the child under
`dispatch/jobs/<child>/` for the server to pull.

Run the two steps under one nonce (32 hex):

```sh
# 1. What the BOINC database says: error_mask, canonical_resultid, assimilate_state. Read-only.
usnm-boinc-step --env prod --target bridge --step wu-terminal --wait-mins 5 \
  --var BATCH_NONCE=<nonce> --var HANDOFF_URL=<hand-off container> \
  --var WU_NAMES=usnm_<parent job id>[,usnm_<parent job id>...]

# 2. The retry. RETRY_DRY_RUN=1 runs every check and reserves nothing.
usnm-boinc-step --env prod --target handoff --step retry --wait-mins 15 \
  --var RETRY_JOB=<parent job id> --var RETRY_NONCE=<nonce> \
  --var RETRY_IMAGE=sha256:<current released worker> --var RETRY_APP_VERSION=<its usnm_ocr version> \
  --var RETRY_REASON=slow-class --var RETRY_TIMEOUT_SECS=3600 \
  --var RETRY_TARGET_HOSTS=1,2,9 \
  --var RETRY_REVIEWED='WU error mask 0x2, no canonical result, claim not finished' \
  --var RETRY_JOURNAL_DIR=/var/lib/usnm-priority-controller-evidence/<run> \
  [--var EXPECTED_HANDOFF_URL=<the host's handoff location>] [--var RETRY_DRY_RUN=1]
```

**The pinned version** is checked on the server (`verify_retry_worker` in `boinc/scripts/acceptance_server.py`). `RETRY_APP_VERSION` must be an active `usnm_ocr` version number in the job's plan class (`docker`, or `docker_lines` for a line job). Other active version numbers don't matter, because the job is pinned to this one. That version may have one active row per platform (Linux, Apple silicon and Intel macOS builds of one release). Every row must carry the same signed worker digest, and that digest must be `RETRY_IMAGE`. The check refuses a version number that isn't active in that plan class or is also active in another one, rows of one version that name different workers, and a `RETRY_IMAGE` that is not the signed worker.

The same code runs as `usnm-boinc controller-retry` (named flags: `--job`, `--nonce`, `--image`,
`--app-version-num`, `--reason`, `--reviewed-reason`, `--timeout-secs`, `--target-host`,
`--journal-dir`, `--dry-run`, and the store URLs, with `--cosmos` for Cosmos). It prints the
child's job id.

**A list.** Reading the ledger is nearly all of a retry's time, so several pages that failed the
same way go in one step: `RETRY_JOBS=<id>[,<id>...]` (`--jobs`, up to 100) in place of `RETRY_JOB`,
with one nonce, reason, review text, deadline and host list for all of them, and one `wu-terminal`
step that named all their workunits. Each job is checked and retried on its own, and a refusal stops
none of the others. The step prints `checked`, `retried` or `refused` with each id (and the child's
id), then a count line, and fails if any was refused. The proof's age is checked for each job, so if
the list takes longer than the hour the rest are refused. The list holds the hand-off lock until it
ends or `--wait-mins` stops it, so give a long list more than the 15 minutes above. After a refusal
or a stopped step, run `wu-terminal` again under a new nonce and repeat the whole list with the same
settings: a job already retried returns the child it has, and one that was only reserved is finished.

**The parent's journal** is the live hand-off's `dispatch/jobs/<id>/record.json`, or, with
`RETRY_JOURNAL_DIR` (`--journal-dir`), an archive or evidence copy: a directory holding
`jobs/<id>/`, `dispatch/jobs/<id>/`, `<id>/` or `record.json` itself, with the page beside the
record (the live hand-off's page is used when it is not). The step mounts that directory
read-only; it must be under `/var/lib/usnm-priority-controller-evidence` or the local hand-off root
(`USNM_BOINC_RETRY_JOURNAL_ROOTS` changes the list). A copy that lives on another host, such as a
hand-off archive, is copied to one of those first. Nothing is ever written to it. When neither
the copy nor the live hand-off has the page (`prune-job-pages` frees the page of a published
job), the step reads the kept copy of the same scan from the directories the host's `kept-scans`
file names, and uses it only when its sha256 is the one in the job's request.

**Terminal proof** is the BOINC database's, not the journal's. `wu-terminal` writes
`scheduler/wu-terminal.json` (each workunit's id, `error_mask`, `canonical_resultid` and
`assimilate_state`, with the nonce and the time), and `retry` accepts it only for its own nonce, no
more than an hour old, with an `error_mask` other than 0 and `canonical_resultid` 0. A journal that
predates terminal fields (stage `failed` or `submitted`, no `terminal`) is given the database's mask
in scratch, as the marker the assimilator would have written; if the assimilator's `_error` marker
is in the hand-off container's `spool/<id>/`, it must carry the same mask. A parent whose marker is
`_no_output_files` is retried with `usnm-boinc retry --expected-no-output-files`, not here.

**Refused before anything is reserved:** a claim for the page that ended `finished`; a canonical
result anywhere, which is a database `canonical_resultid`, output in the parent's `spool/<id>/`,
an `accepted/` directory in its `dispatch/jobs/<id>/`, an import in the native ledger or a published
ALTO for the page in `ocr-out`; a bundle or line job; a journal that is not `failed` (or `submitted`
with the database's proof); a page that differs from its request's scan. After these, the same
checks as `usnm-boinc retry` apply: the native ledger must hold the parent's exact permanent
failure as its latest outcome, and a queue-fed parent's claim must be conclusively `dead_lettered`.
A parent is retried once from here: a second run finds the child named in
`dispatch/retries/<parent>.json`; a failed child is retried from its own journal, with a fresh
review naming it. `--out-url` is required (the published-ALTO check is never skipped). On Blob
Storage the check lists the names that start `alto/<doc id>.`; a local store lists a directory,
so there it lists `alto/` and filters.

**Not beside an archive.** The step stops while a history archive holds the controller's lock, or a
plan's (#2725). Run it again when the archive has ended. After an archive that was killed, that can
take up to five minutes. The `deadline-retry` step does the same, and so does a
`dead-letter` step with `SUPERSEDES_FAILED_JOB`.

**Dry run.** `RETRY_DRY_RUN=1` (`--dry-run`) runs everything above and the checks
`retry::prepare` makes under the native lease, without reserving: a queue-fed parent's claim is
conclusively `dead_lettered`, the page's batch and title are still published, and the parent's
row is the page's latest ledger row with a message-bound permanent failure. It also refuses a
live journal that cannot be reconciled (below). The reservation checks them again.

**Resuming.** Before it reserves, the step writes `dispatch/retries/<parent>.intent.json`: the time
the child is made at and a digest of what was asked (image, app version, deadline, reason, review
text, hosts). If the step stops after the reservation, a repeat with the same settings makes the
same child in fresh scratch, writes its files and index, and finishes; other settings are refused,
since they would be a different child on the same reservation. An intent whose time is in no ledger
row is a run that stopped first, and is replaced. The time is set after the parent's permanent
outcome (the reservation would move it there), so it is the ledger row's. The child's page and
request are written first and its journal last, only if there is none: a journal that is there has
its files, an interrupted export is repaired on the repeat, and a journal the server has moved on
is never put back. Run it through the step, which holds the hand-off lock: a direct
`controller-retry` takes none, and two at once on one parent stop at the intent (the second finds
the first's).

**The live parent.** The controller reads a retry's lineage from the live journals and needs the
parent there, failed. After the reservation, and before the child is written, the step writes the
parent's journal to `dispatch/jobs/<parent>/record.json` when it is absent (failed, with the
database's proof); when it is there as `submitted`, or as `failed` with no terminal fields, the step
sets those and changes nothing else; any other live state, another job's journal, or other terminal
proof is refused before anything is reserved, never overwritten. The hand-off steps share one lock,
so nothing writes the journal in between. The archive is never touched.

**The owning plan (#1981).** The child is journaled under the plan the parent's journal names
(`plan` in its `record.json`: the controller plan that exported it, not the batch's plan in the
ledger row), and that plan's ticks collect it. A plan owns a journal only for a page in its
allocation, with the page's whole lineage live. The step does not move a page to another plan and
does not change any plan's claims, so it retries a page only where the parent's plan can still own
the child:

- a parent whose journal is in the live hand-off: its plan's ticks hold the page, and the child
  may be on any released image (only a page's first job must be on the plan's image);
- an archive-only parent of a fixed page list, which keeps its pages.

It refuses, before anything is reserved or written and in a dry run too:

- an archive-only parent of a queue-fed plan (its journal carries a ledger row). That page's claim
  left the plan's state when its journals were archived, so the parent and child written back
  would be journals of a page outside the allocation, and every later tick of that plan would stop
  with "plan already exists with a different allocation/image; operator migration required". A
  drain plan with no claims stopped that way on 14 November 2026, after twelve such retries;
- an archive-only parent that is itself a retry: its lineage is archived.

So retry a queue-fed page while its failed journal is still live, before it is archived. There is
no route yet that gives an archived page to a live plan: the live plan would have to hold the
page's claim first.

Children already stranded that way are taken out of the live hand-off with
`archive_history.py reconcile --kind stranded-retry`
([batch-scheduler.md](batch-scheduler.md#a-page-two-plans-claim-1685)), dry run first.

**Reason and deadline.** `RETRY_REASON` is `slow-class` or `segfault-once`. A slow-class retry needs
`RETRY_TIMEOUT_SECS` (`--timeout-secs`, up to 3600), longer than the parent's (than every parent's,
for a list), since the same deadline runs out again. A segfault-once retry keeps the parent's settings, takes no deadline, and is for a
first attempt only. An `exact-identity` retry (#2600) is described below. The child uses the image and app version given (the current released worker's
digest and its `usnm_ocr` version, as for `usnm-boinc retry`) and goes through normal validation: no
trust shortcut, and the usual gold, spot-check and import checks apply to its result.

**Target hosts.** `RETRY_TARGET_HOSTS` (`--target-host`, repeated) restricts the child to hosts that
have a gold report for the child's image in the page's scope, from the hand-off container's
`gold/trust.json`. One host that is not golded for it, or whose trust is held, refuses the whole
list. It uses the same assignment route that native, gold, line and Surya units use. The child's
journal names the hosts; submit it with `RETRY_TARGET_HOST=<one of them>`:

```sh
usnm-boinc-step --env prod --target bridge --step submit-remote --wait-mins 15 \
  --var JOB_ID=<child job id> --var HANDOFF_URL=<hand-off container> --var RETRY_TARGET_HOST=<host>
```

`usnm-boinc submit --target-host` then checks that host against the trust list again, for the child's
image, and refuses a host the journal does not name, a host with no trust list, and (for a child
whose journal names hosts) a submission with no host at all, so the restriction is never dropped
on the way to the pool. It needs `<enable_assignment>1</enable_assignment>`, as every targeted unit does.
**A targeted unit is never reissued.** Stock `create_work` sets the transitioner's
`TRANSITION_NO_NEW_RESULTS` flag on assigned work, so if its host goes offline or its result fails
the transitioner makes no replacement result, and with `--max_error_results 3` a unit whose first
result failed gets no error mask for good. Such a child is created with 1 (stock `create_work` refuses 0) and the bridge's submit step sets its workunit row to 0, so its first error fails it. Watch a targeted child's workunit and result rows
directly; the stale-assignment fallback is the separate #1919 work. A child with no target hosts is
ordinary pool work.

**Provenance.** The child's journal carries `retry_of` (the parent's job id), `parent_image` (the
image the parent ran on), the `reason` and the target hosts (`retry.provenance`). The request the
worker reads is unchanged, so no worker release is involved. `collect` publishes the page with the
note in the ALTO's `sourceImageInformation`, after the scan's own identifiers (inserted before the
element's real closing tag, in its namespace prefix if it has one; the element is ALTO's own,
`alto/Description/sourceImageInformation` in an ALTO namespace, so a closing tag in a comment or
CDATA section, or a foreign element of that name, does not take it; an ALTO with no such element, or
with it empty, is not published):

```xml
<fileIdentifier fileIdentifierLocation="usnm_retry_of">PARENT JOB ID</fileIdentifier>
<fileIdentifier fileIdentifierLocation="usnm_parent_image">sha256:PARENT IMAGE</fileIdentifier>
<fileIdentifier fileIdentifierLocation="usnm_retry_reason">slow-class</fileIdentifier>
```

A rebuild counts re-reads by these three. The published file's name already carries the child's
12-hex job prefix. `export` copies the journal as it is. As with #1159's retry, every strict
journal consumer (controller, server, bridge, native sync and seeder) needs a build that reads
`retry.provenance` before the first child exists.

**Origin of every import (#1956).** Each page `collect` publishes, retry or not, also carries where
it was read, as `fileIdentifier`s after the retry's own, in the same element:

```xml
<fileIdentifier fileIdentifierLocation="usnm_engine_image">sha256:FULL IMAGE DIGEST</fileIdentifier>
<fileIdentifier fileIdentifierLocation="usnm_job_id">FULL JOB ID</fileIdentifier>
<fileIdentifier fileIdentifierLocation="usnm_boinc_host">HOST ID</fileIdentifier>
<fileIdentifier fileIdentifierLocation="usnm_platform_family">amd64</fileIdentifier>
```

The image is the job's `engine.image` (the build the unit was sent), not a digest the worker
reports. The host id is `collect --host-id` (also what `--trust` gates on), or the spool's
`<wu>__host_id` when none is given; it is saved on the job's record before the put, so a re-run
publishes the same bytes. The platform family is `host_trust::family` of the host row's `os_name`
and `p_vendor` (the platform actually run, not the app version's), given as `collect
--host-os-name` and `--host-p-vendor`; the spool has no copy of them, so a caller that does not
pass them publishes no `usnm_platform_family`. An import with no host id still publishes, with the
image and job id, and logs `boinc_import_no_host`. No worker release or parquet change is
involved. Pages published before this carry none of it; the BOINC database has the host for them
(workunit `usnm_<job id>`, canonical result's `hostid`).

### Exact-identity retries (#2600)

Between #2574 and #2601 the exporter and the retry named some jobs, first attempts and retries,
by the job's exact identity, the hash of its exact score. Workers built before #2574 hash the
legacy score, so every such job fails on them with "job identity mismatch". `Job::exact_only`
finds these jobs: the id is the exact identity and not the legacy one. A retry prepared now hashes
the legacy score, so a child of one of these jobs runs anywhere.

The server never submits such a job. `usnm-boinc submit` settles a reserved first attempt that
came off the work queues as failed with no output files (the server's own `usnm_<id>_no_output_files`
marker in `results/0`), makes no workunit and prints `exact-only <id>`; for a native or targeted
unit the bridge then skips setting its row's `max_error_results`, as there is no row. One of an
explicit cohort has no claim to dead-letter, and a failed journal would stop its plan's tick, so
its submit fails instead and the page must be prepared again. So does a reserved exact-only
retry: every child has a ledger row, so the row does not say whether its plan is queue-fed. A bundle leaves them out, and a bundled one that fails in its bundle is settled
the same way (the marker goes to the hand-off spool) instead of being requeued as a single. The
controller then collects each as failed and dead-letters its claim, as it does for an errored or
cancelled workunit. The cloud submit path skips them.

Their pages are read again by one operator step, given an explicit list of job ids:

```sh
usnm-boinc-step --env prod --target handoff --step retry --wait-mins 15 \
  --var RETRY_REASON=exact-identity --var RETRY_JOBS=<id>[,<id>...] \
  --var RETRY_IMAGE=sha256:<released worker> --var RETRY_APP_VERSION=<n> \
  --var RETRY_REVIEWED='<what was reviewed>'
```

Add `--var RETRY_DRY_RUN=1` first: it runs every check and reserves nothing.

Each job must prove itself, or it is refused and the others go on: its id is exact-only; its
journal is failed with terminal fields; its terminal marker (an error mask, for example 16 for an
operator's cancel, or no output files) is still in the hand-off spool and gives those same fields;
it has no output anywhere (as for any retry from here); and, for a first attempt, its claim ended
`dead_lettered`. No wu-terminal proof or nonce is read, and the reason takes no deadline or target
hosts: the child keeps the parent's settings. A repeat for a job already retried checks again that
it is exact-only and that its child was made for this reason. One process
(`controller-retry --jobs`) takes the whole list and reads the ledger once, then only what was
written since, for each job and again before each reservation. The step prints `checked`,
`retried` or `refused` with each id (and the child's id), then a count line, and fails if any was
refused. A dry run reserves nothing.

The batch scheduler does not submit retry children itself. Submit each child the step printed,
as for any controller retry:

```sh
usnm-boinc-step --env prod --target bridge --step submit-remote --wait-mins 15 \
  --var JOB_ID=<child job id> --var HANDOFF_URL=<hand-off container>
```

## What runs on the host

| Unit                               | What                                                                                                                                                                | Notes                                                                                                                     |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `usnm-boinc-mysql.service`         | MySQL 8.4 (the same major and minor as the Azure server), from `mysql-setup.sh`                                                                                     | Host network, `bind_address=127.0.0.1`, `mysqlx=OFF`, `require_secure_transport=ON`                                       |
| `usnm-boinc-server.service`        | The bridge image running `entrypoint.sh --serve`: Apache and the BOINC daemons                                                                                      | `--entrypoint` set, because the bridge image's own entrypoint is `bridge-job`                                             |
| `usnm-boinc-step`                  | `onprem-step.sh`: one bridge step at a time, in place of the Azure bridge job                                                                                       | The controller reaches it with `step_command` over ssh, using a forced command and `--from-ssh`                           |
| `usnm-boinc-step --target publish` | Publishes an app version from a local appver image, in place of the Azure publish job                                                                               | Root on the host only; `boinc/scripts/boinc-app-release.sh --onprem-host --onprem-ct` builds the image and runs it (#961) |
| `usnm-boinc-step --target handoff` | The hand-off job's `claim`, `release`, `collect` and `export`, in place of the Azure hand-off job; `--target scans --step receive` takes the controller's scan push | The controller's `--onprem-handoff`; settings in `/etc/usnm-boinc/handoff.env` (#967)                                     |
| `cloudflared`                      | A Cloudflare Tunnel with ingress `boinc.usnewsmap.com` → `http://localhost:80`                                                                                      | Public ingress with no inbound port                                                                                       |
| `usnm-image-security-check.timer`  | A daily check of the server image against `bookworm-security`, and of the MySQL pin                                                                                 | A failed `usnm-image-security-check.service` is the alert ([Security updates](#security-updates), #969)                   |
| `usnm-feeder-slot-guard.timer`     | A read-only check for a stale or unknown `--allapps` allocation every five minutes                                                                                  | A failed `usnm-feeder-slot-guard.service` is the local alert ([Feeder allocation guard](#feeder-allocation-guard-1462))   |
| `caddy`                            | TLS for `boinc.usnewsmap.com` on the LAN, on 443, in front of `http://localhost:80`                                                                                 | [LAN access](#lan-access-1357)                                                                                            |
| `usnm-boinc-lan-tls.timer`         | Daily pull of the LAN certificate from the TLS vault                                                                                                                | Fails closed: a bad certificate leaves the installed one                                                                  |
| `usnm-boinc-lan-guard.service`     | nftables: port 80 answers loopback only                                                                                                                             | Apache stays reachable to cloudflared, not the LAN                                                                        |

All containers use the host network. Podman 4.3's CNI backend has no DNS for container names, so
`usnm-boinc-mysql` is mapped to 127.0.0.1 in `/etc/hosts` and with `--add-host`.

**Identity.** The host is an Azure Arc machine in the on-prem group. `lib.sh`'s `kv_token` (its Arc
path is #943, which this needs) and `usnm-store`'s credential both follow the Arc challenge flow when `IDENTITY_ENDPOINT` and
`IMDS_ENDPOINT` are set with no `IDENTITY_HEADER`. The containers mount `/var/opt/azcmagent/tokens`
read-only for the challenge file.

**Database TLS.** `mysql-setup.sh` makes a private CA under `/srv/usnm-boinc/mysql-tls`. The
server certificate's SANs are `usnm-boinc-mysql`, `localhost` and `127.0.0.1`. The containers mount `ca.pem` over
`/usr/local/share/usnm/mysql-ca.pem`, so the TLS patch (`boinc/scripts/patch-server-db-tls.py`)
verifies the server unchanged.

**Credentials.** The admin and runtime passwords come from the BOINC Key Vault, the same ones the
Azure server uses. They are kept in `/etc/usnm-boinc/secrets` (0600). The root password is local.

## Feeder allocation guard (#1462)

After a reviewed image containing the guard has been deployed and its instrumented
feeder has started at a coordinated boundary, install the host check from that
reviewed checkout:

```sh
install -m 0644 boinc/scripts/onprem/usnm-feeder-slot-guard.service boinc/scripts/onprem/usnm-feeder-slot-guard.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now usnm-feeder-slot-guard.timer
systemctl start usnm-feeder-slot-guard.service
```

The oneshot runs the image's read-only check as `boincadm` in the running server
container. `drift` exits 1 and `unknown` exits 2, so both fail the unit and appear
in `systemctl --failed` and `journalctl -u usnm-feeder-slot-guard.service`.
`maintenance` is distinct from a match and does not fail the unit. The unit sends
no external notification; monitor failed units and missing timer runs separately,
or enable the feed monitor's opt-in
[`feeder_allocation` check](boundaries-and-monitoring.md#live-feed-health-1441),
which runs the same command and alerts through the BOINC feed alerts.
An unreachable container, old feeder, stale snapshot or failed verified-TLS query
is unknown, not success. So is `feeder_restart_hold`: the server's supervisor loop
stopped restarting a feeder that kept stopping
([The loop's restart bound](feeder-refresh.md#the-loops-restart-bound)). The image's independent five-minute JSON event is useful
for diagnosis. See [Allocation drift detection](../apps/app-release.md#allocation-drift-detection)
for the scope and limitations, and [Feeder-only refresh](feeder-refresh.md) for the
recovery procedure.
Neither check restarts a process or edits work.

## Security updates

The images start from pinned digests, so their Debian packages don't change after a build, and
the host's own automatic updates never reach them. Each image that serves Apache and PHP takes
Debian's security updates when it is built: the server and bridge Containerfiles, the overlays
and `security-overlay.Containerfile` run `apt-get upgrade` from the image's sources, which
include `bookworm-security`. The build then fails if `php8.2-common` or `apache2` is older than
`PHP_FLOOR` or `APACHE_FLOOR`, now 8.2.37-1~deb12u1 from DLA-4993-1 (17 December 2026) and
2.4.67-1~deb12u3 from DSA-6323-1 (6 June 2026). Each floor is the version of bookworm's last
advisory for that package, so a newer build from bookworm's own suite passes it too.
`test_security_updates.py` in `boinc/images/server` checks that every one of them
upgrades and enforces both floors.

After a Debian security advisory for a package in the image (PHP, Apache, OpenSSL, curl):

1. For PHP or Apache, raise `PHP_FLOOR` or `APACHE_FLOOR` in all of those Containerfiles to the fixed version, and `--php-floor` or `--apache-floor` in `usnm-image-security-check.service`, through a pull request. `test_image_security_check.py` fails when the unit and the Containerfiles disagree.
2. On the on-prem BOINC host, build `security-overlay.Containerfile` on the running image: `RUNTIME_IMAGE` is `SERVER_IMAGE` from `/etc/usnm-boinc/server.env`, and `SECURITY_REFRESH` is today's date, so a cached build runs the upgrade again. The file's header has the command. Only packages change; the project's code stays as it was.
3. Set `SERVER_IMAGE` in `server.env` to the new image and restart `usnm-boinc-server.service`. The step runner reads the same file, so the next step uses it too.
4. Check the running image: `podman exec usnm-boinc-server php -v`, and `podman exec usnm-boinc-server dpkg-query -W php8.2-common apache2 openssl libcurl3-gnutls` against the advisory's fixed versions. `systemctl start usnm-image-security-check.service` runs the scheduled check now and exits clean when nothing is pending. It reads `SERVER_IMAGE`, not the container, so it only vouches for what runs after step 3's restart.

A full rebuild from `main` (base, then server, then bridge, as `boinc/scripts/build-boinc-images.sh`
orders them) also takes the updates, since the server and bridge stages upgrade.

### Scheduled check

`usnm-image-security-check.timer` runs `image-security-check.sh` on the host once a day (about 06:23
host time, with up to 15 minutes of random delay; `Persistent=true` makes up for a missed run). It
starts a throwaway container from `SERVER_IMAGE` (`podman run --rm --pull=never`, host network, so
`apt-get update` works) and runs `apt-get update` and a simulated `apt-get upgrade` in it, then
compares `php8.2-common` and `apache2` with the two floors, which the unit passes as `--php-floor`
and `--apache-floor`. Nothing in the image changes and nothing restarts. It fails the unit (exit 1) for:

- An upgrade the image's own apt sources offer. The journal line says `SECURITY` when it comes from the security archive and `UPDATE` otherwise: a security fix can also arrive in a point release, so both fail. Building `security-overlay.Containerfile` on the image clears them.
- `KEPT-BACK`: a package that `apt-get upgrade` leaves alone because upgrading it needs a new package or a removal. apt prints no upgrade line for it, so the check reads the "not upgraded" count. The overlay and the Containerfiles run the same `apt-get upgrade`, so building the overlay does not clear it; install the package by name in their upgrade step, through a pull request.
- `BELOW-FLOOR`: `php8.2-common` or `apache2` older than its floor.
- `MYSQL-DRIFT` and `MYSQL-BELOW-FLOOR`, below. A same-version rebuild of the MySQL tag (`MYSQL-REBUILD`) is an informational line and doesn't fail the unit.

It exits 3, which also fails the unit, when it can't answer. Examples are a failed `apt-get update`, no security archive in the image's apt
sources, no digest in the MySQL unit, and a failed `podman pull` or `podman image inspect` of the MySQL image. A check that couldn't run never
reads as clean. The alert is the failed unit, in `systemctl --failed` and in
`journalctl -u usnm-image-security-check.service`; nothing routes it anywhere else yet. The check
sees what bookworm publishes: a CVE the Debian security tracker still lists as open for bookworm has
no package to take, in the build or here.

Install, as root on the host, from a checkout of `main`. The floors are in the unit, so run the
same lines again after a floor changes:

```sh
install -m 0755 boinc/scripts/onprem/image-security-check.sh /usr/local/bin/usnm-image-security-check
install -m 0644 boinc/scripts/onprem/usnm-image-security-check.service boinc/scripts/onprem/usnm-image-security-check.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now usnm-image-security-check.timer
```

Uninstall:

```sh
systemctl disable --now usnm-image-security-check.timer
rm /etc/systemd/system/usnm-image-security-check.service /etc/systemd/system/usnm-image-security-check.timer /usr/local/bin/usnm-image-security-check
systemctl daemon-reload
```

Run by hand with `usnm-image-security-check --php-floor <version> --apache-floor <version>`; add
`--image <image>` to check another image (for example the overlay before step 3), `--mysql-image <name:tag>`
to check another tag of the MySQL image (default `docker.io/library/mysql:8.4`), and `--skip-mysql`
to leave the MySQL part out, and `--mysql-floor <version>` to fail while the pinned MySQL is older than a version a security advisory fixed (see below). `--mysql-image` must be a name with a tag; a registry port is fine.
The check exits 2 for a name with no tag or with an `@digest`,
because it asks what the tag resolves to now and neither can show a moved tag.

### The MySQL image

The official MySQL image is Oracle Linux based, so `bookworm-security` doesn't apply to it. Its only
signal is a new digest for the `8.4` tag. `mysql-setup.sh` resolves `docker.io/library/mysql:8.4` to a
digest once and writes it into `usnm-boinc-mysql.service`, so the database stays on that image until
someone moves it. The check pulls the tag (`podman pull -q`, then `podman image inspect` for its
`.Digest`, as `mysql-setup.sh` does). A new digest alone does not fail the unit: Oracle rebuilds the
`8.4` tag on a base-image refresh without a new MySQL release (the pin and the tag were both
`8.4.13-1.el9` on 11 November 2026, under different digests), and a nightly failure for that
only teaches people to ignore the alert. So the check also reads `MYSQL_VERSION` from the
environment of the pinned image (`name@digest`) and of the tag, and:

- Same version under a new digest: logs `MYSQL-REBUILD` and passes.
- A different `MYSQL_VERSION`, or one that can't be read for either image, so a rebuild can't be shown: `MYSQL-DRIFT`, which fails the unit.
- `--mysql-floor <version>` given and the pinned `MYSQL_VERSION` older than it: `MYSQL-BELOW-FLOOR`, which fails the unit whether or not the digest moved, until the database is rolled onto a fixed version. Set it in `usnm-image-security-check.service` through a pull request when a MySQL security advisory (Oracle's quarterly Critical Patch Update) fixes something in 8.4 that the pin predates. Without the flag there is no such check.

It only reports. A new version is not always a security fix, so read the 8.4 release notes first.

To roll the database onto the new digest, when no bridge step is running (the restart takes
`usnm-boinc-server.service` down with it, because the server requires the database):

1. Run `mysql-setup.sh` again on the host. It is safe to re-run: it keeps the CA, certificates, data and secrets, pulls the tag, and writes the new digest into the unit.
2. `systemctl restart usnm-boinc-mysql.service`. MySQL gets up to 110 seconds to stop cleanly (`--stop-timeout 110`).
3. `systemctl start usnm-image-security-check.service` no longer reports drift or a version below the floor.

## Moving the data

The project share's storage account allows no public access, so data leaves Azure from inside the
BOINC environment and goes through R2 (bucket `usnm-boinc-project`, private):

- `r2-relay-job.sh` copies the share as a bridge-job execution with its command overridden. It skips the html cache, logs, the `tls464-*` backups, and every upload the database no longer needs. Each pass fits in the job's timeout and resumes on the next run. `RELAY_PART` (`download`, `quality`, `project-quality`, `uploads`, `rest`) splits a full pass across executions run side by side.
- `db-dump-job.sh` dumps the database (`--single-transaction`) to `db/<name>.sql.gz`. It also writes `db/<name>.uploads-filter`, which names the upload files of every result whose workunit isn't assimilated yet. With `RELAY_UPLOADS_FILTER` set to it, the uploads part copies exactly those.
- On the host, `r2-pull.sh` copies the tree into `/srv/usnm-boinc/project`, and `db-import.sh --name <dump> --replace` loads a dump.

The R2 token is limited to this bucket and expires once the move is done.

A trial (2026-10-21) took 21 s to dump, with a 37 MB file, and 77 s to import.

## The project tree after a copy

The copy doesn't bring the share's ownership or modes, and the share's runtime code is older
than the images. After each pull, before the server starts:

1. `chown -R 1000:1000 /srv/usnm-boinc/project` (boincadm), `chmod -R g+rwX` on the project, and `chmod 755` on the files in `bin/` and `cgi-bin/`. The share gave every file the same permissive mode, and the web pages write `html/cache` as `www-data`, which is in the boincadm group. The daemons create a `log_<host>` directory when they start, and the scheduler and upload handler log there as `www-data`, so it needs mode 2775. The relay skips `html/cache`, but a pass run before that exclusion copies Azure's cache, so delete those files: a cached `server_status` page shows the old host's daemons as Not Running.
2. `refresh-project-code.py apply --ack-server-stopped`, run in the bridge image with the server stopped. The share's `html/inc`, `py` and `bin` copies predate the TLS patch. The Azure database doesn't enforce TLS, so this never failed there. The on-prem database does.

## Cutover order

1. On Azure, make the tree still, as for the share move (`docs/boinc/server/server-and-apps.md`, "Moving the project share"): stop the priority controller and wait for running bridge executions. Then, as `boincadm` in `/project/usnmocr`, run `touch stop_maintenance`, `bin/stop`, then `touch stop_sched stop_upload`, and wait a minute for requests in flight. The scheduler and the upload handler then refuse with errors that clients retry, so no result lands on Azure after the final copy. Keep these files on Azure through the cutover.
2. Final `db-dump-job.sh`, then the five `RELAY_PART`s side by side, with `RELAY_UPLOADS_FILTER` set to that dump's filter. Each relay execution must log `RELAY complete`.
3. On the host: `r2-pull.sh`, `db-import.sh --replace`, then the project tree steps above.
4. On the host, remove `stop_maintenance`, `stop_sched` and `stop_upload` (they came over in the copy) and start the server. Point `boinc.usnewsmap.com` at the tunnel (proxied CNAME).
5. Start the controller under a new plan whose `step_command` reaches `usnm-boinc-step` (plans are immutable, so the change needs a drain). End `step_command` with `--` after the host (`["ssh", "-i", "<key>", "-o", "BatchMode=yes", "root@<host>", "--"]`). Without it, ssh reads the step's `--env` as one of its own options.
6. After it is verified, set `"server": "onprem"` in `boinc/infra/boinc/env/<env>.json` and run `boinc/scripts/provision-boinc.sh`. It deletes the project storage accounts, their private endpoints and the rest of the Azure server (see below).

The bridge steps read and write the hand-off container in the main environment's storage, so
the on-prem group needs a role there before step 5.

## Hand-off steps on-prem

`claim`, `release` and `collect` run on the host (#967
phase 3); prod's Azure hand-off job was retired on 6 November 2026 (#308). `dead-letter` runs here too, and as root on the host it also takes an operator's
`SUPERSEDES_FAILED_JOB` and `CONFIRM_MESSAGE_SHA256`
([boinc-batch-scheduler.md](batch-scheduler.md#a-retried-page-claimed-after-its-dead-letter)).
`deadline-retry` (#1417, the same section) runs as root on the host only, never over ssh;
the controller's export takes its `HANDOFF_DEADLINE_RETRIES`. `usnm-boinc-step --target handoff --step claim|release|collect` runs the bridge
image's `handoff-job.sh`, the Azure job's own command, from `SERVER_IMAGE`, the image the other
bridge steps use. It runs as the host's own Arc machine identity, which ADR-0008's Cosmos
amendment gives the hand-off job's grants. The container mounts only the Arc agent's challenge
directory, with no project tree, database or Key Vault. It takes `HANDOFF_STEP` and only that
step's inputs, over ssh or as root.

Before the Azure exit (19 November 2026, #1367), `/etc/usnm-boinc/handoff.env` held the Azure job's settings, in the form of the example below. Prod's file now points `HANDOFF_URL`, `CURATED_URL`, `REFERENCE_URL` and `OUT_URL` at local directories on the BOINC host (hand-off state, curated lake, reference and `ocr-out`; see [local state](local-state.md#local-lake-mounts)) and `QUEUE_URL` at the pgmq database; `COSMOS_ENDPOINT` still names the Azure Cosmos DB account. The file has the Azure job's settings, without its Container Apps
`AZURE_CLIENT_ID`, plus the Arc endpoints, and nothing else (`usnm-boinc-step` refuses any
other name). The Azure form:

```sh
HANDOFF_URL=https://<exchange account>.blob.core.windows.net/boinc-handoff
COSMOS_ENDPOINT=https://<cosmos account>.documents.azure.com:443/
CURATED_URL=https://<lake account>.blob.core.windows.net/curated
REFERENCE_URL=https://<lake account>.blob.core.windows.net/reference
OUT_URL=https://<exchange account>.blob.core.windows.net/ocr-out
QUEUE_URL=https://<exchange account>.queue.core.windows.net
IDENTITY_ENDPOINT=http://localhost:40342/metadata/identity/oauth2/token
IMDS_ENDPOINT=http://localhost:40342
```

The values are the job's environment: `az containerapp job show --name usnm-boinc-handoff-caj-<env>
--resource-group rg-usnm-<env> --query "properties.template.containers[0].env"`. The
controller then sends the steps here with `--onprem-handoff claim --onprem-handoff collect`
([boinc-batch-scheduler.md](batch-scheduler.md#on-prem-claim-collect-and-export-967)), and
`export` too with `--onprem-handoff export`: the controller then pushes the scans straight to this host (`--target scans --step receive`, into `/srv/usnm-boinc/project/handoff-scans`), export mounts them read-only, and `submit-remote` takes each page from them, so no scan goes through Azure (#1116). With `USNM_SHARE_SCANS=1` in `bridge.env` it refers to them instead of copying each page into its job folder ([boinc-batch-scheduler.md](batch-scheduler.md#sharing-scans-instead-of-copying-them-2653)). A plan whose config sets `scan_stage` skips the receive step for scans: the controller host copies them into this tree itself, where the tree is also a directory there ([boinc-batch-scheduler.md](batch-scheduler.md#a-local-scan-stage)), and export reads the same names either way. With `scan_in_place` as well, a scan in a directory that this host's `kept-scans` file lists is not copied: export reads the original through a read-only mount ([boinc-batch-scheduler.md](batch-scheduler.md#reading-the-original-scans-in-place-2653)). Receive and that copy both hold a POSIX lock on `.stage-scans.lock` in the tree while they write and prune it.
`handoff-scans` is a mount of its own dataset on the storage host, exported over NFS (an `mpN` entry for the CT, as for `download/` and `quality/`), not the CT's root disk. The exact dataset and export paths are in the operator runbook. It was on NVMe, because the push writes every scan into it and export reads them back, until 4 December 2026 and has been on the HDD pool since: a staged tree holds about four days of pushes (45 GB on 11 November 2026, 583 GB on 8 December 2026), and the root disk sits on a thin pool that cannot grow. The dataset runs with `sync=disabled` (8 December 2026, maintainer-approved; only this dataset changed). A storage-host crash can lose the last seconds of acknowledged writes, so a scan the push reported as staged may be absent afterwards. Receive writes each file under a temporary name and renames it, and ZFS commits transaction groups in order, so a staged file is whole or absent, never cut short. An export cannot read an absent scan, and its job names the scan; the page waits until that scan is pushed again. Revert on the storage host with `zfs set sync=standard` on the dataset. Every staged scan is a copy of one under `keep/` or `buffer/` of `/tank/ocr/scans`; receive's four-day prune frees only the staged copy. The held `pages` of each OCR bundle is freed by the [hand-off retention step](batch-scheduler.md#hand-off-retention-held-bundle-scans). The receive writes eight files at a time (each file on that mount costs a create, a commit and a rename, and one after another those waits were about 60% of a push; 8 December 2026). A queue-fed export keeps its temporary files (its copies of the listed scans, and each job's page until the job is put back) in a tmpfs sized at twice the listed scans plus 2 GiB, when that is no more than `USNM_BOINC_EXPORT_TMPFS_MAX_MB` (16384 by default; 0 turns it off) and no more than half the memory the host reports as available (`MemAvailable`) when the step starts; a larger export, a line export, and an export on a host whose available memory cannot be read use the container's disk. The tmpfs is the host's memory, charged as the job fills it: a 500-page step peaked at 5.2 GiB (8 December 2026). Exports of two plans can run at once, each under its own plan lock, and a receive holds up to sixteen scans in memory besides, which is why one export takes no more than half of what is available. Lower `USNM_BOINC_EXPORT_TMPFS_MAX_MB` on a host with less memory to spare.
`texts-export` runs on the host with the local copy of curated (`boinc/scripts/texts-export-onprem.sh`, [boinc-quality.md](../apps/quality.md)).

The hand-off steps take `/run/usnm-boinc-handoff.lock`, not the step lock: they touch only Azure
storage, Cosmos and the queues, and the controller runs one at a time. `spool-out` and
`batch-inventory` take it too: they only read the project and the database. A collect of 100 jobs
doesn't keep publishing or submits waiting, and a publish doesn't fail a claim or a spool-out.

A controller whose plans tick side by side (#1836) sends `PLAN_SCOPE=<plan>` with each step. The
runner keeps it to itself. A scoped hand-off step, `spool-out` or `batch-inventory` takes
`/run/usnm-boinc-handoff.lock` shared and then `/run/usnm-boinc-handoff.plan-<plan>.lock`, inside the
same lock wait: one such step per plan, several plans at once. A step without a scope still takes
the hand-off lock to itself, so the held-page archive's bridge step and an operator's step wait for
every plan's and keep them all out. `batch-inventory`, `native-spot` and `container-spot` get the
scope as `BATCH_SCOPE` and write their report under `scheduler/plans/<plan>/` in the hand-off
container (from `$HANDOFF_DIR/scheduler-plans/<plan>/`) instead of `scheduler/`, so no plan reads or
uploads another's. `submit-remote`, `native-spot`, `container-spot` and the gold steps stay on the
step lock whatever the scope: they create workunits and change the trust list, which every plan
shares. Without `PLAN_SCOPE` nothing changes.

Every `usnm-boinc` process of a hand-off step needs access tokens from the Arc agent, and a
collect runs several processes for each job. Four collects at once drew HTTP 429 from the agent
(#1447). So `handoff-job.sh` gives an execution's processes one token cache (`USNM_TOKEN_CACHE`, a
private directory it removes when it ends): one process fetches a token and the others reuse it
until five minutes before it expires. With that image, a batched `collect` takes
`COLLECT_PARALLEL=<1 to 8>` (the controller's `--collect-parallel`) and collects that many jobs
at once. The default is still one at a time.

A batched `collect` (`JOB_IDS`) runs one `usnm-boinc collect --jobs` process for a group of its
jobs, between each job's own copy down and write back. A process per job took about 8 s a job,
and each loaded the whole ledger and opened its stores to look up one page; the one process
loads the ledger once. Before each job reads its page, the process lists the ledger again and
reads only the files written since, so a page that was dead-lettered and queued again while
the group ran is refused as it would be by a process of its own.
Jobs collected at once share that listing. Up to two listings run at once, so two jobs list
side by side as before. A job waits in two cases: a running listing began after the job needed
one, or two listings are already running. When a listing ends, the job answers from the newest
listing that began after the job needed one, found nothing new, and began after every listing
that read new files had ended. That need not be the listing it waited for. If there is none,
the job looks again, and the first waiting job to find no usable listing starts the next one.
After five complete refreshes without a usable listing the job answers from what it has read,
because `ocr-sync` checks every part again. If a listing's reads failed part way and none begun since
has finished, the job fails instead and is collected again later. A job collected alone, or with
`COLLECT_PARALLEL=1`, lists for itself as before, so the saving grows with `COLLECT_PARALLEL`.
Each job still has its own dispatch root and its own status, so one failed job does not stop the
rest. Every collect logs a `boinc_collect_timing` line: the seconds its ledger load, its two
puts and the whole job took, how many ledger listings the job started (`ledger_listed`), and
whether its page came from a listing another job started (`ledger_shared`, 0 or 1).

`COLLECT_GROUP_JOBS=<1 to 100>` is how many jobs are in a group, and so how many jobs' files
are on disk at once: a group is copied down, collected and written back, and its files are
deleted before the next group is copied down. The default is 10. One job's files can reach
about 100 MiB (ALTO is up to 32 MiB, and a job can hold it three times: in its spool, in the
journal's accepted or kept copy, and as a line job's LoC ALTO), so ten jobs need at most about
1 GiB of the Azure job's 2 GiB of scratch, where 100 jobs copied down together could need more
than it has. A larger group is one ledger load for more jobs; raise it only where the scratch
disk is larger. `JOB_IDS` names each job once: a repeated id is refused before anything is
copied down.

A batched `export` of queue-fed pages takes `EXPORT_TOGETHER=1` (the controller's
`--export-together`, #2387): one `usnm-boinc export --page-batches` run for all the batches of the
execution, then each batch on its own only if that run fails. The step runner passes the variable
only from the commit that added it, so install the new `usnm-boinc-step` with the image.

A resumed `export` of several batches also takes `HANDOFF_JOB_PAGES`, the page of each job in
`HANDOFF_JOBS`. The step runner refused it over ssh until 8 December, which failed every export
of a plan with `--batch-export` once pages of more than one batch had journals but were not yet
submitted. `test_onprem_step.py` now compares the controller's export variables with the step
runner's list. Install the new `usnm-boinc-step` before a plan runs with `--batch-export` again.

To ship a hand-off fix without a new server image, build the changed `usnm-boinc` or
`handoff-job.sh` over the running image, built on bookworm from the running image's source plus the
fix, and put the new image's `sha256:<id>` in `/etc/usnm-boinc/handoff-image`. Only hand-off steps
read that file. `/etc/usnm-boinc/stage-image` does the same for `quality-stage` alone, which
writes only its campaign's tree (#529). Delete either once `SERVER_IMAGE` carries the fix:

```dockerfile
FROM <SERVER_IMAGE>
COPY usnm-boinc /usr/local/bin/usnm-boinc
COPY handoff-job.sh /usr/local/lib/usnm-boinc/handoff-job.sh
```

## Azure after the cutover

### Local handoff journals

A queue-fed priority-controller plan can set `handoff_root` to an existing local
directory, mounted into bridge and handoff containers at `/handoff-state`. The
controller uses filesystem locking and reads inventory and journals directly;
Azure handoff reads are refused in this mode. Every handoff step must be routed
on-prem. The root must contain `dispatch/jobs`, even for an empty initial queue;
a missing inventory is an error, not an empty-backlog fallback. The root must be
owned by the controller's service user with mode `0700`: claims hold private
queue receipts.

The on-prem runner mounts `/srv/usnm-boinc/handoff-state` read-write when present.
An operator can select its host path with `USNM_BOINC_HANDOFF_ROOT`; SSH callers
cannot choose a container mount. The runner independently requires a canonical,
non-symlinked root owned by its service user with mode `0700`. The controller must
see the same filesystem as the runner. Set
`HANDOFF_URL=/handoff-state` in the host's handoff settings at cutover. Bridge
calls use this fixed container path, never a caller-selected local directory.
The controller passes `EXPECTED_HANDOFF_URL` to every on-prem handoff step.
The runner compares it with its host-owned setting before launching anything;
a mismatch fails without hiding queue messages or modifying either backend.
Local handoff calls without this marker are refused.

For the initial local cutover, colocate the priority controller and authoritative
handoff root on the BOINC host. Separate containers may bind the same host
directory, but a cross-host filesystem mount is not qualified by the local
locking tests. Do not retain an independently writing controller on the scan-fetch container.
Before enabling the replacement timer, stop the old timer, wait for its current
tick to exit, and verify that no old controller or bridge writer remains.

Qualify the intended filesystem before switching authority: reject a second
controller while the first holds its lock, kill the disposable lock owner and
confirm a fresh process can recover, then replay an isolated submitted job
through separate CLI containers without changing its stage or bytes or creating
another job. Run these checks with networking disabled against private copies;
they do not authorize a live cutover or substitute for actual returned-result
collection.

Stop new controller starts and wait for its current tick and bridge steps to
finish before the final state copy. Copy and independently verify dispatch
requests and journals, claims (including live pop receipts), spools, trust,
scheduler inventory, and any still-needed input objects. Preserve job IDs,
scientific identities, stage history and queue leases. Then switch both the
controller and host settings together. Keep the Azure copy read-only for
rollback; never run one writer against each copy.

Acceptance requires real submission, returned-result collection, restart and
duplicate-free replay using the local journals. Changing this transport alone
does not migrate the queue backend, Cosmos or lake storage. Key Vault and
managed-identity credential access may remain in Azure.

With `"server": "onprem"`, `provision-boinc.sh` deploys only what the on-prem server still uses: the two identities (the main environment's Bicep reads `usnm-boinc-id-<env>`), the Key Vault the host reads, the VNet (its `aca` subnet is in the main environment's storage network rules) and the static site. The stack deletes the rest: the server app, its jobs and environment, MySQL, both project storage accounts, Log Analytics, the workbook and the private endpoints. The provision then checks that the on-prem server answers at the master URL. Prod moved on 2026-10-21.

`mysql-admin-password` in the vault still gets a new value on every provision. It no longer matters: the on-prem host keeps its own copy in `/etc/usnm-boinc/secrets/db-admin`.

Work that ran as Azure jobs, and where it runs now:

| Work                                                         | On-prem                                                                                                                                                                                                              |
| ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Bridge steps (the controller's submit, spool-out, inventory) | `usnm-boinc-step`                                                                                                                                                                                                    |
| Gold bundle                                                  | `usnm-boinc-step --env prod --step gold-bundle --var GOLD_CAMPAIGN=<campaign> --wait-mins 360`, run as root on the host                                                                                              |
| App version publish                                          | `boinc/scripts/boinc-app-release.sh --onprem-host <Proxmox host> --onprem-ct <id>`: builds the `appver` image in the container and runs `usnm-boinc-step --target publish` (#961)                                    |
| Quality wave                                                 | the on-prem feeder in the batch container (#962, [boinc-quality.md](../apps/quality.md#on-prem-feeder-v1-wave10-on)): staged inputs reach the server through `usnm-boinc-step`; the server reads no scan data itself |

## Cloudflare

`boinc.usnewsmap.com` is a proxied CNAME to the tunnel. Volunteer clients and the controller are scripts, so the zone's bot checks are set up not to block them. That configuration is kept outside this repository. [ADR-0024](../../design/adr/0024-cloudflare-tunnel-and-r2-credentials.md) records the ADR-0009 exception for the Cloudflare credentials.

## LAN access (#1357)

**Status: the network-wide records were rolled back on 30 October 2026, and [project-run clients](#project-run-clients) now use a hosts entry instead.** Everything else on the LAN goes through Cloudflare. Firefox failed with `SSL_ERROR_INTERNAL_ERROR_ALERT`, because the gateway still forwarded the public HTTPS record advertising Cloudflare's Encrypted Client Hello, and Caddy here can't answer its outer name, `cloudflare-ech.com`. Both local records were removed. Caddy, the certificate, its timer and the guard remain. Don't restore the records until browsers are handled and tested as well as BOINC clients. The rest of this section, up to the 30 October live acceptance, describes that setup as designed.

Home hosts don't go out to Cloudflare and back in through the tunnel. The UniFi gateway's local
DNS answers `boinc.usnewsmap.com` with the BOINC server container's LAN IPv4 and IPv6 addresses. Its IPv4 address has a DHCP reservation. The address isn't written here. Anywhere else, the name is still Cloudflare's.
Clients keep the master URL, scheduler, download and upload URLs, and normal certificate
checks. The controller's `--server-status-url` is unchanged.

On the BOINC server container, Debian's Caddy serves 443 with a public Let's Encrypt certificate for the name and
reverse-proxies to `localhost:80`, Apache's only allowed path, which cloudflared also uses. There's
no image change or server restart. `origin-tls.yml` issues the certificate (`origin_tls.py --target
boinc-lan`, with its own ACME state) into the deploy-only secret `usnm-prod-boinc-lan-tls`. The
host's Arc identity can read only that secret, never the DNS token or the ACME account.
`usnm-boinc-lan-tls.timer` pulls it daily, checks name, expiry, key, chain and that it's not older
than the installed one, and restarts Caddy when it changes. The vault name has no default: the
unit reads `USNM_TLS_VAULT` from `/etc/usnm-boinc/lan-tls.env`, which the setup script writes
from `--vault` and which must match the repository variable of the same name
(`docs/operations/origin-tls.md`). Caddy's access log,
`/var/log/caddy/boinc-lan.log`, shows the LAN clients; Apache sees `::1` for both paths.

```sh
python3 scripts/azure/origin_tls_bootstrap.py --boinc-lan   # operator, once: the secrets and grants
gh workflow run origin-tls.yml -f validate-dns=true         # then check the run
tar -C boinc/scripts/onprem/lan-tls -cf - . | ssh root@<Proxmox host> 'cat > /root/lan-tls.tar'
ssh root@<Proxmox host> 'pct push <onprem-ct> /root/lan-tls.tar /root/lan-tls.tar && pct exec <onprem-ct> -- sh -c "mkdir -p /root/lan-tls && tar -C /root/lan-tls -xf /root/lan-tls.tar && /root/lan-tls/lan-tls-setup.sh --vault <TLS vault name>"'
```

Then add the gateway's local A and AAAA records (using the BOINC server container's current LAN addresses).
Wait for both cached public record types to expire before checking the cutover.
**Rollback:** delete both local records, and clients go back
through Cloudflare when their resolver cache expires. Caddy and the guard can stay. To remove the
guard, `systemctl disable --now usnm-boinc-lan-guard`.

### Live acceptance (30 October 2026 UTC)

The public certificate expires 27 January 2027. Both local DNS record types now resolve to
the BOINC server container; public resolvers still return Cloudflare. Direct HTTPS passes normal certificate
validation from a LAN workstation, the first client container, the local evaluation container and the scan-fetch container. Caddy recorded actual BOINC scheduler RPCs,
downloads and uploads returning 200, including Linux and Mac clients, without changing their
master URL or work-acquisition settings. The public tunnel still returns 200.

Non-loopback port 80 is refused. Reloading nftables preserved the guard; its enabled boot
dependencies include nftables, and nftables wants the guard. The certificate sync succeeded
again with an unchanged certificate. The BOINC server's PID and startup timestamp did not
change. A reboot of the BOINC server container was deliberately not performed during active work; boot ordering was
checked with systemd instead.

### Project-run clients

Clients the project runs on the LAN reach the BOINC server container through one entry in their own
`/etc/hosts`, so the network's DNS and every browser stay as they are. This covers hosts 2, 9, 10
and 12. The master URL, scheduler, download and upload URLs don't change. Certificate validation
stays on. The client checks Caddy's public Let's Encrypt certificate against the roots it already
trusts, with nothing disabled and no new root added. The client resolves the name for each new
connection, so running tasks and the client itself need no restart. A connection already open to
Cloudflare stays in use until it's been idle for about two minutes, so the Caddy log can lag the
change by a few minutes.

In the client's container, as root, using the BOINC server container's current LAN IPv4 address:

```sh
cp -p /etc/hosts "/etc/hosts.pre-boinc-lan-$(date -u +%Y%m%dT%H%M%SZ)"
printf '%s boinc.usnewsmap.com\n' "$BOINC_LAN_IPV4" >> /etc/hosts
getent ahosts boinc.usnewsmap.com    # only that address
curl -sS -o /dev/null -w '%{http_code} %{ssl_verify_result}\n' https://boinc.usnewsmap.com/server_status.php?xml=1
```

Append in place, keeping the file's inode, because a client in its own mount namespace may hold
the same file. Keep the entry outside the `# --- BEGIN PVE ---` block. Proxmox rewrites only that block,
so the entry survives a restart. Check the result in `/var/log/caddy/boinc-lan.log`, where
the client's LAN address appears, and in the validator log.

**There's no automatic fallback to Cloudflare.** If Caddy or its certificate fails, these clients
retry with BOINC's usual backoff and keep their finished work. The tunnel runs on the same container,
so losing the container stops both paths anyway. If the BOINC server container's address changes, update each entry.

**Rollback:** delete the entry, or restore the backup, on that client. Its next connection goes
through Cloudflare. No restart is needed.

Live acceptance (1 November 2026, all four hosts, no client restarted): real scheduler RPCs on
each host and real uploads on hosts 2, 9 and 10 returned 200 in the Caddy log from each client's LAN address, and
the validators accepted the results those uploads carried. Host 12 runs no tasks, so it proved the
scheduler path only. In Cloudflare's analytics the LAN's public address went from 367 POSTs and
62 MB of uploads in the hour before, to 1 POST and 0.1 MB in a 30-minute window after. Caddy logged
about the same upload rate over that period.

## Qwen model files on R2

The four Qwen model files are too large for Cloudflare's cache (512 MB on the plans the zone can use) and are the largest repeat downloads, so they're also hosted in the public R2 bucket `usnm-boinc-models`, at `https://models.usnewsmap.com`. Xiaomi-OCR-0's GGUF and projector (#1776) are hosted there too, so every model file comes the same way. Workunits don't change. The Single Redirect `usnm_boinc_models_r2` sends those exact `/usnmocr_download/<dir>/<name>` paths to the object of the same name with a `302`. The BOINC client follows it. The rule runs at Cloudflare, so a client that reaches the server directly downloads from the server. [Project-run clients](#project-run-clients) do that, so all six files must stay on the server while they use the LAN path. Other clients follow the redirect.

The rule lists exact paths on purpose, so a file that isn't in the bucket keeps coming from the server. The server's copies stay in place as the source of truth.

When `weights.lock` adds a model file:

1. Upload it to the bucket under its physical name, with `Cache-Control: public, max-age=31536000, immutable`, and check that its `ETag` equals the `.md5` file's checksum. The object must fit one `PUT` (under 5 GiB). A multipart upload's `ETag` isn't the file's MD5, so hash a full download of it and compare that with the `.md5` file before adding the path.
2. Check `https://models.usnewsmap.com/<name>` returns the same `Content-Length`.
3. Add the path to the rule. Remove paths of revisions no workunit uses.

To undo it, delete the rule. Downloads go back to the server at once.
