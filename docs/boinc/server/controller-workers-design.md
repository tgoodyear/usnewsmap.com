# BOINC controller: from one tick to separate workers

Status, 25 Dec 2026: stage 1 is built. Stage 2 is built as the crate [`usnm-controller`](../../../crates/README.md); the last section says how to install it. Of stage 0, the CI set (check 1), the exporter build on each job, the refusal of untested kinds of job for version 106 (part of check 2), the first batch (3), the pattern stop (4) and the recall command (6) are built: [job-gate.md](job-gate.md). All but the CI set and the recall are behind settings that are off by default, and a recall only lists until told to cancel. The rest is design only.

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
- **One plan's hand-off steps stay serial at first.** The per-plan hand-off lock is exclusive for a whole step. Until it is narrowed, a plan's refill can wait for one collect step, though not for a whole collect phase.
- **PostgreSQL becomes needed for collection too,** not just for claims. If it is down, workers finish the step they hold and wait.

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
3. **Reservation ledger.** Stages 1 and 2 of the locking design, with the ledger in PostgreSQL.
4. **Refill worker,** for the main plan first, then a native plan once it has the pause check from stage 1. Needs separate state, the lease holder and the ledger from section 5. The tick stops refilling a plan that has the flag. Rollback: clear the flag once the worker's reservations are settled.
5. **Archive in slices.** Section 4 of the locking design, after its split of the host locks (L2). Only the plan being archived pauses.
6. **Observe, collect and renew workers.** Observe comes first, since it writes the rows that wake the others. Renew needs the short claim-shard locks (L3), or it would wait behind whole hand-off steps. The timer then runs the periodic check that rebuilds missing rows, and gold and spot work until those have a worker.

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
