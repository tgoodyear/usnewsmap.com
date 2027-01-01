# BOINC host locking: design for concurrent plans and batches

Status: design only, 29 Nov 2026. No code or production change goes with this document.

See also [controller-workers-design.md](controller-workers-design.md) (24 Dec 2026), which splits the tick into workers and moves the reservation ledger (L1) to PostgreSQL.

The aim is about three times the pages an hour of the hand-off pipeline (claim, export, submit, collect, archive) without loosening any guarantee it gives today. Those guarantees are:

- A job is never submitted twice.
- A journal is never lost.
- An uncertain submission is always reconciled before anything else touches its job.

## 1. Where the time goes today

Measured from the controller host's journals and the BOINC host's `usnm-boinc-step` container logs, 28 Nov 18:00 to 29 Nov 18:00 UTC.

The main plan (`queue-feed-13`) published 8,170 pages in that window, about 340 an hour, in 43 full ticks. That figure includes the hours its timer was stopped for the held archive.

**Controller phase time**, summed over every plan:

| Phase     | Runs  | Total  | Median | p90    | Max     |
| --------- | ----- | ------ | ------ | ------ | ------- |
| push      | 97    | 3.00 h | 93 s   | 243 s  | 345 s   |
| inventory | 1,294 | 2.72 h | 4.3 s  | 14.5 s | 111 s   |
| export    | 92    | 2.65 h | 99 s   | 163 s  | 254 s   |
| collect   | 519   | 2.64 h | 0 s    | 0 s    | 1,101 s |
| claim     | 44    | 1.49 h | 91 s   | 263 s  | 345 s   |
| submit    | 41    | 1.08 h | 72 s   | 143 s  | 340 s   |
| journals  | 1,374 | 0.83 h | 1.4 s  | 4.1 s  | 30 s    |

The main plan's step containers on the BOINC host ran for:

| Step          | Runs | Total  | Median | p90   |
| ------------- | ---- | ------ | ------ | ----- |
| export        | 169  | 2.87 h | 69 s   | 109 s |
| collect       | 103  | 2.80 h | 75 s   | 209 s |
| claim         | 128  | 1.68 h | 39 s   | 64 s  |
| submit-remote | 97   | 0.88 h | 29 s   | 61 s  |
| spool-out     | 101  | 0.32 h | 7 s    | 32 s  |

These times count from a container's first log line to its last, so they leave out podman start-up and the lock wait.

Three things follow:

- **One plan's tick is serial, so a single plan has a ceiling.** Its phases run one after another, and every phase pays an ssh, podman and start-up cost of 15–20 s. #2236 and #2237 cut the claim and export costs. Even so, a plan that ticked without a break would top out near 1,600 pages an hour at about 2.2 s a page. That figure is an estimate built from the per-page costs above.
- **More pages an hour needs plans that run side by side (section 3, L3).** The locks below are what stop that today.
- **The held archive pauses the main plan.** Its dispatch (about 0.3 s a page) and its bridge (about 0.6 s a page) both run with the controller paused. At 4,500 pages an hour, the archive alone would need more than the hour.

## 2. Inventory of the locks and what they protect

### Locks on the BOINC host (`/run`)

**`usnm-boinc-step.lock`**, always exclusive. It is taken by:

- `onprem-step.sh` for every `bridge:*` step except `quality-stage`, `qwen-models`, `spool-out` and `batch-inventory`. That covers `submit-remote`, `gold-onboard`, `gold-promote`, `native-spot`, `container-spot` and `register-apps`.
- The quality feed: `quality-ship.sh`, `qwen_shipment.py`, `qwen_feed.py`, `quality_results*.py` and `qe_loc_server.sh`.
- `usnm-qwen-cohort-auto.service`, `onprem_artifacts.py` and `onprem_acceptance.py`.
- The archive bridge (`archive_history.py bridge`).

| What it actually protects                                                                                                             | Where                                                                                     |
| ------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| The bridge job records (`Stage::Submitting` / `Submitted`, the write-ahead state of each submission)                                  | `<handoff root>/jobs/<id>/record.json`, written by `submit.rs`                            |
| Staged inputs in the project download tree                                                                                            | Per-job file names via `dir_hier_path`, written atomically by `atomic_download`           |
| Workunit and result rows                                                                                                              | MySQL, through `create_work`. Workunit names are unique per job (`record.job.workunit()`) |
| **The room check:** count pending work against the cohort high watermark and the global hard cap (4,096), then create up to that room | Qwen shipments, submit, gold and spot replays                                             |
| App versions, templates and signed builds                                                                                             | `register-apps`, `gold-promote`, app releases. Every submit reads them                    |
| Quality-feed state                                                                                                                    | Its own files. Some of it also has a lock of its own                                      |

Hold times: Qwen ships and quality collects hold it for 5–17 minutes (from the scheduler's own comments). A main-plan submit holds it for 29 s at the median and 61 s at p90. A held-archive bridge holds it for 5–15 minutes.

**`usnm-boinc-handoff.lock`**, which goes through a writer-preference gate (`.gate`):

- Taken **shared**, together with an exclusive per-plan `usnm-boinc-handoff.plan-<plan>.lock`, by every `handoff:*` step of a scoped plan (`--plan-scope`) and by `bridge:spool-out` and `bridge:batch-inventory`.
- Taken **exclusive** by `handoff:renew`, `handoff:write-held-pages`, unscoped hand-off steps and the archive bridge.

| What it protects                     | Where                                                                                                                                |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| Hand-off dispatch journals           | `dispatch/jobs/<id>/…`: the record, `accepted/`, deadline-retry. A plan writes only its own jobs, under the controller lease's fence |
| Claim files                          | `claims/<doc>.json`. Renew and release rewrite them across plans                                                                     |
| Held-pages lists                     | One per plan, plus the archive's `archived_held`                                                                                     |
| The bridge results spool and bundles | Spool-out moves them into the hand-off. The archive bridge drains them                                                               |

Hold times: export is 69 s at the median, collect 75 s (p90 209 s), claim 39 s. These are shared holds, so the plans' hand-off steps already overlap one another.

**`usnm-boinc-stage.lock`** is used by `bridge:quality-stage` only.

**`usnm-boinc-models.lock`** is used by `bridge:qwen-models` only, the check of the shared model files that a native `qwen-submit` runs before it takes the step lock. It keeps two checks from reading the same files at once. A submission that cannot get it within its lock wait is refused, as by a busy step lock, and does not check the files under the step lock instead. Nothing depends on it for safety. `qwen submit --models-only` itself also waits for `.qwen-models.lock` in the BOINC project, because the quality feed's `qwen_submit.py --phase prepare` runs it directly, without `onprem-step.sh`.

### Locks on the controller host

**The admission lock** (`Admission`, #1836):

- **Who holds it:** one plan at a time, from the start of its claim through its export, submit, gold and spot replays. In practice that is minutes per tick.
- **What it protects:** two room checks made against a fresh inventory. No page is exported by two plans, and no two plans each fill the same room under the global cap.

**This is the lock that keeps two plans from claiming, exporting or submitting at the same time,** whatever the host locks allow. The main plan has priority on it.

**Per-plan controller leases** (`handoff_lock.py`) are fenced records with a TTL. They already let plans run side by side and are not a bottleneck.

**The held archive's locks:** `/run/usnm-boinc-held-archive.lock` and its `.gap` and `.run` files. The archive also stops the plan's timer.

### Why the obvious overlap fails

#2238 tried to run the archive bridge while the plans tick. The bridge takes both host locks exclusively, and every tick step needs one of them, so each tick's host steps either fail on the host's short lock wait or stall for the whole bridge. #2238 is now a draft and is not to be deployed.

## 3. Proposed locking

The rule: **lock the resource a step changes, for as long as it changes it, and no longer.** Every step that changes a job's state keeps a per-job write-ahead record, so a crash is recovered by reconciling that record, never by holding a lock for longer.

### L1. Admission becomes a short reservation

Replace the admission lock's minutes-long hold with a **reservation ledger** on the controller host: `scheduler/reservations.json`, written atomically under a short flock. A reservation carries its plan, its lease generation and three amounts:

- **Pages**, for claim.
- **Journal slots**, for export, counted against the soft cap and the 10,000 cap.
- **Workunit room**, for submit, gold, spot replays and Qwen shipments, counted against the cohort watermark and the global hard cap.

In one critical section of well under a second, a plan reads the latest inventory and journal count, subtracts every live charge, and writes its own reservation. It then claims, exports and submits with no lock held.

**Charges move; they do not vanish.** A slot or room unit stays charged to the reservation until the count that sees it has taken it over:

- **Journal slots** move to the live journal count once the export that wrote the journals has finished. On recovery, an export without a receipt keeps its whole charge until the hand-off is read again.
- **Workunit room** stays charged after `Submitted`, and while a record is `Submitting` (uncertain), until an inventory taken after the submit counts that workunit. Only then is it released.

**An expired reservation is not freed by its TTL alone.** Before its charge is reclaimed:

1. Its owner's lease is fenced (the existing generation check), so a late write is refused.
2. The owner's running steps are drained. An ssh step whose fence has expired still finishes its `create_work`, so this waits for the step's own timeout.
3. The owner's `Submitting` records are reconciled. The inventory step does this an hour after their last write for those whose workunit exists, and leaves the others to a person ([A submit that stopped part way](batch-scheduler.md#a-submit-that-stopped-part-way-1698)).

Until all three are done, the reservation stays charged in full.

**Prerequisites for page ownership, missing today.** Admission is what keeps two plans from exporting one page today. The pieces that would take its place do not exist yet:

- Claim upload uses an overwriting `handoff put` (`handoff-job.sh`).
- `Claim` (`claim.rs`) has no owner field.
- A queue lease excludes other readers of one message, but not a second message for the same page.

So, before admission can be dropped (stage 2), these must land:

- **A per-page ownership file**, `owners/<doc>.json`. It is created with an exclusive create, and carries the plan, its lease generation and the claim's message sha256. A plan that loses the create drops its claim of that page and releases the message.
- **Owner and fence checks in export.** Export refuses a page unless the ownership file names this plan and generation, and the generation is still current.
- **Reclaiming ownership.** An ownership file whose plan's lease has expired and been reconciled (as above) may be taken over by another plan. That is a compare-and-replace under the page's claim shard lock (L3), never a blind overwrite.

### L2. Split `usnm-boinc-step.lock` and the state-directory lock by resource

**Two locks serialize the bridge today:**

- `/run/usnm-boinc-step.lock`.
- **The bridge state directory's own `.lock`.** `Lock::take` (`lib.rs`) takes it exclusive and nonblocking, and it is taken by submit (`submit.rs`), bundle submit (`bundle/submit.rs`), the hand-off pull (`handoff.rs`) and the archive bridge.

Splitting only the first would let concurrent steps start, then fail on the second. Both are replaced together.

| New lock                                                      | Mode                                                                                                                                       | Taken by                                                          |
| ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- |
| `project-config` (read/write)                                 | Shared by `submit-remote`, the spot replays and Qwen create. Exclusive by `register-apps`, `gold-promote`, app releases and feeder refresh | Every step that reads or changes app versions or templates        |
| `state` (read/write), replacing `<state dir>/.lock`           | Shared by every per-job writer. Exclusive only for whole-directory work: migrations and repairs                                            | The state directory as a whole                                    |
| `job/<shard>` (256 shards by job id hash), exclusive          | `submit-remote` and bundle submit per job, `spool-out` per job, the hand-off pull per job, the archive bridge per job                      | The bridge job record and staged inputs of the jobs in that shard |
| `bundle/<id>`, exclusive                                      | Collect and spool-out of a bundle, archive drain of a bundle                                                                               | A bundle's results and spool                                      |
| `mysql-writers`, a counting semaphore of N slots (start at 3) | Each `create_work` batch                                                                                                                   | Not correctness: a bound on MySQL load                            |

Ordering: `project-config`, then `state`, then `job/<shard>` in ascending order, then `bundle/<id>`. A step never waits for an earlier lock in this order while it holds a later one. This order rules out deadlock.

**Mixed versions (stage 3).** A new-style step takes the old global locks shared:

- `/run/usnm-boinc-step.lock` with `flock -s`.
- The state directory's `.lock` with a shared `flock`, in place of `try_lock`.

It then takes the new locks. An old-style step still takes both exclusively, so it never overlaps a new one. New-style steps overlap only each other. The switch back is the same setting.

The quality feed keeps its own internal locks. It takes `project-config` shared, plus an L1 reservation, in place of the global step lock.

### L3. Hand-off locks

- Keep the shared hand-off lock for scoped steps.
- **Claim files get shard locks**, `claim/<shard>`, by doc id. **Every** claim mutator holds the page's shard lock across both its queue operation (receive, update or delete) and the claim-file update. That covers claim upload, renew, `finish`, release and dead-letter.
  - The file update is a compare-and-replace on the message sha256 and the stage the mutator read.
  - So renew cannot overwrite a terminal marker, and claim upload cannot replace a renewed receipt.
  - With that in place, `renew` no longer needs the exclusive hand-off lock.
- `write-held-pages` writes one file per plan, atomically (write and rename). Its readers already tolerate a whole-file swap. It then needs only its own plan's lock.
- The exclusive hand-off lock remains only for maintenance and migrations.
- **The per-plan lock stays exclusive for a plan's whole step.** It also protects the plan's state, report and summary writes. So **one plan's steps stay serial.** Concurrency comes from running more plans, for example the main queue split into partitions, not from overlapping one plan's batches. A narrower per-plan design is out of scope here.

### What can now overlap, and why it is safe

| Running together                           | Why it is safe                                                                                                                                                                                                                                                                                                                                           |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Export for batches of **different plans**  | Disjoint pages: each page's ownership file names one plan, and export checks it and the plan's fence. Disjoint jobs: each job belongs to one page. Journal slots come from separate reservations. They share nothing locked except the shared hand-off lock                                                                                              |
| Submit for batches of different plans      | Each job takes its `job/<shard>` lock under a shared `state` lock. The write-ahead `Submitting` record is saved before `create_work`. Workunit names are unique in MySQL, so a second `create_work` for the same job fails instead of creating a duplicate. Room comes from separate reservations, and stays charged until inventory counts the workunit |
| Collect for one plan while another submits | Collect reads `accepted/` results and writes hand-off `accepted/` stamps for its own jobs. Submit writes other jobs' records. Shared bundles are guarded by `bundle/<id>`                                                                                                                                                                                |
| Two plans' ticks                           | Each has its own lease, its own per-plan hand-off lock and its own reservation, instead of the admission hold. Inventory is a read                                                                                                                                                                                                                       |
| Archive bridge and any tick                | The bridge takes one job's or bundle's locks at a time (section 4). Dispatch has already taken those jobs out of every plan's hand-off                                                                                                                                                                                                                   |
| Two batches of one plan                    | Not overlapped: the per-plan lock keeps them serial (L3)                                                                                                                                                                                                                                                                                                 |

## 4. The archive bridge, rewritten

The archive bridge today plans the batch, then moves every job's journals and every spool entry, all inside one exclusive hold of both host locks. It is already resumable: the plan is written to disk before any move. The plan records each file's size and sha256, and `move()` checks each file against those before it unlinks the source.

**As built (`bridge --slice-secs`, `held-archive.sh --alongside`).** A smaller form of this section runs on today's two global locks, before the shard locks of L2 exist. It differs from the text below in five ways:

- The locks are both host locks, held for up to about a minute and a half at a time, and a slice moves as many whole jobs as fit.
- There is no marker file. The step runs only after the batch's dispatch is complete, so its jobs are out of `dispatch/jobs/`, where export, submit and collect find their work. Each time the locks are taken, before anything is moved, all of the batch's jobs are checked against `dispatch/jobs/`, and every current journal outside the batch is checked for a bundle the plan counts as drained. Either one stops the step.
- The files are hashed without the locks. Under them, the plan is checked by name, inode, size and modification time before it is written, and each move checks the sha256.
- The hand-off lock is taken as `onprem-step.sh` takes it: its `.gate` first, then the lock. The step lock comes after it. No script in this repository waits for one of the two while it holds the other, and a slice lets go of what it took when one is busy, so the order cannot deadlock. No shared step can start while the gate is held, and one that already holds the hand-off lock can run for minutes. So while the archive waits, it keeps the gate for a minute, opens it for a minute, and so on. After ten minutes, or half its wait if that is shorter, it queues for the gate and keeps it until it has the lock, so that shared steps can't starve it.
- One run lock for each archive keeps two batches that share a bundle from running at once.

**The marker lives outside the moved files.** The plan hashes every file under a job's directory, `record.json` included. A mark written into the record after planning would make `move()` refuse it, and would break the unsliced rollback. So the mark is a separate per-batch file, `archiving/<batch>.json` in the state directory:

- It lists the batch's job ids and the plan's sha256.
- It is written atomically before the plan is used.
- It is read by submit, spool-out, the hand-off pull and collect, which refuse any job it lists.
- The old code ignores it, because it lives outside every job directory.

**Plan step.** The plan step holds the `job/<shard>` locks of the batch's jobs, in ascending order, for a few seconds at most. It writes in this order:

1. `plan.json`, as today. It already refuses a job whose record is not in a drained stage, and so never moves an uncertain submission.
2. The marker file.

A kill before step 2 leaves a plan with no marker. The rerun takes the shard locks again, checks every planned file's sha256, and writes the marker. If a file changed in the meantime, it replans instead.

**A job that is not ready stops the batch; it is not skipped.** A planned job that is still `Submitting`, or has no settled result:

- keeps the batch **incomplete**. The receipt is not written, so `held-archive.sh` retries the batch first on its next run, as it does today for an unbridged batch;
- is reported in a `waiting_jobs` count.

It does **not** go into `absent_jobs`. Dispatch has already removed the job from the controller and the hand-off, so no later batch could find it again.

**Move slices.** One slice per job:

1. Take the job's shard lock.
2. Check that the marker lists the job.
3. Move its files in the plan's order. Each move is copy, fsync, verify against the plan's sha256, then unlink the source.
4. Remove the job directory, then release the lock.

A bundle drains under its `bundle/<id>` lock once every one of its jobs has moved. Each slice holds its lock for milliseconds to seconds.

**A crash inside a slice.** A kill can leave a job half-moved: some files at the target, some still at the source, and perhaps `record.json` already gone from the source. Recovery does not need the record at the source. For each planned file, the rerun checks the source first, then the target:

- **At the source, matching the plan:** move it.
- **At the target, matching the plan, with no source:** already moved.
- **Anything else:** refuse the batch, and leave every file where it is.

A job is done when every planned file is at its target. The marker keeps every other step away from the job the whole time.

**Receipt.** Once every planned job has fully moved, counts and digests are checked as today and the receipt is written. Then the marker file is removed.

**Dispatch.** It still changes the plan's controller state, so it keeps its pause. That pause is per plan: with L1, only the plan being archived pauses, and the others go on ticking. Dispatch is about 0.3 s a page.

## 5. Expected pages an hour

These are estimates. Stage 1 measures them before anything else changes.

- **Ceiling of one serial plan:** about 1,600 pages an hour after #2236 and #2237 (2.2 s a page).
- **Three main-queue partitions ticking side by side:**
  - If each kept its pace, that is about 4,500 pages an hour.
  - If host contention slowed each step by 30–50 %, it is 3,000–3,500 pages an hour.

The limits that remain:

| Bottleneck                                  | Evidence on 29 Nov                                                                                                                                     | What it means                                                                                                                                                                                                         |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| BOINC host I/O over NFS to the storage host | Load average well above the core count, mostly processes in D state. I/O pressure "full" averaged 1.9 % over 60 s. CPU pressure was low (3–4 % "some") | Collect and export copy scans and results, so concurrency mostly adds NFS traffic. Watch I/O pressure at each stage                                                                                                   |
| MySQL on the BOINC host                     | `mysqld` at 75 % of one core during ticks                                                                                                              | The `mysql-writers` semaphore caps `create_work` concurrency. Raise it only while lock waits stay low                                                                                                                 |
| BOINC host CPU                              | Low CPU pressure                                                                                                                                       | Not the bound today                                                                                                                                                                                                   |
| Journal cap                                 | 10,000. Main had 3,000–8,000 journals during the day                                                                                                   | **At 4,500 pages an hour the archive must move 4,500 journals an hour.** At its 29 Nov pace of 900–1,300 an hour, the cap fills in about 2–3 hours. The archive rewrite (section 4) must land before throughput rises |
| Archive dispatch pause                      | About 0.3 s a page                                                                                                                                     | 4,500 pages an hour costs about 22 minutes of pause an hour, spread across plans. One plan alone stays near its serial ceiling                                                                                        |

## 6. Staged rollout

Each stage ships on its own, behind a flag or a config key, and has its own rollback. Every stage ends with 24 hours of the metrics below before the next begins.

**Stage 0. Lock telemetry only.**

- `onprem-step.sh` and `archive_history.py` log, per step: each lock taken, its mode, how long it waited for it and how long it held it.
- As built: one JSON line per lock `acquired`, `refused` and `released` (event `boinc_lock`, with `lock`, `mode`, `target`, `step`, `plan`, `pid` and `secs`: the wait for `acquired` and `refused`, the hold for `released`) to the host journal under the tag `usnm-boinc-lock`. The hand-off gate's release is logged when the gate goes, the other locks' when the run ends. `archive_history.py` writes the same lines for the locks it takes itself, never to stdout. `USNM_BOINC_LOCK_TELEMETRY=0` turns it off; a sink that fails never fails the step. Read it with `journalctl -t usnm-boinc-lock -o cat --since …`.
- Rollback: the previous image.

**Stage 1. Reservation ledger, behind `--reservations`.**

- Plans still take the admission lock as well, so the ledger is checked against today's behavior.
- An alert fires on any difference between what the ledger reserved and what admission would have allowed.
- Rollback: drop the flag.

**Stage 2. Admission becomes reservation-only, for two native plans.**

- Then for the main plan split into two queue partitions.
- Prerequisite: page ownership files and the export owner check (L1) are deployed and have run for 24 hours with zero ownership refusals between plans.
- Rollback: re-enable the admission lock by config. Open reservations are not dropped. They stay charged until each one's work is counted by inventory, or until its owner has been fenced, drained and reconciled (L1). Only then does admission alone decide room again.

**Stage 3. Split the step lock, behind a host setting `USNM_BOINC_LOCKS=split`.**

- The old global lock is still taken shared by every new-style step and exclusive by old-style ones, so mixed versions are safe.
- Both global locks (the step lock and the state directory's `.lock`) are taken shared by new-style steps and exclusively by old-style ones (L2).
- Rollback: `USNM_BOINC_LOCKS=global`, once the new-style steps running have ended.

**Stage 4. Archive bridge in slices, behind `--sliced`.**

- First batch is run by hand with the controller paused, then unpaused.
- Rollback: the unsliced bridge. It resumes a sliced batch because the plan format is unchanged and the marker lives outside the moved files. It must also accept a job that is already partly at the target, so that recovery check goes into the unsliced code first, in stage 3.

**Stage 5. Three main partitions.**

- Raise the `mysql-writers` slots only while lock-wait p90 stays under 10 s and I/O pressure "full" stays under 5 %.
- Rollback: one partition. Each partition's claims expire or are released by its own lease.

**Metrics at every stage:**

- Pages an hour.
- Lock wait and hold, at p50 and p90 per lock.
- `ownership_conflicts`, which must stay at 0.
- Uncertain submissions: `Submitting` records older than one tick, which must be 0 after reconcile.
- Duplicate workunit names refused by `create_work`, which must be 0. Any refusal means a submit race.
- Journals against the cap.
- I/O and CPU pressure on the BOINC host.

### Failure modes and how each is prevented

| Failure                                       | Prevented by                                                                                                                                                                                                                                                                                    | Detected by                                                                                                                                 |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| **Double submission**                         | The `job/<shard>` lock around the record's `Submitting` write and `create_work`. Unique workunit names in MySQL as a backstop. A reservation is settled only after the record says `Submitted`                                                                                                  | `create_work` duplicate-name refusals. Inventory counts workunits per job                                                                   |
| **Lost journal**                              | The archive moves a job only under its shard lock, only when the batch's marker file lists it, and each file only after copy, fsync and a sha256 check against the plan. A half-moved job is finished or refused, never skipped. No step deletes a journal it did not move to a verified target | The receipt's digest. A `files_still_in_place` count greater than 0 refuses the receipt. A daily count of journals against hand-off records |
| **Uncertain submission moved or resubmitted** | The archive refuses `Submitting` records. Submit reconciles any `Submitting` record (checking the server for its workunit name) before touching the job, under the same lock                                                                                                                    | The age of `Submitting` records                                                                                                             |
| **Cap overshoot**                             | Every creator reserves first. The ledger's check and write happen in one critical section                                                                                                                                                                                                       | Inventory's global pending count against 4,096                                                                                              |
| **Deadlock**                                  | The fixed lock order, and no lock held across an ssh round trip                                                                                                                                                                                                                                 | Lock-wait telemetry, and step timeouts that log what they held                                                                              |
| **Stale lease writes**                        | The existing fence check before launch and before each slice                                                                                                                                                                                                                                    | Fence refusals                                                                                                                              |

### Tests

- **Unit:** the reservation ledger's arithmetic, its charge transfers and its fenced reclaim; ownership-file create and takeover; the lock order, and the archive's refusal of `Submitting` and unsettled jobs.
- **Concurrency harness:** a test that runs two or three fake plans' export, submit, collect and archive loops against a local hand-off root and a MySQL container, at random interleavings, with kills (SIGKILL) injected at these points:
  - between write-ahead and `create_work`;
  - between the archive's plan and marker writes;
  - between archive slices;
  - between individual file moves inside a slice;
  - between a claim mutator's queue operation and its claim-file update.

  After each run it checks:

  - no duplicate workunits;
  - every journal is either in place or in the archive with a matching digest;
  - no `Submitting` record is left after reconcile;
  - global pending never exceeds the cap.

- **Host acceptance:** each stage runs on the BOINC host against a test plan before production plans get the flag.
