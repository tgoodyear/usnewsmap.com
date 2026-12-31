# The page table

`usnm_pages.pages` in the queue database holds one row for each page and piece of OCR work: whether the page is waiting, done, failed or withdrawn, who asked for it, and its queue message. It is a shadow. `usnm-ingest page-table` fills it from the OCR ledger and compares the two. With [one setting](#writing-from-the-steps) on, the steps that change the ledger or a claim write to it as well. Nothing takes work from it or changes its behaviour because of it. The queues, the claims and the ledger decide everything, as before.

The reason for it: to learn which pages are outstanding, every step that needs to know lists and reads more than 13,000 ledger files. A query answers the same question from one index.

## What is in it

A page has one row for its first reading (`work` is `first`) and one for each re-read list that asked for it (`work` is the list's sha256). At most one of a page's rows is open.

| `state`      | Meaning                                                                              |
| ------------ | ------------------------------------------------------------------------------------ |
| `waiting`    | Asked for, with no outcome yet. `blocked` is `unroutable` when no plan could take it |
| `assigned`   | Claimed for BOINC. Filled only while the steps write to the table                    |
| `submitted`  | Has a BOINC job. Not filled yet                                                      |
| `done`       | Imported, or imported before                                                         |
| `failed`     | Dead-lettered, or never sent                                                         |
| `withdrawn`  | Taken back                                                                           |
| `superseded` | A later request of the page came before this one had an outcome                      |

**`waiting` can include pages a plan has claimed or sent out.** The loader reads the ledger and the queues' messages, not the claims or the journals. So a claim made while the setting was off, or whose write failed, leaves its row `waiting`. A claim whose lease ran out leaves its row `assigned`. Don't use either count as the size of the backlog. `plan`, `generation`, `job` and `answered_at` are not filled yet.

`message` is the queue's message, byte for byte, and `request` is its sha256. The ledger does not hold the messages, so the loader copies them from the queues. It hides and takes none. A row whose message was never in a queue when the loader ran has none.

`ledger_applied` names the ledger files in the table. `checks` has one report for each comparison.

## Setting it up

1. As the database's owner, run [`pages.sql`](../../../scripts/onprem/queue/pages.sql) in the queue database. It is safe to run again.
2. Run `usnm-ingest page-table --check` where `ocr-seed` runs, with the same settings (`USNM_CURATED_URL`, `USNM_OCR_QUEUE_URL`). It uses the role `ingest_producer`. The first run reads the whole ledger.

A ledger file is applied once, in the transaction that records its name, so a run that was cut off goes on where it stopped. Without `--check`, a run reads only the files it has not applied. `--ledger-cache <dir>` keeps copies of the files between runs, so that a check, which reads all of them, fetches only the new ones. A run fails if the ledger lists no files, or lacks one the table was filled from.

Files are applied by day, and requests before outcomes within a day. A file's name does not give its place, because some start with a time and some with a hash. A request that comes late still goes to its place among the page's rows, and takes the outcome that was its own. A row holds only the latest outcome of its request. So when a late request takes an outcome from an earlier row, that row is left `superseded` with none, even if it had another before. Only the page's latest request decides whether it is outstanding, so only that one is compared: use the ledger, not the table, for the history of earlier requests. An outcome that comes before every request of its page is counted in `no_request` and not kept. If its request arrives in a later run, the comparison reports the page as `open_differs` or `other_outcome`; to repair that, drop the schema and fill it again, which takes a few minutes.

## Writing from the steps

With `USNM_PAGE_TABLE_WRITE=1`, each step changes today's records first and the table right after:

| Step                                                                 | What it writes                                                                                        |
| -------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `ocr-seed`, `ocr-enqueue`, `ocr-requeue`, `ocr-withdraw`, `ocr-sync` | The rows of each ledger file it creates, with the file's name in `ledger_applied`, in one transaction |
| `ocr-seed`, `ocr-enqueue`, `ocr-requeue`                             | The messages it is about to send                                                                      |
| `claim pull`                                                         | To `assigned`, with the time of the claim                                                             |
| `claim release`                                                      | To `waiting`                                                                                          |
| `claim dead-letter`                                                  | An open row to `failed`, with cause `permanent`. The outcome comes from the ledger                    |
| `claim deadline-retry`                                               | `timeout_secs`. The claim is still held, so the state stays                                           |

A claim step changes a row only if it is still open and still asks for the same message. A released message can be claimed again, so the row also keeps the time of the latest claim it was told of, and a write about an older claim does nothing. A repeated write does nothing either.

A failed write never fails its step. A ledger file may hold a step for 10 seconds, and a claim step for 5, plus up to 5 to read back the claims it ended. After a failure an ingest command leaves the table alone for five minutes, so a table that is down costs it that wait once every five minutes. Each failure is logged as a warning that starts with `page table:`.

What a step could not write, the daily run applies, if it was in the ledger. Until then the table is behind. An outcome whose request the table does not have yet is left to the daily run too, because a file is applied only once. A claim, release or deadline that could not be written is not made up for, but the page's outcome closes its row all the same.

The BOINC steps that write a few ledger rows themselves (cohort reservations, controller retries, and re-reads and claims settled by `claim retire-settled`) don't write to the table. The daily run applies those files.

To turn it on, in this order:

1. Run the current [`pages.sql`](../../../scripts/onprem/queue/pages.sql) again as the database's owner. It adds the column `claimed_at` and lets the role `boinc_claim` change who holds a page.
2. Install the `usnm-ingest` build, and run `usnm-ingest page-table --check` with it.
3. Install the hand-off image and `onprem-step.sh`. An `onprem-step.sh` older than the setting refuses a `handoff.env` that has it.
4. Add `USNM_PAGE_TABLE_WRITE=1` to the ingest settings: `ingest-env.sh --page-table`, or the line by hand. Only where the steps write the production ledger: rows of any other ledger make the daily run fail.
5. Add the same line to `handoff.env`. Its `QUEUE_URL` must be the PostgreSQL one.

To turn it off, remove both lines. The table is then a shadow filled by the daily run, as before, and nothing has to be repaired. Rows left `assigned` get their state from the ledger when their pages are answered. Remove the line from `handoff.env` before going back to an older `onprem-step.sh`.

## The comparison

`--check` reads the whole ledger, compares it with every page's rows, and records a report. It prints the report as JSON and fails if a page differs without a known reason. Pages that differ are compared again, up to three times, with the ledger files written since. `differences` counts those that still differ, by kind:

| Kind                          | Meaning                                                                                           |
| ----------------------------- | ------------------------------------------------------------------------------------------------- |
| `not_in_table`                | The ledger has a request and the table has no row                                                 |
| `not_in_ledger`               | The table has a row and the ledger has no request                                                 |
| `other_request`               | The table's latest request is another one than the ledger's                                       |
| `open_differs`                | One says the page is outstanding and the other says it is not                                     |
| `other_outcome`               | The latest outcome differs                                                                        |
| `other_cause`                 | The outcome is the same and its cause differs                                                     |
| `other_state`                 | The row's state is not the one its outcome gives                                                  |
| `dead_letter_without_outcome` | The claim step dead-lettered the page more than 24 hours ago, and the ledger still has no outcome |

`explained` counts the pages that differed for a known reason, which are not in `differences`:

| Kind                     | Meaning                                                                                          |
| ------------------------ | ------------------------------------------------------------------------------------------------ |
| `changed_during_check`   | The page no longer differed when it was compared again                                           |
| `dead_letter_on_its_way` | The claim step dead-lettered the page in the last 24 hours, and `ocr-sync` has not read that yet |

**The comparison can't see a write that a step missed**, because the run applies the ledger's missing files before it compares. Read `loaded` for that: `files` is how many files no step had applied, and `samples` names the first five. The run's log names every one (`applied a ledger file`). With the setting on, expect only the files of the BOINC steps named above. The claims are not compared with anything.

Before anything reads the table to make a decision, it must go seven days with no unexplained difference and no unexpected file. This lists the last days' checks:

```sql
SELECT at, report->'check'->'differences' AS differences, report->'check'->'explained' AS explained,
       report->'loaded'->'files' AS files, report->'loaded'->'samples' AS samples
FROM usnm_pages.checks WHERE at > now() - interval '8 days' ORDER BY at;
```

`messages` sorts the messages in the queues: `matched` ones belong to the page's open request, `closed` ones to a page with nothing open, and `other_time` ones to an earlier or later request of an open page.

## Undoing it

[Turn the setting off](#writing-from-the-steps) and stop the runs, then drop the schema: `DROP SCHEMA usnm_pages CASCADE`. Nothing else uses it.
