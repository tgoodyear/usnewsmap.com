# The readings table

`usnm-boinc readings` keeps one table of every attempt at reading a page on BOINC, failures included. It answers questions the kept text can't: which jobs failed, how often and why, which pages were in them, and with which model and settings each page was read.

A row is one page of one attempt. `job_outcome` and `job_reason` are the attempt's, the same on all its rows. A job can finish as `ok` with an error on one of its pages. The exports don't show that and neither does this table, so don't count failed pages from it. An attempt whose page list is gone has a single row with no page.

It isn't installed anywhere yet.

## Where it comes from

- **The exports of `db_purge`.** When BOINC removes finished work from its database, it writes the rows to `archives/result_archive_<time>.xml` and `wu_archive_<time>.xml`. It does so 30 days after the work finished. It finishes an export after 1000 jobs (`--max_wu_per_file`) or when its daemon stops, and a run reads only finished exports, so the table is 30 days behind plus the time to fill one export. The number of exports doesn't matter to a run: it takes every finished one it hasn't read, oldest first.
- **The page lists** sent with the jobs, under the project's download directory. They hold the pages, the regions, the model and the settings. The file deleter keeps these files.

Work that `boinc/scripts/archive_history.py db` removed from the database never reaches `db_purge`. It is in that tool's own archive and not in this table, so a count from the table can be too low for a time when the tool ran.

`db_purge` writes a job after its attempts. When it is stopped in between, the job is in a later export, and the run looks for it there. If no finished export holds it yet, the run fails and a later one succeeds.

When it is stopped while it writes an attempt, the export holds only part of it, or only its line in the index beside the results (`result_index_<time>.xml`). BOINC's database may have dropped the attempt already. `missing` in `current.json` lists the attempts that are named this way and that no export has given whole. The table lacks them, so check that list before relying on a count. A finished export must hold exactly the attempts its index names, or the run fails.

Work that reads no page (quality estimates, checks of a computer) is counted and left out. `other` in `current.json` lists its attempts, so that one an export gave whole isn't called missing when a later export only names it.

## Running it

```sh
usnm-boinc readings --archives <project>/archives --download <project>/download --out <dir>
```

A run reads only the exports the table doesn't hold yet. It passes over the newest one while `db_purge` may still be writing it. It writes a new table, `readings-<UTC time>.parquet`, with the old rows and the new ones. Then it reads that table back and compares its attempts, by outcome, with the exports. Only when they agree does it point `current.json` at the new table. Read `current.json` first to find the table in use.

If a source can't be read, a count differs, an older export has lost one of its two files (or both, with an index file still there), or an export that was already read has changed size or is gone, the run fails and `current.json` stays as it was.

| Option               | Meaning                                                                                                                                                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `--withhold <file>`  | Workunit names, one per line, that stay out of the table, for a study that must not be looked at yet. Can be repeated                                                                                                          |
| `--keep <n>`         | Dated tables that stay, the new one included (7, at least 2)                                                                                                                                                                   |
| `--from-scratch`     | Reads every export again. Jobs whose page lists have gone since then lose their pages, so compare the counts afterwards                                                                                                        |
| `--max-attempts <n>` | Takes no further export once the run has added this many attempts, to spread the first load over several runs. Exports are taken whole, oldest first; `waiting` in `current.json` counts those left. Not with `--from-scratch` |

An export is read once, so `--withhold` must name a study's work before its export is read. What it kept out stays out, also when `db_purge` writes it again, and `current.json` lists those attempts. To let withheld work in when the study closes, run with `--from-scratch` and without the option.

`--from-scratch` also fails when an export the table was made from has changed or is gone, because the new table would lack its work. If that is what you want, move `current.json` away first.

## The columns

| Column                                             | Meaning                                                                                                                                                                                                                                                 |
| -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `result_id`, `workunit_id`, `workunit`             | The attempt and its job in BOINC                                                                                                                                                                                                                        |
| `app_id`, `app_version`, `host_id`                 | What ran it and where                                                                                                                                                                                                                                   |
| `job_outcome`                                      | `ok`, `client_error`, `no_reply`, `not_needed`, `validate_error` and BOINC's other outcomes                                                                                                                                                             |
| `job_reason`                                       | Why it failed, as one fixed word: from BOINC's exit status, then the line the worker writes about its own failure, then the rest of its log. `unknown` when nothing matched                                                                             |
| `exit_status`, `validate_state`                    | BOINC's codes                                                                                                                                                                                                                                           |
| `accepted`                                         | BOINC took this attempt as the job's result                                                                                                                                                                                                             |
| `sent`, `received`                                 | UTC                                                                                                                                                                                                                                                     |
| `cpu_seconds_job`, `pages_in_job`                  | For the whole job. The exports have no elapsed time and no time per page                                                                                                                                                                                |
| `kind`                                             | The page list: `ocr_bundle`, `request`, `qwen`, `ndlocr` or `surya`                                                                                                                                                                                     |
| `doc_id`, `language`, `group`, `queued_for`        | The page, the language it was read as, the campaign's group and why the page was queued                                                                                                                                                                 |
| `batch`                                            | The batch the scan came in, where the list names it. A Penn State page has an id like LoC's, and only its batch (`psu_...`) tells them apart                                                                                                            |
| `scan_sha256`                                      | The scan that was read                                                                                                                                                                                                                                  |
| `reader`, `reader_version`, `model`, `settings`    | `tesseract`, `llama.cpp`, `ndlocr-lite` or `surya`, and what it ran with. `model` is null when the computer chose between several; `settings` then lists them. `page_mode`, `slots` and `crops=precut:<format>` are there only for a job that used them |
| `image_digest`, `weights_digest`, `prompt_version` | The exact build                                                                                                                                                                                                                                         |
| `regions`, `region_boxes`                          | The regions the job gave, in the scan's pixels. Null for a page the reader divides itself                                                                                                                                                               |
| `export`                                           | The number in the name of the export the row came from                                                                                                                                                                                                  |

Three of the words say why a program did not do its work on a computer. `program_blocked` means that Windows refused to start it (error `0x11c7`). `program_missing` means that its file, or on Windows a library that it needs, was not there. `no_usable_gpu` means that the main program ran but got no usable GPU: there was none, or the check for one failed. `start` is any other failure to start. For a `usnm_qwen` task the first two also cover `llama-server`, the program that lists the GPUs and reads the page, when the app version reports `program` in its failure line. An older version gives `no_usable_gpu`, `model_start` or `reader_failure` there. Rows from before these words were added have `start` for both, until a run with `--from-scratch`.

An `ok` attempt ran to its end. BOINC may still have judged it invalid, which `validate_state` shows, and it says nothing about how good its text is.

No text from a volunteer's computer is kept, only the fixed word in `job_reason`. The table has host ids and no names or user ids. LoC's words, which some page lists carry, are left out too.
