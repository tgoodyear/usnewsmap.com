# The readings table

`usnm-boinc readings` keeps one table of every attempt at reading a page on BOINC, failures included. It answers questions the kept text can't: which pages a reader failed on, how often and why, and with which model and settings each page was read.

A row is one page of one attempt. An attempt whose page list is gone has a single row with no page.

It isn't installed anywhere yet.

## Where it comes from

- **The exports of `db_purge`.** When BOINC removes finished work from its database, it writes the rows to `archives/result_archive_<time>.xml` and `wu_archive_<time>.xml`. It does so 30 days after the work finished, so the table is about 30 days behind.
- **The page lists** sent with the jobs, under the project's download directory. They hold the pages, the regions, the model and the settings. The file deleter keeps these files.

Work that reads no page (quality estimates, checks of a computer) is counted and left out.

## Running it

```sh
usnm-boinc readings --archives <project>/archives --download <project>/download --out <dir>
```

A run reads only the exports the table doesn't hold yet. It passes over the newest one while `db_purge` may still be writing it. It writes a new table, `readings-<UTC time>.parquet`, with the old rows and the new ones. Then it reads that table back and compares its attempts, by outcome, with the exports. Only when they agree does it point `current.json` at the new table. Read `current.json` first to find the table in use.

If a source can't be read, a count differs, or an export that was already read has changed size, the run fails and `current.json` stays as it was.

| Option               | Meaning                                                                                                                                                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `--withhold <file>`  | Workunit names, one per line, that stay out of the table, for a study that must not be looked at yet. Can be repeated                                                                                                          |
| `--keep <n>`         | Dated tables that stay, the new one included (7)                                                                                                                                                                               |
| `--from-scratch`     | Reads every export again. Jobs whose page lists have gone since then lose their pages, so compare the counts afterwards                                                                                                        |
| `--max-attempts <n>` | Takes no further export once the run has added this many attempts, to spread the first load over several runs. Exports are taken whole, oldest first; `waiting` in `current.json` counts those left. Not with `--from-scratch` |

An export is read once, so `--withhold` must name a study's work before its export is read. To let withheld work in when the study closes, run with `--from-scratch` and without the option.

## The columns

| Column                                             | Meaning                                                                                   |
| -------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `result_id`, `workunit_id`, `workunit`             | The attempt and its job in BOINC                                                          |
| `app_id`, `app_version`, `host_id`                 | What ran it and where                                                                     |
| `outcome`                                          | `ok`, `client_error`, `no_reply`, `not_needed`, `invalid` and BOINC's other outcomes      |
| `reason`                                           | Why it failed, as one fixed word; `unknown` when nothing matched                          |
| `exit_status`, `validate_state`                    | BOINC's codes                                                                             |
| `accepted`                                         | BOINC took this attempt as the job's result                                               |
| `sent`, `received`                                 | UTC                                                                                       |
| `cpu_seconds_job`, `pages_in_job`                  | For the whole job. The exports have no elapsed time and no time per page                  |
| `kind`                                             | The page list: `ocr_bundle`, `request` or `qwen`                                          |
| `doc_id`, `language`, `group`, `queued_for`        | The page, the language it was read as, the campaign's group and why the page was queued   |
| `scan_sha256`                                      | The scan that was read                                                                    |
| `reader`, `reader_version`, `model`, `settings`    | `tesseract` or `llama.cpp`, and what it ran with                                          |
| `image_digest`, `weights_digest`, `prompt_version` | The exact build                                                                           |
| `regions`, `region_boxes`                          | The regions the job gave, in the scan's pixels. Null for a page the reader divides itself |
| `export`                                           | The number in the name of the export the row came from                                    |

An `ok` attempt ran to its end. That says nothing about how good its text is.

No text from a volunteer's computer is kept, only the fixed word in `reason`. The table has host ids and no names or user ids. LoC's words, which some page lists carry, are left out too.
