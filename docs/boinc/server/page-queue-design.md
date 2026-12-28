# Page work: one table in place of claims

Status: proposal, 28 December 2026. Nothing here is built.

Today a page waits as a queue message. A plan _claims_ the message under a lease, and the claim is kept, renewed, ended or given back until the page is done. This document proposes one database row per piece of page work instead, with no lease. It changes section 3 of [controller-workers-design.md](controller-workers-design.md) for pages only: that document's controller jobs, plan leases and room reservations stay.

## Why claims exist, and what has changed

Leased messages suit many workers that compete for one queue and can vanish. Our own OCR nodes worked that way. They no longer read the queues: the direct queue worker was retired in #966, and local OCR runs through BOINC only ([ocr-node.md](ocr-node.md)). The BOINC hand-off's `pull` (`crates/usnm-boinc/src/claim.rs`) is the reader that is left. What is left is a few plans on one controller, already kept apart by the admission lock and by the check of each other's journals. BOINC keeps its own deadlines and retries once a job is submitted.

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

- The three claim phases took 245 minutes, 17% of the 1,446 minutes the log covers.
- 48 of 184 claim steps took nothing because `ocr-sync` held its lock.
- The steps received 155,100 messages to claim 62,162 pages. They hid 77,254 that could not be used yet.
- At the end of that day about 92,000 of 141,000 messages were hidden.

**What this will not fix.** Export, journal reads and submit took 859 minutes, and this proposal leaves them as they are. It should make refills steadier and the code smaller. It will not make a round fast by itself.

## Proposal

### The table

One row per piece of work, in the PostgreSQL database that holds the queues now:

| Column                                             | Meaning                                                                                        |
| -------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `page`, `work`                                     | Primary key. `work` is `first` for a first reading, or the name of a re-read list              |
| `state`                                            | `waiting`, `assigned`, `submitted`, `done`, `failed`, `withdrawn` or `superseded`              |
| `blocked`                                          | Why no plan can take the page yet, such as no cached scan. Empty when one can                  |
| `message`, `request`                               | The exact queue message, with its score and time, and its hash. `request` names this request   |
| `batch_version`, `language`, `reason`, `queued_at` | As in the ledger's queued row                                                                  |
| `attempt`, `timeout_secs`                          | Which try this is, and the page deadline an operator approved for it, if any                   |
| `plan`, `generation`, `job`                        | Who took it, under which plan lease generation, and the job, once its journal exists           |
| `answered_at`, `outcome`, `cause`, `changed_at`    | When an answer came in while the row was assigned, how it ended, and when the row last changed |

The message is stored whole because the score is part of the job's ID, and the ledger's rows do not always keep it. The ledger's queued rows get the message as a new field before stage 2, or the table could not be rebuilt from them.

A second unique index allows one open row per page (`waiting`, `assigned` or `submitted`), whatever its `work`. That is today's rule, that a page has one outstanding request. It also makes `page_owners` unnecessary, which is still empty.

### How a row may change

Every change names the state and the `request` it expects, and does nothing if the row has moved on. So a late write can't reopen a finished row or settle a newer request. A change made for a plan also locks the plan's lease row for share and compares the generation, as section 5 of the controller design requires. A generation stored in the row would not stop a stale worker by itself.

1. The seeder or a request inserts the row as `waiting`.
2. The refill worker picks waiting rows that are not blocked and that its plan may take, priority first, with `FOR UPDATE SKIP LOCKED`. It sets `assigned` with its plan and generation. There is no job yet.
3. It exports as now, reads the journals, and sets `job` where the journal holds the row's exact message.
4. It submits as now. When BOINC has the workunit, the row becomes `submitted`.
5. `ocr-sync` imports the result and sets `done`, or `failed` with the cause.

`assigned` is needed because the page table and BOINC's tables are in two databases. No transaction can cover both.

**What a plan may take.** `blocked` is only for reasons that hold for every plan. The checks that differ by plan stay in the pick: its languages, its manifest and the engines it can route to (`crates/usnm-boinc/src/claim.rs`, in the verdict). A row that one plan must leave is still open to another. The status page counts those apart from blocked rows.

**An answer for a page that is assigned.** `ocr-sync` sets `answered_at` and leaves the state alone, so the plan keeps the page until its own job is accounted for. The export leaves out an answered page, as it does since #2731, and the submit step checks again just before it sends. The plan then closes the row: `done` if its job was never submitted, or `submitted` if it was or may have been. A submitted row that is already answered becomes `done` when its job settles.

**A second try.** The seeder and `ocr-requeue` may ask again for a page that failed, under the rules they have now. The same row goes from `failed` to `waiting` with the new message and request, and `attempt` goes up. Doing it twice changes nothing. The earlier try stays in the ledger.

**A deadline retry.** A higher `attempt` alone would build the same job again. The operator's record with the new deadline (`DeadlineRetry` in `claim.rs`) stays, and `timeout_secs` carries it. The row goes back to `waiting` only with that record.

**A re-read of a page whose result is held.** The old row is still `submitted`, because a held result is not imported. In one transaction, and only after the check of the held-pages list that `enqueue.rs` makes today, the old row becomes `superseded` and the re-read's row is inserted. If the held result is released later, it carries the old request. It can then be imported as a reading, but it can't settle the new row.

**A withdrawal.** `ocr-withdraw` sets `withdrawn` on waiting rows only. It leaves assigned and submitted rows alone and reports them. Another plan can then queue the page.

### After a crash

An assigned row never expires by time. Before a refill worker picks anything, it waits for its plan's earlier steps to end, as sections 10 and 11 of the controller design describe. It then checks every assigned row of the plan, those of the current generation included, because a restarted worker can keep its generation.

It looks for a journal with the page and the row's exact message. A workunit's name is not enough: the job ID leaves out the time of the request and the plan, so an earlier failed try can have the same ID.

| Found for the row's request                   | Then                                                                  |
| --------------------------------------------- | --------------------------------------------------------------------- |
| No journal                                    | `waiting`                                                             |
| Journal `prepared`                            | Finish the export                                                     |
| Journal `reserved`, no workunit               | Submit it                                                             |
| Journal `submitting`                          | Keep the row, and reconcile the job as today. Never submit on a guess |
| Journal submitted                             | `submitted`                                                           |
| Journal `published` or `failed`               | Close the row with that outcome                                       |
| Only a journal or workunit of another request | Leave the row assigned, and settle the older try first                |

If the journals or the BOINC database can't be read, nothing changes.

### Keeping the ledger and the table in step

The ledger files are written to object storage, so a file and its rows can't be committed together. The file is written first. Its rows are then applied in one transaction, which also records the file's name in a second table, `ledger_applied`. Applying a file twice changes nothing.

A crash between the two leaves a file that isn't recorded. Every writer, and the refill worker before it picks, first lists the ledger files and applies those that are missing, oldest first. If it can't list them, it takes no pages. A request is then late at worst, and an outcome is never missed by a pick.

### The `ocr-sync` lock

Taking pages would no longer need it. The claim holds that lock so that the ledger can't change while messages are checked against it. Here the pick reads one row, and the row lock and the conditions above are enough.

### Blocked pages

Today a page without a cached scan is received, hidden and received again. With `blocked` it is not looked at again until something changes. The step that changes it clears the reason: the scan fetcher when the scan arrives, or the release when its batch is published. A daily pass checks every blocked row again, in case a step missed one.

## What happens to each part of today's claims

| Today                                       | Then                                                                             |
| ------------------------------------------- | -------------------------------------------------------------------------------- |
| Claim, pop receipt, claim file              | The row, set to `assigned`                                                       |
| Renew, lost lease                           | Gone                                                                             |
| Release                                     | Set back to `waiting`                                                            |
| Dead letter                                 | `failed`, with the cause                                                         |
| Deadline retry                              | The same row, back to `waiting`, with the operator's record                      |
| Held pages                                  | The row stays `submitted` until the result is settled or a re-read supersedes it |
| Re-read of an answered page                 | A new row with its own `work`                                                    |
| Retire a settled claim                      | Gone: `done` is the end                                                          |
| Journals, admission lock, room reservations | Unchanged                                                                        |

## Stages

Each stage has a rollback and a measured period before the next. New code is in Rust.

1. **Stop waiting with pages in hand.** The small change to today's tick in #2742, merged on 28 December. It needs none of the rest.
2. **Table in shadow.** Fill it from the ledger, the exact messages in the queues, the claims and the journals, and compare it each day. Nothing reads it. Rollback: drop it.
3. **Write to both.** Every step that changes today's records changes the rows too: the seeder, requests, `ocr-requeue`, `ocr-withdraw`, `ocr-sync`, and the claim, release and dead-letter steps. Go on after seven days without an unexplained difference. Rollback: stop the extra writes.
4. **Take pages from the table,** in the Rust refill worker, for the main plan only. This needs that worker live for the plan first (section 11 of the controller design, now in shadow). Both paths now use one ownership check. The old claim takes a message only if it can move the page's row from `waiting` to `assigned` for its own plan, and gives the message back if it can't. That holds until the row is settled, however long a message was hidden. Rollback: stop the plan's refill, let its steps end, settle its assigned rows as after a crash, and return the plan to claims. The old claim keeps the row check for as long as any row is open.
5. **The other plans, then remove the claims.** This waits until the refill worker can do what those plans need: native hosts with their pause check, cohorts and re-read lists. It refuses them today. The tick and the held-page archive must also read rows instead of the claim hand-over file, and the dashboard and the feed checks must count rows. Then delete the messages, the claim files and the claim code. After that there is no simple way back.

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
- Ledger files not yet applied, and the age of the oldest.

## Open questions

- Should `work` name the OCR version, so that a new version can add rows for pages already done? That makes re-reads easy to list, but a release could then queue millions of pages. If so, adding rows for a version should be its own approved step.
- Should the journals move into this database later? Reading them took 265 minutes in the day measured, more than claiming.
