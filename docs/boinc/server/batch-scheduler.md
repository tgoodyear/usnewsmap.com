# BOINC volunteer batch controller

Issue [#525](https://github.com/tgoodyear/usnewsmap.com/issues/525). The controller chains the cache push, hand-off export, bridge `submit-remote`, assimilator `spool-out` and trust-checked hand-off `collect`. It runs one bounded tick, not a daemon, and does nothing remotely without `--apply`. Prod runs it from a pinned checkout ([below](#on-prem-controller-host-ct-211)).

A failed subprocess leaves `last-command-failure.json` (mode `0600`, replaced atomically) in the private state directory: step label, timestamp, exit code or exception class, and the last 16,384 characters of each output stream (partial timeout output included), never arguments. Only the latest failure is kept; a later success doesn't erase it, and a failure to write it is reported. Telemetry never carries subprocess output. The file is sensitive: read it on the controller host, not in GitHub, CI or telemetry, and check its timestamp and label before tying it to a tick. Nothing retries automatically.

## Recovering a contract-invalid canonical output

BOINC validity doesn't prove native output integrity. Don't patch a checksum in `result.json`, replace output with empty files, reset the journal, or release a failed page to rediscover the same workunit. Trust holds, missing files and transport errors aren't permanent failures. Once the exact job, canonical result and assimilator spool are reconciled, the local-only disposition is:

```sh
usnm-boinc reject-output --root "$dispatch_root" --spool "$canonical_spool" \
  --job "$job" --expect-result-sha256 "$result_sha256" \
  --expect-text-sha256 "$text_sha256" --expect-alto-sha256 "$alto_sha256"
```

Hashes come from the reviewed canonical bytes (empty files included). It rejects only invalid result JSON or a failed native provenance, checksum or UTF-8 contract; it refuses missing or changed files, accepted snapshots, bundles, unsubmitted jobs and valid outputs. It keeps the bytes and a content-free receipt in `quarantine/<job>/rejected/` before marking the job `failed`. Replays are idempotent; conflicting receipts or bytes fail.

For a remote hand-off, back up both dispatch journals and the canonical files under the exclusive operator and controller locks, then on a private copy:

1. Compare bridge `handoff/jobs/<job>/record.json` with collection `dispatch/jobs/<job>/record.json` (the latter can stay reserved while the bridge is submitted; don't advance it). Identity, plan, stamp and ledger must match, with a confirmed submitted workunit, no bundle and no uncertain submission; a mismatch needs reconciliation, not disposition.
2. Use the submitted bridge record; fetch collection `dispatch/jobs/<job>/accepted/` into it and check the bridge's. Any accepted manifest makes the command refuse; never discard it. Keep existing quarantine files so a retry can't overwrite conflicting evidence.
3. Write the failed record to both records above and the quarantine to collection `dispatch/quarantine/<job>/` (via `handoff put`) and the bridge's quarantine path; verify all hashes before resuming.

`--dead-letter-failed` then sends only that page to `ocr-deadletter` with the journal's reason, keeping the reservation and scientific database. Confirm settlement and a clean next tick; a lost lease needs reconciliation. Requeue is never automatic. Before settlement, roll back by restoring the journals under the same locks; after it, never restore a submitted journal or replay work: keep the receipt and reconcile the dead letter and reservation.

## Allocation and boundaries

An explicit cohort is page keys from one prefetch manifest snapshot, one base batch and one native plan, reserved for this controller (not also an on-prem node plan); the exporter still reserves the ledger and refuses conflicts. LoC batch names are case-sensitive (`curiv_joshuaTree`, `lu_Cypher`); use the base batch, not `_verNN`. Other pages stay on-prem work unless the controller reads the queues ([Queue-fed work](#queue-fed-work)). It never fetches from LoC, changes scanfetch, rolls the worker image, issues gold outside [onboarding](#gold-onboarding-901), overrides trust, attaches clients or retries terminal failures.

The host needs Python 3.9+, Azure CLI, `jq`, Bash, an Azure login and the checkout's environment outputs. Bridge steps run through `boinc/scripts/start-boinc-bridge.sh` or, with `step_command`, `usnm-boinc-step` on the BOINC host ([boinc-onprem.md](onprem.md), cutover step 5). Server and bridge images need `batch-inventory`; keep the immutable worker pin. Don't deploy server or bridge images, or run the controller, while another release owner is changing them.

An explicit cohort's configuration is operator-owned JSON outside version control; replace the example's illustrative values and `image` digest with the approved pin. `push_command` is a trusted literal argv prefix for `scripts/ocr-node/push-boinc-scan.sh` (from another host, e.g. `ssh -o BatchMode=yes <user>@<host> pct exec <ct> -- …`); it gets `--scan`, `--manifest`, account and root options and only reads cached scans and sidecars.

```json
{
  "schema_version": 1,
  "env": "dev",
  "account": "exchange123",
  "plan": "volunteer-cohort-1",
  "batch": "example_batch",
  "manifest": "snapshot-1/manifest.parquet",
  "image": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "push_command": ["/opt/usnm/scripts/ocr-node/push-boinc-scan.sh"],
  "scans_root": "/tank/ocr/scans",
  "manifests_root": "/tank/ocr/manifests",
  "batch_size": 10,
  "max_pending": 40,
  "pages_per_host": 2,
  "pages": [
    {
      "page": "sn12345678/1900-01-01/ed-1/seq-1",
      "scan": "/tank/ocr/scans/keep/example_batch/sn12345678/1900-01-01/ed-1/seq-1.jp2"
    }
  ]
}
```

Each scan must be the page's manifest scan with sidecar (the exporter checks). Up to 10,000 pages, 1 to 100 per tick. The hash pins allocation, limits and image: don't edit configuration or state mid-cohort. Finish or drain, reconcile failures and get operator approval before migrating the configuration or allocating another cohort. A fixed page list with a page another plan's journal is for is refused before any state or export, naming the page and that plan; keep the original plan's journals and choose other pages, historical cohorts included. A queue-fed plan passes such a page over instead ([below](#a-page-two-plans-claim-1685)).

### On-prem controller host (CT 211)

Prod runs the queue-fed priority controller in the scan-fetch container (#866) as its Arc identity, the `USNM_BOINC_HANDOFF_RUNNER` that pushes scans. `USNM_BOINC_CONTROLLER_ONPREM` (`infra/modules/boinc-controller.bicep`) grants it subscription Reader and a custom role on the main and BOINC groups to read, update and start the hand-off and bridge jobs (so it can act as their identities, a risk accepted for this host). On the host:

- `/opt/usnm`: main pinned to one commit ([Moving the controller checkout](#moving-the-controller-checkout-1412));
- `/root/.config/usnewsmap/prod/.env`: non-secret outputs;
- `/etc/usnm/boinc-priority-controller.json`: `claim_queues ["ocr-priority"]`, `claim_languages ["eng", "deu"]` (widened to `srp` by `--claim-language srp` since 7 November), `lease_hours` 36;
- `/var/lib/usnm-priority-controller`: state;
- push command `/opt/usnm/scripts/ocr-node/push-boinc-scan.sh` (local).

`--skip-claim-language <lang>` (repeatable) is the other way: a queue plan stops claiming _new_ pages in a language of its `claim_languages` (or `--claim-language`) without changing the allocation digest. Pages already claimed in it are exported, collected and published as before, and their messages left in the queue wait there. It must leave at least one language, and isn't for a native plan, whose trusted hosts are admitted per claimed language. Main skips `deu` since 26 November 2026: stock-engine German reads have no per-language evidence and would be discarded (#2127: 10.2% CER stock vs 4.6% for the fine-tuned Fraktur model B), so German CPU waits for Fraktur B.

Each plan ticks in its own unit, `usnm-boinc-priority-controller@PLAN.service`, from the template in `boinc/scripts/onprem/controller/` ([Per-plan ticks](#per-plan-ticks-1690)); the live plan is `@main`. Until a host is migrated, it runs every plan from one shared `usnm-boinc-priority-controller.service` (and the draining plans from `usnm-boinc-drain.service`). The live plan's tick runs with `--apply`, `--server-status-url https://boinc.usnewsmap.com/server_status.php?xml=1` (without per-app status every app's work counts as OCR, which can block priority claims while unrelated GPU queues are full) and `--max-global-pending 3000` (2000 until 3 November, [#1474](https://github.com/tgoodyear/usnewsmap.com/issues/1474)), from `/etc/usnm/boinc-priority-controller.flags` (on the shared service, `ExecStart` in drop-in `usnm-boinc-priority-controller.service.d/batch.conf`). The unit sets `Environment=USNM_SETTINGS_HOME=/root/.config/usnewsmap`, since a system service needn't inherit `HOME` and the hand-off launcher then can't find its local environment file (the bridge launcher's stack discovery still works); verify hand-off `--what-if` under systemd, not only a shell. Each plan's timer uses `OnBootSec=5min` and `OnUnitInactiveSec=5min`; the live plan's events are in `journalctl -u usnm-boinc-priority-controller@main.service`. Stop the plan's timer and let its tick finish before any configuration change; for maintenance that needs the controller paused, [pause every plan](#pausing-every-plan).

Keep `max_pending: 40`, `pages_per_host: 2`, `batch_size: 10` (admission `min(40, active_hosts * 2)` under the global cap). A status fetch or parse failure stops the tick. Tune with runtime flags, never by changing the configuration hash or resetting state; shorten ticks with [`--refill-cap`](#refill-cap-1447).

**Other apps' budget (#1474).** Stranded `usnm_qwen` replicas fill any cap, so `usnm_ocr` stops with `blocked_by: "global_safety_cap"`. `--other-app-budget B` counts other apps' unassimilated workunits (the inventory's `pending_workunits_by_app`) toward the cap only up to `B`, which must be below a cap set explicitly (flag or `max_global_pending` in the configuration), leaving the cohort `cap - B` less collection backlog. The count is per app, not the residual after OCR's named workunits, so unlisted OCR work counts in full. OCR plans only (Surya refuses it). Under a budget, all apps' work counted in full may not pass the feeder's 4,096 slots (`shmem_work_items`, reason `global_hard_cap`, which `max_global_pending` doesn't lift). `--global-hard-cap N` (4,096 to 100,000, only with a budget) raises that bound for a queue of more jobs than slots: the feeder holds a window of the unsent results ([Feeder visibility](../apps/app-release.md#feeder-visibility)), the rest wait in the database, and `priority desc, workunitid` still serves user pages first. Before raising it, check that each app's cache share and query budget in `config.xml` still cover what must stay visible (Qwen's ready baseline, #860), since stranded work of another app counts toward the raised bound in full as well. Server images without the count discount nothing (`other_app_workunits: null`). Neither the pinned checkout nor the server image has it yet. To enable:

1. Roll the server image past it ([release pipeline](onprem.md#reviewed-resumable-release-pipeline-551)) and [move the checkout](#moving-the-controller-checkout-1412), in either order.
2. Add e.g. `--max-global-pending 3000 --other-app-budget 2500` to the live plan's flags file (leaves `usnm_ocr` 500: the 300 high watermark in #1474 plus margin; the budget is the operator's choice).
3. Dry-run (`controller-tick.sh --plan main --dry-run` shows `other_app_budget`; an invalid budget fails), run one tick.
4. Check `other_app_workunits` (not `null`), `global_pending_counted`, `global_hard_cap`, `backpressure_reason` before starting the timer. Removing the flag reverts.

### Per-plan ticks (#1690)

A oneshot service runs its `ExecStart` lines in order and stops at the first that fails, so in the shared service one plan's failed tick stopped the plans after it. Each plan now has its own unit and timer, from `boinc/scripts/onprem/controller/`:

- `usnm-boinc-priority-controller@.service` runs `controller-tick.sh --plan %i` from `/opt/usnm` at `Nice=10`, as the shared and drain services did, with no start timeout. A tick stopped with SIGTERM (`systemctl stop`, a shutdown) unwinds as it does on Ctrl-C: it releases its controller lock, prints a `boinc_batch_failure` line with `terminated by SIGTERM` and exits 143; later SIGTERMs are ignored while it releases, and a first SIGTERM that arrives while the lease is already being released waits until that release has ended (#1698). One that arrives after the tick's work and just before that release begins is followed by the release all the same. The termination line carries what any failure line does (`timings`, the held results, `native_pause_cleared` for each pause clear still owed). If the release fails after a SIGTERM, the release's own failure line comes first, then the termination line, and the exit status is still 143. A tick killed outright (SIGKILL, the OOM killer, a power loss) can't do that. With the storage-account lease, the lease id a tick asks for is written to `<state dir>/controller-lease.json` and synced to disk before the acquire is sent, and it stays there until the tick that asked for it has released that lease itself (a failed acquire or a failed release leaves it, since either may have left the lease held). The file holds every request left this way, each with the time it was asked and, once a tick has tried to release it, the time of the last try (`tried_at`), at most 100 of them. The plan's next tick tries to release each recorded id before it takes its own lease, with one `boinc_batch_stale_lease` line on stderr (`released`, `record_kept`, `requests_kept`, `requests_tried`). Each release call takes at most 60 seconds and all of them at most 5 minutes, and none is sent after one that timed out or could not be started; the requests not reached stay for the next tick. The requests no tick has tried go first, then the ones tried longest ago, and among equals the newest. So the requests one tick did not reach are the first the next tick tries, and newer requests can't keep an older one that holds the lease from being reached. A tick stopped by a signal during the releases still writes what it tried; one killed outright does not. If a release failed and none went through, the tick reads the lock blob's lease state. With the blob still leased, or its state unreadable, every request is kept and the tick fails, as its own acquire would have, and the next tick tries again. Otherwise the tick goes on, and a request it tried is dropped only when it is more than an hour old, whether or not its release went through: a killed tick can leave its `az` child running, and that child can retry its acquire and take the lease after the id was released or the blob was seen unleased, so a younger request stays and each later tick tries its release again. Only recorded ids are released, so a lease someone else holds by then is never touched. A lease left with no record (a state directory that was lost) is still broken at boot or by hand. Feed health fires `controller_tick` on a tick still running past its hang limit instead.
- `usnm-boinc-priority-controller@.timer` starts the plan's next tick a set time after its last one ended, failed or not: each plan's cadence (below) is a drop-in, `usnm-boinc-priority-controller@PLAN.timer.d/cadence.conf`, and the template's own 5 minutes applies only without one. A plan whose bridge steps timed out (for example behind a long job on the BOINC host's step lock) tries again on its next tick, while the other plans go on ticking.
- `controller-tick.sh --plan PLAN` reads `/etc/usnm/boinc-priority-controller.PLAN.json`, `/var/lib/usnm-priority-controller.PLAN` and the plan's flags in `/etc/usnm/boinc-priority-controller.PLAN.flags`. The plan `main` is the live plan in the unsuffixed paths the shared service used, so no configuration or state moves. `--dry-run` runs the plan's tick without `--apply` or the lock, `--print-command` prints the command one argument per line, `--print-timer` prints the plan's timer drop-in, and `--add-flag ARG` (repeatable) adds an argument for one run, such as `--resume-native`.
- `install.sh`, run as root from `/opt/usnm` once the checkout holds these files, installs the template, the held-page archive's units and each plan's cadence drop-in (from every `boinc-priority-controller*.flags` in `/etc/usnm`) into `/etc/systemd/system`, and reloads systemd. It checks every flags file first and installs nothing if `controller-tick.sh` refuses one. It enables and starts nothing and doesn't write `/etc/usnm`. Run it again after changing a plan's cadence.

#### Flags files by kind

A flags file holds the plan's complete `batch_scheduler.py` flags. Each line is split on blanks, so a flag and its value can share a line, and a one-line, space-separated file (the native tick script's extras) works as it is. Blank lines and `#` lines are skipped. No shell reads it: quotes and backslashes are refused and nothing is expanded, so write paths and URLs plainly. It may not set `--config`, `--state-dir` or `--apply` (or an abbreviation of one), which the script sets, nor `--resume-native`, which goes in `--add-flag` for one run.

Lines starting with `@` describe the plan:

| Setting                         | Meaning                                                                  | Default                                     |
| ------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------- |
| `@kind main`, `native`, `drain` | required                                                                 |                                             |
| `@every TIME`                   | the timer's `OnUnitInactiveSec` (`TIME`: a number and `s`, `min` or `h`) | `main` and `native` `2min`, `drain` `30min` |
| `@boot TIME`                    | the timer's `OnBootSec`                                                  | `main` and `native` `5min`, `drain` `17min` |

The defaults are the cadences CT 211 ran on 12 November 2026 (`main` every 2 minutes since #529, `native-feed-4` every 2 minutes, the draining plans every 30 minutes). Every kind must have `--onprem-handoff claim`, `--onprem-handoff collect` and `--onprem-handoff export` in its file: without one, that hand-off step would go to the Azure hand-off job, which prod no longer has, so `controller-tick.sh` refuses to tick the plan (and `install.sh` refuses to install). A `drain` plan must have `--drain`, and only a `drain` plan may have it.

`main`, transcribed from the shared service's `ExecStart` (drop-in `batch.conf`); keep every flag the live line has:

```sh
@kind main
--server-status-url https://boinc.usnewsmap.com/server_status.php?xml=1
--max-global-pending 3000
--onprem-handoff claim
--onprem-handoff collect
--onprem-handoff export
# ... the rest of batch.conf's flags, e.g. --claim-language srp, --refill-cap 175,
# --check-state-dir /var/lib/usnm-priority-controller.queue-feed-10 (one per draining plan)
```

A native plan: the fixed flags from `native-feed-tick.sh`'s command line, then the plan's old extras file pasted as it is (on CT 211, `/etc/usnm/native-feed-native-feed-4.flags`, one line):

```sh
@kind native
--server-status-url https://boinc.usnewsmap.com/server_status.php?xml=1 --max-global-pending 3000 --other-app-budget 2500
--rest-journals --batch-spool-out --batch-collect --batch-export
--onprem-handoff claim --onprem-handoff collect --onprem-handoff export --dead-letter-failed
<the extras line, e.g. --check-state-dir ... --refill-cap 96>
```

`units_per_cpu` is in the plan's configuration, not its flags, so it carries over. A draining plan, from the drain service's line for it:

```sh
@kind drain
--drain <the rest of that line, --onprem-handoff claim, collect and export included>
```

`boinc/scripts/onprem/controller/test_controller_units.py` runs files of these three shapes through `--print-command` and `--print-timer` and checks the exact command and cadence.

One plan per instance replaces the host-only units: the shared service for the live plan, `usnm-boinc-drain.service` for the draining plans (#1784), and `usnm-boinc-native-feed@PLAN` with `native-feed-tick.sh` for the native plans (#1780; their configuration and state paths are already the template's).

To run a plan's tick by hand with an extra flag, stop its timer, wait for its service as below, then:

```sh
cd /opt/usnm
USNM_SETTINGS_HOME=/root/.config/usnewsmap \
  boinc/scripts/onprem/controller/controller-tick.sh --plan native-feed-3 --add-flag --resume-native
systemctl start usnm-boinc-priority-controller@native-feed-3.timer
```

#### The tick lock

Every plan's tick waits up to 30 minutes for `/run/usnm-boinc-controller-tick.lock` and holds it to the end, as the shared and drain services did, and `held-archive.sh` holds it for its whole run (#1766; `usnm-boinc-held-archive.service` sets `USNM_HELD_ARCHIVE_TICK_LOCK`). A tick that can't get it in time fails with a `boinc_batch_failure` that feed health classes as `lock_busy`.

A plan other than `main` skips its tick (a `boinc_batch_skipped` line, exit 0) instead of waiting while a held-page archive runs: the scheduled `usnm-boinc-held-archive.service`, a hand-run `usnm-held-archive-*` unit (such as `usnm-held-archive-queue-feed-11`), or any run that holds `held-archive.sh`'s own lock, `/run/usnm-boinc-held-archive.lock`. A `drain` plan also skips (`controller_paused`) while `usnm-boinc-priority-controller@main.timer` is stopped, as the shared drain service's `ExecCondition` did for the shared timer. Both are checked before the lock, every 30 seconds while waiting for it, and once it is taken. `main` doesn't skip: the archive stops `main`'s timer and starts a `main` tick when it ends. A run with `--gap-mins` (below, #2012) lets go of the lock between batches and leaves `/run/usnm-boinc-held-archive.lock.gap`: `skip_reason` in `controller/controller-tick.sh` then ignores the unit's state and the hand-run units, and a plan ticks until the next batch takes the lock again. A run that is still queued behind another archive's locks (#2131) holds and pauses nothing: while it waits, `held-archive.sh` writes its systemd invocation ID to `/run/usnm-boinc-held-archive.lock.queued.d/`, and `skip_reason` doesn't count a unit whose current invocation is listed there, so the only skip left is the lock's, while another archive's batch holds it. On 23 Nov 2026 native plans skipped for 7 and 13 minutes behind queued archive runs before this. A native plan keeps ticking while only `main` is paused; to pause every plan, use [Pausing every plan](#pausing-every-plan).

The lock stays host-wide, so a native plan still waits for a `main` tick to end (10 to 20 minutes when it refills or runs gold). A narrower lock isn't safe while these hold:

- `main()` holds the hand-off container's controller lease (`scheduler/controller.lock` in `boinc-handoff`, `Transport.lock`) for the whole tick and doesn't wait for it, and every plan but a Surya plan takes the same blob. A second plan's tick beside the first fails at once with "the controller lease is leased"; the tick lock makes it wait. Narrowing the host lock alone gains nothing.
- `batch-inventory` writes one `scheduler/inventory.json` for the container, and `Transport.inventory` refuses one without its own nonce ("stale/concurrent inventory"), so two plans' inventories would overwrite each other.
- A tick lists every plan's journals and decides ownership from that listing: `owned_records` and pages two plans claim (#1685), other plans' archives and claims (`--check-state-dir`, #1713, read under the lease for that reason), and the SQL/journal check. That needs no other plan exporting, collecting or archiving meanwhile.
- The BOINC host runs one step at a time per lock (`onprem-step.sh`: `usnm-boinc-step.lock` for submit and gold, `usnm-boinc-handoff.lock` for hand-off steps, `spool-out` and `batch-inventory`) and waits at most `USNM_BOINC_STEP_LOCK_WAIT_SECS` (up to 300 s) before the step fails. Plans ticking side by side would queue there as well. A Qwen ship or collect held the step lock for 5 to 17 minutes, and a Qwen publication up to 48 minutes, until publication stopped walking every root's jobs under it (see [quality.md](../apps/quality.md)), so `--step-lock-wait-secs 1200` (0 to 1200, default 0) makes `submit-remote` and the gold steps ask for that long with `--lock-wait-secs`, which `usnm-boinc-step` takes up to 1200 s in place of the host's setting; the wait is added to their `--wait-mins`, so the step keeps its 30 minutes. Install a launcher that takes `--lock-wait-secs` on the BOINC host before setting the flag, or every such step fails as an unknown argument. A native tick that waits the full 1200 s runs past 900 s, inside the 1800 s a non-live plan's tick may take (#1837), but a main-plan gold tick that waits that long is a slow tick. `native-spot` is not one of these steps: it always asks for its plan's `native_spot_check.lock_wait_secs` (10 s by default) and is skipped for the tick when the lock stays held (#1919).
- A native plan's `submit-remote` that fails only because the lock stayed held (the launcher's one `another bridge step ... lock` line, and no step started) doesn't pause the plan when a fresh inventory shows no workunit and no bridge journal for any of those jobs: they stay reserved and the next tick submits them again (`boinc_native_submit_lock_retry`, `native_lock_retry` in the state). Any other failure, any sign of a partial submit, an inventory that cannot prove it or the seventh such timeout in a row pauses the plan as before.

Ticking plans side by side needs a lease and an inventory blob per plan (a `batch-inventory` change in the bridge image) and ownership checks that hold while another plan's journals change: [Plans side by side](#plans-side-by-side-1836) has them. Surya plans take no lease, but they take the tick lock as well.

#### Plans side by side (#1836)

`batch_scheduler.py --plan-scope --admission-lock FILE` lets a plan's tick run beside other plans' ticks. Use it with a step runner on the BOINC host that takes `PLAN_SCOPE` ([onprem.md](onprem.md)), for a plan whose hand-off steps all run on-prem against the Azure hand-off container and whose name is lower-case letters, digits and dashes:

- The plan takes its own controller lease, `scheduler/plans/<plan>/controller.lock`, not `scheduler/controller.lock`. A second tick of the same plan still fails it at once, and so does a lease a dead tick left when the plan's state directory has no record of it (above). `break-stale-lease.sh --plan-leases` breaks every leased plan lease as well as the shared one, under the tick lock taken exclusively.
- Its `batch-inventory`, `native-spot` and `container-spot` reports are read from `scheduler/plans/<plan>/`, and its hand-off steps, `spool-out`, `batch-inventory`, `submit-remote` and the spot steps carry `PLAN_SCOPE=<plan>`. On the BOINC host one plan's hand-off steps then run beside another's; `submit-remote`, the spot steps and gold still take the step lock one at a time.
- The admission lock (`--admission-lock`, a file on the controller host that every such plan names) is held by one plan at a time around gold and around everything from publishing held pages through claims, exports, submits and spot replays. On taking it, the tick reads every plan's journals and the `--check-state-dir` plans' claims again, and a fresh inventory: workunits other plans created since this tick's own inventory count against every cap (`extra_workunits` in the tick's `admission`). So a page two plans claimed is exported by the first and passed over by the second (`ownership_conflict`, as before), and two plans never fill the same room under the global cap. Inventory, collect, spool-out, dead letters and reports run outside it.
- Priority: flock queues nobody, so the main OCR plan could wait its whole `--admission-wait-secs` behind native plans whose ticks hold the lock 20 to 30 minutes each. A priority plan holds a shared flock on `<admission lock>.waiting` while it waits; every other plan takes the admission lock only while no priority plan is waiting, and polls (within its own wait) otherwise. A holder is never cut off, so the priority plan waits for at most the tick that holds the lock. Priority plans are the ones named by `--admission-priority-plan PLAN` (repeatable); without it, every plan whose app is `usnm_ocr` (the main queue feed) has priority and the native plans don't.
- A tick that doesn't get the lock in `--admission-wait-secs` (default 900, at most 3600) claims, exports, submits and replays nothing that tick and ends normally, with `"admission": {"held": false}`. The next tick tries again.
- The held-page archive still runs alone: it takes the tick lock exclusively and side-by-side ticks hold it shared, so an archive waits for the running ticks and none starts while it runs.

`controller-tick.sh` runs every plan this way while `/etc/usnm/boinc-priority-controller.side-by-side` exists: it takes the tick lock shared and adds `--plan-scope --admission-lock /run/usnm-boinc-controller-admission.lock`, which a flags file may not set (`--admission-wait-secs` may go in one). It is one switch for every plan: a plan holding the lock alone beside plans holding it shared could wait for ever. The boot lease break runs with `--plan-leases`. To turn it on, with a step runner from #2038 or later on the BOINC host and a checkout with this change installed (`install.sh`, for the lease-break unit):

```sh
# pause every plan as in "Pausing every plan", then:
touch /etc/usnm/boinc-priority-controller.side-by-side
xargs -r systemctl start < /root/controller-timers.txt
```

To turn it off, pause every plan the same way, `rm /etc/usnm/boinc-priority-controller.side-by-side`, and start the timers. Each plan's lease under `scheduler/plans/` is released at the end of its tick; one a dead tick left is broken at the next boot, or by `break-stale-lease.sh --plan-leases` run by hand with every plan paused.

Without `--plan-scope` nothing changes. `test_batch_scheduler.py` (`SideBySidePlanTests`) runs two plans' ticks at once against one queue and one hand-off container: a page with two queue messages is exported by one plan only, every journal is written once, and the global cap holds across both; without the admission lock the same ticks export the page twice.

A plan's failure fails its own unit only. Its next tick starts on its own timer, so a failed tick needs no operator. A native plan's pause on an unpublished native result or a refused submission is the tick's own state ([Native OCR plans](#native-ocr-plans-1780)). A pause from a submission still needs `--resume-native` once, run by hand as above; one from collection ends by itself once a clean collect leaves nothing unpublished or kept (the plan's own journal of a page passed over for another plan's journal counts too, `pause_journals`, and a tick never collects it, so a result held there keeps the pause, [#2326](https://github.com/tgoodyear/usnewsmap.com/issues/2326)), and `--resume-native` is how to have released results collected again. Don't leave the flag in the flags file.

#### Pausing every plan

Archive, reconcile, a checkout move and other maintenance that needs the controller paused stop every plan's timer, not only `main`'s. Stop the held-page archive first: a run stops `main`'s timer and starts it again when it ends, so a list taken during a run would miss `main`, and the run would start it again mid-maintenance. Keep the list of the timers that were running, so a plan an operator stopped stays stopped:

```sh
systemctl list-units --plain --no-legend --state=active usnm-boinc-held-archive.timer \
  | awk '{print $1}' > /root/controller-timers.txt
xargs -r systemctl stop < /root/controller-timers.txt
# repeat until it prints inactive or failed: the archive's run has ended and restarted main's timer
systemctl is-active usnm-boinc-held-archive.service
systemctl list-units --plain --no-legend --state=active 'usnm-boinc-priority-controller@*.timer' \
  | awk '{print $1}' >> /root/controller-timers.txt
xargs -r systemctl stop < /root/controller-timers.txt
# repeat until it prints nothing: no plan's tick is running
systemctl list-units --plain --no-legend --state=activating,deactivating 'usnm-boinc-priority-controller@*.service'
# ... the maintenance ...
xargs -r systemctl start < /root/controller-timers.txt
```

#### Monitoring

The controller feed source reads one unit: `SOURCE_ARGS="controller --unit usnm-boinc-priority-controller@main.service ..."` ([boundaries-and-monitoring.md](boundaries-and-monitoring.md)). A draining or native plan's failures stay in its own unit and never count toward the live plan's `failed_in_a_row`; feed health doesn't watch them yet. `systemctl list-units --state=failed 'usnm-boinc-priority-controller@*'` lists the plans whose last tick failed. `scripts/ocr-node/throughput-collect.py` reads `CONTROLLER_UNIT`, the shared unit's name, so its `ocr_collect_pages` series counts nothing from the per-plan units until it reads `@main` (#1784).

#### Migration from the shared service

The operator does this on the controller host between ticks. Nothing in `/var/lib` changes, so no state needs a reconcile, and rollback is putting the old units back.

These outside pieces read the shared unit's name and change at the same time:

- `scripts/ocr-node/throughput-collect.py` (`CONTROLLER_UNIT`, installed as `/usr/local/bin/usnm-throughput-collect`): until it reads `usnm-boinc-priority-controller@main.service` and is reinstalled, the dashboard's `ocr_collect_pages` counts nothing (#1784).
- `/etc/usnm-boinc/feed-source-controller.env` passes `--unit usnm-boinc-priority-controller.service` explicitly, so the feed source's new default doesn't apply until step 10 edits it.
- Feed health watches only the `--unit` it is given. Alerts on every plan's unit need the feed health change for all plans in `feed_collect.py` and `feed_status.py`; until it is in the monitor bundle (`/opt/usnm-feed-monitor`), only `main`'s failures alert.

1. **Open a rotation window** for the whole migration, so the missing ticks don't page: `python3 /opt/usnm-feed-monitor/feed_status.py --rotation-start --minutes 60 --reason "per-plan controller units (#1690)"` on the evaluator host.
2. **Save the old units**: `systemctl cat usnm-boinc-priority-controller.service usnm-boinc-priority-controller.timer usnm-boinc-drain.service usnm-boinc-drain.timer 'usnm-boinc-native-feed@*' usnm-boinc-held-archive.service > /root/controller-units-<date>.txt`, and copy those unit files and their `.d/` drop-in directories from `/etc/systemd/system`, `native-feed-tick.sh` and every `/etc/usnm/native-feed-*.flags` into `/root/controller-units-<date>/`, noting each one's original path. Record which timers start at boot: `systemctl is-enabled usnm-boinc-priority-controller.timer usnm-boinc-drain.timer 'usnm-boinc-native-feed@*.timer' usnm-boinc-held-archive.timer > /root/controller-units-<date>/enabled.txt` (one line per timer, in that order; name each native timer).
3. **Write the flags files** while the old units still run, one per plan, as in [Flags files by kind](#flags-files-by-kind): `/etc/usnm/boinc-priority-controller.flags` for `main` and `/etc/usnm/boinc-priority-controller.PLAN.flags` for the others. Each starts with its `@kind`, then every argument after `batch_scheduler.py` in the plan's old command except `--config`, `--state-dir` and `--apply`: for `main`, `ExecStart` in the shared service's `batch.conf`; for a draining plan, its line in `usnm-boinc-drain.service`; for a native plan, the command line in `native-feed-tick.sh` (the fixed flags, the hand-off ones included) followed by the plan's extras file, `/etc/usnm/native-feed-PLAN.flags` (`native-feed-native-feed-4.flags` on CT 211). Leave `--resume-native` out. Add `@every` or `@boot` only for a cadence other than the kind's default. Check a native plan's file against `native-feed-tick.sh` flag by flag: the extras file alone lacks the hand-off flags, and the plan refuses to tick without them.
4. **Pause everything old**: first `systemctl stop usnm-boinc-held-archive.timer` and repeat `systemctl is-active usnm-boinc-held-archive.service` until it is inactive or failed (a running archive starts the shared timer again when it ends). Then `systemctl stop usnm-boinc-priority-controller.timer usnm-boinc-drain.timer 'usnm-boinc-native-feed@*.timer'` and repeat `systemctl is-active usnm-boinc-priority-controller.service usnm-boinc-drain.service 'usnm-boinc-native-feed@*.service'` until none is active or activating.
5. **Move the checkout** to a commit with this change ([Moving the controller checkout](#moving-the-controller-checkout-1412): steps 1 and 2, then step 3's commands up to the second `sha256sum`; the first tick comes in step 8). From that commit `held-archive.sh` and `archive_history.py` name `@main` by default; `held-archive.sh` fails rather than skip while only the shared timer is active.
6. **Install**: `cd /opt/usnm && boinc/scripts/onprem/controller/install.sh`. It writes each plan's cadence drop-in from step 3's files; read them with `systemctl cat usnm-boinc-priority-controller@PLAN.timer` and compare with the old timers saved in step 2 (`main` and `native-feed-4` every 2 minutes, the draining plans every 30 minutes after 17 at boot). Remove `/etc/systemd/system/usnm-boinc-held-archive.service.d/tick-lock.conf` (the unit now sets the same) and `systemctl daemon-reload`.
7. **Check each plan's command** against its old line: `controller-tick.sh --plan PLAN --print-command` (one argument per line) must show the same arguments as the old command (the position of `--apply` aside), each `--onprem-handoff` value on its own line, and `--dry-run` must report the `config_sha256` that the plan's `state.json` holds.
8. **Start the plans one at a time**, `main` first: `systemctl start usnm-boinc-priority-controller@PLAN.service` (one tick; read `journalctl -u usnm-boinc-priority-controller@PLAN.service -n 50 --no-pager`), then `systemctl enable --now usnm-boinc-priority-controller@PLAN.timer`.
9. **Retire the old units**: `systemctl disable usnm-boinc-priority-controller.timer usnm-boinc-drain.timer 'usnm-boinc-native-feed@PLAN.timer'` (each native plan), remove their unit files, drop-ins, `native-feed-tick.sh` and the `native-feed-*.flags` files (copies are in step 2's directory), and `systemctl daemon-reload`.
10. **Point monitoring at `@main`**: set `--unit usnm-boinc-priority-controller@main.service` in the controller source's `/etc/usnm-boinc/feed-source-controller.env`, start `usnm-boinc-held-archive.timer`, and close the window with `feed_status.py --rotation-end` once a `main` tick is reported.

No tick runs twice. The old timers are stopped and their services idle before any new timer starts, each plan's state directory has its own `controller.lock` (taken without waiting, so a second tick of the same plan fails instead of running beside it), and every tick takes the tick lock and the controller lease. An old timer left enabled by mistake only adds ticks one after another. The controller is paused from step 4 to step 8, about as long as a checkout move.

**Rollback**:

1. Pause the new plans ([Pausing every plan](#pausing-every-plan)) and `systemctl disable` their timers.
2. Copy everything saved in step 2 back to its original path from `/root/controller-units-<date>/`: the unit files and drop-ins (the held-archive unit and its `tick-lock.conf` too), `native-feed-tick.sh` and the `native-feed-*.flags` files.
3. If the checkout stays on the new commit, add `Environment=USNM_CONTROLLER_UNIT=usnm-boinc-priority-controller` to a `usnm-boinc-held-archive.service` drop-in, since `held-archive.sh` names `@main` by default; if it moves back, run only the checkout move's rollback commands up to and including the `sha256sum` check, not its timer restart: `/root/controller-timers.txt` names the per-plan timers, whose `controller-tick.sh` isn't in a checkout from before them. Step 5 starts the old timers.
4. `systemctl daemon-reload`, after every file above is in place, so the archive starts with the restored environment.
5. `systemctl enable` each old timer that `enabled.txt` lists as `enabled` (step 9 disabled them, and copying the unit files back doesn't restore that), set the controller source's `--unit` back to `usnm-boinc-priority-controller.service`, start the old timers and the held-archive timer, and check one tick of each. The flags files can stay; the old units don't read them.

### Moving the controller checkout (#1412)

Moving `/opt/usnm` deploys the controller (`boinc/scripts/batch_scheduler.py`, `scripts/ocr-node/push-boinc-scan.sh`, `boinc/scripts/start-boinc-bridge.sh` with `scripts/lib/`, settings in `infra/env/` and `boinc/infra/boinc/env/`). `onprem-step.sh` and the images deploy separately. Keep one commit of main, no local edits; until #1412 closes it is an older commit with a hand-placed `batch_scheduler.py`.

1. **Read the range**; deploy first anything a commit needs on `step_command` or in an image, and note changes to what `state.json` or journals hold:

   ```sh
   cd /opt/usnm
   git fetch origin
   git status --short   # anything listed is a local edit or stray file: step 3 saves it
   git log --oneline HEAD..<commit> -- boinc/scripts/batch_scheduler.py \
     scripts/ocr-node/push-boinc-scan.sh boinc/scripts/start-boinc-bridge.sh scripts/lib/ \
     infra/env/ boinc/infra/boinc/env/
   ```

2. **Test** while the timer runs the old checkout. The dry run reads only configuration; its `config_sha256` must match `state.json`'s or it stops with "immutable allocation changed":

   ```sh
   mkdir /root/usnm-pin-<commit>
   git -C /opt/usnm archive <commit> | tar -x -C /root/usnm-pin-<commit>
   cd /root/usnm-pin-<commit>
   python3 -m unittest boinc/scripts/test_batch_scheduler.py \
     boinc/images/server/test_batch_inventory.py
   python3 boinc/scripts/batch_scheduler.py --config /etc/usnm/boinc-priority-controller.json \
     --state-dir /nonexistent <the live plan's flags file, without --apply>
   ```

   Then check both versions own the same jobs in the same stages, from a state copy taken between ticks (files only, since the journal cache is the last full listing a tick made, not the container now; never run a tick against the copy, even `--drain`, since a tick acts on the live feed):

   ```sh
   cp -a /var/lib/usnm-priority-controller /root/usnm-pin-state-<date>
   python3 -B - /opt/usnm /root/usnm-pin-<commit> /root/usnm-pin-state-<date> <<'PY'
   import hashlib, importlib.util, json, sys
   from pathlib import Path

   *trees, state_dir = sys.argv[1:]
   config_path = Path("/etc/usnm/boinc-priority-controller.json")
   # A tick writes journal-snapshot.json only after a complete download, and removes it first
   # when it downloads again, so the cache must hold exactly the files it lists.
   snapshot = Path(state_dir, "journal-snapshot.json")
   assert snapshot.exists(), "no complete journal snapshot; copy the state again after a clean tick"
   expected = json.loads(snapshot.read_text())["files"]
   cache = Path(state_dir, "journal-cache")
   files = {str(path.relative_to(cache)): path for path in cache.rglob("*") if path.is_file()}
   assert set(files) == set(expected), "journal cache doesn't match its snapshot"
   records = []
   for name, path in sorted(files.items()):
       data = path.read_bytes()
       assert hashlib.sha256(data).hexdigest() == expected[name], f"journal cache changed: {name}"
       records.append(json.loads(data))
   seen = []
   for tree in trees:
       spec = importlib.util.spec_from_file_location("controller", f"{tree}/boinc/scripts/batch_scheduler.py")
       controller = importlib.util.module_from_spec(spec)
       spec.loader.exec_module(controller)
       config = controller.load_config(config_path)
       state = json.loads(Path(state_dir, "state.json").read_text())
       assert state["config_sha256"] == controller.digest(config), "configuration digest differs"
       controller.QueueFeed(config, state, None, None).restore()
       owned = controller.owned_records(config, json.loads(json.dumps(records)))
       seen.append(sorted((record["job"]["id"], record["stage"]) for record in owned.values()))
   print(len(records), "journals,", len(seen[0]), "owned:", "same" if seen[0] == seen[1] else "DIFFERENT")
   PY
   ```

3. **Move** detached; start the timers only after a clean tick, otherwise roll back (step 5). Every plan runs from this checkout, so [pause every plan](#pausing-every-plan) first:

   ```sh
   cd /opt/usnm
   git rev-parse HEAD                                            # the previous pin
   sha256sum boinc/scripts/batch_scheduler.py                    # the previous file
   git diff --binary HEAD > /root/usnm-checkout-<date>.diff \
     && git reset -q --hard                                      # staged and unstaged edits, if any
   mkdir /root/usnm-checkout-<date>.untracked                    # move each `??` path here
   git checkout --detach <commit>
   git status --short                                            # must print nothing
   sha256sum boinc/scripts/batch_scheduler.py
   systemctl start usnm-boinc-priority-controller@main.service   # one tick by hand
   journalctl -u usnm-boinc-priority-controller@main.service -n 50 --no-pager
   xargs -r systemctl start < /root/controller-timers.txt
   ```

4. **Record** both commits, both sums, the diff path, the empty status and the first tick on the issue; add this as a comment to the live plan's flags file:

   ```sh
   # /opt/usnm at <commit> since <date> (#<issue>). Revert: <previous commit>, /root/usnm-checkout-<date>.diff.
   ```

5. **Roll back**: pause every plan as in step 3, unless step 3 already paused them and they haven't been started since: then keep `/root/controller-timers.txt` as it is, since pausing again would overwrite it with an empty list. Never roll back the state directory; if step 1 showed state or journal changes, plan the reconcile before moving:

   ```sh
   cd /opt/usnm
   git checkout --detach <previous commit>
   git apply /root/usnm-checkout-<date>.diff                     # if the previous checkout had local edits
   sha256sum boinc/scripts/batch_scheduler.py                    # must match the recorded previous file
   xargs -r systemctl start < /root/controller-timers.txt
   ```

   A previous commit from before the per-plan units has no `controller-tick.sh`: roll back the units first ([Migration from the shared service](#migration-from-the-shared-service), Rollback).

### Batched steps (#932)

Runtime flags (no hash change) put a tick's pages in one execution per step instead of one per page (an Azure Container Apps execution cost 1 to 2 minutes, about 40 minutes per 10-page tick, 20 October 2026; on-prem steps start none):

- `--batch-submit`: `submit-remote` with `JOB_IDS=<id>,...`; stops at the first failing job, reconciled next tick before any other submission.
- `--batch-spool-out`: `spool-out` with `HANDOFF_SPOOLS=<id>=<spool>,...`.
- `--batch-collect`: hand-off `collect` with `JOB_IDS=<id>,...`.
- `--collect-parallel N`: with `--batch-collect`, N jobs at once (`COLLECT_PARALLEL`, 1 to 8, default 1, #1447; serial is about 2.5 s a job), sharing one token cache ([boinc-onprem.md](onprem.md#hand-off-steps-on-prem)). Needs an image and host `usnm-boinc-step` that allow it.
- `--rest-journals`: list and fetch journals over the storage REST API with az's token (needs an az login), 16 at a time, instead of one `az` process per call (a 32,000-blob dispatch listing: 25 s and 20 s CPU with az, 2 s this way). Changed journals are fetched singly up to 2,000 (`az` does one `download-batch` past 32). Lists use delimiter `t`, so `accepted/` and `request.json` collapse to prefixes while every hex job id's `/record.json` keeps its ETag (#308), cutting list egress about 71% (1.08 MB to 0.31 MB per digit, 6 November 2026). The re-list ETag consistency checks are unchanged.
- `--batch-export`: hand-off `export` for up to 20 base batches per execution (more go in several; without the flag a queue-fed tick runs one execution per batch), `HANDOFF_BATCHES` giving each page's batch in `HANDOFF_PAGES` order (requested pages span many batches, #1055).
- `--export-together` (with `--batch-export`, queue plans only; #2387): up to 250 base batches per execution, and the execution first runs one `usnm-boinc export --page-batches` for all of their pages (`EXPORT_TOGETHER=1`). Without it each batch has its own export run, about 3.6 s each, of which about 2 s is loading the ledger under the `ocr-sync` lock; requested pages come about 2.5 to a batch, so a 300-page refill spent over six minutes there. One bad page fails the combined run. It reserved nothing, so the execution then exports each batch on its own, as without the flag, and builds the same job ids. The hand-off image and the step runner on the BOINC host must both have the option before a plan's flags file names it: an older runner refuses `EXPORT_TOGETHER` and the tick stops.

Spool-out, collect and export carry on past a failing job and fail at the end, so one held page doesn't hold up the others; the tick then stops. Each job keeps its single-job checks. Add a flag to `ExecStart` only once the image taking its variable is live (bridge image for submit and spool-out, hand-off image for collect and export), with the timer stopped. Each page is still its own workunit: several pages per workunit is configuration (`pages_per_unit`, `bundle_app_version`; #1059, [boinc-ocr-bundles.md](../apps/ocr-bundles.md)), so turning it on makes a new plan.

### Refill cap (#1447)

`--refill-cap N` (1 to 2,000, `MAX_TICK_PAGES`; `batch_size` is also at most 2,000) sets the pages claimed, exported and submitted per tick, below `batch_size` or above it: `batch_size` is in the plan's allocation hash, so the cap is how a running plan's ticks grow without a migration (29 Nov 2026). The limit was 1,000 until 8 Dec 2026. A tick then cost about 4 minutes whatever it refilled and about 0.32 s a page on top, so a third of a 1,000-page tick was fixed cost; a 2,000-page tick runs about 15 minutes, under `tick_trend`'s 22-minute median. A refill above 1,000 pages is refused unless as many journals lie between the high mark and `--max-journals` ([journal soft cap](#the-journal-soft-cap-2131)). Collection takes at least as many, and at least `batch_size`. A claim starts no new step after `CLAIM_SECONDS` (600 s; at 300 s a tick never claimed much past 450 pages). Claim and export steps take up to 500 pages (`WIDE_STEP_IDS`, 29 Nov 2026: each execution's ssh, podman and start-up cost 15–20 s whatever it took); every other bridge and hand-off step takes at most 100 pages, jobs or doc ids, so the controller runs scan push, submit, spool-out, collect, release and dead-letter in steps of at most 100, and never splits a bundle across submit steps. A failed spool-out or collect step doesn't stop the others; once every step has been tried, the first error is raised. A claim step that takes fewer pages than it asked for ends the claim, and if a later claim step fails, the controller keeps the claims the earlier steps made. A full refill took 11 to 13 minutes on the 5-minute timer (November 2026; `submit` about 3.5 s a job). A smaller `batch_size` would also shrink collection, leaving results that stop the refill (`collection_backlog`), and changes the hash. Refilling still runs to the high watermark, over more ticks. Shown as `refill_cap`. It needs a checkout with the flag; set it like any flag: stop the timer, wait for a running tick to end, edit `ExecStart`, `systemctl daemon-reload`, one tick, start the timer.

### On-prem claim, collect and export (#967)

Journal metadata is cached as an account-bound snapshot in the state directory. Every read lists all names and ETags; an identical listing reuses validated records, and up to 32 changes are fetched incrementally after retained files are rechecked by digest (more, or another account, does a full refresh). Directory symlinks are rejected. A download invalidates the marker first and must match a second ETag listing before publishing a snapshot; bad or changed local records fail closed. The cache is never a claim or acknowledgement; don't restore state from it.

The hand-off steps default to the Azure hand-off job, which prod no longer has (#308, 6 November 2026), so prod passes `--onprem-handoff claim`, `collect` and `export` (runtime flags). These send the steps via `step_command` to `usnm-boinc-step --target handoff` on the BOINC host ([boinc-onprem.md](onprem.md#hand-off-steps-on-prem)); `claim` brings `release` and `dead-letter`. They need `step_command` and the host's `/etc/usnm-boinc/handoff.env`; dry runs show `onprem_handoff`. `texts-export` runs with `boinc/scripts/texts-export-onprem.sh` on a host with a local curated copy. With `export` on-prem, the push sends scans straight to the BOINC host (`usnm-boinc-step --target scans --step receive`, a tar into `/srv/usnm-boinc/project/handoff-scans`), so no scan goes through Azure (#1116).

### Retirement evidence (#1116)

Summaries carry `timings.execution_routes`: the launcher actually used (`onprem` or `azure`), failed launches included, scan pushes apart from journal and lease operations, with no argv, credentials, page text or scan paths. A non-queue scan push still uses the Azure container. To audit a window:

```sh
journalctl --all -u usnm-boinc-priority-controller@main.service --since "$START" --until "$END" \
  -o json --no-pager > controller-journal.jsonl
python3 boinc/scripts/handoff-window.py --journal controller-journal.jsonl \
  --since "$START_UNIX_SECONDS" --until "$END_UNIX_SECONDS"
```

Use the same UTC bounds, at least 24 hours apart, in quiet gaps (`--all` keeps fields over 4096 bytes). Each invocation needs a start marker, one terminal summary and a finish marker inside the window. The audit rejects failures, held or backlog results, alerts, Azure launches or pushes, missing route counters, plan changes, duplicate ticks, gaps over 20 minutes, native systemd failure records (including by `UNIT`), and windows without real on-prem claim, collect, export, push (`timings.scan_pages` > 0) and new publications. Exit 0 means only that this controller-routing telemetry window passes.

The on-prem launcher fails fast on the project mutex. For coordinated rollouts only, `USNM_BOINC_STEP_LOCK_WAIT_SECS=120` in the controller's SSH forced-command environment waits for a concurrent producer (0 to 300 s, below `--wait-mins`, from the runtime budget; a timeout never starts a container without the mutex). Never stop a producer, remove the lock or edit a plan to avoid contention. Deploy the reviewed launcher before setting this, keep the previous launcher and forced command for rollback, and start a clean-day window only after the rollout.

### Production priority canary

On 19 October 2026 page `sn99066040_1865-08-12_ed-1_seq-2` (plan `priority-feed-1`, job `a9ba35b339d479442d0efcfeefa9bbab2f31ab4989b88db569cd3c0c0f0761bb`) went from `ocr-enqueue --reason user` (04:36:52 UTC) to `imported` (06:28:01): claimed 05:10:14, returned by host 10 05:18:33, published 06:25:06. Collection first held it for missing exact-image gold; one targeted challenge (CER 0.0716 against 0.08734328574534386) put hosts 1, 8 and 10 in the v5 trust list with no override. Calibration and a throttling wait dominated; it isn't a latency guarantee. Bounded scanning promises neither ownership nor a fixed tick count, and admission doesn't make the returning host calibrated, so keep gold onboarding and fail-closed quarantine.

### Gold onboarding (#901)

A result from a host without gold evidence for its scope is held, and hand-off `collect` stops the tick on it. With `gold_onboarding` the controller calibrates hosts itself:

```json
"gold_onboarding": [
  {"campaign": "current247c-amd64-calibration-20261017", "language": "eng", "profile": "eng",
   "engine_base": "sha256:<the worker's TESSERACT_IMAGE digest>",
   "interval_minutes": 60, "max_hosts": 10}
]
```

`campaign` must be the scope's calibrated challenge, whose `prepared.json` `manifest_sha256` matches `gold/trust.json` (eng/eng, worker 247c: manifest `d8cd7279…`); otherwise `gold-promote` refuses it. `engine_base` is `sha256:` or `name@sha256:`. A due scope runs two bridge steps before collection:

1. `gold-onboard` gives each untrusted known host one targeted unit for the scope, challenge and `image` (one outstanding per host, `max_hosts` per pass). Units count against the global cap like the refill (uncollected journals of every plan, recovered reservations, unexported selections), shared across scopes; at zero room the pass is skipped (`gold-promote` still runs, with the configured `max_hosts`). They count as in flight for the refill, and under `--other-app-budget` count in full that tick and as other-app work in later ticks. Failed units are retried; one scored over the threshold is a verdict. Hosts no loaded gold app version can reach are skipped and printed (#1418), since such a unit logs "App version for assigned WU not found" and holds cap space until its deadline. A host newly skipped this way loses its outstanding unit from this scope: `gold-onboard` does what `cancel_jobs --name` does to the scope's own unit (the workunit is marked cancelled and its unsent results become over and not needed), in one transaction that locks the unit's results, then deletes the unit's assignment row (cancel first, so an unassigned live unit can't go to another host). The cancel is conditional, which `cancel_jobs` is not: a unit a client already holds (an in-progress result, including one the scheduler sends as the cancel starts) or one with a successful result (both checked under the transaction's locks) is left alone, a cancelled unit whose assignment row survived a failed delete only has the row deleted, and other scopes' and campaigns' units for the host are never touched. `gold-promote` reads the same cancelled mark (error mask bit 16, as `cancel_jobs` also sets it): a unit cancelled with no successful result is no evidence from its host, for or against. The unit counts as nothing collected (its host stays pending and is judged on its other attempts), its leftover results are left out of the native snapshot, and it no longer fails the host's collection. Results saved from before the cancel are dropped from the host's evidence too. A cancelled unit is recorded in its unit directory (`cancelled`) while BOINC still has the workunit, so it stays cancelled after BOINC purges the workunit; a workunit BOINC has lost that was never recorded cancelled is not treated as cancelled. Loaded versions are the latest per platform and plan class, or all from `min_version`. From the `host` row, a host qualifies when:
   - OS and CPU vendor give the version's platform. A host with no platform is judged on the rest; one with no `misc` is judged without client version and Docker;
   - the client is within `min_core_version` and `max_core_version`;
   - the plan class is in `plan_class_spec.xml` and its bounds and `<docker/>` hold (a runtime in `misc`, on Windows in an allowed WSL distro, without `dont_use_docker` or `dont_use_wsl`);
   - the version packages the job's engine (`Dockerfile` `FROM` its image, or a native manifest named for it) and `engine_base` is bound for the platform in `gold-engine-platforms.json`.

   `usnm_gold` is container-only, so hosts without Docker or Podman (5 and 13) get nothing; a host that installs one is picked up on its next scheduler request. Units already outstanding for skipped hosts are left as they are.

2. `gold-promote` (`usnm-boinc host-trust promote`) judges each untrusted host's evidence against the scope's `max_cer` and `manifest_sha256` and adds passing hosts. It never changes a threshold or challenge or removes a host. Each promotion goes in `host-trust/promotions.jsonl` with workunit and result ID, and a recorded workunit is never reused. Records are written before the trust change and committed after; an uncommitted one is finished only if `trust.json` is unchanged and the threshold and challenge are current, and otherwise settled without adding the host, with the ledger reread under the controller lock and the list version rechecked under the trust lock.

The same tick publishes a newly trusted host's held results. A scope is due `interval_minutes` (10 to 1440, default 60) after its last run, or after an hour while results are held if that is sooner. A run takes about 12 minutes on CT 230, so a shorter held wait put it on every tick and pushed ticks past `controller_tick`'s 15-minute limit. Its steps are timed as the tick's `gold` phase. A tick whose `gold-onboard` ran (not skipped at the cap) collects but doesn't claim, export or submit (`backpressure_reason` `gold_tick`): `controller_tick` fires while a tick runs past 15 minutes, and gold plus a refill took about 20. It also collects at most one step (100 jobs), so a slow collect can't add 10 minutes on top. The next tick refills and collects the rest, and never runs gold itself, so even a 10-minute interval leaves every other tick to refill. With `--gold-refill-when-empty` (a runtime flag, outside the allocation digest) a gold tick refills as well while the server status shows none of the plan's app unsent, since a finished slow tick is no longer a `controller_tick` failure and hosts otherwise sit idle through it; `gold_refilled` in the tick line says a gold tick submitted work. `--backlog-refill-when-empty` (also a runtime flag) does the same for a tick whose collect leaves results uncollected (`collection_backlog`): the refill goes ahead while the server status shows none of the plan's app unsent. Without it a long collect tail stopped every claim, and on 22-23 Nov 2026 the CPU hosts sat idle for hours; the room the uncollected results take still counts against the cohort and global caps. `--backlog-refill-under N` (a runtime flag, 1 to `MAX_JOBS`) lets the refill go ahead while at most N of the plan's results wait after the tick's collect, whatever is unsent. A plan that keeps thousands of pages out has results arriving during every collect, so hardly a tick ends with none waiting: on 8 Dec 2026 `queue-feed-13` refilled on one tick in six and held about 500 jobs against a target of 10,000. More than N waiting means collection is behind, and the refill waits as before. Either flag alone opens the refill: with both, a plan whose app has nothing unsent refills whatever waits, and N applies only while BOINC still has work to send. Set N to about two ticks of collection (`--refill-cap`, at least `batch_size`). The marker (`gold_tick` in the state) is saved as soon as it is set or cleared, so a failed collect doesn't keep gold deferred; runs are recorded before their steps, so failures wait for the next due time. A failed step adds `gold_onboarding_failed` without stopping the tick. Tick and `boinc_batch_failure` lines report `gold_onboarding`, `collection_held` and `oldest_held_seconds`. Drain ticks skip gold. An entry's optional `image` (a `sha256:` worker digest, default the plan's `image`) is the worker it onboards and promotes hosts onto, so a plan can calibrate its hosts on a new worker before it rotates onto it (#1687). It's outside the allocation digest; up to four scopes, one per language and profile. Over ssh the controller may set only `GOLD_CAMPAIGN`, `GOLD_LANGUAGE`, `GOLD_PROFILE`, `GOLD_ENGINE_IMAGE`, `GOLD_ENGINE_BASE`, `GOLD_ENGINE_VERSION` and `GOLD_MAX_HOSTS`. `gold-promote` needs a bridge image whose `bridge-job.sh` has that step.

### Native OCR plans (#1780)

A plan with `"app": "usnm_ocr_native"` feeds the native build ([native-ocr.md](../apps/native-ocr.md), rollout step 5) to hosts with no container runtime. It is a queue-fed plan of its own, with its own state directory, `image` the native digest (`check-native-ocr-build.py` prints it), and `claim_languages` limited to the scopes its hosts are trusted for. It takes no bundles, `cohort` or `cohorts`. Its `gold_onboarding` is native gold (below):

```json
{
  "schema_version": 1, "source": "queue", "app": "usnm_ocr_native", "env": "prod",
  "account": "exchange123", "plan": "native-feed-1", "manifest": "snapshot-1/manifest.parquet",
  "image": "sha256:<the native build's engine.image>",
  "push_command": ["/opt/usnm/scripts/ocr-node/push-boinc-scan.sh"],
  "scans_root": "/tank/ocr/scans", "manifests_root": "/tank/ocr/manifests",
  "batch_size": 10, "max_pending": 10, "pages_per_host": 24,
  "claim_queues": ["ocr-bulk"], "lease_hours": 96, "claim_languages": ["eng"],
  "native_hosts": []
}
```

- **Hosts.** `native_hosts` (up to 100 host ids) are the only hosts its units go to. Empty, the plan claims and sends nothing (`no_native_hosts`). The list is outside the allocation digest, so add or remove a host between ticks with no migration; a unit already out finishes on its host.
- **Trusted hosts (#1780).** `"native_hosts": "trusted"` in place of the list makes a new host need no edit: each tick the plan's hosts are the ones the BOINC host's `gold/trust.json` admits for the plan's `image` in every language the plan claims (`claim_languages` and `--claim-language`), of those that asked for work in the last day (`host_cpus`), less its `native_spot_check` peers, at most 100, lowest ids first. `batch-inventory` gets them from `usnm-boinc host-trust native-trusted`, which applies the check submission makes (`Trust::refuse_native_job`: the scope's policy for the language's routed profile at PSM 3 and 300 DPI, not held, the host not held for the build, and the build's passing challenge run in the embedded `native-build-trust.json`), as `native.from_trust_list` (true when the hosts came from the trust list) (digest, language, hosts). A page of any claimed language may go to any host, so a host must be admitted for all of them, and each job goes only to a host admitted for its own page's language too: a job reserved under an earlier tick's `--claim-language` may be one this tick's hosts aren't all admitted for, and a job no such host has room for waits. An inventory without the key (the step failed, or a server image from before it) gives no hosts, and so does one without `native_host_units` (below): the plan fails closed and never assigns a unit submission would refuse, which would pause it. Tick lines carry `native.hosts` (the list this tick used) and `native.trusted_hosts`. Switching between a list and `"trusted"` needs no migration.
- **Platform (#1971).** A native plan admits by its own units and its own hosts' room, so one platform's stalled hosts take no room from another platform's plan. BOINC's status page is coarser: it counts an app's results across every platform, so a plan's `cohort.in_progress` and its starvation alert used to show the other platforms' units too (on 13 November a Linux plan's alert showed 94 in progress, all on two silent Windows hosts). `batch-inventory` now reports `usnm_ocr_native` results in progress by the platform of the app version each was sent with (`native_in_progress_by_platform`), and every native plan's report and alert carry it as `in_progress_by_platform`, with no configuration. A native plan may also set `"platform"` to its build's platform (`x86_64-pc-linux-gnu`, `windows_x86_64`, `arm64-apple-darwin` or `x86_64-apple-darwin`); its `in_progress` is then that platform's count. `platform` is in the allocation digest, so setting it on a running plan is a new plan, as for any bound below. From an inventory without the count, `in_progress` stays the app's and `in_progress_by_platform` is null. A container plan's `platform` is `all` only. Unsent results have no app version yet and are still counted per app.
- **A host's room is shared (#1780).** Several plans can feed one build (one per source), so a host must not get `pages_per_host` from each. `batch-inventory` reports every unassimilated `usnm_ocr_native` unit assigned to each host (`native_host_units`: the count, and the job ids of the `usnm_<job>` ones), whatever plan, spot replay or retry made it. A plan takes off its host's room the units there that aren't in its own `native_targets`, so each plan's limit (`units_per_cpu` times CPUs, at most `pages_per_host`, and its spot checks' limit) bounds every native plan's units on the host together. Ticks are one at a time under the tick lock, so a tick's inventory has every earlier tick's units; side by side (#1836) the count, and the trusted hosts, are read again from the inventory taken under the admission lock. Plans sharing hosts should have the same `pages_per_host` and `units_per_cpu`: each fills only up to its own. Applies to listed plans too when the inventory has the count; tick lines carry `native.other_units`. Spot replays take the same room: a replay goes to its peer only while the peer's limit (as a plan host's) less every native unit on it, this tick's included, leaves one; otherwise it stays queued. So that a refill can't fill a peer first every tick, the normal assignment counts each queued replay to one of the plan's active hosts as a unit already out there, and leaves its room. With `max_global_pending` set, which the replay step counts against, the refill also leaves the queued replays that can go this tick (unexpired, to active hosts, within their peer's shared room as the admission inventory has it side by side; at most 100, and at most what `max_per_tick` leaves after the comparisons, #1940) their room under the global cap. Over 20,000 native units the inventory leaves the count out.
- **Native gold (#1780).** A native plan may have `gold_onboarding`, as a container plan does (`engine_base` the build's `engine.base`, `image` by default the plan's). Its `gold-onboard` and `gold-promote` carry `GOLD_NATIVE=1`, which the controller may set over ssh (it names no host): `gold-onboard` gives one `usnm_gold_native` challenge unit to each host BOINC saw ask for work in the last day that a live version packaging the build could be sent to (platform, client bounds, plan class and the reviewed binding, as for `GOLD_NATIVE_HOSTS`) and that isn't trusted for the build, `max_hosts` per pass, one outstanding per host. `gold-promote` admits on the scope's threshold as for a named host, so trust stays the only gate; with `"trusted"` a host passing gold gets work on the next tick. Such a pass also retires version drift: a host's outstanding `usnm_gold_native` unit of another build that no live version packages for that host any more (the gold hook refuses it with "Gold job image differs from registered native build", and it holds cap space to its deadline) is cancelled and unassigned as an unreachable unit is (never one a client holds or that succeeded), and the same pass issues the host a unit for the current build. Hosts already trusted for the current build are scanned too: they get no new challenge, but their superseded-build units are retired. Only the hosts' outstanding `usnm_gold_native` units, read in one bounded query, are looked at. At the global cap a native plan still runs a cleanup-only `gold-onboard` (`GOLD_MAX_HOSTS=0`, which `bridge-job.sh` takes only with `GOLD_NATIVE=1`; recorded as the run's `gold-retire` step): it issues nothing, so superseded units can't fill the cap for good. The room is then counted again from a fresh inventory, and the pass issues what that allows. A unit of a build some live version still packages is another campaign's and is left alone, as are container gold units. `GOLD_NATIVE_HOSTS` by hand still works, and excludes `GOLD_NATIVE`.
- **CPU fill.** A host's room is `units_per_cpu` (default 1) times the CPUs its client reports (`batch-inventory`'s `host_cpus`, from `host.p_ncpus`, active hosts only), at most `pages_per_host`, less its units not yet settled. The target is the hosts' room, at most `max_pending`, under the global cap. Each unit goes to the host with the most room left, recorded in the state (`native_targets`) before submission. A bridge image without `host_cpus` gives every host none.
- **Submission.** `submit-remote` with `NATIVE_UNITS=<job>=<host>,...` (allowed over ssh) runs `usnm-boinc submit --app usnm_ocr_native --target-host <host> --trust $SHARE_DIR/gold/trust.json` for each job. It creates the unit only if `Trust::refuse_job` admits the host for the job's scope and native digest, pins it to the newest `usnm_ocr_native` version the feeder loads (not deprecated, and at or above `min_version`, or else the highest of its platform and plan class) that packages the job's build, and stops at the first refusal.
- **Pause.** A native result a collect attempt leaves unpublished (its host isn't trusted for the build, or its collect failed; a result past `batch_size` not yet tried is only backlog) or keeps under a held scope pauses the plan for as long as it is there, whether it came in this tick or before, and a failed or refused submission pauses it too. The tick doesn't stop: it reports `backpressure_reason` `native_paused` and a `native_paused` alert, and claims, exports and submits nothing while paused. The alert and `native.paused` carry the first five `jobs` and the numbers of all of them: `count`, `unpublished` and `kept` ([#1993](https://github.com/tgoodyear/usnewsmap.com/issues/1993)). A result still held, or kept and not yet archived ([Archive held pages](#archive-held-pages-835)), pauses it again after a `--resume-native`.
- **How a pause ends.** A pause from a submission (`cause` `submit`) ends only when an operator passes `--resume-native` once. It stays a submission's pause if a result is then left unpublished or kept: its reason, jobs and time are unchanged, and what the collect found is recorded beside it as `native.paused.collect` until nothing is unpublished or kept. A pause from collection (`cause` `collect`) also ends by itself ([#1961](https://github.com/tgoodyear/usnewsmap.com/issues/1961)), and only this way: in a tick whose collect step ran without an error and took every result that was waiting (none left past `batch_size`), the journals, read again after it, show no result of the plan unpublished and none kept. A failed or partial collect, or one result still there, leaves the pause as it is. The tick that clears it carries a `native_pause_cleared` alert and `native.pause_cleared` (when it was paused, the reason, the first five jobs, the count, and how many results the tick collected), goes on to claim and submit, and the last five clears stay in the state file as `native_pause_clears`. The alert stays owed (`native_pause_clear_pending` in the state file) until a summary that carries it has been written out: `batch_scheduler.py` drops the marker only after the controller lock is released and the summary line is flushed. If the tick fails after the clear, or the lock release or the output fails, the `boinc_batch_failure` line carries `native_pause_cleared` (a list of every clear still owed) and the next tick's summary carries the alerts again. The owed clears are a queue: a second clear before the first was alerted is added to it, each owed clear has its own alert in the summary, and a clear leaves the queue only when a flushed summary carried its alert. `native.pause_cleared` shows the newest owed clear.
- **Kept results after a release.** A tick doesn't collect a kept result again, so one whose hold was released still reads `held` and would pause the plan again. `--resume-native` and `--release-native-spot-hold` therefore collect each result the plan keeps once more ([#1993](https://github.com/tgoodyear/usnewsmap.com/issues/1993)), a collect step's worth a tick (`native_recollect` in the state file lists the ones still to try; it is `true` from the command until the next tick, which reads the plan's records and fixes the list). One whose hold is released is published, and the pause then ends as above; one still held is kept again and the pause stays. If such a collect fails, that tick fails and the result isn't tried again until the next `--resume-native`. That holds when another result of the same collect step is left unpublished too: the pause is recorded first, then the tick fails with the collect's error. When a step collects its results together, the error doesn't say which result failed, so any failure of a step that holds one of these results fails the tick. A collect that stops at its first failure (neither batching flag set) didn't try the results after that one, so they stay on the list for the next tick. Release the hold on the BOINC host (`usnm-boinc host-trust release-hold`) before either flag, or pass `--resume-native` again after it. A collect failure that leaves nothing unpublished still fails the tick. Tick lines carry `native` (hosts, room, units out, the pause).
- **Lock.** Every plan takes the hand-off container's controller lease, so a native plan's tick runs after the live plan's, not beside it: each waits for the host's tick lock ([The tick lock](#the-tick-lock)). Container plans count native workunits among OCR's pending work, so the native units also take a little of their room.
- **Sizing.** `batch_size` is the most a tick refills, `max_pending` the most units out across hosts, and a host's room is `units_per_cpu` times its CPUs or `pages_per_host`, whichever is lower. Set `max_pending` to the sum of the hosts' rooms and `batch_size` to at least the most one tick refills. Units are sent only when a host asks, and a client whose request finds no work backs off before it asks again. On 12 November 2026 a 24-thread host with a room of 12 drained it in about two minutes, asked again with none left, and sat idle for 12 minutes while 12 new units waited. With a room of 24 it ran all 24 units at once, about 190 seconds each, and was idle for the 30 to 40 minutes between ticks, because ticks wait for the main controller's tick lock and a main tick that refills or runs gold holds it 10 to 20 minutes. After a tick a host stays busy for about the room divided by its CPUs, rounded up, times the measured unit time (here 24 units on 24 CPUs is one round of about 190 seconds). To cover a gap between ticks, set `units_per_cpu` to the gap divided by the unit time, rounded up, and check that `pages_per_host` and `max_pending` leave room for it.
- **More than 100 units on a host (#2029).** `pages_per_host` is at most 100 unless the config sets `pages_per_host_max`, the ceiling for this plan: 100 to 1,000 and at most `max_pending`. A host with many threads and a long gap between ticks can need it: 64 CPUs at `units_per_cpu: 4` is a room of 256, which the default ceiling cuts to 100. Set `pages_per_host_max` only as high as the largest host needs, and `pages_per_host` up to it. A native plan sets `pages_per_host` at the top level of its config: it takes no `cohorts`, and one with the key is refused at startup. In a container plan a cohort's `pages_per_host` override may also go up to the ceiling. The ceiling is not in the allocation digest; `pages_per_host` is, so raising it is still a new plan. Everything else that bounds a host's units still applies: `max_pending`, the global cap, and the host's room shared across plans.
- **Spot checks.** With `native_spot_check` (#1863), a share of each host's published pages is read again on a peer through the bridge step `native-spot`, which runs after the plan's submit with a short step-lock wait and is skipped for the tick when the lock is busy (#1919), takes at most `max_per_tick` items and, with `budget_secs`, starts no further run of them once that time has passed ([#1940](https://github.com/tgoodyear/usnewsmap.com/issues/1940), [native-ocr.md](../apps/native-ocr.md#native-spot-checks)), and a host gets its full room only while its checks run; otherwise `canary_pages_per_host`, and none while held. An opt-in `cross_build` setting lets a peer be on a build that native-build-trust.json lists as a cross-build pair of the plan's (compared by limits: a page outside them holds no host by itself, but it is kept out of the collect until a third reading settles it, and a host's rolling pairs can trip its feed hold, a pair under word F1 0.50 only after it is scored against LoC's text, per the Science Coordinator's decisions of 16 Nov 2026, [native-ocr.md](../apps/native-ocr.md#native-spot-checks)). A mismatch holds both hosts and raises `native_spot_mismatch`; `--release-native-spot-hold HOST --note TEXT`, run once by hand, releases a host in the plan's state after its `trust.json` hold is released on the BOINC host. Tick lines carry `native.spot_check`. The mechanism is in [native-ocr.md](../apps/native-ocr.md#native-spot-checks).
- **Changing a bound or adding a platform.** `batch_size`, `max_pending`, `pages_per_host`, `units_per_cpu` and `image` are in the allocation digest, so changing one is a new plan: drain the old one (`--drain` collects and sends nothing; a native plan's claims are exported and submitted in the tick that makes them, so a drain normally strands nothing for `archive_history.py reconcile`; dry-run it to be sure), start the new one with `--check-state-dir` for each plan it follows, and disable the old timer once its units are collected. Each platform's build has its own digest ([native-ocr.md](../apps/native-ocr.md#native-usnm_ocr-on-more-platforms)), so macOS and Windows hosts get plans of their own, each with the build's `image` and its hosts in `native_hosts`; more hosts of the same build only extend that list. Each plan ticks in `usnm-boinc-priority-controller@PLAN.service` and its timer (config `/etc/usnm/boinc-priority-controller.PLAN.json`, state `/var/lib/usnm-priority-controller.PLAN`, the plan's own flags in `/etc/usnm/boinc-priority-controller.PLAN.flags`; [Per-plan ticks](#per-plan-ticks-1690)). Until CT 211 is migrated it runs `native-feed-tick.sh PLAN [flags]` from `usnm-boinc-native-feed@PLAN.service`, with the flags in `/etc/usnm/native-feed-PLAN.flags`.

### Container spot checks (#1934)

A container `usnm_ocr` plan has no second reading of its results: the units are quorum 1 and `sample_trivial_validator` accepts any well-formed result, so a host whose gold report passed once is trusted for every page it returns afterwards. With `spot_check`, a share of the pages each tick publishes is read again on a different host and the two texts are compared. It follows the native spot check ([native-ocr.md](../apps/native-ocr.md#native-spot-checks), #1863), with limits that depend on the two hosts' platforms. It is off unless the plan has the block, which is outside the allocation digest, so turning it on needs no migration.

```json
"spot_check": {"share": 0.02, "max_per_tick": 20, "max_outstanding": 100, "budget_secs": 60, "lock_wait_secs": 10}
```

Every key is optional and the values shown are the defaults, so `"spot_check": {}` turns it on. `share` is above 0 and at most 0.5; `max_per_tick` 1 to 100; `max_outstanding` 1 to 1000; `budget_secs` 1 to 600; `lock_wait_secs` 0 to 60. Native plans take `native_spot_check` instead and refuse this block, and so does a plan with `pages_per_unit` above 1: a bundled page's result comes from its bundle's workunit, which the replay doesn't read.

- **The draw.** After a tick's collect, each page it published and not yet drawn from (not a held one) is drawn with probability `share`, from the system random source, so a host can't tell at dispatch which of its pages will be read again and every host's results are sampled at the same rate. A drawn page is queued in the state (`container_spot.pending`); with `max_outstanding` replays already out it is counted as `backlog` and dropped, never queued for later. Each drawn page id is kept in `container_spot.seen`, so a page a stopped tick published is drawn by a later one, and only once; the first tick after the block is added marks the pages already published as seen and draws none of them. The draw makes no step call.
- **The replay.** The bridge step `container-spot` runs `usnm-boinc host-trust container-spot`. For each queued page it takes the host BOINC recorded for the page's canonical result, requires that host to be trusted for the job's image and scope and not held, and picks a peer: another host with a gold report for the same worker image, not held, that the inventory saw ask for work in the last day (`host_cpus`), and whose family is known. It creates a `usnm_ocr` unit `usnm_spot_<job>_<source>_<peer>`, assigned to the peer, from the original's own request and scan, and journals it under `host-trust/container-spots/<job>/<peer>/`. A page is replayed once.
- **Pairing and limits.** The family of a host is what its container ran, read from the host row (`os_name` and `p_vendor`): Apple Silicon is arm64, an Intel or AMD CPU on Linux, Windows or macOS is amd64, and a host whose row says neither is not used as a source or a peer. The platform of the app version it was sent is not used: an Apple Silicon client reports `x86_64-apple-darwin` as well as `arm64-apple-darwin` and runs the arm64 image under either. A peer of the source's own family is preferred, spread over the candidates by the job's digest; if there is none, a peer of the other family.

  | Pair                    | Character error rate | Word F1       | Length ratio (replay over original) |
  | ----------------------- | -------------------- | ------------- | ----------------------------------- |
  | Same family (strict)    | at most 0.01         | at least 0.98 | 0.98 to 1.02                        |
  | arm64 and amd64 (cross) | at most 0.10         | at least 0.90 | 0.90 to 1.10                        |

  The measures are those of `usnm_ocr_quality::align::pair` on the two texts as `import` stores them: the character edit rate over the mean of the two lengths, the word-bag Dice, and the ratio of the characters. The pairing is recorded in the replay's journal when the unit is made, and the comparison uses it. Native units are compared byte for byte, ALTO confidence aside, because a native build is shown identical to another before they are paired; two container hosts of one image can differ by CPU (#1835), so a container pair is compared against limits.

- **A failure holds the host.** A replay outside its limits, or one that isn't a valid result of its job, holds both hosts for the image in `trust.json`, because one comparison can't say which of the two is wrong. The verdict is journaled before the holds are written, so a run stopped in between completes them. The collect gate (`Trust::refuse_job`) then keeps each held host's new results in `quarantine/` with the record marked `held`, as it does for a host with no gold report, until an operator releases the hold after looking: `usnm-boinc host-trust release-hold` on the BOINC host for each host, then `--release-container-spot-hold HOST --note TEXT` on the controller, run once by hand, to clear its state and alert. A replay unit that failed in BOINC, a result BOINC credits to a different host than the one named, a host no longer trusted, or a missing original is no verdict and holds nobody. A compared replay is never compared again.
- **Effect on submit (#1921).** The draw is local and the step runs after submit, with a short wait for the BOINC host's step lock (`lock_wait_secs`, the same value whatever `--step-lock-wait-secs` says). A busy lock skips the step for the tick and loses nothing, and `container_spot_lock_busy` is raised after six hours of skips in a row. Any other failure of the step is recorded as `container_spot_failing` and never fails the tick. No replay is made while draining or past the global caps, resolved as submit resolves them and counting the retained backlog and the units the tick just submitted; comparisons go on.
- **The per-tick budget (#1940).** A tick spends at most `max_per_tick` items on it, comparisons first and then new replays, and the step starts no item once `budget_secs` has passed. What it didn't reach comes back as `deferred` and stays as it was for the next tick. A tick's time on it is therefore at most the lock wait, the budget, and the one item in progress (the BOINC host's run limit is set a few minutes past that, so a stalled step is stopped). Raise `budget_secs` or `max_per_tick` only if `deferred` keeps growing.
- **Reading it.** Tick lines carry `spot_check`: `pending`, `queued`, the hosts `held`, `counts` (`published`, `drawn`, `backlog`, `match`, `mismatch`, `refused`, `failed`, `unverified`, `deferred`, `expired`, `lock_busy`), `failing`, `lock_busy` and this tick's `step` (`ran`, `idle`, `skipped` or `failed`). A queued page not made within 96 hours is given up and counted as `expired`. A replay made and not back within 96 hours is kept, because its unit is still live in BOINC and dropping it would free room for more: it keeps counting against `max_outstanding` and the global cap, and `container_spot_stale` names up to five of the units. Cancelling a unit in BOINC makes the next comparison report it failed, which drops it. `container_spot_mismatch` names each held host.
- **Turning it on.** The trust list needs at least two hosts trusted for the plan's image. With one, every page is refused (`no other active host`) and nothing is held. Add `"spot_check": {}` to one plan's configuration and check after a tick for `spot_check.counts.drawn`, a `container-spot` timing, and `usnm_spot_*` units assigned to the peer in BOINC.

### Separate hand-off runtime

The Azure hand-off job (main resource group, apart from the BOINC server and bridge) ran `claim`, `export`, `collect` and `dead-letter` until 6 November 2026 (#308); no `infra/env/*.json` sets `USNM_BOINC_HANDOFF_IMAGE` now, and prod runs those steps [on the BOINC host](onprem.md#hand-off-steps-on-prem). Setting that image would bring the job back (`boincOnPrem` grants and the shared exchange storage must stay either way); its last pin was `sha256:b4f2f00b2128b7eb32206f210e0673be7f9edc7017133e1684e493ed2922b877`. Its identity had Storage Queue Data Message Processor and Message Sender on `ocr-priority` and `ocr-bulk` only (`handoffQueueIds` in `infra/modules/ocr-exchange.bicep`; no Update Message, ADR-0015). To revive it: provision through #529, set `AZURE_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP` and `BOINC_HANDOFF_JOB` from the main-stack outputs, and change pins image-only with the jobs idle, verifying nothing else changed.

## One tick and backpressure

1. Take a kernel lock and an infinite blob lease on `boinc-handoff/scheduler/controller.lock`; a second controller fails closed. Manual bridge operations ignore the lease, so **one serialized operator owns the jobs**.
2. Run or wait for `batch-inventory`: bridge journal, complete assimilator outputs, and over verified database TLS the active hosts and each app's unassimilated workunits (`pending_workunits`, one read). It writes only `scheduler/inventory.json`, with a per-tick nonce against stale snapshots. Hand-off journals come as metadata in one `az` batch or [`--rest-journals`](#batched-steps-932).
3. Collect up to `batch_size` results even with no hosts or a full queue. Never override host IDs or bypass `--trust`. Partial outputs wait; duplicate spool directories fail closed.
4. Admit. The cohort is runnable `usnm_ocr` work (`app` / `platform` / `resource` only `usnm_ocr` / `all` / `cpu`, matching `Transport.submit()` and the accounting; a native plan may name its platform, [Native OCR plans](#native-ocr-plans-1780)), under one global cap (`max_global_pending` / `--max-global-pending`, up to 100,000 workunits including collection backlog) shared with `usnm_qwen`, `usnm_quality` and `usnm_surya`.
   - `parse_server_status` reads each app's `<unsent>` and `<in_progress>` (`server_status.php?xml=1`, `--server-status-url`, `--server-status-file` or `inventory.json`). Each counter may be up to 10,000,000 (`MAX_STATUS_COUNT`), well above the global cap, so a large backlog in another app is backpressure, not a failed tick ([#1698](https://github.com/tgoodyear/usnewsmap.com/issues/1698)); a larger counter fails the tick as garbage.
   - Headroom (`cohort_pending`, `other_app_pending`, `global_pending`) is in workunits; `*_pending_results` are diagnostics.
   - Watermarks (`low_watermark`, `high_watermark`, flags of the same name, or under `cohorts.<cohort>` / `cohort`): at `cohort_pending <= low_watermark` with active hosts it refills (`refilling: true`) to `high_watermark` (default `min(max_pending, active_hosts * pages_per_host)`), then holds (`cohort_hysteresis`) until back at the low mark; at the high mark the reason is `cohort_high_watermark`.
   - `backpressure_reason`: `"global_safety_cap"` (at `max_global_pending`), `"global_hard_cap"` (all work at 4,096, or at `--global-hard-cap`, under a budget), `"cohort_high_watermark"`, `"cohort_hysteresis"`, `"collection_backlog"` (includes assimilated jobs with partial outputs), `"no_active_hosts"`, `"draining"`. The [budget](#on-prem-controller-host-ct-211) and the 4,096 bound (`FEEDER_SHMEM_SLOTS`) are counted in workunits while the feeder holds results. An uncertain submission blocks allocation.
5. Persist selections before push or export, then push, export and submit at most `batch_size` (or [`--refill-cap`](#refill-cap-1447)) within all limits, recovered reservations included; headroom includes other plans' assimilated, uncollected backlog. Export moves only selected scans, sidecars, journal entries and the manifest snapshot; collection only one journal, its `accepted/` snapshot and result and trust files (accepted bytes are reused even if spool bytes change). Reruns recover from the hand-off and bridge records. Never replay `create_work` for a `submitting` record; a submitted reservation is never submitted twice. A SQL workunit with a missing or stale bridge journal needs reconciliation.
6. Emit `boinc_batch_tick`: selected, published and newly published counts, pages/hour, `cohort_pending`, `other_app_pending`, `global_pending`, `low_watermark`, `high_watermark`, `max_global_pending`, `refilling`, `app_queues`, `global_pending_counted` (what the cap counts), `other_app_workunits`, `other_app_budget`, `global_hard_cap` (4,096 or `--global-hard-cap` under a budget, else `null`), oldest pending age, collection backlog, `ownership_conflicts` (claimed pages passed over, [#1685](#a-page-two-plans-claim-1685)), `backpressure`, `backpressure_reason`, `starvation_alert` and `alerts` (`ownership_conflict` with the count and first pages while any are passed over; `cohort_starvation` when active hosts face `0` unsent or `<= low_watermark` runnable `usnm_ocr` work; `zero_work_starvation` when scheduler logs or status show hosts getting zero tasks). Right after the collect step, a tick that collected pages emits `boinc_batch_collected` (`plan`, `at` the tick's start, `pages` collect left published, `published`, the tick summary's cumulative count at that moment, and `previous`, the count the tick started from), even when the tick then fails; the OCR dashboard's collected count reads it ([#1784](https://github.com/tgoodyear/usnewsmap.com/issues/1784)). Errors emit `boinc_batch_failure` and exit nonzero without command output or credentials. Past 80% of a lifetime cap (`MAX_JOBS` for dispatch journals, claims and bridge journals; the server's `existing_jobs_limit` and `spool_entries_limit`) each tick writes a `boinc_batch_cap_warning` (`cap`, `count`, `limit`, `at`) to stderr and carries on: [archive](#archive-drained-history-1483) first (#1483). Only newer server images report `spool_entries` and `spool_entries_limit`.

Collection backlog goes first. A terminal, failed or held collection stops the tick with state intact; fix it in its own workflow and rerun. Targets count page workunits, not replicas.

## Queue-fed work

With `"source": "queue"` the controller takes pages from the exchange's Azure Storage queues `ocr-bulk` and optionally `ocr-priority` (#296). Since the direct worker's retirement (#966) it's their only consumer.

```json
{
  "schema_version": 1, "source": "queue", "env": "dev", "account": "exchange123",
  "plan": "queue-feed-1", "manifest": "snapshot-1/manifest.parquet", "image": "sha256:...",
  "push_command": ["/opt/usnm/scripts/ocr-node/push-boinc-scan.sh"],
  "scans_root": "/tank/ocr/scans", "manifests_root": "/tank/ocr/manifests",
  "batch_size": 10, "max_pending": 40, "pages_per_host": 2,
  "claim_queues": ["ocr-bulk"], "lease_hours": 96
}
```

No `batch` or `pages`; `claim_queues` and `lease_hours` are required. Bulk workunits get a three-day `delay_bound`; `reason` `user` pages (`ocr-priority`) get one day and priority 10 (#866), which the feeder's `priority desc, workunitid` order serves first (no app uses homogeneous redundancy). Claiming `ocr-priority`, set `lease_hours` 36.

```
ocr-bulk (and ocr-priority) --claim--> claims/<doc_id>.json in boinc-handoff
  -> push the page's cached scan -> export --claims -> submit
  -> BOINC -> spool-out -> collect (ocr-out) -> delete the queue message
```

### The claim

`claim` (`usnm-boinc claim pull`) receives up to `CLAIM_MAX` messages hidden for `lease_hours` (default 96; Azure allows seven days), holding the `ocr-sync` lock across ledger read and receive (producers write the row first). A message is used only if:

- the ledger has the page outstanding with the same batch, reason and language;
- the batch is published at that version, the title isn't Japanese and an installed Tesseract model covers the language;
- the page is on the newest fetched-scans list (volunteers never fetch from LoC);
- with `claim_languages` (`CLAIM_LANGUAGES`, `--language`), its language is listed (#866). Set it to the languages `trust.json` has a policy for, or results outside it are held all lease. Deploy a hand-off image that knows `CLAIM_LANGUAGES` first; an older one ignores it and claims every language. `--claim-language LANG` (repeatable) adds a language to `claim_languages` for the claim step; as a flag it leaves the allocation digest alone, so no drain or new plan. It only widens an explicit list, refuses a code already listed, and the dry run's plan event shows the languages used. The controller runs `--claim-language srp` for the Serbian hold ([note](../../notes/2026-11-07-serbian-trust-hold.md)); remove the flag to stop claiming it (pages already claimed are still collected).

A held scope (#835, German until calibrated) may stay listed: `collect` keeps the result unpublished, marks the record `held` and succeeds ([gold check](gold-check.md#host-trust-for-usnm_ocr)). Held jobs count as settled and are reported as `scope_held`; the message returns after its lease and a later claim keeps the job. Held journals and spool outputs count toward the caps; `dispatch --include-held` [archives them](#archive-held-pages-835). After calibration, collect them by hand (`restore-held` first if archived).

Answered pages are deleted. So is the message of a page whose held result is settled: the controller puts its `archived_held` pages (its own and those of every `--check-state-dir` plan), each with its job's message sha256, in `scheduler/held-pages/<plan>.<NNNN>.json` every tick of a queue-fed plan, before it claims (a tick that claims nothing, a draining plan's included, publishes too, since #1754; a failed upload is logged as `boinc_batch_held_pages_unpublished` and the tick goes on; only when the list changed; parts of at most 50,000 pages, the plan's surplus parts deleted). A claim reads every plan's list, and that same message, back after its lease, is deleted rather than claimed again, whether or not this claim could have used it. The seeder reads the same lists (`USNM_OCR_HANDOFF_URL`, [on-prem OCR](../../operations/onprem-ocr.md)): it doesn't count a settled page in its window or queue it again after 14 days (#1754). Its archive and `archived_held` entry stay; `restore-held` publishes from the archive, and the deleted message only makes `finish` report `lease_lost`. A different message for such a page is claimed as before. The list also holds the message of every journal, of any plan, settled for good with a result: published, or kept by a held scope even before it is archived. Each one is the sha256 of the journal's own message as the queue holds it, so only that exact message is deleted, and never one whose job is pending, in flight or failed. The export can read a message's score one float ulp off the seeder's (75 of 560 queue-feed-11 pages, 11 November 2026), so a journal's message then hashes to nothing the claim recorded: when the journal's own sha256 isn't among the `message` shas of the page's claims (this plan's and every `--check-state-dir` plan's), the sha256 with the score one ulp up or down is listed too if a claim recorded it, and no other is. Without this, a draining plan's held pages came back after their lease, and the live plan claimed each one and passed it over as `settled_elsewhere` (11 November 2026: 502 of qf-13's claims in four ticks were queue-feed-11's). On a priority queue, a message waiting for a trusted host in its language (`untrusted_language`) is hidden for an hour and one waiting for its scan in the fetcher's cache (`no_cached_scan`) for five minutes (`PRIORITY_UNTRUSTED_HIDE`, `PRIORITY_NO_SCAN_HIDE`, 29 Nov 2026), in place: sent back, about 1,000 of them came back on every claim step and took most of its 30–40 s. Such a request is in line again within the hour once its language is trusted or added to the claim languages, and within five minutes of its scan being cached. Other unusable messages on a priority queue are sent back (copied, original deleted, or released in place on pgmq); on a bulk queue they stay hidden for the lease. No node reads the queues any more, so nothing else would move an unusable message from the front: until 11 November 2026 a bulk queue whose front was unusable was peeked and skipped, and about 14,000 held Serbian pages in front of the local English and German ones stopped the claim. Queues are read in `claim_queues` order sharing one `CLAIM_MAX`. Each queue has its own receive budget (`--max-receives`, default 10 × the claim limit, #1057), so a tick receives at most the budget times the number of queues; a repeated sent-back message ends a priority queue's scan. A step that reads a queue to its budget says so (`budget_spent` in the summary), and the controller then claims again past a short step. It starts no new step after 300 seconds of claiming, however the last one ended. The step logs claimed, sent-back, deleted, held and hidden counts per queue and why messages weren't usable; the controller logs each step as `boinc_batch_claim_step`. Each used message becomes `claims/<doc_id>.json` (text, pop receipt, lease end, ledger row), uploaded before the summary `scheduler/claims.json` even if the run fails, because the pop receipts exist nowhere else; a message whose claim file couldn't be written returns when its hide ends; `claims/` expires after 30 days.

### Renewing held claims (#2146)

A claim is a lease: its message stays hidden for `lease_hours` from the claim, and then comes back to the queue. A plan can hold a page longer than that without fault (LoC throttles scans, the export waits), and before #2146 nothing extended the lease, so another plan claimed the same message and passed it over as an [ownership conflict](#a-page-two-plans-claim-1685) (23 and 24 November 2026: `main` held English pages past its 36 h lease, and `native-feed-9` claimed them).

Each tick of a queue-fed plan now renews the leases of the claims it still holds, after it settles failed pages and before gold or the refill, draining or not:

- **Which claims.** One whose page has no journal of this plan yet, or whose journal isn't settled (published, failed for good or kept by a held scope), and isn't being released. Passed-over pages count by this plan's own journal.
- **When.** Once more than half of its lease has gone. The controller keeps each claim's `claimed_at`, `lease_from` and `lease_until` (Unix seconds) in its state from the claim summary, and updates them on each renewal and when the same message is claimed again. A claim recorded before these fields (an older controller or hand-off image) is due at once.
- **How many.** At most 100 a tick (one step), those whose lease ends first.
- **The step.** `renew` (`usnm-boinc claim renew`, `HANDOFF_RENEW=<doc_id>:<message sha256>[:<claimed_at>],...`, `CLAIM_LEASE_HOURS`, `RENEW_NONCE`) loads each `claims/<doc_id>.json`, checks it is still this claim (same message sha256, and the same `claimed_at` when given, so another plan's later claim of the same message is never renewed), extends the message's hide to `lease_hours` from now under the claim's receipt, and saves the claim with the new receipt and `lease_until`. pgmq moves the message's `vt` only while it is still the receipt's (`set_vt` with the receipt as a guard); Azure uses Update Message, which returns a new pop receipt; the local queue renames the held file. The summary (`scheduler/renew.json`, or `scheduler/plans/<plan>/renew.json` with `--plan-scope`) names the claims renewed and those no longer held. The step goes with `--onprem-handoff claim`, takes the plan's scope and fence like `claim`, and over ssh takes only its own three inputs.
- **Lost claims.** A claim whose receipt no longer holds its message (`lease_lost`: deleted, or taken again after a lapse), whose claim file is another claim (`claimed_again`), that has no claim file (`no_claim`) or that ended (`ended`) is marked `lease_lost` in the state with the reason and logged in `boinc_batch_claim_renew`; it isn't asked again, and nothing is deleted or released. The page's journal and claim stay as they are, and the ownership check works as before.
- **Claims recorded without `claimed_at`.** Such a claim is renewed by its message alone, so the step can't tell its own claim file from another plan's later claim of the same message. When another plan's state (`--check-state-dir`) holds that very claim (the same page, message and the renewed file's `claimed_at`, not let go of and with its lease unexpired), the claim file is that plan's: this claim isn't given its `claimed_at` or lease, and is marked `lease_lost` with `claimed_elsewhere` instead. A sibling that is legacy too names no `claimed_at` and never counts, so of two legacy holders the first to renew keeps the claim and the second yields to it. An adopted `claimed_at` is marked `claimed_at_from: renew` and checked again on each renewal: if two plans adopted the same claim (each read the other's state before either renewed), the one whose plan name sorts later yields, and any adopter yields to a plan that pulled the claim. Before this, a legacy claim whose lease had run out took on the newer claim, two or three plans renewed one claim with none ever losing it, and the page stayed an `ownership_conflict` (28 Nov 2026).
- **Failures.** A failed renew step is logged as `boinc_batch_claim_renew_failed` and the tick goes on; the next tick asks again. A step that fails after renewing some claims still writes its summary, and those claims' new leases are recorded.

On Azure Storage queues a renewal needs Update Message, which the hand-off identities don't have (Message Processor and Message Sender only, `infra/modules/ocr-exchange.bicep`): there each renewal fails and is logged, and the lease runs out as before. Prod uses pgmq, where `boinc_claim` has `UPDATE` on the work queues (`scripts/onprem/queue/setup.sql`).

### The rest of the tick

The tick claims `min(batch_size, target - pending)` (or the [refill cap](#refill-cap-1447)) less unstarted claims, saving each to state before `push-boinc-scan.sh --keep-page <batch>/<lccn>/<date>/<edition>/<seq>`, which finds `.jp2` or `.jpg` in the fetcher's keep set, then its buffer set (requested pages, #1055), uploading a buffer scan under its keep name. A page without a scan is released and dropped; with `--skip-truncated-scans` a cut-short JP2 is [dead-lettered](#a-page-whose-jp2-loc-holds-cut-short-1457). Export runs per batch with `HANDOFF_CLAIMS=1`, building each job from the claim (batch version from the row, language from the message, scan matching its sidecar), writing no ledger row and checking under the `ocr-sync` lock that the row is still outstanding (`ocr_local::boinc::adopt`). `collect` imports against that row.

### A page that fails for good

The Tesseract page deadline (`engine.timeout_secs`, export `--timeout-secs`) defaults to 1800 s, max 3600; it was 600 s before 25 October (#1159). It's part of the job identity. When a workunit's error mask is set, `collect` marks the journal `failed` and the tick stops. With `--dead-letter-failed` (#1154) the controller runs hand-off `dead-letter` (`JOB_IDS`): a v2 `permanent` letter on `ocr-deadletter` with the journal's `error`, message deleted, claim `ended: dead_lettered`. The controller records the job in its state and passes over its journal, which stays in `dispatch/`, and `ocr-sync` drains the letter. Needs the on-prem host's Message Sender role on `ocr-deadletter`. The claim and the failed journal stay with the plan on purpose: the superseding dead letter and the deadline retry below both start from them. So if a producer feeds the page again as a new message and another plan claims it, the two plans collide; [reconcile](#a-page-two-plans-claim-1685) gives the page back once the first plan is draining.

### How the engine ended on a failed page (#1869)

A worker ends a failed unit's stderr with one `usnm_engine_failure {json}` line ([A page that is too slow](../apps/native-ocr.md#a-page-that-is-too-slow-1919)). With `USNM_RECORD_ENGINE_FAILURE=1` in the BOINC host's `bridge.env`, `spool-out` reads the failed result from the BOINC database, for a page's own unit (`usnm_<job id>`) whose spool has an `_error` or `_no_output_files` marker:

- With `_error` the unit has no canonical result. The step reads `exit_status` and `stderr_out` of the result a client reported as failed last (`outcome = 3`, newest `received_time`).
- With `_no_output_files` it reads the canonical result's `exit_status` only. The class is `no_output`, which the server sets whatever that result's stderr holds.

`handoff put-spool --failed-result <file>` takes the row and writes `spool/<job id>/failed_result.json` to the hand-off container. The object has `exit_status`, which is BOINC's and so the task's status (117 for a native unit killed at its CPU limit, 1 for any other failure), and `engine_failure`, the line's JSON. The reader takes the last line of `stderr_out` that holds `usnm_engine_failure `, wherever it is in the text, reads the first JSON value after it, and checks it as the journal does. The BOINC client writes each byte over 127 of a task's stderr as `&#<decimal>;` before it reports the result, so `é` is `&#195;&#169;` in the database. The reader turns a run of these back into its bytes where they are UTF-8, before it looks for the line, and leaves any other as text. The client doesn't mark its own escapes, so text the engine printed that spells a whole character this way is read as that character. `handoff get-spool` copies the object down beside the spool files. `collect` saves the two values in the journal record as `result_exit_status` and `engine_failure` when it first marks the job `failed`, and never changes them after that, because a retry's dead letter is compared with the one stored earlier.

None of this can fail a step or change what happens to the page. A query that fails, a line that is missing, cut or not valid, and an object that can't be read are logged and left out, and the record has what could be read, which may be `result_exit_status` alone. `error`, `terminal` and the retry rules are unchanged. A page that failed inside a bundle is requeued to run alone, and nothing is recorded for the bundle's failure.

The dead letter of a page with a recorded failure has `; engine failure class <class>` after the journal's `error`. Only the class goes there, because dead letters are shown in status documents. The exit status, signal and stderr text stay in the journal. The data catalog keeps `failure.engine` (class, exit status, signal) as before. It reads `result_exit_status` and doesn't keep it.

Every reader of the journal record refuses a field it doesn't know, so the setting is turned on in this order:

1. Deploy `scripts/corpus/data_catalog.py`, the server image (it runs the bridge steps) and the hand-off image from a commit that has `result_exit_status`, in any order, along with any other installed `usnm-boinc` that reads journals. None of them writes anything new while the setting is absent.
2. Add `USNM_RECORD_ENGINE_FAILURE=1` to `bridge.env`. The next `spool-out` step reads it.

To turn it off, remove the line. Records written in the meantime keep the two fields, so after that none of those readers may go back to a commit without the field. CI runs the two queries with the step's own client call on MySQL 8.4, against tables that have the columns the step reads with their types from BOINC's `db/schema.sql` (`boinc/scripts/test_boinc_scripts.py`). They have not been run against the production database, and no real `result.stderr_out` with the line has been read: when this was written (7 December 2026), no unit from a build that prints the line had failed in production.

### Stranded native workunits (#1919)

A native unit is assigned to one host, so BOINC never makes a replacement result for it. A unit whose result failed (a CPU-limit kill, "too many exit(0)s"), or whose host never came back for it, stays open with no error mask and no result. The page is lost, and the controller's `native_targets` keeps its slot, so the host's room shrinks by one for each.

`boinc/scripts/native-stranded.py` settles them and keeps each page on a durable list, `/project/maintenance/native-stranded.json`. It runs inside the BOINC server container, as root:

```sh
ssh root@<boinc host> 'pct exec 230 -- podman exec -i usnm-boinc-server python3 - plan' < boinc/scripts/native-stranded.py
```

- `plan` is read-only for the database: it counts the stranded units by reason (`too_slow_sigxcpu`, `exit0_loop`, `client_error`, `assigned_no_result`, the last after `--stale-hours`, 6 by default) and writes the list. Each entry holds the page, the workunit, the parent job sha, its image and `engine.timeout_secs` from the job's journal, the assigned host, the reason and the result's exit status. The list is only ever added to, and keeps what an earlier run read of a journal that can't be read now. `--max-units` is at least 1, and the `--journal` is opened before anything changes.
- `settle --max-units N --confirm-count <plan's total> --journal <file> --apply` writes the list, then cancels each unit as `bin/cancel_jobs --name` does for any cancelled job, in one transaction that locks the workunit and its results and changes nothing if a result is in progress or successful by then (the unit is then reported as `skipped`). The transitioner marks it `WU_ERROR_CANCELLED` (0x10), the assimilator writes the terminal marker, `collect` fails the journal and the plan's next tick drops the slot. Without `--apply` it is a preview. Do one unit first (`--max-units 1`) and check that its marker reaches the spool and the journal fails.
- `count` reads the list file only and prints the total, how many are settled and the count by reason.

A cancelled page is the plan's failed page: with `--dead-letter-failed` it is dead-lettered, and the retry route (`usnm-boinc retry`, "A page that fails for good" above) reads it with `--expected-error-mask 16`. The list keeps the true reason, which the mask doesn't. Nothing is deleted and no error mask is set by hand.

### Stranded targeted workunits of other apps (#1944)

Any unit submitted for one host carries the same flag and an `assignment` row: a container retry's child sent with `--target-host`, and line, gold and Surya units targeted the same way. If the host goes away, or its only result fails, the unit stays open like a native one. `boinc/scripts/targeted-stranded.py` covers every app but `usnm_ocr_native`, with the list at `/project/maintenance/targeted-stranded.json`. It runs the same way:

```sh
ssh root@<boinc host> 'pct exec 230 -- podman exec -i usnm-boinc-server python3 - plan' < boinc/scripts/targeted-stranded.py
```

- `plan` is read-only for the database: it counts the stranded units by app and by reason and writes the list. `assigned_no_result` is a unit with no result at all once its deadline has passed: its creation time plus its `delay_bound`, and never sooner than `--stale-hours` (6 by default). `result_failed` is a unit whose results all ended without a success. A unit with a result in progress is not listed; that result's own report deadline ends it. Each entry holds the app, the workunit, the host or hosts it was assigned to, the reason, the last exit status, the deadline and, for a unit named for a job (`usnm_<sha>`), the page, plan and image from its journal.
- `settle --app <app>` previews one app: `settle.units` is how many it would cancel. With `--max-units N --confirm-count <settle.units> --journal <file> --apply` it writes the list, then cancels each unit in the same guarded transaction as `native-stranded.py`, and records the reason and the original host in the journal. Only units named for a job are cancelled: such a unit becomes the controller's failed page, which the retry route reads with `--expected-error-mask 16` and can send to another host or leave to the pool. A unit with any other name (gold onboarding's, a benchmark's) is counted as `other_names_left` and cancelled only with `--any-name`, when whatever submitted it is known to read a cancelled unit.
- The cancel can't stop BOINC's scheduler from sending the unit at the same moment: the scheduler reads a targeted unit's error mask outside a transaction and creates the result without reading it again. So `settle --apply` waits `--late-result-wait-secs` (5 by default) after its last cancel and reads the cancelled units' results again. A unit with an unsent or in-progress result by then is counted in `late_results`, gets `late_result_hosts` on the list and a journal line, and the run exits 1. The unit stays cancelled, the host computes a result nothing uses, and the page is still retried from the failed unit. Running `settle --apply` with the project's scheduler stopped rules the window out.
- `count` reads the list file only.

The assignment row is never dropped and nothing is deleted. The server's inventory counts, by app, the units assigned to a host that have no result after creation plus `delay_bound` (`assigned_no_result_by_app`, native OCR included), and each tick's event reports it as `assigned_no_result` (`null` from a server image without the count). The controller only reports the count; it cancels nothing.

### A page whose JP2 LoC holds cut short (#1457)

Some LoC JP2s are truncated at the source (a box or tile-part past the end, or no EOC marker) yet match LoC's checksums. The fetcher no longer files them and workers fail them unread ([boinc-quality.md](../apps/quality.md#undecodable-source-scans)), but older cached ones reach the push. `--skip-truncated-scans` (off by default) pushes with `push-boinc-scan.sh --skip-truncated`, which checks headers of a `.jp2` matching its sidecar (`quality_feed.py jp2-check`) and on truncation prints `truncated <page> <reason>` and exits 3. A scan that doesn't match its sidecar isn't checked: it's pushed with a warning and export's sidecar check stops it. The controller then runs `dead-letter` with `SOURCE_TRUNCATED_DOCS=<doc_id>:<message sha256>` (`usnm-boinc claim dead-letter --source-truncated …`), which refuses if the claim is now another message and otherwise sends `source_truncated: LoC's JP2 is cut short at its source; not OCRed (#1457)` and deletes the message. The page is listed in `jq .source_truncated <state dir>/state.json` for reporting to LoC. A failed step is retried first next tick, even while draining or out of room. Export's re-push of a page (its scan went to another destination, or it is a deadline retry) is checked the same way: a page found cut short then is dead-lettered and listed like a first push's, and is not exported. A deadline retry's page, whose failed journal must keep its allocation, is not exported either but stays claimed (`boinc_batch_export_truncated_kept`, and later ticks pass it over). A page with a live journal stops the tick: reconcile the journal first. Without the flag such a page is exported, the worker fails it unread, and it needs `--dead-letter-failed`. It needs a hand-off image and host `onprem-step.sh` that take `SOURCE_TRUNCATED_DOCS`, the Message Sender role, and `python3` with `boinc/scripts/onprem/quality-feed/` beside the push script.

### A retried page claimed after its dead letter

A dead-lettered page can be queued again with a new `queued_at` (#1417). Its new claim conflicts with the old one and stops every tick ("claimed a page already in this plan with a different message"); `JOB_IDS`, `usnm-boinc retry` and `release` can't settle it. As root on the BOINC host (the controller's ssh key can't set `SUPERSEDES_FAILED_JOB`):

```sh
# Dry run: checks, prints the newer message's sha256 and changes nothing.
usnm-boinc-step --env prod --target handoff --step dead-letter \
  --var SUPERSEDES_FAILED_JOB=<the dead-lettered job's id> --wait-mins 10
# Compare the sha256 with the claim summary's message_sha256 for the page, then confirm it.
usnm-boinc-step --env prod --target handoff --step dead-letter \
  --var SUPERSEDES_FAILED_JOB=<the dead-lettered job's id> \
  --var CONFIRM_MESSAGE_SHA256=<the newer message's sha256> --wait-mins 10
```

(`usnm-boinc claim dead-letter --supersedes-failed-job <id> --curated-url <curated> [--confirm-message-sha256 <sha256>]`.) It checks the failed job is queue-fed and not a retry, the claim is live, outstanding and for the same page, batch and language with a later `queued_at`, and the ledger's latest outcome is that job's `permanent` letter. It writes `dispatch/jobs/<failed job>/superseding/<message digest>.json`, sends one v2 `permanent` letter (`.sent` marker), deletes the message and marks the claim `ended: dead_lettered` (a rerun prints `already ended`). If the lease had lapsed (`dead_letter_lease_lost`) or the marker wasn't written, rerun after the next claim pull. A rerun never resends a letter `ocr-sync` has drained, but an undrained letter with no `.sent` marker is sent again; both copies settle the same attempt. Each later attempt needs the same step.

#### Retrying it with another page deadline

To run the attempt instead, record a longer deadline as root on the BOINC host (the controller's ssh key can't run `deadline-retry`):

```sh
# Dry run: checks, prints the newer message's sha256 and changes nothing.
usnm-boinc-step --env prod --target handoff --step deadline-retry \
  --var SUPERSEDES_FAILED_JOB=<the dead-lettered job's id> --var TIMEOUT_SECS=3600 --wait-mins 10
# Compare the sha256 with the claim summary's message_sha256 for the page, then confirm it.
usnm-boinc-step --env prod --target handoff --step deadline-retry \
  --var SUPERSEDES_FAILED_JOB=<the dead-lettered job's id> --var TIMEOUT_SECS=3600 \
  --var CONFIRM_MESSAGE_SHA256=<the newer message's sha256> --wait-mins 10
```

(`usnm-boinc claim deadline-retry --supersedes-failed-job <id> --timeout-secs <s> --curated-url <curated> [--confirm-message-sha256 <sha256>]`.) The deadline must be 1 to 3600 s, not the failed job's own, and must not rebuild an earlier job of the page (e.g. 600, 3600, 600 s), and no superseding dead letter may have been started for the message. While the record exists, the superseding dead letter refuses the same job and message. It writes `dispatch/jobs/<failed job>/deadline-retry/<message sha256>.json`; a rerun prints `already recorded`, and deleting it undoes the retry until the controller takes the claim. When a pull next returns the message (lease lapse, or `release` with `HANDOFF_DOCS=<doc id>`), the tick replaces the claim (with no record it stops as before; with an unreadable or invalid one it keeps the pull's other claims, then stops), records `deadline_retries`, logs `boinc_batch_deadline_retry`, and export (`HANDOFF_DEADLINE_RETRIES`, `usnm-boinc export --deadline-retry <failed job>`) builds a new job with the recorded deadline, re-pushing the scan (the host prunes staged copies after four days; the hand-off container's `scans/` expire after 30). Roll out the hand-off image, host `onprem-step.sh` and controller from one revision first: an older host script refuses `HANDOFF_DEADLINE_RETRIES`, so export fails closed; `archive_history.py` leaves such pages (`unresolved_retry_lineage`).

### A page two plans claim (#1685)

A queue-fed tick passes over a claimed page that another plan's journal is for. It exports, submits and collects nothing for that page, logs `boinc_batch_ownership_conflict` on stderr (the page, the other plans and this plan's own journal stage) when it first sees it in a tick, and reports `ownership_conflicts` and an `ownership_conflict` alert in `boinc_batch_tick`. The page takes no pending slot as missing work (its unsettled journals still count), and fresh claims are checked as soon as they are made, so a tick that can export nothing still reports them. The plan's own journals of the page are still checked: an image or allocation mismatch, two roots or a branching retry still stop the tick. Nothing in the controller resolves the conflict by itself, because either plan may be the one whose job counts. One case is no conflict: when this plan has no journal of the page and every other plan's journal of it is published or kept by a held scope, the page is passed over the same way, but without the log line or the alert, and counted in the tick's `settled_elsewhere`. A held page's queue message comes back after its lease, so a live plan claims it again; its work is done and owned by the other plan.

The held-page archive (`archive_history.py dispatch`) passes over such a page the same way: a queue-fed plan's claimed page that another plan's journal is for stays out of the batch (skipped as `ownership_conflict`), with every plan's journals of it and its claim as they are, and the rest of what is eligible is archived. The summary's `ownership_conflicts` gives the count and the first five, and a `boinc_archive_progress` warning names them. Before #2146, one such page stopped the archive altogether: from 25 November 2026 the main plan's archive refused every run over one native-feed-8 page and about 20 pages native-feed-9 had claimed after main's lease lapsed, and the dispatch journals passed their 10,000 cap within a day, so every plan's `read-journals` failed (#2131). The archive still refuses what the tick refuses: an image or allocation mismatch in the plan's own journals, two roots or a branching retry, and any conflict in a fixed page list. It also refuses a batch that would change which pages are in conflict.

#### A lapsed reservation is superseded (#2146, part 2)

Since [held claims are renewed](#renewing-held-claims-2146), a live plan never loses a page it still holds, so a conflict now comes only from a plan whose lease ran out: a retired or stopped plan, a lease that lapsed before the renewal existed, or a renewal that failed. Two rules settle the commonest case without an operator, and both sides apply the same evidence:

- **The plan holding the message wins.** A tick supersedes another plan's journal of a claimed page, and exports the page as its own, when that journal is a `reserved` root (no retry, not held, not kept by a held scope) that never reached BOINC (no bridge journal), its queue message is the very message this plan's claim holds now (the same sha256: the queue gives a claimed message to another plan only after its lease runs out), and the other plan has let go: its claim of that message is gone, or marked `lease_lost` by its renewal. That evidence must come from the owner's own state among the `--check-state-dir` states, which name their plan (`plan`, saved by every tick since this change): an owner whose state wasn't read, or doesn't name its plan yet, is never superseded, nor is anything without `--check-state-dir`. A reservation built with this plan's own engine image isn't either: a job id leaves the plan out, so this plan's export would build the same id, which the hand-off refuses as another plan's; it stays a conflict for `reconcile --kind unsubmitted`. The page is no conflict, the tick reports `superseded_reservations` and logs `boinc_batch_superseded_reservation` once, and the other journal is left as it is.
- **The plan that lost its lease stands down.** A tick passes over, for good and without an alert, a claimed page its renewal marked `lease_lost` while its own journal is still an unsubmitted reservation (a reserved root with no bridge journal): it never submits or exports it again (`stood_down` in the tick summary, `boinc_batch_stood_down` once), whether its journal is still its own page's or already sits beside the winner's. The tick checks again right after its renewals, before any submit or export, so a lease found lost in this tick stands the page down at once. So the two plans never both run the page: the loser stops at the mark, and the winner waits for that mark.

Both kinds of stale reservation (superseded, and stood down) stay in the hand-off and still count against the global cap and every backlog count, as any unsettled journal does: they hold cap room until `archive_history.py reconcile --kind unsubmitted` gives them back (the steps below). A takeover, once made, stands: if the winner's own claim is later marked `lease_lost`, its job in flight stays its own and is collected, while a lost claim still gets no new export or submit. Two `--check-state-dir` states that name the same plan are refused (the tick fails), so directory order never decides whose claims count.

Nothing settled is ever discarded: another plan's published or scope-held journal still makes the page [settled elsewhere](#a-page-two-plans-claim-1685), and one that reached BOINC (submitting, submitted, or with spool output) is never superseded, because its workunit may still report. That stays a conflict until its plan collects it: run the owning plan's tick with `--drain` (below), and once its journal is published the other plan's tick counts the page as settled elsewhere and the alert clears. A superseded journal stays in the hand-off until it is given back with `reconcile --kind unsubmitted` (the steps below); it does no harm meanwhile, but the archive passes over the page (as a conflict) until then.

**The 25 Nov native-feed-8 page** (`sn82014138/1860-03-21/ed-1/seq-3`) is the reached-BOINC case: a reserved root with a bridge journal, from a plan retired without a timer. Settle it by letting native-feed-8 collect it:

1. On the BOINC host, read the job's bridge journal: `jq -r .stage /srv/usnm-boinc/project/handoff/jobs/<job id>/record.json` (the job id is in `boinc_batch_ownership_conflict`'s journal, or `archive_history.py reconcile`'s dry run under `skipped.reserved_with_bridge_journal`).
2. If it is `submitting` (an uncertain submission), check BOINC for workunit `usnm_<job id>` (`usnm-boinc status`) and record what you find with the bridge step `reconcile` (`BRIDGE_FOUND=present` or `absent`), as for any uncertain submission.
3. With every plan running, start one tick of the plan by hand with its flags file and `--drain`: `systemctl start usnm-boinc-priority-controller@native-feed-8.service` (its unit reads `boinc-priority-controller.native-feed-8.flags`; add `--drain` there first if it isn't). A `submitted` job is collected when its result is in; `absent` puts the job back to `reserved`, which the draining tick never submits, and `reconcile --kind unsubmitted` then gives it back.
4. Check the live plans' next ticks: `ownership_conflicts` 0, `settled_elsewhere` (or the page exported by its claimant).

The usual cause is a draining plan's stranded page ([above](#drain-without-changing-the-allocation)). `boinc/scripts/archive_history.py reconcile` gives the draining plan's stranded claimed pages back, by kind (`--kind`, repeatable; all three by default):

| Kind            | The draining plan's claimed page                                                                                                                                                                            |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dead-lettered` | its only journal is a failed root in `dead_lettered`, with no retry, no `deadline_retries` entry, no `supersedes` on the claim and no `superseding/` or `deadline-retry/` record                            |
| `journal-less`  | has no journal of the plan (claims with `source_truncated` are left to the tick)                                                                                                                            |
| `unsubmitted`   | its only journal is a `reserved` root, not held by a scope, with no `spool/` output and no bridge journal (the bridge writes one, at `submitting`, before `create_work`; `crates/usnm-boinc/src/submit.rs`) |

Anything else is listed under `skipped` with its reason and left alone, as are bridge journals, the BOINC database, the queues and `ocr-deadletter`. Each page's claim and selection, and its job's `held_since` and `dead_lettered` entries, go to `<archive dir>/reconcile/<NNNN>/controller/state-entries.json` first; then the job's blobs are copied, checked and deleted as `dispatch` does (`controller_step` and `handoff_step`). The page's queue message isn't touched: a dead-lettered page's message is gone already, and the others come back when their lease runs out, for a live plan to claim.

Before anything changes, every plan given (the draining one and each `--check-config`) must accept the journals and its own state as they will be, with `owned_records` as a tick runs it, no page passed over. The dry run shows both (`owned_records.before`, `owned_records.after`) and the pages two plans claim (`collisions`). A page whose draining job reached BOINC isn't given back, so a live plan that claimed it still refuses and the apply stops: collect it first, or settle it by hand.

1. [Pause every plan](#pausing-every-plan), so no plan ticks meanwhile.
2. On the BOINC host, list the bridge journals into a file and copy it to the controller host: `ls /srv/usnm-boinc/project/handoff/jobs > bridge-jobs.txt`. Take it only after every plan is paused (step 1), so no submission is missed; the apply plans again under the locks against this listing.
3. Dry-run, naming every plan on the hand-off container (each `--check-config` with its `--check-state-dir`, in order):

   ```sh
   python3 /root/usnm-archive/archive_history.py reconcile \
     --config /etc/usnm/boinc-priority-controller.<draining plan>.json \
     --state-dir /var/lib/usnm-priority-controller.<draining plan> \
     --check-config /etc/usnm/boinc-priority-controller.json \
     --check-state-dir /var/lib/usnm-priority-controller \
     --bridge-jobs bridge-jobs.txt --archive-dir /srv/usnm-archive
   ```

   Read `found`, `pages`, `skipped`, `collisions` and `owned_records.after` (every plan `ok`). Reconcile works on the hand-off where the plans' controllers read it: `--handoff auto` (the default) follows `--ssh-reads` in each plan's flags file (`boinc-priority-controller[.PLAN].flags` beside `--config`) and then reads the hand-off root on the BOINC host through its step runner; `--handoff azure` or `--handoff onprem` forces one. It still refuses a plan whose config sets a local `handoff_root`.

4. Apply with the same arguments and `--apply --confirm-controller-paused --confirm-plan-draining`, plus the dry run's counts as `--expect-dead-lettered N --expect-journal-less N --expect-unsubmitted N` (one per kind asked for). It holds every plan's `controller.lock` and the controller lease, plans again and refuses if the counts differ or a plan would still refuse (for `stranded-retry`, see [the pages a run leaves alone](#a-page-two-plans-claim-1685) below). The receipt is `receipts/reconcile.json`, with each plan's `owned_records` afterwards; a run stopped half way resumes when rerun. A submission changes only the bridge journal, so the hand-off checks can't see one: a resume of a run with `unsubmitted` pages needs a new `--bridge-jobs` listing, taken after the run was planned, and refuses if it names any of them. A resume also needs the same plans and configs it was planned with (the manifest's `checked_plan_digests`), holds all their locks, and runs every plan's `owned_records` again on what the run leaves before changing anything more.
5. Start the timers again (`xargs -r systemctl start < /root/controller-timers.txt`) and check the next tick reports `ownership_conflicts: 0`.

`--kind dead-lettered --kind journal-less` needs no bridge listing. The archive is the only copy of what was given back; back it up with the controller state. To undo, restore the blobs from `handoff/` and the entries from `controller/state-entries.json` with the controller paused, before any plan claims the pages again.

**Retries stranded outside a plan's allocation (#1981).** `--kind stranded-retry`, given alone, is for a reviewed retry journaled under a plan that holds no claim of its page: `controller-retry` wrote twelve of them under a drain plan on 14 November 2026, and now refuses to ([onprem.md](onprem.md#controller-side-retry-of-a-failed-container-page-1938)). The plan's tick refuses every journal of such a page ("plan already exists with a different allocation/image"). The kind finds pages with no claim in the plan's state whose journals of the plan are one lineage (or the child alone) ending in a `reserved` retry child with no bridge journal, no `spool/` output, no held scope and no `selected`, `held_since` or `dead_lettered` entry left in the plan's state for the page or the lineage's jobs, and archives the whole live lineage out of the hand-off: the child, and the failed parents the retry wrote back beside it, where they are there. Anything else of an unclaimed page is listed under `skipped` (`unclaimed_not_a_reserved_retry`, `reserved_with_bridge_journal`, `reserved_with_spool_output`, `reserved_held_by_scope`, `unclaimed_with_controller_state`) and left; a `--page` that is claimed, or is not such a retry, is refused. The steps are the ones above, with `--bridge-jobs`, and `--apply --confirm-controller-paused --confirm-plan-draining --expect-stranded-retry N`; a plan with no unit left counts as paused.

No controller state changes: the plan has no claim of these pages, and a page it still keeps another entry for is passed over. A resumed run stops if the plan has since claimed one of its pages, or keeps a `selected`, `held_since` or `dead_lettered` entry for one of its pages or jobs. The parents' journals in the archive they were retried from, the claims in the hand-off, the queues and the native ledger are not touched: the child's reservation stays the page's latest ledger row, and `dispatch/retries/<parent>.json` and `.intent.json` stay in the hand-off (the on-prem archive steps reach only the per-job prefixes). So the page is not retried again by this step, and `controller-retry` of the same parent still answers with the given-back child's id and exports nothing. The child is not moved to a live plan. Once it is given back, the page can be requested again as a new first attempt, which a live plan claims like any other message. The steps follow.

**Pages the run leaves alone (#2339).** The apply refuses while any plan would still refuse its journals afterwards, and two kinds of page this kind never changes can keep that true: another unclaimed page of the plan that was passed over (`skipped`), and a page two plans collide on, which a queue-fed tick passes over but the check does not. The dry run lists both under `left_refusing` (`count`, `pages`), with `left_refusing.owned_records`: each plan's check on every other journal. Settle those pages first where there is a step for them. Otherwise give the count as `--expect-left-refusing N`: the apply then requires that count again under the locks and every plan `ok` in `left_refusing.owned_records`, so a refusal for any other page, one of the run's own included, still stops it. The receipt keeps the whole check in `owned_records`, which still fails, and the one the run was judged on in `left_refusing`. A resume needs the same count. The other kinds do not take the flag.

A page skipped as `reserved_with_bridge_journal` has a retry child the bridge pulled, so BOINC may hold or have run its workunit. The listing gives ids, not stages. It stays out of the give-back and out of the steps below, and its journals keep the drain plan's own tick refusing, which matters only if that plan is to tick again. On the BOINC host, read the stage in `handoff/jobs/<child>/record.json`. A `submitted` child has a workunit that can still return. No step collects it for a plan without the claim, and none gives the page back, so leave the page until one exists ([#2340](https://github.com/tgoodyear/usnewsmap.com/issues/2340)).

#### Reading a given-back page again (#2339)

A first attempt's job id is built from the page, batch, language, reason, score, batch version, scan and engine (the image and the page deadline with it). The plan and the queue time are not in it. So a live plan with the failed first attempt's image and deadline builds the same id for the page, and BOINC keeps the failed workunit `usnm_<id>` and the bridge its journal. The live plan then exports the job and stops: every tick ends with `SQL/journal mismatch for job <id>` and submits nothing, for any page, while the workunit row exists. If the row is gone and the bridge journal is not, the tick runs, but the job is never submitted and the page stays reserved. No step takes such a journal back from a live plan ([#2340](https://github.com/tgoodyear/usnewsmap.com/issues/2340)), so check before requesting.

1. In the give-back's dry run, read `first_attempts`: for each page the first attempt's id (`root`), its `image` and `timeout_secs`, whether the bridge lists it (`bridge_journal`) and which of the checked plans have that image (`same_image`). Where the hand-off no longer has the first attempt, `root` is null and `first_parent` is the job the retry was made from. Read that job's record in the archive it was retried from. If it has a `retry` entry it is a retry too: follow `retry.previous_job` until a record has none. That record is the first attempt, and its id, `engine.image` and `engine.timeout_secs` are the ones step 3 needs. Check the plans' images against it by hand.
2. Give the pages back as above and start the timers. A drain plan that still has a page left alone keeps refusing its journals, so leave its timer stopped. Check the next tick of each plan started (`ownership_conflicts` as before the run, no stop).
3. The queue does not choose a plan: any running plan that claims from the page's queue and admits its language can take the message. Give every such plan as `--check-config` in step 1, and apply the test below to each of them. Request only the pages whose first attempt none of them can rebuild. A plan cannot rebuild it when the plan is not named in `same_image` (a list of plan names, from the plans given as `--check-config`), or its page deadline (export `--timeout-secs`, 1800 s unless set) is not the first attempt's `timeout_secs`. A page whose id would be rebuilt waits until the workunit row and the bridge journal of `root` are both gone. Removing them is outside these steps.
4. Dry-run, then request, in the batch container ("Queue pages by hand" in [on-prem OCR](../../operations/onprem-ocr.md#ocr-pickup-ocr-sync-296)): `ocr-enqueue --pages <doc ids> --reason bulk --plan <a name for the ledger> --include-outstanding --dry-run`, then without `--dry-run`. `--include-outstanding` is needed because the given-back child's reservation is still the page's latest ledger row. Check the counts against the pages given.
5. After the claiming plan's next ticks: each page is claimed and exported under an id that is not its `root`, `ownership_conflicts` is unchanged, and no tick stops. Then the result or a dead letter settles the page as for any other.

### The queue message's life

| What happens                                    | The message                                                                     |
| ----------------------------------------------- | ------------------------------------------------------------------------------- |
| Claimed                                         | Hidden for the lease                                                            |
| Held past half its lease, journal not settled   | Hidden for a new lease from now (`renew`, #2146); the claim gets a new receipt  |
| `collect` published the page                    | Deleted by `collect` (`usnm-boinc claim finish`)                                |
| Delete failed, or the lease ended first         | Visible; a claim deletes it as answered, or a node rereads it (newest row wins) |
| The job failed or was never collected           | Visible after the lease; the controller stops on terminal failures              |
| JP2 cut short at LoC (`--skip-truncated-scans`) | Dead-lettered and deleted before export (`SOURCE_TRUNCATED_DOCS`)               |
| Same message after its lease, job pending       | Same claim, hidden again; a different message stops the feed                    |
| Second delivery within one pull                 | Deleted; the first claim keeps its pop receipt                                  |

Delivery is at-least-once; `ocr-sync` and the ledger tolerate a page read twice. Claims carry no search text.

### Rollout order and edge cases

- Queue-fed journal records carry the claimed ledger row; deploy hand-off and bridge images from one revision (#529).
- A page re-queued after a lapse (the seeder re-queues after 14 days) or a dead letter is a new job; two jobs for one page stop the controller ([settle it](#a-retried-page-claimed-after-its-dead-letter)).
- If a node imports a page whose claim lapsed, `collect` marks the BOINC job `published` with a `superseded` note and publishes nothing (an error for explicit cohorts).
- A claim that fails after taking messages leaves claim files, which the controller records before stopping.

## Surya waves

A plan with `"app": "usnm_surya"` keeps a Surya campaign's queue topped up ([#968](https://github.com/tgoodyear/usnewsmap.com/issues/968), [boinc-surya.md](../apps/surya.md)), with no manifest, scan push, OCR queue, hand-off job or journal; stage the quality campaign's pages first (`quality-stage`). `usnm_surya` was retired on 2 November 2026 ([boinc-surya.md](../apps/surya.md#retirement-2-november-2026)); the plan kind stays for reruns.

```json
{
  "schema_version": 1,
  "env": "prod",
  "plan": "surya-wave1",
  "app": "usnm_surya",
  "low_watermark": 100,
  "high_watermark": 400,
  "server_status_url": "https://boinc.usnewsmap.com/server_status.php?xml=1",
  "step_command": ["ssh", "-o", "BatchMode=yes", "usnm-boinc-step@boinc.example"],
  "surya": {
    "campaign": "surya-wave1",
    "quality_campaign": "quality-2026",
    "engine_image": "sha256:<64 hex>",
    "engine_llama": "sha256:<64 hex>",
    "engine_weights": "sha256:<64 hex>",
    "timeout_secs": 600,
    "stage_pages": 50,
    "submit_units": 200
  }
}
```

Names are `[a-z0-9-]` (`SURYA_CAMPAIGN`, `QUALITY_CAMPAIGN`). Optional: `timeout_secs` (60 to 14400, default 600), `stage_pages` (1 to 500, default 50), `submit_units` (1 to 2000, default 200); watermarks are required. At or below `low_watermark` unsent, a tick runs `surya-stage-crops` (`SURYA_MAX=stage_pages`, `SURYA_TIMEOUT_SECS`, three engine pins) then `surya-submit` with `SURYA_MAX` = min(`submit_units`, (`high_watermark` − unsent) / 2), each unit being two results; with under two results of room it runs nothing. `--drain` runs nothing, and without `--apply` it prints the steps a tick would run at an empty queue. A status without the app or a failed step stops it. There's no Azure lease and state isn't hash-bound, but engine pins are bound to the campaign; a new engine needs a new `campaign`. `surya-collect` stays manual. Over ssh the key may set only `SURYA_CAMPAIGN`, `QUALITY_CAMPAIGN`, the `SURYA_ENGINE_*` pins, `SURYA_MAX` and `SURYA_TIMEOUT_SECS` on `surya-stage-crops`, and `SURYA_CAMPAIGN` and `SURYA_MAX` on `surya-submit`.

## Validation, scheduling and recovery

### Drain without changing the allocation

`--drain --apply` ([#833](https://github.com/tgoodyear/usnewsmap.com/issues/833)) still locks, inventories and collects through the trust gates, but selects, pushes, exports and submits nothing (`draining: true`). Remove it to resume. It cancels no BOINC work and releases no reservations.

A draining plan therefore strands three kinds of claimed page for good: jobs it exported but never submitted, claims it never exported, and pages it dead-lettered. Their messages come back on the queue, and a live plan that claims one collides with the draining plan ([#1685](https://github.com/tgoodyear/usnewsmap.com/issues/1685)). When a plan is retired to `--drain`, dry-run [`archive_history.py reconcile`](#a-page-two-plans-claim-1685) to list them, and give them back; jobs it already submitted are left to be collected.

To stop bulk seeding as well, first save the `USNM_OCR_SEED_*` values, then clear `USNM_OCR_SEED_PLAN` (now `fetched-eng-20261106`) in `infra/env/<env>.json`: `scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_PLAN --unset`; `scripts/onprem/ingest-env.sh` passes it to the on-prem pickup. Keep `ocr-sync` running (imports, dead letters, the user priority feed) and coordinate manual enqueue or requeue commands. Don't move or purge queue messages. Before giving drained pages to BOINC, reconcile their ledger state and match image, model and trust scope.

Offline validation (no Azure or SSH calls, no state):

```sh
python3 boinc/scripts/batch_scheduler.py \
  --config /opt/usnm-controller/cohort.json \
  --state-dir /opt/usnm-controller/state
python3 -m unittest -v boinc/scripts/test_batch_scheduler.py \
  boinc/images/server/test_batch_inventory.py
```

For a new plan: run one approved `--apply` tick, check reservations, host IDs, trust, published ALTO and Parquet and `ocr-sync`, confirm a second tick duplicates nothing, then schedule it with its own [per-plan unit](#per-plan-ticks-1690).

State and journals are durable recovery state. After a crash the lease stays held: stop the schedule, inspect executions and journals, reconcile `submitting` jobs, and only once the former owner is confirmed stopped may the serialized operator break the stale `scheduler/controller.lock` lease. Never delete journals, reset state or break a live lease. A missing reply doesn't mean `create_work` failed.

The inventory fails closed above 10,000 journals (`USNM_MAX_JOURNALS` in `bridge.env`; [Raising the journal cap](#raising-the-journal-cap)), the spool cap (default 100,000 entries, `USNM_MAX_SPOOL_ENTRIES` in the BOINC host's `bridge.env`, 1 to 1,000,000, reported as `spool_entries_limit`, #1864; see [Spool lookup](#spool-lookup-2008)) or the workunit cap (default 50,000, `USNM_MAX_EXISTING_WORKUNITS` in the BOINC host's `bridge.env`, 1 to 200,000, reported as `existing_jobs_limit`; older server images: 10,000). BOINC keeps workunits `delete_delay_hours` (168) after they finish (#1483). The cap covers rows (`existing_workunits`) and pages (`existing_jobs`); the 80% warning uses the larger.

### The journal soft cap (#2131)

`read-journals` fails closed above 10,000 dispatch journals (`MAX_JOBS`, here and in `handoff_read.py`; [Raising the journal cap](#raising-the-journal-cap)), and every plan's tick reads them before it collects, so a count past the cap stops collection, publishing and refills for every plan at once, and nothing settles journals for the archive to take. On 25 and 26 November 2026 that happened twice in a day.

So each tick counts every plan's dispatch journals (the `dispatch_journals` it already warns on) against two marks. At the high mark (`--journal-high-mark`, default 90% of `MAX_JOBS`, 9,000) the plan claims and exports no new pages: claimed pages wait, and no export adds a journal. Collect, publish, lease renewal, gold, submit and spool-out go on, so journals keep settling and the held archive can drain them. It resumes below the low mark (`--journal-low-mark`, default 85%, 8,500). Between the marks the previous tick's answer holds (`journal_soft_cap` in the state), so it doesn't flap. Every plan reads the same journals, so all stop and resume together. The tick line carries `journals`, `journal_high`, `journal_low` and `journal_soft_cap`, and `backpressure_reason` is `journal_soft_cap` while it holds (after `draining`). The marks are flags so they change without the allocation digest; both need `0 < low < high <= MAX_JOBS`.

Without the admission lock (#1836), which counts journals again under the lock, a tick can still overshoot the high mark by what plans export in the same minute (at most each plan's refill cap), which is why it sits 1,000 journals under the cap: keep the plans' refill caps together within that margin. The controller checks only a plan's own refill, and only above 1,000 pages. Only above `MAX_JOBS` does `read-journals` fail.

### Raising the journal cap

`MAX_JOBS` (10,000) bounds more than the journal count: every plan's claims, the pages a plan has out (`pending_jobs`, so 1,000 workunits of 10 pages), a plan's `max_pending`, watermarks, an explicit page list and the bridge's jobs. To keep more out, raise it in every reader together; unset, each stays at 10,000, so deploying the code alone changes nothing.

- **Controller.** `--max-journals N` (3 to 150,000; the soft cap's default marks need at least 3) in the plan's flags file, or `USNM_MAX_JOURNALS` in its environment, for every plan, since every plan reads every journal. The soft cap's default marks follow it (90% and 85%). A plan's `max_pending` may then be up to N; `max_pending` is in the allocation digest, so a larger one is a new plan (see _Changing a bound_ above).
- **Hand-off reads.** With `--ssh-reads`, a raised cap is sent to `onprem-step.sh --target handoff --step read-journals|read-object` as `MAX_JOURNALS=N`, which passes `--max-journals` to `handoff_read.py`. The `read-object` limit (16 MiB) and the controller's own hand-off limit grow by 16 MiB for each 10,000 journals, since `inventory.json` names every journal.
- **Bridge.** `USNM_MAX_JOURNALS=N` in the BOINC host's `bridge.env`, for `batch-inventory`. Raise `USNM_MAX_EXISTING_WORKUNITS` with it: `existing_jobs` counts pages, so 10,000 bundles of 10 pages, plus finished ones kept `delete_delay_hours`, need more than 100,000.
- **Archive.** `archive_history.py` reads `MAX_JOBS` from the scheduler, so give its unit the same `USNM_MAX_JOURNALS`.

Each tick reads every journal several times (`read-journals` on the host, `batch-inventory` on the bridge), so tick time and memory grow with the count: measure a tick at the new size before raising `--refill-cap` or the watermarks.

The feed evaluator's `controller_cap` check fires at 92% of the worst lifetime cap (`CAP_FIRE_PERCENT` in `feed_status.py`; 85% until 29 Nov 2026). That is above the soft cap's default high mark (90%), so with the default marks the count normally stays below it while the soft cap holds; a `--journal-high-mark` above 9,200 would put the alert below the mark. The check also covers claims and bridge journals, which the soft cap doesn't measure. The feed-condition alert splits on its `Check` dimension, so the feed-condition alert splits on its `Check` dimension, it arrives as its own `controller_cap` alert, separate from the other checks.

Follow-up: a tick that finds journals past `MAX_JOBS` still can't collect, since collecting needs the journals of the jobs it collects. Reading only the plan's own unsettled journals would let it, but that changes the hand-off read step and its cache; until then, the soft cap and the archive keep the count away from it.

### Archive drained history (#1483)

`boinc/scripts/archive_history.py` moves the oldest fully published pages' history out of every capped store into a retained archive, a batch at a time, deleting nothing it hasn't copied and checked. Without `--apply` each step is a dry run with no lock and no writes. Run in order per batch:

| Step       | Host                       | Stores                                                                                                                                       |
| ---------- | -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `dispatch` | controller host            | state's `claims`, `selected`, `held_since`, `dead_lettered`, then blobs `dispatch/jobs/<id>/`, `dispatch/quarantine/<id>/` and `spool/<id>/` |
| `bridge`   | BOINC host                 | bridge journals `$HANDOFF_DIR/jobs/<id>/` and spool outputs under `results/`                                                                 |
| `db`       | where mysql reaches the DB | finished `workunit` rows and their `result` rows                                                                                             |

A page qualifies when its journals form one retry chain ending `published`, last written at least `--min-age-hours` (24) ago, and state agrees (claimed for that batch in the current plan; in an older plan not claimed, selected or in a fixed plan's page list). With `--check-state-dir` (repeatable), a page any of those other plans has claimed or selected stays (`claimed_by_another_plan`). Otherwise, once its journals were gone, that plan would export it again under the same deterministic job id, whose workunit row the batch leaves, and every tick would refuse with `SQL/journal mismatch` (#1713). Name every other plan on the hand-off. Oldest first, `--pages` (1,000) per batch; fixed page lists never. Prepared, reserved, submitting, submitted and failed (including dead-lettered) pages stay. State goes before blobs. Each blob is copied, its sha256 kept in `handoff-sha256/`, and deleted only if unchanged. `claims/<doc_id>.json` and the `ocr-out` ledger stay. The state's `published` count drops by the pages archived, so `newly_published` stays right while `pages_per_hour` falls. Each step writes its plan (`manifest.json`, `bridge-plan.json`, `db-plan.json`) first and a receipt in `receipts/` last, and resumes when rerun with the same arguments; a changed blob stops it. Dry run and apply check that the same pages need work before and after the batch, and the apply refuses otherwise. The `dispatch` apply holds the controller's lock file (refusing if missing: wrong `--state-dir`) and lease; a killed apply leaves the lease held, broken as for a crashed controller once the process is confirmed gone.

**On-prem hand-off (#1367, since 19 Nov 2026).** With the plan's controller running `--local-lock --ssh-reads`, the hand-off is a directory on the BOINC host (`/srv/usnm-boinc/handoff-state`), not the Azure container, and `dispatch`, `restore-held` and `reconcile` work on it there: `--handoff auto` (the default) reads the plan's flags file beside `--config` (`boinc-priority-controller[.PLAN].flags`) and uses the BOINC host when it has `--ssh-reads`; `--handoff azure` or `onprem` forces either. No `az`, token or Azure request is involved. `handoff_ssh.py` (beside `archive_history.py`, on the controller host only) asks the host's step runner over the config's `step_command`, with the controller's key, for `archive-list`, `archive-read`, `archive-delete` and `archive-write` (`handoff_archive.py`, beside `onprem-step.sh` on the BOINC host, and only for `dispatch/jobs/<id>/`, `dispatch/quarantine/<id>/` and `spool/<id>/`). What changes: the controller's own local lock record (`lock-acquire` with a 5 minute TTL, renewed every 30 seconds, released at the end) stands where the blob lease did, per plan when `/etc/usnm/boinc-priority-controller.side-by-side` exists; every delete and write carries its holder and generation, so the host refuses it once the record has moved on; a blob's ETag is the file's device and inode, size and modification time (the shape `LocalStore` gives), so `delete` still refuses a blob changed since it was archived; there is no Content-MD5 (a file is not hashed to be listed), so the manifest has `md5: null` and the copy is checked by size and the sha256 taken when it was copied; a job's blobs are deleted in one request, `record.json` last, and an emptied job directory is removed. Planning, the controller state step, the archive layout, receipts, resume, the caps and the `bridge` and `db` steps are unchanged. A batch of 100 pages sends about 1,000 blobs over ssh, six at a time.

Deleting blobs needs `blobs/delete` on `boinc-handoff`: the controller identity (`boincHandoffRunner`) has it via the archiver role (`USNM_BOINC_HELD_ARCHIVE`, `infra/modules/ocr-exchange.bicep`). Otherwise the apply stops with HTTP 403 `AuthorizationPermissionMismatch`; rerun as an operator with at least Storage Blob Data Contributor on `<account resource ID>/blobServices/default/containers/boinc-handoff`. A broader role an operator already holds (e.g. Storage Blob Data Owner) also works, but don't grant one for this. The tool's only `az` call, to the first `az` on its `PATH`, is:

```sh
az account get-access-token --resource https://storage.azure.com/ \
  --query '{token:accessToken,expires:expires_on}' -o json
```

`expires_on` must be a number: `az account get-access-token --resource https://storage.azure.com/ --query 'type(expires_on)' -o tsv` prints `number` from Azure CLI 2.54.0 on. If not, upgrade the CLI rather than substitute `expiresOn`: the tool parses `expires` with `int()`, so a date string stops the step. It asks again 10 minutes before expiry, so rewrite the token file before then. For an operator token:

1. On the controller host, create root-owned 0700 `/root/usnm-archive` with a 0700 `azshim/az` that prints a 0600 `/root/usnm-archive/.maint-token.json` only for exactly the call above and otherwise exits non-zero; it never calls the real `az`.
2. Mint the token on a workstation with the same command and pipe it over `ssh` into that file, unprinted; refresh it by `mv` from a 0600 temp file.
3. Run with `PATH=/root/usnm-archive/azshim:$PATH python3 archive_history.py …` only; never change `PATH` in a profile or for the service.
4. Delete the token, the wrapper and any copies afterwards (e.g. on any jump host).

The maintainer approves each live run:

1. [Pause every plan](#pausing-every-plan): `--confirm-controller-paused` checks `usnm-boinc-priority-controller@main` (`--controller-unit`), and another plan's tick would hold the controller lease.
2. Put `archive_history.py` beside the controller's `batch_scheduler.py` (e.g. `/root/usnm-archive`) and dry-run `dispatch`; read `pages.eligible`, `batch` and `outstanding_pages.unchanged`. Allow about 7 MB a page on an archive dataset off the root filesystem.

   ```sh
   python3 /root/usnm-archive/archive_history.py dispatch \
     --config /etc/usnm/boinc-priority-controller.json \
     --state-dir /var/lib/usnm-priority-controller \
     --archive-dir <archive dir> \
     --check-state-dir /var/lib/usnm-priority-controller.<other plan>
   ```

3. Apply with `--apply --confirm-controller-paused` (receipt in `<archive dir>/batches/<NNNN>/receipts/dispatch.json`).
4. Copy `manifest.json` and `receipts/dispatch.json` unchanged to `/srv/usnm-boinc/project/archive/batches/<NNNN>/` on the BOINC host, using the same `<NNNN>` (the step refuses another batch's receipt or a `bridge-plan.json` from another manifest), and `archive_history.py` from the same checkout to `/srv/usnm-boinc/project/archive/`. Run `bridge` as root; it holds `/run/usnm-boinc-step.lock`, `/run/usnm-boinc-handoff.lock` and `$HANDOFF_DIR/.lock`, so other bridge steps fail meanwhile, and archives a bundle's output only when none of its pages remain. It refuses a `--handoff-dir` or `--results` that is a symlink: name the directory it points to. `/srv/usnm-boinc/project/archive` is its own mount on the BOINC host, not the host's root filesystem: the bridge moves each batch's journals and results there (3–7 GB a batch), and the Qwen feed pauses while the host has less than 50 GB free (`storage_backpressure`). In the on-prem deployment it is the ZFS dataset `cold/usnm-boinc-archive` on pve-big over NFS (it was `bulk8/usnm-boinc-archive` until 13 Nov 2026, when `bulk8` was destroyed); the bridge copies across filesystems when a hard link can't be made.

   ```sh
   python3 /srv/usnm-boinc/project/archive/archive_history.py bridge \
     --batch-dir /srv/usnm-boinc/project/archive/batches/<NNNN> \
     --handoff-dir /srv/usnm-boinc/project/handoff \
     --results /srv/usnm-boinc/project/usnmocr/results
   # then the same with --apply --confirm-controller-paused
   ```

5. Run `db` in `usnm-boinc-server` with a 0600 mysql defaults file for a user that can delete from `workunit` and `result` (remove it afterwards); the bridge receipt must name the batch's manifest. In 500-workunit transactions it locks (`SELECT ... FOR UPDATE`), exports to `db/chunk-<NNNN>-attempt-<N>/` and deletes only workunits assimilated (2) with inputs deleted (2) whose results are over (5) with outputs deleted (2); the rest are `deferred` to `db_purge` and still count toward the workunit cap. A stop before `COMMIT` rolls the chunk back and the resume exports it again; after `COMMIT` the export counts as deleted.

   Deferred rows can be retried later, once `file_deleter` has finished with them and before `db_purge` removes them. Rerun with `--apply --confirm-controller-paused --recheck-deferred`: it needs the batch's complete `receipts/db.json` and its `db-plan.json`, looks only at the rows the receipt records as deferred, checks each again under its lock, and exports and deletes those now finished into a new `db/chunk-<NNNN>-attempt-<N>/`. Rows the receipt already records as deleted are never planned again, and the step's final check that every archived row is gone still runs. The receipt is rewritten with the new totals and a `rechecks` entry only when something changed, so a second run with nothing new leaves every file as it was. Run it as often as needed until `deferred` is 0 in the receipt. The plain dry run shows how many rows are ready now.

   ```sh
   podman exec usnm-boinc-server python3 /project/archive/archive_history.py db \
     --batch-dir /project/archive/batches/<NNNN> \
     --mysql-defaults-file <defaults file> --database <DB_NAME from the server's settings>
   # then the same with --apply --confirm-controller-paused
   ```

6. Repeat until well under the cap, start the timers again, and watch a tick end without `dispatch inventory limit/consistency failure`.

The archive is the only copy; back it up with the controller state.

#### Spool lookup (#2008)

`spool_candidates` in `boinc/images/server/batch-inventory.py` no longer walks the results tree. Other apps' results (mostly `usnm_quality`) made `spool_entries` reach 85,412 of 100,000 in prod and the walk slow, while the controller needs only its own jobs' outputs. It now lists the entries of the results directory (the batch directories the assimilator writes, `results/<batch>/`), then makes one `lstat` for each output name of each journalled job and bundle in `results/` and in each batch directory: `usnm_<id>__file_{result.json,text.txt,layout.xml}`, `_error` and `_no_output_files`, and the `usnm_ocrb_<bundle>` names (`results.json`, `texts`, `layouts`). The batch directories themselves are never listed, so the cost follows the journals, not the tree. Symlinks are neither followed nor returned, and the checks on what it finds (complete or terminal outputs, one spool per job, nothing outside `results/`) are unchanged.

- `spool_entries` now counts the entries of `results/` and the job output files found. It is typically a few hundred, not the size of the tree. `spool_entries_limit` is the spool cap: 100,000 unless `USNM_MAX_SPOOL_ENTRIES` in `bridge.env` sets another value from 1 to 1,000,000 (#1864; a value outside that range fails the inventory, and the step runner reads `bridge.env` on each run, so a change needs no restart). `warn_near_cap` in `batch_scheduler.py` and the feed-health alert read both as before.
- The inventory still fails closed with "inventory spool limit reached" above that many such entries, above `MAX_SPOOL_DIRS` (1,000) directories, or when directories times output names would pass `MAX_LOOKUPS` (5,000,000, about 100 directories for 10,000 journals; times `USNM_MAX_JOURNALS` / 10,000, rounded down, when that is larger).
- A spool deeper than `results/<batch>/` is not found. The bridge's `HANDOFF_SPOOL` check accepts any path under `results/`, but the assimilator writes one level.
- `archive_history.py bridge` still walks the whole results tree once per run, as a dry run and an apply, to find a batch's outputs.

The change is in the server image: roll it by the [release pipeline](onprem.md#reviewed-resumable-release-pipeline-551), and not while an archive run has the plans paused. An older image keeps the full walk and its counts.

#### Nightly archive report (#2008)

`boinc/scripts/onprem/usnm-boinc-archive-report.timer` runs `archive-report.sh` on the controller host at 05:10 UTC every day. It is a dry run and a report only: it runs `archive_history.py dispatch` without `--apply` for one batch of `--pages 1000` (`--min-age-hours 24`), which takes no lock, pauses nothing and writes nothing but `/var/lib/usnm-archive-report/latest.json`. The maintainer approves each live run (above), so nothing applies by timer. The run ends one of three ways:

- **Skipped** (exit 0, `"ready": false`) when `pages.eligible` is 0 or a batch is planned already and waiting for its steps.
- **Failed** (exit 1, `boinc_archive_report_failure`) on any failed check: the dry run exits non-zero or prints no result, the journals and state disagree (`outstanding_pages.error`), the batch would leave pages needing work again (`outstanding_pages.unchanged`), the batch is larger than `--pages`, the archive dataset is not mounted or lacks the space the apply needs. The tool's own checks decide; the script adds none of its own that weaken them.
- **Ready** (exit 0, `"ready": true`) with the batch's pages and bytes, the journal counts before and after, and the command to approve.

`controller/install.sh` copies the two unit files; enabling the timer (`systemctl enable --now usnm-boinc-archive-report.timer`) is a separate step.

#### Archive held pages (#835)

`dispatch --include-held` also archives held jobs (`reserved` with `held`) whose chain ends in the held job, in the current plan, with a message sha256 on the claim and both `dispatch/quarantine/<job>/` and `spool/<job>/` present. The manifest marks them `"held": true`; they leave an `archived_held` entry, don't lower `published`, and keep their queue message hidden on redelivery (a different message stops the tick). Ticks report `scope_held_archived` and warn at 80% of `MAX_ARCHIVED_HELD` (200,000). One hour is enough age:

```sh
python3 /root/usnm-archive/archive_history.py dispatch --include-held --min-age-hours 1 \
  --config /etc/usnm/boinc-priority-controller.json \
  --state-dir /var/lib/usnm-priority-controller \
  --archive-dir /srv/usnm-archive
```

`usnm-boinc-held-archive.timer` on the controller host runs this every hour, at a fixed offset after :30 UTC (#2131). Every 4 hours was too slow: on 23 Nov 2026 each run cleared about as many journals as a 500-page refill cap added between runs, the count stayed at the 10,000 journal cap for ten hours and most ticks failed at `handoff/read-journals`. The unit file carries the main plan's flags (`--skip-if-busy --pages 1000 --max-batches 10 --gap-mins 10 --max-pause-mins 10 --max-minutes 55 --lock-wait-mins 30`, explained below), so a run stays inside its hour and pauses `main` for about 10 minutes a batch. A run that is still going when the next one is due delays it; systemd doesn't start a second copy ([`held-archive.sh`](../../../boinc/scripts/onprem/held-archive.sh), unit files in `boinc/scripts/onprem/`):

1. Stop the live plan's timer (`usnm-boinc-priority-controller@main.timer`) and wait for its tick (exit if it was already stopped), then take the tick lock, so no other plan ticks until the run ends; other plans skip their ticks meanwhile.
2. Bridge any batch with a dispatch receipt but no `receipts/bridge.json`.
3. Apply up to 10 batches (`--include-held --min-age-hours 1`, at most `--pages 1000` each) into `/srv/usnm-archive`, each bridged via `usnm-boinc-step --target archive --step bridge --var ARCHIVE_BATCH=<NNNN>`.
4. Restart the live plan's timer and a tick, however it ended.

**Ticks between batches (#2012).** One run holds the pause, the tick lock and the archive lock from its first batch to its last, and a plan other than `main` skips every tick meanwhile. On 15 Nov 2026 `usnm-boinc-held-archive-native-feed-4.service` ran 5:30 to 6:40 PM ET (the tick it waited for ran until 6:06 PM, then dispatch, the hand-off step and the bridge took 34 minutes for 856 pages) and native-feed-4 made no workunits; host 13 (24 CPUs) drained its 30 minutes of buffered work and then backed off for about 90 minutes. The exclusive section is needed only while a batch is dispatched and bridged: `dispatch` takes the controller's blob lease and needs the plan's timer stopped (`--confirm-controller-paused`), the bridge removes the batch's journals and results under the BOINC host's step locks, and a tick lists every plan's journals. Nothing needs the controller held between two batches. `held-archive.sh --gap-mins N` (default 0, off, as before) does so in `gap`: after a batch another follows, it releases the archive lock and the tick lock, starts the timer and a tick, waits up to N minutes for that tick to end (not at all if none starts within a minute, `USNM_HELD_ARCHIVE_TICK_START_SECS`), takes the archive lock back and runs `pause_controller` again (stop the timer, wait for a running tick, take the tick lock) before the next dispatch. Each batch runs in the same full pause with the same checks. The run lock, `/run/usnm-boinc-held-archive.lock.run`, is held throughout, so two archives still never overlap. `--max-minutes N` (default 0, no limit) is a budget for the whole run: `over_budget` starts no further batch once the run is N minutes old or what is left cannot cover the longest batch so far (`--batch-mins N`, default 10, until one has run), and `wait_mins` and `gap_mins` cap each wait (the controller's tick, the tick lock, the gap) to what is left. The first batch is held to the same test (16 Nov 2026: 5:30 to 7:50 AM ET under `--max-minutes 90`, because the budget was read only between batches). The bridge step's `--wait-mins` is not reduced: `onprem-step.sh` also uses it as the step's execution allowance, and its own step-lock wait is at most `USNM_BOINC_STEP_LOCK_WAIT_SECS`. A wait that runs out fails the run, which resumes next time, except in the gap: when the budget is spent there (the gap's tick can fill what is left), `gap` sets `BUDGET_ENDED` and returns without pausing again, and the run ends well with the controller running and `"budget_ended": true` on its `boinc_held_archive` line (the closing dry run needs the pause, so it is skipped). A batch under way is never cut short. Use both with a small `--pages`, so a batch holds the pause for about 10 minutes, and size `--max-batches` to the backlog (native-feed-4 adds 65 to 100 pages an hour). A drop-in on `usnm-boinc-held-archive-native-feed-4.service` (host-local, with the unit) is the place for it:

```sh
# /etc/systemd/system/usnm-boinc-held-archive-native-feed-4.service.d/gap.conf
[Service]
ExecStart=
ExecStart=/usr/bin/bash -c 'args=(); for d in /var/lib/usnm-priority-controller /var/lib/usnm-priority-controller.*; do [ "$$d" != /var/lib/usnm-priority-controller.native-feed-4 ] && [ -f "$$d/state.json" ] && args+=(--check-state-dir "$$d"); done; exec /usr/bin/bash /opt/usnm/boinc/scripts/onprem/held-archive.sh --config /etc/usnm/boinc-priority-controller.native-feed-4.json --state-dir /var/lib/usnm-priority-controller.native-feed-4 --pages 250 --max-batches 6 --gap-mins 20 --max-minutes 90 "$${args[@]}"'
```

**Bounding the pause (#2156).** A gap ticks the controller only between batches; a batch itself, dispatch and bridge, runs in the full pause, with `main`'s timer stopped. On 26 Nov 2026 the main plan's run took 1,000-page batches (about 30 to 40 minutes each), so `main` collected and refilled nothing for most of each hour: BOINC had none of its work unsent while 1,168 of main's results waited to be collected, and those uncollected results kept main's pending count above its low watermark. `held-archive.sh --max-pause-mins N` (default 0, off; needs `--gap-mins`) sizes each batch to the pause instead of a fixed `--pages`: the next batch asks for the last one's pages times N minutes over the seconds it took, at most `--pages`, at most twice the last batch's and at least 25. A run's first batch takes the size the previous run settled on, kept in `<archive dir>/held-archive.pages` (100 when there is none), and each batch logs `boinc_held_archive_batch_size` (`pages`, `seconds`, `next_pages`). A batch that overruns N is finished, never cut short; the next one is smaller. The pages archived per hour stay about the same, in more and shorter batches, with a `main` tick in each gap. The main plan's unit file runs it this way since #2131; a drop-in of this shape changes it for one host:

```sh
# /etc/systemd/system/usnm-boinc-held-archive.service.d/zz-cadence-<date>.conf
[Service]
ExecStart=
ExecStart=/usr/bin/bash /opt/usnm/boinc/scripts/onprem/held-archive.sh --skip-if-busy --pages 1000 --max-batches 10 --gap-mins 10 --max-pause-mins 10 --max-minutes 55 --lock-wait-mins 30
```

**Nothing to archive (#2131).** A run used to find out that it had no work only inside the pause. On 24 Nov 2026 three native plans' runs each held it for most of an hour (one from 1:31 to 2:15 AM ET) and archived nothing, and the other native plans skipped their ticks meanwhile. `held-archive.sh --skip-if-idle` (default off) asks first: with only the run lock held, and the controller still ticking, it runs the dispatch step's dry run, the read-only one `archive-report.sh` runs daily. While it reads, the run counts as queued, so no plan's tick skips for it. If no batch waits for its bridge step and the dry run reports 0 eligible pages, no planned batch to resume, and journals and state that agree (`outstanding_pages` unchanged, with no error, which is what `dispatch --apply` requires), the run logs `boinc_held_archive` with `"skipped": "nothing to archive"` and exits 0 without stopping a timer or taking the archive lock. It also names its systemd invocation in `/run/usnm-boinc-held-archive.lock.no-pause.d`, and the monitoring collector leaves such a run out of `archive_runs`, as it does a run that is still queued, so a dry run that took a minute or more is not counted as a pause and does not hold back `usnm_ocr_no_work`. Markers over a day old are removed by the next idle run. In every other case it goes on as without the flag, including a dry run that fails, prints no result or takes over 10 minutes (it logs a warning). A dry run beside a running tick can read the state and the journals a moment apart, which is why only "nothing" is trusted and a batch is still planned inside the pause. A run that does have work pays for one more dry run before it pauses. Add the flag to a plan's archive drop-in; the repo's unit file for `main` does not set it.

**Waiting for the locks (#2052).** Every archive unit (the main plan's and each native plan's) shares `/run/usnm-boinc-held-archive.lock.run` and `/run/usnm-boinc-held-archive.lock`, so one that starts while another runs used to fail with "another held-page archive is running" and lose its slot (the main plan's 7:30 PM ET run on 18 Nov 2026, while native-feed-4's ran; `dispatch_journals` then sat near 90% of its cap). `held-archive.sh --lock-wait-mins N` (default 30, 0 fails at once) makes `take_lock` wait for them instead: it logs `boinc_held_archive_lock_wait` (`"waiting": true`, then `"waiting": false` with `waited_seconds` once it has them) and fails with the old message only when N minutes pass. `--max-minutes` counts from the moment the locks are held, so a run that queued keeps its whole budget. Nothing is paused or stopped while it waits. On a busy host give the units that run longest a larger N than the default.

**Staggered slots (#2052).** The units' timers fired at the same :30, so the later ones queued on the locks and hit `--lock-wait-mins 90`, failing exactly 90 minutes after they started (about half the runs). `usnm-boinc-held-archive.timer` now sets `RandomizedDelaySec` (90 minutes then; 55 minutes since the hourly cadence of #2131, so a slot stays inside its hour) with `FixedRandomDelay=true`: the delay is a fixed offset derived from the timer unit's name, so each plan's timer (give every per-plan timer a drop-in with the same two lines) keeps its own slot in the cycle, the same one every time. The offsets are hashes, not reservations, so two can land close together; add `--skip-if-busy` to the units' `ExecStart`. A run that finds another archive holding the run lock then logs `boinc_held_archive_busy` ("busy, next slot") and exits 0 at once. A plan skips at most one slot in a row: the skip leaves `held-archive.skipped` in its `--state-dir`, and its next run waits for the lock (up to `--lock-wait-mins`) as it would without the flag, removing the marker once it holds the lock. So a plan whose slot keeps landing inside a longer plan's run still archives every other cycle and can't be starved while each run exits 0. Only archives hold `.run`, so that is never a tick problem: a tick that holds the archive lock past `--lock-wait-mins` still fails the run. `--archive-runs` (`feed_collect.py`) reports a run once, so two units that show the same start and end no longer give two identical `[start, null]` entries. Deploy: copy the timer and `held-archive.sh` into place, add the drop-ins and `--skip-if-busy`, `systemctl daemon-reload`, then restart each `usnm-boinc-held-archive*.timer`; `systemctl list-timers 'usnm-boinc-held-archive*'` shows the offsets.

**Waiting for the BOINC host's locks before the pause (#2118).** The bridge step on the BOINC host takes that host's step lock, which a Qwen ship or a quality collect holds for minutes, and `archive_history.py bridge` waits for it for up to 30 minutes. That wait used to sit inside the pause: on 23 Nov 2026 the main plan's timer was off from 01:48 UTC until the run was stopped at 02:07. `held-archive.sh --bridge-lock-wait-mins N` (default 0, off; at most 30) moves it out. Before the run pauses a ticking controller, at its start and after each `--gap-mins` gap, it asks the BOINC host to wait until the bridge step's locks are free (`usnm-boinc-step --target archive --step lock-wait`, which runs the installed tool's `bridge-locks` step), for up to 30 minutes or what is left of `--wait-mins` and `--max-minutes`. Whole minutes are asked for; with less than a minute left the host tries the locks once without waiting, so the wait never runs past the budget. A run that queued behind another archive has used none of its budget yet, so the queue's time does not shorten the wait. If the wait uses the budget up, the run ends well with the controller left running and nothing paused. The controller keeps ticking meanwhile, the run counts as queued at its start so other plans don't skip for it, and the time counts toward `--max-minutes` but not toward `--lock-wait-mins`. Each bridge step under the pause then waits at most `N` minutes (`--var ARCHIVE_LOCK_WAIT_MINS=N`). The locks are free only at the moment the host answers, and a batch's dispatch runs between that and its bridge step, so a ship can still take the step lock first: `N` is the most the pause then waits. A bridge step refused after `N` minutes fails the run like any failed bridge; the controller starts again and the next run bridges that batch first, right after its own wait outside the pause. If the locks stay held for the whole wait outside the pause, the run fails with nothing paused. The same happens when the BOINC host's step script or installed archive tool does not know the step, so the unit file in the repo does not set the option: update the BOINC host's step script and `archive_history.py` first, then the controller's checkout, then add the option to the archive units with a drop-in. A small `N` trades a longer pause for a failed run when a ship overlaps a bridge step, and a failed run delays that plan's archive by a slot. The tests drive a stand-in for the BOINC host, so the step over the real connection, and a unit stopped while it waits, have not been run yet. Before the drop-in, run the step by hand from the controller with the locks free (`--target archive --step lock-wait --var ARCHIVE_LOCK_WAIT_MINS=1 --wait-mins 2`, exit 0), then read the first runs' `boinc_held_archive_bridge_lock_wait` lines and pause lengths.

**Tick before each batch (#2012).** Even with gaps, a batch of 100 to 250 pages held the pause for 18 to 25 minutes on 16 Nov 2026, long enough to drain a host (host 13, 24 CPUs, 196 native results an hour) that was only at its canary buffer. `--pre-batch-tick` (default off) makes the run refill the cohort first: before each batch takes the pause it runs one tick of the plan's controller unit, `systemctl start "$UNIT.service"`, the command the plan's timer runs, and waits for it to end (at most `--wait-mins`). In `held-archive.sh`, `tick_before_batch` does this before the first batch (and before a later one when there is no `--gap-mins`): it lets the archive lock and the tick lock go, sets the `.gap` file so the tick does not skip, calls `pre_batch_tick`, takes the locks back and runs `pause_controller`. With `--gap-mins`, the tick `gap` starts is the one before the batch when it ends within the gap; `gap` calls `pre_batch_tick` only if none was seen or it is still running (a second start would add a whole extra run). A tick that fails is logged as a `boinc_held_archive_pre_batch_tick` line with `"ok": false` (the gap's own tick too, with `"gap_tick": true`) and the batch goes on. A tick still running when the wait ends (`wait_secs`: `--wait-mins`, or what is left of `--max-minutes`; a tick queued behind another plan's on the tick lock counts) fails the run with `"timed_out": true`: the unit has no start timeout, so waiting on in `pause_controller` would only grant it another allowance, and the exit trap starts the timer again at once without killing the tick. The pause, the dispatch checks and `--check-state-dir` are unchanged. Add the flag to the drop-in's `held-archive.sh` command line, and size `--max-minutes` for the extra tick time.

The other plans still skip while a batch runs (the lock is held), and `main`'s own run is unchanged unless it is given the flags too.

Without `--check-state-dir`, `held-archive.sh` checks every sibling `<state dir>.*` that holds a `state.json` (the drain plans), so it never archives a page another plan claimed (#1713). No db step (#1587). It logs one `boinc_held_archive` line (`journalctl -u usnm-boinc-held-archive`), and feed health watches it (`--maintenance-unit usnm-boinc-held-archive.service`; failures as `controller_tick`, #1441; no missed-tick alarm until 15 minutes after). With `--archive-runs` on the controller source, `usnm_ocr_no_work` stays pending while any archive unit runs and for an hour after, within the bounds in [boundaries-and-monitoring.md](boundaries-and-monitoring.md) ("Held-page archive runs"). Keep the BOINC host's `archive_history.py` in step. A failure fails the unit. 1,000 pages take about 15 minutes, with no refill meanwhile; pause with `systemctl stop usnm-boinc-held-archive.timer`, and a run stopped half way resumes on the next one.

A plan that follows another on the same worker exports the same job id for a page, and the BOINC row of an archived job stays. Give the live plan `--check-state-dir <dir>` (repeatable) for each draining plan with the same worker: a page one of them archived as held (`archived_held`) is then kept hidden as if this plan had archived it, and a reserved job of this plan with that job id is settled as held instead of stopping the tick with `SQL/journal mismatch` (11 November 2026). Ticks report these as `scope_held_elsewhere`. Such a job's own journal stays at `dispatch/jobs/<id>/record.json`, the path the archived one came from, so `restore-held` refuses that page until the duplicate journal and its claim are given back (`archive_history.py reconcile` on the plan once it drains).

To publish held pages after calibration, restore them with the controller paused (`blobs/write` only):

```sh
python3 /root/usnm-archive/archive_history.py restore-held --batch <NNNN> \
  --config /etc/usnm/boinc-priority-controller.json \
  --state-dir /var/lib/usnm-priority-controller \
  --archive-dir /srv/usnm-archive
# then the same with --apply --confirm-controller-paused; --page <page> restores one page
```

It verifies sha256, uploads with `If-None-Match: *` and the archived Content-MD5 (journal last), refuses if `MAX_JOBS` would be passed (`claims_after`, `journals_after`, `fits`), restores state entries and writes `receipts/restore-held-<time>.json`. Then collect with hand-off `collect` and `JOB_IDS`.

#### Hand-off retention: held bundle scans

`submit-bundle` keeps a second copy of each OCR bundle's scans, `$HANDOFF_DIR/bundles/<id>/pages`, beside the bundle's manifest `ocr_bundle.json`, and puts the same bytes into the download tree. Nothing reads the held `pages` after `create_work`: `spool-out` splits an assimilated result with `ocr_bundle.json`, and `reconcile` asks BOINC about the workunit. `archive_history.py bridge` moves the page journals and the spool outputs but never touched `bundles/`, so the copies piled up on the BOINC host's root disk, 20 to 45 MB a bundle (about 27 GB after three days of OCR, 11 November 2026).

`boinc/scripts/onprem/handoff-retention/` frees them: `usnm-handoff-retention.timer` runs `handoff_retention.py prune-bundles` hourly in the BOINC host's CT. It deletes a bundle's `pages` only when it is at least two hours old, no page journal names the bundle in a stage before `submitted` (a bundle no journal names, because the archive moved them, qualifies), and every scan in it has another copy (rule of 8 November 2026: no scan is deleted). The BOINC host can't see `/tank/ocr` and must not read it, and the scan server doesn't serve it, so `scan_confirm.py` runs on the storage host (`usnm-scan-confirm.timer`, as the scans' owner, every 6 hours): for each row of `index-full.jsonl` it checks that `keep/` or `buffer/` of `/tank/ocr/scans`, or `/cold/ocr-scans`, holds the file at the indexed size with a sidecar naming the indexed sha256, and writes the confirmed sha256 values (hashes only) to `scan-confirmed/confirmed-sha256.txt` in the `handoff-scans` share, which the BOINC host mounts. `prune-bundles` cuts `pages` by `ocr_bundle.json`, requires each slice's sha256 to match the manifest and be on that list, and otherwise keeps the file and journals the bundle once as `kept: no other copy` (or `kept:` and the reason, such as no readable manifest). A list that is missing, torn or more than 24 hours old stops the run before anything is deleted. It keeps `ocr_bundle.json`, every page journal under `jobs/` (never deleted, only archived) and every scan. It journals each file before and after its unlink in `/var/lib/usnm-handoff-retention/journal.jsonl`, is bounded by `--max-bundles` and `--max-bytes`, and stops before deleting anything if a journal is unreadable. Dry run it with `/opt/usnm-handoff-retention/handoff-retention.sh --what-if`; the summary line shows the bundles and GiB it would free and why it kept the rest. `install.sh [--enable]` puts the code and units in the CT.
