# BOINC controller: from one tick to separate workers

Status, 25 Dec 2026: stage 1 is built. Stages 2 to 4 are built as the crate [`usnm-controller`](../../../crates/README.md); sections 9 to 11 say how to install them. The stage 4 worker refills no plan until that plan's settings say so, and it has not run in production. Of stage 0, the CI set (check 1), the exporter build on each job, the refusal of untested kinds of job for version 106 (part of check 2), the first batch (3), the pattern stop (4) and the recall command (6) are built: [job-gate.md](job-gate.md). All but the CI set and the recall are behind settings that are off by default, and a recall only lists until told to cancel. The rest is design only.

The scheduler and the workers are written in Rust. The Python tick gets no new duties: each stage moves one from it to the Rust controller, and the tick is deleted when it has none left.

Today a timer starts one process per plan, and that process does everything in order: read the inventory, collect, claim, export, submit, report. This document proposes separate long-running workers that take work from a queue in PostgreSQL, and checks that keep a job no worker can complete from ever being sent. It builds on [host-locking-design.md](host-locking-design.md), which covers how to shorten the locks. Of that design, only stage 0 (lock telemetry) is built.

## 1. What goes wrong today

Measured from the controller's journal, 24 Dec 00:00 to about 23:00 UTC.

|                             | Main plan | Native plans together |
| --------------------------- | --------- | --------------------- |
| Ticks ended                 | 26        | 699                   |
| Of those, failed            | 12        | 21                    |
| Median tick                 | 45 min    | under 0.1 min         |
| Longest tick                | 98 min    | 57 min                |
| Time spent in ticks         | 18.6 h    | 32.5 h                |
| Waiting for admission       | 2.5 h     | 17.7 h                |
| Claim steps run, and failed | 8, 3      | 21, 12                |

The main plan also ran 357 lease renewals, of which 72 failed, and spent 6.0 h collecting.

Three causes:

- **The refill waits for everything before it.** Collection comes first in a tick, so a slow collect delays the claim that keeps volunteers supplied. The main plan reached its claim step 8 times in the day.
- **A plan waits for other plans.** The admission lock is held from a plan's claim to its last submit.
- **Maintenance stops the plan.** The held archive stops the main plan's timer while it runs. On the evening of 24 Dec the main plan had gaps of 61 and 39 minutes between ticks.

A fourth fault is separate from the order of steps, and splitting the tick would not fix it:

- **Jobs that cannot succeed reach volunteers (#2600).** A change on 21 Dec made the exporter compute some job ids in a way the released worker does not. The worker rejects such a job on every computer. Of the single-page jobs created from 21 to 24 Dec, 2,601 had such an id. None succeeded, and by the evening of 24 Dec 2,331 had failed at least once. Over the same days 12,241 other single-page jobs succeeded and none failed this way. Each bad job may use up to three volunteers' attempts before BOINC gives up. Until the server check of 24 Dec (#2626), nothing stopped more of them being sent. Section 4 is about this.

## 2. Is there a queue already?

Partly. Work enters through a queue, and after that it moves by files, locks and timers.

| Step                                     | How work is handed over today                                                                    |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Pages waiting for OCR                    | A `pgmq` queue in PostgreSQL (`ocr-bulk` and its relatives), with leases and a dead-letter queue |
| Scans to fetch                           | A PostgreSQL job table read with `FOR UPDATE SKIP LOCKED`, with leases and retries (`pgjobs.rs`) |
| Claim to export, submit, collect, report | Journal files and `state.json`, found by listing them on each tick                               |
| Jobs to volunteers                       | BOINC's own database and feeder                                                                  |
| Results to the importer                  | Files in the hand-off, found by a timer                                                          |
| Who may run now                          | File locks and the plan lease                                                                    |

The third row is where the tick is, and it is the part to change.

## 3. Proposal

### One queue, in the PostgreSQL we have

Add a table of controller jobs with the same shape as the scan fetcher's: `queued`, `claimed` with an expiring lease, `done`, or `exhausted` for an operator. Workers claim rows with `FOR UPDATE SKIP LOCKED`. Each claim raises the row's claim number, as the fetcher's `claim_no` does, and every heartbeat and completion must name the current one. A worker that stalled past its lease can then change nothing in the row. The steps it already began are stopped by the plan's lease and hand-off locks (section 5), not by the row.

No new broker (NATS, RabbitMQ or Kafka). The Kafka client in this repository serves the search index build only. Reasons to stay with PostgreSQL:

- The claim path already depends on it, so it adds no new service that can fail.
- A room reservation and the job that uses it can commit in one transaction. A separate broker cannot do that.
- The volume is small: thousands of pages an hour.

The controller-job table is only a list of hints. The tables for reservations, page ownership and open pairings (sections 4 and 5) are different: they are safety state, and section 5 says how they are restored.

`NOTIFY` wakes an idle worker. Notifications are lost while a worker is disconnected, so every worker also polls, about every 30 s. A lost notification then costs seconds, never work.

### A job says where to look, not what to do

The journals and the bridge's job records stay the record of truth. A queue row means "plan P may need a refill" or "job J has a result to collect". The worker reads the current state and decides. So:

- A row delivered twice is safe: both workers read the current state, and the plan's hand-off lock and lease generation let only one of them act on it at a time. The second then finds the work done.
- A lost or deleted job table can be rebuilt, from the journals, the claim records, the configured plans and the current inventory. Journals alone are not enough: a claim can need renewing before it has a journal, and an empty plan waiting for its first refill has none.
- An uncertain submission is still settled by reconciling its record, as today. The queue never retries a submit by itself.

### The workers

| Worker  | Does                                 | Woken by                             | Must not wait for                             |
| ------- | ------------------------------------ | ------------------------------------ | --------------------------------------------- |
| Refill  | Claim, export, submit                | Unsent work at or below the low mark | A whole collect phase, archive, reports       |
| Collect | Spool out results, collect, settle   | Results returned                     | Refill of any plan                            |
| Renew   | Extend claim leases                  | Its own clock, well inside the lease | Anything that takes longer than a few seconds |
| Archive | Move settled journals out, in slices | Journal count above a mark           | Another plan's work                           |
| Observe | Inventory, reports, health line      | Its own clock                        | Any lock                                      |

Rows carry a priority. Refill for an empty queue comes first. The low mark is inclusive, as in the scheduler today (`pending <= low_target`), because a one-slot plan's low mark can be zero.

The archive's dispatch step removes controller state and hand-off journals, so it still pauses the plan being archived: the tick and every worker of that plan stop and drain first. Other plans go on.

Gold onboarding and promotion, and the native and container spot checks, stay in the tick until a worker is given their schedule, state and reservations. The tick is not retired before that.

### Limits that remain

- **Backpressure stays.** The refill still stops at the journal cap and the global workunit cap. It also keeps the scheduler's `collection_backlog` rule: results waiting to be collected stop it, unless the backlog is within `--backlog-refill-under`, or BOINC has nothing unsent and `--backlog-refill-when-empty` is set, or stage 1's low-queue rule applies. The refill worker reads the waiting count for itself and applies the same rule.
- **One plan's hand-off steps stay serial at first.** The per-plan hand-off lock is exclusive for a whole step. Until it is narrowed, the steps of a plan's tick wait for each other. The Refill and [Collect](controller-collect-worker.md) workers have hand-off scopes of their own, so their steps do not wait for the tick's.
- **PostgreSQL becomes needed for claims and refill.** If it is down, those workers finish the step they hold and wait. [Collecting](controller-collect-worker.md) goes by the journals alone and needs no database.

## 4. Jobs that cannot succeed

**The rule: no job goes to volunteers unless the released worker is known to accept it.** If that cannot be shown, the job is not sent. The rule holds in full only once every served worker version ships the acceptance program in check 2. Version 106 does not, so while it is served the rule is met for known faults and tested kinds of job, and the rest is limited by checks 3 to 5. An empty queue is better than a queue of jobs that waste volunteers' time.

The fault in #2600 passed our tests because the tests compared the new exporter with the new worker code. Volunteers were running the older, released worker. So every check here uses the released worker, not the code beside the exporter.

### Before a job is sent

1. **A check on every change.** The build keeps a fixed set of job files covering each kind of job: single page, bundle, line job, retry, native, and scores that round differently. CI builds them with the new exporter and gives them to every worker version BOINC may still send. A rejection fails the build. This would have stopped the 21 Dec change before release.
2. **A check on every job.** Just before a workunit is created, the server runs the released worker's own acceptance check on the exact bytes to be sent: id, contract version, limits, and that each input exists with the stated digest. It does this for every worker version the job could go to. A worker release therefore ships its acceptance check as a small program that the server keeps beside that version. Version 106 has none. Until it is retired, the server has the id check added on 24 Dec (`exact_only`, #2626), which stops the one mismatch we know of. For version 106 the server also refuses any kind of job that the CI set does not cover. Neither proves that version 106 accepts every job, so retiring it soon after the next worker release is part of this work.
3. **A small first batch.** A new pairing of exporter build, worker version and kind of job starts closed. It may send a few jobs, and opens when enough of them have succeeded on at least two computers. Until then the previous exporter build keeps feeding the queue. This catches what a check cannot see, such as a job that runs out of memory.

A job that fails check 2 gets no workunit. It is set aside with its reason, its page keeps its place for a corrected job, and an alert is raised on the first one.

### If one gets through

4. **Stop on a pattern.** The worker reports a refusal with its own exit code, separate from a crash or a computer's fault. When three different jobs of one pairing are refused on two or more computers, that pairing closes at once and the server sends no more of its jobs. Failures are counted by pairing and reason as well as by computer, so the health line can tell bad jobs from a failing computer.
5. **Do not try a refused job again.** A second refusal of the same job, from another computer, ends it. Today it goes on to the third.
6. **Recall.** Every job records its exporter build. One command lists the open jobs of a pairing and cancels them, with a dry run first. On 24 Dec finding and cancelling them was done by hand.

### Remaking the pages

A cancelled or refused job's page goes back through export and gets a new job, with a new id, that passes check 2. The old job is never sent again.

### What this does and does not promise

With a worker version that ships its acceptance program, check 2 stops any job that version would refuse on reading it. With version 106, checks 1 and 2 stop the known mismatch and untested kinds of job, and a new fault could still get through. No check foresees every failure while a job runs. In both cases the first batch and the stop limit how many jobs are lost.

## 5. What has to change first

- **`state.json`.** One process owns it for a whole tick and rewrites it whole. Giving each field one owner is not enough, because each writer would still save its old copy of the others' fields. Each writer, the tick included, needs its own file or table row, or has to lock, read again, change its own fields and write. This comes before stage 4.
- **Room checks.** Admission makes two plans' room checks safe. The reservation ledger (L1 in the locking design) replaces it, in PostgreSQL. A transaction alone does not stop two plans reserving the same room, so the read, the check and the reservation run under one lock (one row that every plan locks first). Charges cover the global cap and, for native plans, each computer's slots, for submits and spot replays alike. A charge stays until the inventory counts the work.
- **Page ownership.** The ownership check in L1 is still needed before two plans may export side by side. It becomes a unique row per page.
- **Restoring safety state.** Reservations and page owners must not come back from an old backup as they were: a missing row could let two plans use the same room or export the same page. After a restore every worker stays stopped, the lease generation is raised so that older steps are refused, steps in flight are drained, and the rows are rebuilt from the journals, the bridge's records and the inventory. Only then do workers start.
- **Lease ownership.** Today one tick holds the plan's lease and the local `controller.lock`. A worker cannot take the same lease, and if it shared the tick's, the tick could release it while the worker still ran. The lease moves to a holder that outlives both, which renews it and hands each worker its generation. The lease is released only when no worker holds it. The local run lock narrows to one per worker.
- **Fencing.** Every worker's writes carry the plan's lease generation, and the host refuses an old one, as it does today. PostgreSQL has to refuse it too. The plan's current generation is a row there, raised before a new holder starts. Each transaction that writes a reservation, a page owner, a pairing or a controller job first locks that row for share, compares its generation and rolls back if it is old. A takeover locks the row for update, so it waits for open transactions and every later one from the old holder fails.

## 6. Stages

Each stage has a flag, a rollback and 24 hours of measurement before the next.

0. **Bad-job checks.** Section 4, starting with the CI set (1), then the pattern stop (4), then the worker's acceptance program with the next worker release (2, 5) and the first batch (3). The exporter build is recorded on each job from the start: the stop and the recall command (6) both need it, though it checks nothing itself. These work with today's tick and wait for none of the stages below. No worker takes over submitting (stage 4) before checks 1 to 4 are live.
1. **Refill first, inside today's tick.** When BOINC has fewer unsent jobs than a set number (at least 1, so an empty queue always qualifies), run the refill before collection, and give collection a time budget. This sets only the order: whether the refill claims anything is still decided at the inclusive low mark (section 3). No new process, table or lock. The backlog is still counted against the cap. Container plans only: a native plan's collect can find a result that must pause the plan, so its refill stays after it, in the later refill worker too, until an equal check runs before the refill. Rollback: drop the flag.
2. **Job table in shadow.** A Rust scheduler reads BOINC's counts and writes a row when a plan is low. A Refill worker takes the row, reads the counts again and records what it would have done. The tick knows nothing of either, and nothing acts on the rows. The worker does not yet check the refill's other limits (the hard caps, the journal cap, a paused or draining plan), so "would refill" means only that the plan was low. Rollback: stop both services.
3. **Reservation ledger.** Stages 1 and 2 of the locking design, with the ledger in PostgreSQL. The tick does not use it, so its admission lock stays, and the worker takes that lock too (section 10). Rollback: `restore --begin --apply` closes it.
4. **Refill worker,** for the main plan first, then a native plan once it has the pause check from stage 1. Needs separate state, the lease holder and the ledger from section 5. The tick stops refilling a plan that has the flag. Rollback: clear the flag once the worker's reservations are settled.
5. **Archive in slices.** Section 4 of the locking design, after its split of the host locks (L2). Only the plan being archived pauses.
6. **Observe, collect and renew workers.** [The collect worker](controller-collect-worker.md) is written, off by default, and looks for finished pages itself, so it does not have to wait for Observe. Observe writes the rows that wake the others. Renew needs the short claim-shard locks (L3), or it would wait behind whole hand-off steps. The timer then runs the periodic check that rebuilds missing rows, and gold and spot work until those have a worker.

Stages 0 and 1 are worth doing alone: they need none of the rest.

## 7. How we will know it works

- Time from "unsent work at or below the low mark" to the next submit: p50 and p90. This is the main measure.
- Unsent jobs, and hours a day at zero.
- Failed claims and failed renewals, as a share of those run.
- Lock wait per lock, from the stage 0 telemetry.
- Jobs refused by a worker, by exporter build and worker version. The target is zero.
- For any that get through: jobs sent before the pairing closed.
- Must stay at zero: duplicate workunit names, pages exported by two plans, and uncertain submissions older than one reconcile.

For section 4, a test replays the 21 Dec change against worker version 106. CI must reject it, the server check must refuse it, and with both turned off the pattern stop must close it within its limit.

For the workers: the concurrency harness in the locking design, with workers killed between the reservation, the write-ahead record, the submit and the row's completion.

## 8. Open questions

- What time budget should collection have in stage 1? It should come from a replay of recent ticks, not a guess.
- How many jobs in a first batch, and how many successes open it? It should be small enough to waste little and large enough to include each kind of job.
- May the pattern stop also cancel the unsent jobs of a pairing by itself? This document has it stop new submits, and leaves the cancel to an operator.

## 9. Running stage 2

One binary, `usnm-controller`, with one service per worker: separate services restart and deploy on their own. Each needs the job table's location and the plans to watch.

1. As the database's owner, run [`scripts/onprem/queue/controller.sql`](../../../scripts/onprem/queue/controller.sql) in the queue database. It adds the role `controller_service` and the schema `usnm_controller`, and is safe to run again. Issue a client certificate for the role ([queue setup](../../../scripts/onprem/queue/README.md)).
2. On the controller host, write `/etc/usnm/controller-service/location` (root only): `postgres://<queue-host>/usnm_queue?user=controller_service&sslcert=<client.crt>&sslkey=<client.key>&sslrootcert=<ca.pem>`.
3. Write `/etc/usnm/boinc-controller.json`. `low_unsent` is the plan's `--refill-first-under`:

   ```json
   {
     "server_status_url": "https://boinc.usnewsmap.com/server_status.php?xml=1",
     "plans": [{ "plan": "<the main plan's name>", "app": "usnm_ocr", "low_unsent": 3000 }]
   }
   ```

4. Run the `controller-build` workflow on the commit to deploy, check its `SHA256SUMS`, and install the binary as `/usr/local/bin/usnm-controller`.
5. Run `boinc/scripts/onprem/controller/install.sh`, then `systemctl enable --now usnm-controller-schedule.service usnm-controller-refill.service`.

`usnm-controller report --database-file /etc/usnm/controller-service/location --days 1` prints one line per plan: how many times it ran low, how long the shadow worker took to decide, and how long the periods that ended lasted. A plan that is low now is counted apart (`still_low`, `still_low_secs`), and so is one that was taken out of the configuration while low (`retired`). To remove stage 2, disable both services and drop the schema.

## 10. Running stage 3

The ledger is seven tables in the schema `usnm_controller`, the service `usnm-controller hold`, and the command `usnm-controller restore`. The Rust API is `crates/usnm-controller/src/ledger.rs`; its first comment gives a worker's order of work.

- **Room.** `reservations` and `room_charges` hold what each plan took of the workunit cap, the journal cap and each computer's slots. Every plan locks the one row of `room_lock`, takes all open charges off the room its inventory shows, and reserves all it asks for or nothing.
- **When a charge ends.** A worker takes a ticket before it reads an inventory, and settles the units that inventory counts. Another plan may have read its own inventory before that work was created. So a settled charge still counts against every inventory whose ticket is older than the settlement. A ticket is refused after an hour.
- **Pages.** `page_owners` has one row a page. A plan that asks for a page another plan owns is told so, and leaves it.
- **Lease.** `hold` keeps each plan's row in `plan_leases` and renews it three times in its length (120 s by default). Workers join the lease and get its generation. A new holder takes over only once the lease ran out, raises the generation, and waits for open transactions. The same holder coming back under its name keeps the generation, so restarting the service stops no worker. On SIGTERM it gives back each lease that no worker is under.
- **A dead worker's charges stay.** Neither a takeover nor time frees them. The next worker lists them (`open_charges`), lets the old steps end, settles its uncertain submissions, and then marks the units counted or unused.

The lease fences what is written in PostgreSQL. It does not replace the plan's lease on the BOINC host, which the tick takes and which fences the hand-off steps there. The stage 4 worker takes lock records of its own there (section 11).

### While the tick still refills

The tick cannot see the ledger, and it is not changed. What keeps it and a worker from spending the same room is the tick's own admission lock (`--admission-lock`):

1. The worker takes that lock (`Admission` in `admission.rs`) before its ticket and inventory, with the tick's `<lock>.waiting` marker, so a priority plan still goes first.
2. It keeps the lock until its submit has ended. Holding it only for the reservation is not enough: a tick that took the lock before the submit would find neither the journals nor the workunits.
3. On taking the lock, a tick reads the inventory and every plan's journals again, so it counts what the worker exported and submitted. In the same way the worker's inventory, read under the lock, counts the tick's work.
4. `page_owners` knows only pages that workers took and those a restore listed. Under the lock, the worker therefore also reads every plan's journals and leaves the pages the tick's plans hold, as the tick itself does.

If the worker is killed, its charge stays and the tick sees the journals it had written. A step it had already started can still be running then. The step's local process has the lock too, so nobody else gets it before the step has ended or reached its time limit, even when the worker's own process is gone. The service unit leaves those processes running (`KillMode=process`).

What is left is a step whose connection breaks, or a controller host that goes down, while the BOINC host carries on. Another plan's tick can then miss the journals the step is about to write, and pass a cap by up to one slice (500 pages). A tick that loses its connection has the same gap today.

This works only while the ticks run with `--admission-lock`, on the same host as the worker. A worker's service must be able to write the lock file and its marker. The lock can go when no tick refills any plan.

### Modes

The ledger is `closed` until it is opened, also right after installing it, and no holder or worker can take a lease then. In `shadow` a reservation is recorded as `shadow`, or as `refused` when it did not fit, and takes no room; no page gets an owner. A worker that joins in shadow must claim, export and submit nothing. In `live` reservations hold room. Changing the mode always goes through closing it, which starts from empty tables.

### Install

1. As the database's owner, run [`controller.sql`](../../../scripts/onprem/queue/controller.sql) again. It adds the tables, and grants the role `controller_service` what it needs on them. No other grant is needed. Stage 2's services can keep running.
2. Install the new `usnm-controller` binary and run `install.sh` as in section 9. It places `usnm-controller-hold.service` and does not enable it.
3. Open the ledger in shadow:

   ```sh
   L=/etc/usnm/controller-service/location
   usnm-controller restore --database-file $L --begin          # says what it would do
   usnm-controller restore --database-file $L --begin --apply
   usnm-controller restore --database-file $L --mode shadow --apply
   systemctl enable --now usnm-controller-hold.service
   ```

To take it out of use, run `restore --begin --apply`: every worker is refused from then on, at its next write. Then disable the service. The tables can stay. Do not drop them while a charge is open, unless that plan's submissions are reconciled first.

### Going live, and after a restore of the database

The same steps do both. A ledger notices by itself when its database was restored from the write-ahead log, failed over or loaded from a dump, and then refuses every worker as if it were closed. Nothing in the database shows that its disk was put back from a snapshot. For that, `hold` notes how far the ledger has come in a file of its own (`--seen-file`), and closes a ledger that is behind it. That file must not be on the database's disk. It still misses what changed after the holder's last look, and it is not watching while the service is stopped, so always start with step 1 after any restore, before the workers start.

1. `usnm-controller restore --database-file $L --begin --apply`. It closes the ledger, raises every generation above any that was ever given out, and prints `restore_no`.
2. Let every step in flight end. Stop the ticks of the plans, or hold the admission lock, so that nothing new starts.
3. Write the input from the journals, the bridge's records and a new inventory. `pages` has every page with an unsettled job. `charges` has work that is or may be submitted and that the inventory does not count, by plan; every number can be left out.

   ```json
   {
     "restore_no": 1798000000000000,
     "pages": [{ "plan": "queue-1", "page": "sn00000000_1900-01-01_ed-1_seq-1" }],
     "charges": [{ "plan": "queue-1", "workunits": 3, "journals": 3, "hosts": { "7": 2 }, "note": "jobs a, b, c" }]
   }
   ```

4. `usnm-controller restore --database-file $L --mode live --input input.json`, then again with `--apply`. It refuses an input with another `restore_no`. It replaces all reservations and owners in one transaction.

While every tick and worker refills under the admission lock, the lists may be empty: `{"restore_no": ..., "pages": [], "charges": []}`. Each of them then reads a new inventory and every plan's journals under that lock before it adds anything, so nothing depends on the ledger's memory. Step 2 still matters: no older step may be running. There is no tool yet that writes the full lists. One is needed before the admission lock is dropped.

## 11. Running stage 4

`usnm-controller refill` without `--shadow` takes over the refill of a container plan: it claims pages, puts their scans in place, exports and submits. Everything else (collecting, the archive, reports, native plans, gold onboarding, cohorts, the re-read list) stays with the tick.

### How it works

A refill job runs as a series of _holds_. In a hold, the worker takes the tick lock (shared), the admission lock and its own lock records on the BOINC host, in that order. It reads the inventory and the journals, looks up how earlier uncertain submits ended, and then works through up to `hold_slices` slices of up to `slice_pages` pages. After each export it reads the journals written since the hold began (`CHANGED_WITHIN`, a number of seconds before the read by the BOINC host's own clock), because only they say which jobs the export made, and lays them over those of the first read. If a page of the slice then seems to have no job, or only a prepared journal, it reads all journals before it decides: the host's clock may have been set forward meanwhile. Before each submit step it checks the claims again. A job, or a whole bundle, with a claim too near its end waits until the tick has renewed the claim. Pages with an unfinished journal come before new claims: the limits count them already, so they go on at a full cap. When a hold has lasted 50 minutes, it sends the slices that are under way and prepares no other. After 58 minutes the next hold sends them, because the ledger takes a ticket for an hour. Up to three slices are under way at a time: while one is submitted, the next is exported, and the one after it is claimed and its scans are put in place. The BOINC host's submit and export steps take different locks, so neither waits for the other. Until BOINC has taken a job in the hold, no slice is exported beside a submit. It gives all locks back between holds. The job ends with the first hold that finds nothing to do.

When no refill job waits, the service looks for plans whose last hold left something open: a submit whose end was not seen, a charge against the ledger's room, or a claim step without its summary. Such a plan gets a hold that only settles, at most every ten minutes. It claims and submits nothing.

- **Lock record.** The worker's records on the BOINC host are `<plan>-refill` and, for the claim step, `<plan>-claim`. The plan's tick can therefore run beside it, and collects while the worker refills. The worker takes and renews both records together, and goes on only while it has both. A running step keeps the tick lock and the admission lock, even when the worker is killed.
- **Limits.** The worker reads the plan's own configuration, flags and state files and follows the same limits in the same order. It refuses a flag it does not know and a plan with native hosts, cohorts or a re-read list. It also refuses a plan without cohort marks and one with a lease of less than two hours. As the tick, it begins below the low mark and goes on to the high mark. BOINC's own counts come from where the tick reads them: `--server-status-file`, `--server-status-url` or the plan configuration's `server_status_url`. The URL must be the `server_status_url` of `/etc/usnm/boinc-controller.json`, or the worker stops. For a file, the worker reads that URL itself. Without any of them it goes by the inventory alone, as the tick does.
- **Gold onboarding.** It stays the tick's, and the plan's configuration keeps `gold_onboarding`. With `--refill-worker` the tick still issues, collects and promotes gold units, and refills on no tick. Gold units have their own app, names and records. They take no page from the queue and write no journal, so they and the worker's jobs cannot be the same page. Both count what is in flight under the admission lock, so together they keep the global caps. The worker leaves `max_hosts` units (default 10) for each gold scope free under those caps, because the tick issues no gold at a full cap. It has no gold tick of its own: while a gold run holds the admission lock, it waits up to 30 minutes, and refills as soon as the lock is free. If the wait runs out, the job ends with `admission_busy`, which is no failure, and the scheduler queues another while BOINC is low.
- **Refused jobs.** A job that the BOINC host's checks refuse stays `reserved` in its journal. The other jobs go out, and each hold offers refused jobs again, after all others: up to one slice, and up to half of what the hold has left. When the host refuses a whole new slice, the job ends with `jobs_refused`. A slice that was exported meanwhile waits for the next hold. A job that the host settles as failed without a workunit (`exact-only`) is not counted as submitted. The tick collects it.
- **Jobs refused for good.** Some reasons can't change by trying again, such as an unknown worker version or a stopped pairing. The host marks those refusals, and the worker counts them per job in `refill_refusals`. It tries such a job again after 15 minutes and then after an hour. On its third refusal (`refused_tries`) the host settles the job as failed, as it does with a job that can't have a workunit: the tick collects it and dead-letters its claim with the reason, so the page is not claimed again until an operator retries it. A busy lock, a failed or timed-out step and a refusal that can change are not counted. A refusal that only the inventory reports, because the worker did not see the submit step's end, is written down but not counted as a try. A job that the host will not settle, because it may have a workunit, stays for an operator (`kept`). The count stays for as long as the host reports the refusal, also when the plan's own journal is archived already. A page that is reserved again after its job was given up can get the same job id. While the host still has the earlier job's result, the new one is neither sent nor collected. It waits until that result is moved away, by hand until the archive has a route for failed jobs (issue #2725), and its count starts at one.
- **Refusals in a row.** After 20 jobs (`refusals_pause`) that were refused for good, with no other job of the plan taken in between, the worker leaves the plan alone. Its refill jobs end with `refusals_paused`, and it only settles what is open. It looks after each submit step, so a step of up to 100 jobs ends first. Of a step with both kinds, the refusals after its last job taken count, in the order in which the host handled them. Restart the service to go on.
- **Pauses.** No hold starts while the plan drains, while the timers are paused, or without the side-by-side switch.
- **The fetcher's lock.** `ocr-sync` can hold its lock for longer than the claim step waits for it. The worker then knows nothing about the stock, so it does not call the queues empty. It still exports and submits the pages it has claimed already. With `claim_ahead` it claims up to that many pages beyond the next slice while the lock is free, up to 500 more in each round, so that the exports can go on meanwhile. These claims run beside the exports and submits: a slice that finds enough claimed pages waits for no claim step. One claim step runs at a time, and a waiting slice has its turn after each. When a claim step fails, no other begins in that hold: the next hold first looks for what it took. These pages take no room under the caps until they are exported, their claims are in the hand-over file like all others, and a later hold takes those whose lease ends first. When no claimed page is left, the hold keeps its locks and tries again for up to 5 minutes from the first busy try, with a pause of 15 seconds after each: a new hold would read every journal again first, which takes about as long, and the fetcher may be at work again by then. A slice that is still being exported or submitted goes out before the next try. When the 5 minutes are up, the worker gives back every lock, keeps no room reserved and starts a new hold after 15 seconds, then 30, 60 and at most 120. After 30 minutes without a page submitted or settled, the job ends with `claims_locked`, and the scheduler queues another while BOINC is low.
- **Uncertain submits.** The jobs of a slice are written to PostgreSQL before the first submit. If the end of a submit is not known, the next hold looks each job up in the inventory and the journals. A job that is still `submitting` stops the worker until the BOINC host knows its end. After an hour the host's inventory step marks it submitted if its workunit exists, and a person settles the others ([A submit that stopped part way](batch-scheduler.md#a-submit-that-stopped-part-way-1698)). No job is submitted again on a guess.
- **Claims.** The worker writes the pages it claimed to the hand-over file before it exports them. The tick and the held-page archive read that file, so a new journal always has its claim. A tick takes the entries into its own state, and the worker then drops them. The worker leaves a page to the tick when its lease ends within the hour, when it has no claim, or when another plan has a journal of it.

### Settings

In `/etc/usnm/boinc-controller.json`, for the plan:

```json
{
  "plan": "<the main plan's name>",
  "app": "usnm_ocr",
  "low_unsent": 3000,
  "refill": {
    "live": false,
    "bad_job_gate_live": false,
    "controller_config": "/etc/usnm/boinc-priority-controller.json",
    "flags": "/etc/usnm/boinc-priority-controller.flags",
    "state_dir": "/var/lib/usnm-priority-controller",
    "handover": "/var/lib/usnm-controller-refill/main.json",
    "priority": true
  }
}
```

| Setting             | Default | Meaning                                                                                            |
| ------------------- | ------- | -------------------------------------------------------------------------------------------------- |
| `live`              | `false` | Refill the plan. Otherwise the worker only records what it would do.                               |
| `bad_job_gate_live` | `false` | Section 4's checks 1 to 4 run on the BOINC host. Without it the worker claims and submits nothing. |
| `handover`          |         | The file the plan's tick reads with `--refill-worker`. The paths must be the same.                 |
| `slice_pages`       | 500     | Pages in one export, at most 500. The first job is submitted sooner with less.                     |
| `hold_slices`       | 4       | Slices before the locks are given back, at most 60. Times `slice_pages`, at least two pages.       |
| `hold_pages`        |         | Pages before the locks are given back, 2 to 30,000. Without it, the plan's `--refill-cap`.         |
| `claim_ahead`       | 0       | Pages claimed beyond the next slice, at most 10,000, for when the fetcher holds its lock.          |
| `priority`          | `false` | Take the admission lock before other plans' ticks do, as the main plan's tick does.                |

The worker also reads from the inventory how the host's checks are set, and submits only when both are `1`.

`repo`, `admission_lock`, `tick_lock`, `side_by_side` and `paused` have the paths of the installed units as defaults.

`refused_tries` (default 3, from 2 to 10) is the refusal of a job on which it is settled as failed. `refusals_pause` (default 20) is how many jobs refused in a row stop the worker for the plan.

### Taking a plan over

Before this: stages 2 and 3 are installed, the bad-job checks are live on the BOINC host (`USNM_REFUSE_UNTESTED_KINDS=1` and `USNM_PAIRING_GATE=1` in `bridge.env`, [job-gate.md](job-gate.md)), its server image reports them in the inventory, and the ticks run side by side. The plan's flags file has `--dead-letter-failed`: without it the tick stops at a job that was given up, and the worker refuses the plan. Leave `gold_onboarding` in the plan's configuration.

1. As the database's owner, run [`refill.sql`](../../../scripts/onprem/queue/refill.sql) after `controller.sql`, before the new binary is installed: its `report` reads these tables too. Run it again when it changes: without `refill_refusals`, no hold gets further than the locks, and without `refill_holds.scans_missing` a hold that finds a scan missing fails before it exports. Giving a job up also needs the server image and the `onprem-step.sh` of the same release. With an older script the job waits an hour and is tried again. An older image marks no refusal as lasting, so none is counted. Install the binary, move the checkout, and run `install.sh`. It places `usnm-controller-refill-live.service` and does not enable it.
2. Open the ledger in `live` as section 10 says, with `usnm-controller-hold.service` running.
3. Add the `refill` settings with `live` still `false`, set `bad_job_gate_live` to `true`, and restart the three services.
4. Add `--refill-worker /var/lib/usnm-controller-refill/main.json` to the plan's flags file. From its next tick on, the tick claims, exports and submits nothing new for the plan. Wait for one such tick to end well: until then the worker stops with "no tick has run with --refill-worker yet".
5. Set `live` to `true`. Then run `systemctl disable --now usnm-controller-refill.service` and `systemctl enable --now usnm-controller-refill-live.service`.
6. Look at `usnm-controller report` and the service's journal. A refill that ends with `host_gate_off` claimed and sent nothing because a check on the host is off or in `preview`, or the server image is too old to say; the journal names it.

Between steps 4 and 5 nobody refills the plan, so keep that time short or start with a full queue.

### Handing it back

1. `systemctl disable --now usnm-controller-refill-live.service`. It ends after its running steps, which can take more than half an hour in the worst case. If it is killed, its steps still run to their end with the admission lock.
2. Settle what the last hold left, while the plan's flags and settings are still the worker's:

   ```sh
   systemd-run --wait --pipe --working-directory=/opt/usnm \
     --setenv=HOME=/root --setenv=USNM_SETTINGS_HOME=/root/.config/usnewsmap \
     /usr/local/bin/usnm-controller refill --settle \
     --database-file /etc/usnm/controller-service/location \
     --config /etc/usnm/boinc-controller.json
   ```

   It claims and submits nothing. If it fails, it says for which plan and why. After "is being submitted, or its submit is uncertain", wait for the BOINC host to settle the job and run it again. An open charge does not stop the tick, but it takes room from the ledger's other plans until a later settling.

3. Remove `--refill-worker` from the plan's flags file. The next tick takes over the claims that are left in the hand-over file, submits exported jobs that BOINC lacks, and refills again. Leave the hand-over file where it is.
4. Set `live` to `false`, and enable the shadow service again if it should watch.

A later take-over starts at step 3 of the list above.

### What stays with the tick

- While the worker has the plan, two repairs wait for the hand-back: exporting pages again after a missed deadline, and replacing another plan's abandoned reservation.
- If a page has two messages, the claim that came second makes one tick fail with the usual error. The next tick goes on.
- `archive_history.py reconcile` must not be run by hand for a page that is only in the hand-over file. Let a tick end first.
- If the summary of a killed claim step is overwritten by another plan's claim, the pages it took come back when their leases run out.
- `pause-timers.sh` does not wait for the worker. The worker starts no new hold while the timers are paused, and has the tick lock while one runs. Before work that needs quiet, wait for it: `flock /run/usnm-boinc-controller-tick.lock true`.

### Measuring it

`usnm-controller report` adds, for each plan: the holds and the pages submitted (`holds`, `refilled_pages`), pages per hour of hold time (`pages_per_hour`), slices whose end is not known (`open_slices`), and the 50th and 90th percentile of the lock waits (`lock_wait_secs`) and of the time from the start of a low period to its first submit (`submit_secs`). Compare them with the tick's figures in section 1 before a second plan is moved.

It also adds the jobs refused for good: those tried again (`refused_jobs`), given up (`given_up_jobs`) and left to an operator (`kept_refused_jobs`), the last reason (`last_refusal`), and whether the last refill job ended because of them (`refusals_paused`). `scans_missing` counts the pages that refill jobs set aside because [their kept scan was missing, or was not the one their job was made from](batch-scheduler.md#a-page-whose-kept-scan-is-missing-1698), once for each run of a job that looked. The count is on the hold (`refill_holds.scans_missing`), so it is there after a failed export too. The worker's log has the event `boinc_refill_refused`, with plan, reason and count, when a plan gets a reason that it did not have in the last day, and `boinc_refill_paused` when the worker stops. The feed-health check has no condition for them: it reads the tick's journals and the BOINC database, not this one. An alert has to match the events or the report.
