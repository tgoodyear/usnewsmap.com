# Reviewed BOINC bootstrap pipeline (#551)

`boinc/scripts/bootstrap_pipeline.py` orchestrates the existing BOINC scripts. It
never imports private signing keys, unlocks storage, merges a PR, resets Git,
reinitializes a partial project, drops a database, or deletes a resource. It does
not replace the proposed subscription/dev bootstrap in PR #634: the isolated
BOINC resource group, registry, policy/waiver prerequisites and credentials must
already exist. It never invokes the full application provisioner.

This page covers the Azure lifecycle, for a server hosted in Azure; an omitted
`server` keeps the schema's Azure default. Prod's server has run on-prem since
21 October 2026. For it, pass `--onprem-host` and `--onprem-ct`, which select the
separate on-prem lifecycle (`boinc/scripts/onprem_pipeline.py`, #1258). That
lifecycle builds local Podman images and reviews an on-prem release manifest instead
of Azure pins. It is described in
[boinc-onprem.md](onprem.md#reviewed-resumable-release-pipeline-551).
Without those arguments, preflight rejects on-prem or unknown server modes from
freshly fetched main, including on resume and `--dry-run`, before invoking
acceptance validation or any lifecycle phase. Do not change production's server
mode to bypass this gate.

## Interface

Run from a clean, current-main checkout. Before any resource mutation the pipeline
verifies that #548's entrypoint `boinc/scripts/acceptance.py` exists on
`origin/main` and in the checkout, and invokes its offline config validator. A
missing entrypoint is an explicit failure, not a fallback to registration-only
acceptance.

Put operator inputs in ignored `target/`, with private directory/file permissions:

```json
{
  "env": "dev",
  "app": "usnm_qwen",
  "version": "2.0",
  "platform": "x86_64-pc-linux-gnu",
  "plan_class": "docker_mt_2b",
  "signing_host": "approved-signing-host.example",
  "acceptance_config": "acceptance-config.json"
}
```

`acceptance_config` is resolved relative to this config, and is exactly #548's
reviewed config format. No passwords, authenticators, key contents or arbitrary
command overrides are accepted by this pipeline's own config. #548 owns private
account configuration and client cleanup; do not put that config in Git. All
fields above are required, and unknown fields are rejected. A `usnm_ocr` release signs with `--hold` by default (#1687): the version is published deprecated, so release it with `app-version-hold.php --action release` (docs/boinc/apps/app-release.md, "Held versions") before the acceptance phase, which needs it sent. `"release_mode": "outrank-pinned"`, the one optional field, publishes it live instead; it is accepted only for `usnm_ocr` and `usnm_gold`. The Azure lifecycle
supports Linux x86_64 container releases: `usnm_ocr/docker`,
`usnm_qwen/docker_mt_2b`, and `usnm_qwen/docker_nvidia_cuda_8b`. Other app,
platform and native build contracts fail before deployment instead of silently
selecting the wrong worker.

```sh
python3 boinc/scripts/bootstrap_pipeline.py \
  --config target/bootstrap-config.json --state-dir target/bootstrap-run --dry-run
```

Dry-run fetches main and invokes **only** #548's offline validation, never any
provision/build/sign/publish/client action. It returns the ordered phase plan. It
may create a private local state directory/lock, but does not advance state.
Tests use fake GitHub/Azure/SSH/registry interfaces; Docker is unnecessary.

Execution uses the same command without `--dry-run`. The runner no longer takes
a `--coordination-claim` URL (#529, the issue it pointed to, is closed) and
rejects the argument. Running it is **not** resource/cost authorization, signing
approval or permission to deploy: the operator must hold the maintainer's
approval and all other necessary approvals for the entire execution window. No
live execution is part of this implementation's acceptance evidence.

## Durable phases

| Phase            | Action and completion gate                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `base`           | Invoke `provision-boinc.sh` only when server/bridge are both absent. Existing immutable runtime pins skip this phase; they are never erased to force bootstrap. Existing script owns safe initialization, secret isolation and partial-project refusal.                                                                                                                                                                                                        |
| `server`         | `build-boinc-images.sh` builds server/bridge from a clean, main-pinned isolated worktree. Existing content-key build caches are retained.                                                                                                                                                                                                                                                                                                                      |
| `worker`         | Dispatch existing main-only `boinc-worker.yml` or `boinc-qwen.yml` with a unique durable correlation; resume by that run, require terminal success, download the immutable final-digest receipt for that exact run/attempt/model/source, verify its public GHCR digest, and record that identity. Mutable commit tags are never promotion inputs. Partial reruns resolve the selected model's latest successful job attempt, not an unrelated model's attempt. |
| `review-runtime` | Commit only allowed server/bridge/worker pin changes, push a deterministic candidate branch, create a PR, then block. No deployment until that PR is merged into main, has recorded approval and successful CI, and the entire main settings document still equals the candidate.                                                                                                                                                                              |
| `runtime`        | Provision from a fresh main-pinned checkout with exactly those reviewed settings.                                                                                                                                                                                                                                                                                                                                                                              |
| `sign`           | Invoke `boinc-app-release.sh --prepare-only` against the configured signing host, pinned worker and exact app/version/platform/plan. The existing isolated SSH/network-disabled signing implementation owns keys. Any signing failure, including locked/unreachable storage, is fatal. It is never bypassed or unlocked. No publication occurs here.                                                                                                           |
| `review-app`     | Open the second immutable pin PR; require the same reviewed-main/CI gates for `images.appver`. Only that field may change; the reviewed app-specific worker pin is immutable during signing.                                                                                                                                                                                                                                                                   |
| `publish`        | Run the existing provisioner from the reviewed main settings; immutable app version replay/registration/public-health checks remain its responsibility.                                                                                                                                                                                                                                                                                                        |
| `acceptance`     | Invoke #548 with exact release identity and a private evidence path. Require accepted canonical client execution **and** completed cleanup; registration alone cannot complete this pipeline.                                                                                                                                                                                                                                                                  |

Qwen CPU/GPU digests are reviewed in app/plan-specific manifests under
`boinc/infra/boinc/releases/<env>-<app>-<plan_class>.json`. Their runtime
PR preserves the shared `images.worker` Tesseract default; signing uses the
reviewed app-specific digest explicitly. The runtime review allowlist permits
only server/bridge changes plus that app pin for Qwen, or server/bridge/default
worker pins for OCR.

Candidate PRs deliberately require review outside the automation; the pipeline
requests their initial Copilot review but never approves or auto-merges its own
artifacts. Promotion accepts recorded GitHub approval, an exact-head explicit
approval event from a verified write/maintain/admin reviewer, or an exact-head
Copilot GREEN/BLUE outcome under the repository policy when no aggregate review
requirement is configured. `REVIEW_REQUIRED`/`CHANGES_REQUESTED` cannot be
overridden by fallback approval. Promotion always requires no unresolved review
threads and successful CI. This does not assume GitHub's aggregate review decision
is configured on the repository. An open PR, running worker build
or pending CI is durable `blocked` status (exit **3**). A scheduler can repeat the
same invocation to advance after these gates without by-hand build/sign/publish
handoffs. Successful completion exits **0**; missing inputs, locked signing,
unexpected dirty files, changed reviewed settings and failed operations exit
**1** with fixed diagnostics. Subprocess output is suppressed to prevent secret
leakage. Cancellation forwards SIGTERM and allows bounded child cleanup before
SIGKILL; acceptance receives its explicit 600-second cleanup budget plus a
60-second grace margin, with repeated parent interrupts masked during teardown.
Inspect the upstream build/PR runs through their normal protected
interfaces; this pipeline does not copy their logs into its receipts.

## State and recovery

Base provisioning and server builds compare the entire workspace settings with
freshly fetched main before any operation, even if local settings edits were
committed cleanly. Promotion's field allowlist is anchored to the original
reviewed source, not a later local settings commit.

State must live below this checkout's ignored `target/`. The private directory
contains atomically written `state.json`, a process lock, managed Git worktrees,
and #548 evidence. Keep it between invocations. The successful acceptance receipt
is checksum-bound to state and revalidated even when resuming a completed run;
missing or altered evidence cannot produce another complete claim. State binds
the complete pipeline
config and acceptance-config checksum; changing either cannot silently resume an
old run. It records phase intent **before** side effects and commits successful
completion **after** gates pass. A completed phase is not rerun. The state lock
serializes the same run locally; existing BOINC provision/signing locks and the
maintainer's approval remain required across runs/hosts.

Interrupted/failed phases are ambiguous and cannot automatically replay. After
reconciling their external effects and approving that exact retry, supply
`--approve-retry PHASE`. This is permission to retry the existing non-destructive
phase, not permission to delete/reset/reinitialize anything. A dirty build or
signing workspace still fails the underlying clean-tree gate, and a prior
acceptance evidence file still fails #548's exclusive-create protection. Those
cases need separately reviewed recovery; the pipeline does not remove evidence,
wipe partial trees or guess that a timed-out side effect never happened. Worker
dispatch intent without a visible matching run similarly blocks rather than
publishing a duplicate. No automatic destructive-recovery mode exists.

### On-prem: staging directory, publication retry and the build's lock (#2470)

**Staging directory.** The `server` phase unpacks the archived source into a private
directory in the server container, `/root/.usnm-bootstrap-<run id>`, and the build keeps
its per-image ID receipts beside it. The verifications and the acceptance phase run
their scripts from that copy, so it stays for the whole run. When the last phase is
done the pipeline removes it and reports `"staging": "removed"` with the result. A
removal that fails does not fail the completed run: the result says `"staging": "left"`,
a fixed warning is printed, and the next invocation of the completed run tries again.
A run that is abandoned before it completes leaves its directory in place. Remove it by
hand once no operation of that run is still going. The local state directory is not
removed (see above).

**Publication blocked at the step lock.** `publish` waits up to 5 minutes for the
production step lock. If the lock is still held then, the step runner ends with status
1 before it starts the publication container. The pipeline cannot tell that status from
a publication that failed part way, so it records `publish` as failed and the next run
needs `--approve-retry publish`. The retry reads the installed runtime back, then asks
for the lock and publishes again with the same reviewed image. A repeated publication
of a version that is already on the share adds nothing: `publish-appver.sh` requires
the version's files to be identical to the image's and fails if they differ, and
`update_versions` skips a version it already has. The approval covers that one attempt.
Once `publish` is recorded as done, no later run publishes again.

**The server build holds the step lock.** The `server` phase builds four images under
the production step lock, and the four builds share one limit of 3 hours 50 minutes
(`BUILD_STAGE_SECS` in `onprem_artifacts.py`, #2493). The pipeline waits 10 minutes
longer than that for the build, so the build ends and frees the lock before the
pipeline stops waiting. A build past the limit is ended with its whole process group,
and the pipeline reports that the shared limit was passed. The phase is then recorded
as failed. The images already built are kept, and a rerun with `--approve-retry server`
resumes from them. A process that left the group is not ended and could still hold
the lock, so check that no build process is left before the retry. The build runs the helper of the pinned commit, so a phase pinned
before the shared limit still has 4 hours for each image, and the pipeline waits just
over 16 hours for it. If the pipeline's wait ends first all the same, or the connection
fails or is lost, the error says that the build may still be running and holding the
lock. Check that it has ended before the retry. Steps that need the
lock wait or report busy until the build ends. Holding the lock is unchanged. The lock is what
keeps a second build or an install from starting while the first build's supervisor is
still running after a lost connection, and the receipts a partial build reuses assume
one build at a time in the staging directory. Giving the build its own lock belongs
with the split of the step lock in
[host-locking-design.md](host-locking-design.md) (stage 3). Until then, run the `server`
phase in a window where the feeds can wait.

Review waits and successful phases resume automatically. Stale/main-divergent
candidates fail closed instead of deploying historical pins. Never edit state to
mark phases complete or bypass a review/signing/cleanup gate. Retain run state,
PR links and acceptance receipts for audit; resource teardown is not inferred
from deleting local state.

## Validation and outstanding operational acceptance

```sh
python3 -m unittest boinc/scripts/test_bootstrap_pipeline.py boinc/scripts/test_onprem_pipeline.py
```

The dedicated `boinc-bootstrap-pipeline` workflow runs only these offline tests
and syntax checks. It has read-only repository permission and no Azure/signing
credentials or publication jobs. The acceptance runner's tests run with the other
script tests in `ci.yml`'s `script-tests` matrix (`scripts/ci/run-unit-tests.py`).

A real end-to-end run needs reviewed operator inputs, an approved
reachable/unlocked signing service, explicit resource authorization, the pin PR
reviews/CI and the maintainer's approval for an execution window, run through
the session that owns production with no other production step running. Its acceptance phase also
needs #548's isolated test account, dedicated client and staged fixture. In the
Azure lifecycle, native and other worker/platform contracts and subscription
bootstrap are outside the supported interface; they fail clearly instead of being
claimed as tested. Live canonical execution/cleanup evidence is not established
by fakes.
