# BOINC host locking: design for concurrent plans and batches

Status: design only, 29 Nov 2026. No code or production change goes with this document.

The aim is about three times the pages an hour of the hand-off pipeline (claim, export, submit, collect, archive) without loosening any guarantee it gives today. Those guarantees are:

- A job is never submitted twice.
- A journal is never lost.
- An uncertain submission is always reconciled before anything else touches its job.

## 1. Where the time goes today

Measured from the CT 211 controller journals and the CT 230 `usnm-boinc-step` container logs, 28 Nov 18:00 to 29 Nov 18:00 UTC.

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

The main plan's step containers on CT 230 ran for:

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
- **More pages an hour needs plans or batches that run side by side.** The locks below are what stop that today.
- **The held archive pauses the main plan.** Its dispatch (about 0.3 s a page) and its bridge (about 0.6 s a page) both run with the controller paused. At 4,500 pages an hour, the archive alone would need more than the hour.

## 2. Inventory of the locks and what they protect

### Locks on the BOINC host (CT 230, `/run`)

**`usnm-boinc-step.lock`**, always exclusive. It is taken by:

- `onprem-step.sh` for every `bridge:*` step except `quality-stage`, `spool-out` and `batch-inventory`. That covers `submit-remote`, `gold-onboard`, `gold-promote`, `native-spot`, `container-spot` and `register-apps`.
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

### Locks on the controller host (CT 211)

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

Replace the admission lock's minutes-long hold with a **reservation ledger** on CT 211: `scheduler/reservations.json`, written atomically under a short flock.

1. A plan reserves pages and workunit room in one critical section of well under a second. Inside it, the plan:
   - reads the latest inventory;
   - subtracts every live reservation;
   - writes its own reservation, which carries a TTL and its lease generation.
2. It then claims, exports and submits with no lock held.
3. It settles the reservation, by count, as each submit lands. An unsettled reservation expires with the plan's lease.

**Page de-duplication without admission.** A queue message is leased to one reader, and a claim file is created with an exclusive create (`put_new`). Export refuses a page whose claim file names another plan. Today this is checked under admission; with the ledger it is checked in the export step itself. Two plans therefore cannot export one page.

**The cap.** It can be passed only by work created outside any reservation. Every creator of workunits takes a reservation first: submit, gold, spot replays and Qwen shipments.

### L2. Split `usnm-boinc-step.lock` by resource

| New lock                                                      | Mode                                                                                                                                       | Taken by                                                          |
| ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- |
| `project-config` (read/write)                                 | Shared by `submit-remote`, the spot replays and Qwen create. Exclusive by `register-apps`, `gold-promote`, app releases and feeder refresh | Every step that reads or changes app versions or templates        |
| `job/<shard>` (256 shards by job id hash), exclusive          | `submit-remote` per job, `spool-out` per job, the archive bridge per job                                                                   | The bridge job record and staged inputs of the jobs in that shard |
| `bundle/<id>`, exclusive                                      | Collect and spool-out of a bundle, archive drain of a bundle                                                                               | A bundle's results and spool                                      |
| `mysql-writers`, a counting semaphore of N slots (start at 3) | Each `create_work` batch                                                                                                                   | Not correctness: a bound on MySQL load                            |

Ordering: `project-config` first, then `job/<shard>` in ascending order, then `bundle/<id>`. A step never waits for a lower-ordered lock while it holds a higher one. This order rules out deadlock.

The quality feed keeps its own internal locks. It takes `project-config` shared, plus an L1 reservation, in place of the global step lock.

### L3. Hand-off locks

- Keep the shared hand-off lock and the per-plan lock for scoped steps.
- `renew` takes per-claim-file locks (sharded like `job/<shard>`), not the exclusive hand-off lock.
- `write-held-pages` writes one file per plan, atomically (write and rename). Its readers already tolerate a whole-file swap. It then needs only its own plan's lock.
- The exclusive hand-off lock remains only for maintenance and migrations.

### What can now overlap, and why it is safe

| Running together                                   | Why it is safe                                                                                                                                                                                                                                                        |
| -------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Export for batch A and batch B, in one plan or two | Disjoint pages: claim files are exclusive. Disjoint jobs: each job belongs to one page. They share nothing locked except the shared hand-off lock                                                                                                                     |
| Submit for batches A and B                         | Each job takes its `job/<shard>` lock. The write-ahead `Submitting` record is saved before `create_work`. Workunit names are unique in MySQL, so a second `create_work` for the same job fails instead of creating a duplicate. Room comes from separate reservations |
| Collect for A while B submits                      | Collect reads `accepted/` results and writes hand-off `accepted/` stamps for its own jobs. Submit writes other jobs' records. Shared bundles are guarded by `bundle/<id>`                                                                                             |
| Two plans' ticks                                   | Each has its own lease and its own per-plan hand-off lock, and its own reservation instead of the admission hold. Inventory is a read                                                                                                                                 |
| Archive bridge and any tick                        | The bridge takes one job's or bundle's locks at a time (section 4). Dispatch has already taken those jobs out of every plan's hand-off                                                                                                                                |

## 4. The archive bridge, rewritten

The archive bridge today plans the batch, then moves every job's journals and every spool entry, all inside one exclusive hold of both host locks. It is already resumable: the plan is written to disk before any move, and `move()` checks each entry's size.

The new shape has three parts.

**Plan step.** It holds the job shards for the batch's jobs, in order, for a few seconds at most, while it does three things:

- Builds the plan, as today.
- Marks each job in its bridge record as `archiving: <batch>` (write-ahead).
- Records the bundles to drain.

A job whose record is `Submitting`, or that has no settled result, is refused and left in place. It goes into the batch's `absent_jobs`, and a later batch retries it. An uncertain submission is therefore never moved.

**Move slices.** These run per job: take the job's shard lock, check the record still says `archiving: <batch>`, move its files, remove the directory, release the lock. A bundle drains under its `bundle/<id>` lock once every one of its jobs has moved. Each slice holds its lock for milliseconds to seconds.

**Receipt.** Once every job is moved, counts and digests are checked as today and the receipt is written.

**Crash.** A rerun reads the plan, skips the jobs already moved (their files are already at the target with the right sizes) and goes on. A job marked `archiving` is refused by submit, spool-out and collect, so no step works on a job halfway out.

**Dispatch.** It still changes the plan's controller state, so it keeps its pause. That pause is per plan. With L1, only the plan being archived pauses; the others go on ticking. Dispatch is about 0.3 s a page.

## 5. Expected pages an hour

These are estimates. Stage 1 measures them before anything else changes.

- **Ceiling of one serial plan:** about 1,600 pages an hour after #2236 and #2237 (2.2 s a page).
- **Three main-queue partitions ticking side by side:**
  - If each kept its pace, that is about 4,500 pages an hour.
  - If host contention slowed each step by 30–50 %, it is 3,000–3,500 pages an hour.

The limits that remain:

| Bottleneck                     | Evidence on 29 Nov                                                                                                                          | What it means                                                                                                                                                                                                         |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CT 230 I/O over NFS to pve-big | Load average 45 on 12 cores, mostly processes in D state. I/O pressure "full" averaged 1.9 % over 60 s. CPU pressure was low (3–4 % "some") | Collect and export copy scans and results, so concurrency mostly adds NFS traffic. Watch I/O pressure at each stage                                                                                                   |
| MySQL on CT 230                | `mysqld` at 75 % of one core during ticks                                                                                                   | The `mysql-writers` semaphore caps `create_work` concurrency. Raise it only while lock waits stay low                                                                                                                 |
| CT 230 CPU                     | 12 cores, low CPU pressure                                                                                                                  | Not the bound today                                                                                                                                                                                                   |
| Journal cap                    | 10,000. Main had 3,000–8,000 journals during the day                                                                                        | **At 4,500 pages an hour the archive must move 4,500 journals an hour.** At its 29 Nov pace of 900–1,300 an hour, the cap fills in about 2–3 hours. The archive rewrite (section 4) must land before throughput rises |
| Archive dispatch pause         | About 0.3 s a page                                                                                                                          | 4,500 pages an hour costs about 22 minutes of pause an hour, spread across plans. One plan alone stays near its serial ceiling                                                                                        |

## 6. Staged rollout

Each stage ships on its own, behind a flag or a config key, and has its own rollback. Every stage ends with 24 hours of the metrics below before the next begins.

**Stage 0. Lock telemetry only.**

- `onprem-step.sh` and `archive_history.py` log, per step: each lock taken, its mode, how long it waited for it and how long it held it.
- Rollback: the previous image.

**Stage 1. Reservation ledger, behind `--reservations`.**

- Plans still take the admission lock as well, so the ledger is checked against today's behavior.
- An alert fires on any difference between what the ledger reserved and what admission would have allowed.
- Rollback: drop the flag.

**Stage 2. Admission becomes reservation-only, for two native plans.**

- Then for the main plan split into two queue partitions.
- Rollback: re-enable the admission lock by config. Any open reservations expire with their leases.

**Stage 3. Split the step lock, behind a host setting `USNM_BOINC_LOCKS=split`.**

- The old global lock is still taken shared by every new-style step and exclusive by old-style ones, so mixed versions are safe.
- Rollback: `USNM_BOINC_LOCKS=global`.

**Stage 4. Archive bridge in slices, behind `--sliced`.**

- First batch is run by hand with the controller paused, then unpaused.
- Rollback: the unsliced bridge. It resumes a sliced plan, because the plan format is unchanged and `archiving` marks are ignored by the old code.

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
- I/O and CPU pressure on CT 230.

### Failure modes and how each is prevented

| Failure                                       | Prevented by                                                                                                                                                                                   | Detected by                                                                                                                                 |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| **Double submission**                         | The `job/<shard>` lock around the record's `Submitting` write and `create_work`. Unique workunit names in MySQL as a backstop. A reservation is settled only after the record says `Submitted` | `create_work` duplicate-name refusals. Inventory counts workunits per job                                                                   |
| **Lost journal**                              | The archive moves a job only under its shard lock, only when marked `archiving`, and only after checking size and digest. No step deletes a journal it did not move to a verified target       | The receipt's digest. A `files_still_in_place` count greater than 0 refuses the receipt. A daily count of journals against hand-off records |
| **Uncertain submission moved or resubmitted** | The archive refuses `Submitting` records. Submit reconciles any `Submitting` record (checking the server for its workunit name) before touching the job, under the same lock                   | The age of `Submitting` records                                                                                                             |
| **Cap overshoot**                             | Every creator reserves first. The ledger's check and write happen in one critical section                                                                                                      | Inventory's global pending count against 4,096                                                                                              |
| **Deadlock**                                  | The fixed lock order, and no lock held across an ssh round trip                                                                                                                                | Lock-wait telemetry, and step timeouts that log what they held                                                                              |
| **Stale lease writes**                        | The existing fence check before launch and before each slice                                                                                                                                   | Fence refusals                                                                                                                              |

### Tests

- **Unit:** the reservation ledger's arithmetic and expiry, the lock order, and the archive's refusal of `Submitting` and unsettled jobs.
- **Concurrency harness:** a test that runs two or three fake plans' export, submit, collect and archive loops against a local hand-off root and a MySQL container, at random interleavings, with kills (SIGKILL) injected between write-ahead and `create_work` and between archive slices. After each run it checks:
  - no duplicate workunits;
  - every journal is either in place or in the archive with a matching digest;
  - no `Submitting` record is left after reconcile;
  - global pending never exceeds the cap.
- **Host acceptance:** each stage runs on CT 230 against a test plan before production plans get the flag.
