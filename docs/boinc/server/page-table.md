# The page table

`usnm_pages.pages` in the queue database holds one row for each page and piece of OCR work: whether the page is waiting, done, failed or withdrawn, who asked for it, and its queue message. It is a shadow. `usnm-ingest page-table` fills it from the OCR ledger and compares the two, and nothing takes work from it or changes its behaviour because of it. The queues, the claims and the ledger decide everything, as before.

The reason for it: to learn which pages are outstanding, every step that needs to know lists and reads more than 13,000 ledger files. A query answers the same question from one index.

## What is in it

A page has one row for its first reading (`work` is `first`) and one for each re-read list that asked for it (`work` is the list's sha256). At most one of a page's rows is open.

| `state`                 | Meaning                                                                              |
| ----------------------- | ------------------------------------------------------------------------------------ |
| `waiting`               | Asked for, with no outcome yet. `blocked` is `unroutable` when no plan could take it |
| `assigned`, `submitted` | Reserved for a plan's claim and its BOINC job. Not filled yet                        |
| `done`                  | Imported, or imported before                                                         |
| `failed`                | Dead-lettered, or never sent                                                         |
| `withdrawn`             | Taken back                                                                           |
| `superseded`            | A later request of the page came before this one had an outcome                      |

**`waiting` includes pages a plan has claimed or sent out.** The loader reads the ledger and the queues' messages, not the claims or the journals. Don't use the count of waiting pages as the size of the backlog.

`message` is the queue's message, byte for byte, and `request` is its sha256. The ledger does not hold the messages, so the loader copies them from the queues. It hides and takes none. A row whose message was never in a queue when the loader ran has none.

`ledger_applied` names the ledger files in the table. `checks` has one report for each comparison.

## Setting it up

1. As the database's owner, run [`pages.sql`](../../../scripts/onprem/queue/pages.sql) in the queue database. It is safe to run again.
2. Run `usnm-ingest page-table --check` where `ocr-seed` runs, with the same settings (`USNM_CURATED_URL`, `USNM_OCR_QUEUE_URL`). It uses the role `ingest_producer`. The first run reads the whole ledger.

A ledger file is applied once, in the transaction that records its name, so a run that was cut off goes on where it stopped. Without `--check`, a run reads only the files it has not applied. `--ledger-cache <dir>` keeps copies of the files between runs, so that a check, which reads all of them, fetches only the new ones. A run fails if the ledger lists no files, or lacks one the table was filled from.

Files are applied by day, and requests before outcomes within a day. A file's name does not give its place, because some start with a time and some with a hash. A request that comes late still goes to its place among the page's rows, and takes the outcome that was its own. A row holds only the latest outcome of its request. So when a late request takes an outcome from an earlier row, that row is left `superseded` with none, even if it had another before. Only the page's latest request decides whether it is outstanding, so only that one is compared: use the ledger, not the table, for the history of earlier requests. An outcome that comes before every request of its page is counted in `no_request` and not kept. If its request arrives in a later run, the comparison reports the page as `open_differs` or `other_outcome`; to repair that, drop the schema and fill it again, which takes a few minutes.

## The comparison

`--check` reads the whole ledger, compares it with every page's rows, and records a report. It prints the report as JSON and fails if a page differs. `differences` counts the pages by kind:

| Kind            | Meaning                                                       |
| --------------- | ------------------------------------------------------------- |
| `not_in_table`  | The ledger has a request and the table has no row             |
| `not_in_ledger` | The table has a row and the ledger has no request             |
| `other_request` | The table's latest request is another one than the ledger's   |
| `open_differs`  | One says the page is outstanding and the other says it is not |
| `other_outcome` | The latest outcome differs                                    |

`messages` sorts the messages in the queues: `matched` ones belong to the page's open request, `closed` ones to a page with nothing open, and `other_time` ones to an earlier or later request of an open page.

## Undoing it

Stop the runs, then drop the schema: `DROP SCHEMA usnm_pages CASCADE`. Nothing else uses it.
