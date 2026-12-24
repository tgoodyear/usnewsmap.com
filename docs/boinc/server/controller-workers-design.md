# BOINC controller: from one tick to separate workers

Status: design only, 24 Dec 2026. No code or production change goes with this document.

Today a timer starts one process per plan, and that process does everything in order: read the inventory, collect, claim, export, submit, report. This document proposes separate long-running workers that take work from a queue in PostgreSQL. It builds on [host-locking-design.md](host-locking-design.md), which covers how to shorten the locks. Of that design, only stage 0 (lock telemetry) is built.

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

Add a table of controller jobs with the same shape as the scan fetcher's: `queued`, `claimed` with an expiring lease, `done`, or `exhausted` for an operator. Workers claim rows with `FOR UPDATE SKIP LOCKED`.

No new broker (NATS, RabbitMQ or Kafka). The Kafka client in this repository serves the search index build only. Reasons to stay with PostgreSQL:

- The claim path already depends on it, so it adds no new service that can fail.
- A room reservation and the job that uses it can commit in one transaction. A separate broker cannot do that.
- The volume is small: thousands of pages an hour.

`NOTIFY` wakes an idle worker. Notifications are lost while a worker is disconnected, so every worker also polls, about every 30 s. A lost notification then costs seconds, never work.

### A job says where to look, not what to do

The journals and the bridge's job records stay the record of truth. A queue row means "plan P may need a refill" or "job J has a result to collect". The worker reads the current state and decides. So:

- A row delivered twice is harmless: the second worker finds nothing to do.
- A lost or deleted table can be rebuilt from the journals.
- An uncertain submission is still settled by reconciling its record, as today. The queue never retries a submit by itself.

### The workers

| Worker  | Does                                 | Woken by                             | Must not wait for                             |
| ------- | ------------------------------------ | ------------------------------------ | --------------------------------------------- |
| Refill  | Claim, export, submit                | Unsent work below the low mark       | Collect, archive, reports                     |
| Collect | Spool out results, collect, settle   | Results returned                     | Refill of any plan                            |
| Renew   | Extend claim leases                  | Its own clock, well inside the lease | Anything that takes longer than a few seconds |
| Archive | Move settled journals out, in slices | Journal count above a mark           | It never stops another worker                 |
| Observe | Inventory, reports, health line      | Its own clock                        | Any lock                                      |

Rows carry a priority. Refill for an empty queue comes first.

### Limits that remain

- **Backpressure stays.** The refill still stops at the journal cap and the global workunit cap. A collect that falls far enough behind will still stop the refill, through the cap and not through the order of steps.
- **One plan's hand-off steps stay serial at first.** The per-plan hand-off lock is exclusive for a whole step. Until it is narrowed, a plan's refill can wait for one collect step, though not for a whole collect phase.
- **PostgreSQL becomes needed for collection too,** not just for claims. If it is down, workers finish the step they hold and wait.

## 4. What has to change first

- **`state.json`.** One process owns it for a whole tick and rewrites it whole. Two workers would overwrite each other. Each field needs one owning worker, or has to move to a table row updated under the plan's lease generation.
- **Room checks.** Admission makes two plans' room checks safe. The reservation ledger (L1 in the locking design) replaces it. This design puts the ledger in PostgreSQL, not in a JSON file, so a reservation is one transaction. The rules for when a charge is released do not change.
- **Page ownership.** The ownership check in L1 is still needed before two plans may export side by side. It becomes a unique row per page.
- **Fencing.** Every worker's writes carry the plan's lease generation, and the host refuses an old one, as it does today.

## 5. Stages

Each stage has a flag, a rollback and 24 hours of measurement before the next.

1. **Refill first, inside today's tick.** When unsent work is under the low mark, run the refill before collection, and give collection a time budget. No new process, table or lock. The backlog is still counted against the cap. Rollback: drop the flag.
2. **Job table in shadow.** The tick writes rows and a worker logs what it would have done. Nothing acts on them. Rollback: stop the worker.
3. **Reservation ledger.** Stages 1 and 2 of the locking design, with the ledger in PostgreSQL.
4. **Refill worker,** for one native plan and then the main plan. The tick stops refilling a plan that has the flag. Rollback: clear the flag once the worker's reservations are settled.
5. **Archive in slices.** Section 4 of the locking design. The main timer is no longer stopped for it.
6. **Collect and renew workers.** The timer then runs only a periodic check that rebuilds missing rows from the journals.

Stage 1 is worth doing alone: it needs none of the rest.

## 6. How we will know it works

- Time from "unsent below the low mark" to the next submit: p50 and p90. This is the main measure.
- Unsent jobs, and hours a day at zero.
- Failed claims and failed renewals, as a share of those run.
- Lock wait per lock, from the stage 0 telemetry.
- Must stay at zero: duplicate workunit names, pages exported by two plans, and uncertain submissions older than one reconcile.

Tests: the concurrency harness in the locking design, with workers killed between the reservation, the write-ahead record, the submit and the row's completion.

## 7. Open questions

- One controller process with several workers inside it, or one service per worker? Separate services restart and deploy on their own. One process is simpler to fence. This document leans to separate services.
- What time budget should collection have in stage 1? It should come from a replay of recent ticks, not a guess.
