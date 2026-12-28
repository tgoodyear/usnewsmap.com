# Page work: one table in place of claims

Status: proposal, 28 December 2026. Nothing here is built.

Today a page waits as a queue message. A plan _claims_ the message under a lease, and the claim is kept, renewed, ended or given back until the page is done. This document proposes one database row per piece of page work instead, with no lease. It changes section 3 of [controller-workers-design.md](controller-workers-design.md) for pages only: that document's controller jobs, plan leases and room reservations stay.

## Why claims exist, and what has changed

Leased messages suit many workers that compete for one queue and can vanish. Our own OCR nodes worked that way. They no longer read the queues: BOINC does all the OCR (`crates/usnm-boinc/src/claim.rs`, at `pull`). What is left is a few plans on one controller, already kept apart by the admission lock and by the check of each other's journals. BOINC keeps its own deadlines and retries once a job is submitted.

The same facts are now kept in several places:

| Record                                     | Says                                                |
| ------------------------------------------ | --------------------------------------------------- |
| `queued` and `outcomes` files (the ledger) | Which pages were asked for, and what became of them |
| Queue message                              | The page is waiting, or hidden under a lease        |
| Claim file and the plan's `state.json`     | Which plan holds the message, and until when        |
| Journal                                    | Which job the page is in                            |
| BOINC database                             | How that job is doing                               |

Most of the claim code keeps these in step: renewals, lost leases, pages answered while claimed, newer messages for a claimed page, and re-reads.

## What it costs

The main plan's log, 27 December 01:30 to 28 December 01:36 UTC:

| Phase                     | Runs | Minutes |
| ------------------------- | ---- | ------- |
| Export                    | 121  | 384     |
| Read journals             | 199  | 265     |
| Submit                    | 133  | 210     |
| **Claim**                 | 17   | 186     |
| Inventory                 | 79   | 104     |
| Push page lists           | 585  | 54      |
| **Retire settled claims** | 31   | 44      |
| Wait for admission        | 48   | 20      |
| **Renew claims**          | 30   | 15      |

- The three claim phases took 245 minutes, about a fifth of the time measured.
- 48 of 184 claim steps took nothing because `ocr-sync` held its lock.
- The steps received 155,100 messages to claim 62,162 pages. They hid 77,254 that could not be used yet.
- At the end of that day about 92,000 of 141,000 messages were hidden.

**What this will not fix.** Export, journal reads and submit took 859 minutes, and this proposal leaves them as they are. It should make refills steadier and the code smaller. It will not make a round fast by itself.

## Proposal

### The table

One row per piece of work, in the PostgreSQL database that holds the queues now:

| Column                                                                 | Meaning                                                                                |
| ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| `page`, `work`                                                         | Primary key. `work` is `first` for a first reading, or the name of a re-read list      |
| `state`                                                                | `waiting`, `assigned`, `submitted`, `done` or `failed`                                 |
| `blocked`                                                              | Why a waiting page can't go yet, such as no cached scan or no route. Empty when it can |
| `batch`, `batch_version`, `language`, `reason`, `queued_at`, `attempt` | As in the ledger's queued row                                                          |
| `plan`, `generation`, `job`                                            | Who took it, under which plan lease generation, and for which job                      |
| `outcome`, `cause`, `changed_at`                                       | How it ended, and when the row last changed                                            |

A second unique index allows one open row per page (`waiting`, `assigned` or `submitted`), whatever its `work`. That is today's rule, that a page has one outstanding request. It also makes `page_owners` unnecessary, which is still empty.

### Life of a row

1. The seeder or a request inserts the row as `waiting`.
2. The refill worker picks rows that are waiting and not blocked, priority first, with `FOR UPDATE SKIP LOCKED`. In the same transaction it sets `assigned` with its plan, generation and job ids.
3. It exports and submits as now. When BOINC has the workunit, the row becomes `submitted`.
4. `ocr-sync` imports the result and sets `done`, or `failed` with the cause.

`assigned` is needed because the page table and BOINC's tables are in two databases. No transaction can cover both.

### After a crash

An assigned row never expires by time. The next holder of the plan's lease has a higher generation. It waits for the old steps to end, as stage 4 does now, and then checks each assigned row from an older generation:

| Found for its job      | Then                                      |
| ---------------------- | ----------------------------------------- |
| A workunit             | `submitted`                               |
| A journal, no workunit | Submit that job again under the same name |
| Neither                | `waiting`                                 |

If the BOINC database can't be read, nothing changes.

### The `ocr-sync` lock

Taking pages would no longer need it. The claim holds that lock so that the ledger can't change while messages are checked against it. Here the row is both the message and the ledger entry, and a row lock is enough. If a result arrives for a page that is already assigned, `ocr-sync` sets `done`, and the export leaves the page out, as it does since #2731.

### Blocked pages

Today a page without a cached scan is received, hidden and received again. With `blocked` it is not looked at again until something changes. The step that changes it clears the reason: the scan fetcher when the scan arrives, the release when a language gets a route. A daily pass checks every blocked row again, in case a step missed one.

## What happens to each part of today's claims

| Today                                       | Then                                                       |
| ------------------------------------------- | ---------------------------------------------------------- |
| Claim, pop receipt, claim file              | The row, set to `assigned`                                 |
| Renew, lost lease                           | Gone                                                       |
| Release                                     | Set back to `waiting`                                      |
| Dead letter                                 | `failed`, with the cause                                   |
| Deadline retry                              | The same row, back to `waiting` with `attempt` raised      |
| Held pages                                  | The row stays `submitted` until the held result is settled |
| Re-read of an answered page                 | A new row with its own `work`                              |
| Retire a settled claim                      | Gone: `done` is the end                                    |
| Journals, admission lock, room reservations | Unchanged                                                  |

## Stages

Each stage has a rollback and a measured period before the next. New code is in Rust.

1. **Stop waiting with pages in hand.** The small change to today's tick in #2742. It needs none of the rest.
2. **Table in shadow.** Fill it from the ledger, the claims and the journals, and compare it each day. Nothing reads it. Rollback: drop it.
3. **Write to both.** Seeder, requests and `ocr-sync` update the rows as well as today's records. Go on after seven days without an unexplained difference. Rollback: stop the extra writes.
4. **Take pages from the table,** in the Rust refill worker, for the main plan only. This needs that worker live for the plan first (stage 4 of the controller design, now in shadow). Messages of pages it takes are hidden, so the old claim can't take them too. Rollback: set assigned rows back to `waiting`, show those messages again and return the plan to claims.
5. **The other plans, then remove the claims.** Delete the messages, the claim files and the claim code. The dashboard and the feed checks count rows instead of messages before this. After it there is no simple way back.

The ledger files keep being written throughout. They are the history, and what the table is rebuilt from.

## Risks

- **A restored database is out of date.** A missing row could send a page twice. The rule for the reservation ledger applies: all workers stay stopped until the rows are rebuilt from the ledger files, the journals and BOINC.
- **Two records disagree during stages 3 and 4.** The daily comparison names each page. Until stage 4 today's records win.
- **A blocked row nobody clears.** The daily pass finds it. Report the number of blocked pages by reason and age.
- **The database is down.** No page can be taken, as today. Collecting goes on from the journals.

## How we will know it works

- Must stay at zero: pages with two live jobs, and assigned rows whose job is neither in a journal nor in BOINC after a check.
- Time from low stock to the next submit, median and 90th percentile, against the week before.
- Hours a day with no queued jobs.
- Time to take pages for a refill. The present figure is 11 minutes on average.

## Open questions

- Should `work` name the OCR version, so that a new version can add rows for pages already done? That makes re-reads easy to list, but a release could then queue millions of pages. If so, adding rows for a version should be its own approved step.
- Should the journals move into this database later? Reading them took 265 minutes in the day measured, more than claiming.
