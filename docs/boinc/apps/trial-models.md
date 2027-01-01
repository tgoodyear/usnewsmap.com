# Trial readings of new Tesseract models

A trial reads the same page scans with one or more new Tesseract models on volunteers' computers,
to find out whether a model is better than production's `eng`. Its results are for study only.

One workunit is one page. One computer reads the page with `eng` from the worker's image (the
control), then with each new model, using the same engine and the same options. A difference
between two readings of a page is then a difference between the models, not between computers.

Trials use the app `usnm_ocr`, in batch 1, with one result per page. Each unit is pinned to one app
version. Its name is `usnm_trial_<sha256 of the job>`.

## Why the models are sent and not built in

A worker image holds the production models, and `models.lock` lists them. Building a new model into
it would mean an image, an app version, a version checkout and a gold check for every candidate.

A trial sends the `.traineddata` files as input files of the job instead. The worker checks each
file's size and sha256, and puts it in a tessdata directory of its own. The worker needs to be
able to read trials once. After that, the next model needs no release and no server roll.

The model files are in the project's public download tree once they are submitted, so anyone can
download them. Don't send a model that must stay private.

## What keeps a trial out of production

- The job has a file and a format of its own (`trial.json`). It isn't an OCR job, and an OCR job
  isn't a trial.
- `trial submit` makes no job record, ledger row, plan scope or trust entry. Production collection
  refuses a result that has no record of its submission.
- Batch 1 sends the results to `results/1`, not to `results/0`, where production's pages go. The
  batch inventory lists the names in both, but looks only at files of jobs in its journals, and a
  trial isn't one. The [version checkout](version-checkout.md) uses the same batch.
- `trial collect` has no option for a store, a ledger or a trust file. It reads only its own
  campaign's names in the spool, and marks every row `"use": "study"`.
- The controller's key can't start the trial steps. An operator starts them.

Workers built before trials existed don't know `trial.json` and fail such a unit without a reading.
The version pin means they aren't sent one. `usnm_ocr_native` is another app: it gets no trials,
and its worker refuses the file. So most Windows computers take no part, and neither does an Intel
Mac while its container version is on hold.

A volunteer gets normal credit for a trial. A model that fails is part of the result and doesn't
fail the unit. A control that fails does fail the unit, and BOINC then sends it again, at most 4
times in all.

## Before the first trial

1. Build the `usnm_ocr` container app from a commit that has trials, with the next unused version
   number. A build made earlier can't read them.
2. Sign it and [publish it on hold](app-release.md#held-versions) for every platform that has the
   live version.
3. Roll the server image, so that the `trial-submit` and `trial-collect` steps exist.
4. Take the version through the [version checkout](version-checkout.md), including the
   `min_version` check, so that production units pinned to the live version stay loaded.
5. Release the version on every container platform before any trial without a target. A computer
   with no version for a unit can otherwise get no `usnm_ocr` work in that request.

## Send a model

### 1. Stage

The page list has one JSON object per line:

```text
{"doc_id":"sn00000000_1900-01-01_ed-1_seq-1","scan":"keep/BATCH/sn00000000/1900-01-01/1/1.jp2","production_text_sha256":"SHA256"}
```

- `doc_id` names the page's files: at most 128 letters, digits, `_` and `-`.
- `scan` is a path under a directory of `--scans`. For a kept scan it starts with `keep/` or
  `buffer/`. The scan can be a JP2 or another format the OCR worker reads.
- `production_text_sha256` is the sha256 of the text production has for the page, when it is known.
  Collection then says whether the control is the same text. It can be left out.

`trial stage` runs by hand, where the scans can be read. It writes nothing to the scans. `--scans`
takes one directory or several, separated by colons, and the first that holds a scan is used.

```sh
usnm-boinc trial stage --root CAMPAIGN_DIR --scans SCANS_DIR --pages pages.jsonl \
  --model news_a=news_a.traineddata --model news_b=news_b.traineddata \
  --campaign news-models-1 --engine-image sha256:DIGEST --engine-base sha256:DIGEST \
  --max-pages 100
```

`--engine-image` is the digest of the worker image in the app version. `--engine-base` is the
Tesseract image it was built on, exactly as the worker image records it in `USNM_TESSERACT_IMAGE`.
The worker refuses a job that names another base. A campaign has 1 to 8 models of at most 64 MiB
each. A model's name is 1 to 32 of `a-z`, `0-9` and `_`, and can't be `eng`.

`campaign.json` then holds what is needed to make the same units again: the engine, the control and
its checksum, each model's checksum, each page's scan, checksum and unit name, and the settings of
every submit. The models are copied to `models/`. Pages that can't be sent are listed with the
reason.

### 2. Submit

The campaign must be in `trial/CAMPAIGN` on the project's share. First send a few pages to the
project's own computers, one computer for each kind of processor:

```sh
boinc/scripts/onprem-step.sh --env prod --target bridge --step trial-submit \
  --var TRIAL_CAMPAIGN=news-models-1 --var TRIAL_APP_VERSION_NUM=VERSION \
  --var TRIAL_MIN_FREE_GIB=GIB --var TRIAL_MAX=3 --var TRIAL_TARGET_HOST=HOST --wait-mins 30
```

Compare the control with production's text, and look at the seconds and the peak memory of each
reading. A large float model may need more memory than the 1536 MiB the unit declares.

Then send at most 24 units without a target, and check that at least 2 computers returned some.
After that, send chunks of about 500. Before each chunk, check the free space of the download tree
and that production's queue and completed count haven't fallen. Trial units count as `usnm_ocr`
work, so they can slow production's refill.

The step refuses to start when the download tree has less than `TRIAL_MIN_FREE_GIB` free.
`TRIAL_PRIORITY` can't be above 0, the priority of the bulk work.

The step looks for the scans in the directories that the host's `kept-scans` file lists, or in
`/project/handoff-scans` when the host has no such file. `TRIAL_SCANS` names others, separated by
colons, as the step's container sees them. A scan that isn't the staged one stops the submit.

Running the step again sends only pages that haven't been sent. `submitting` is written in the
page's directory before the unit is made, and becomes `submitted` after. A page left at
`submitting` is skipped until a person looks for its unit name on the server. Delete the marker if
the unit isn't there, or rename it to `submitted` if it is.

### 3. Collect

```sh
boinc/scripts/onprem-step.sh --env prod --target bridge --step trial-collect \
  --var TRIAL_CAMPAIGN=news-models-1 --var TRIAL_SPOOL=/project/usnmocr/results/1 --wait-mins 30
```

It writes `out/<doc id>/<model>.txt` and `.xml` (ALTO) for each reading, with `eng` for the control,
and `out/index.jsonl` with one line per page. It can be run again as more results arrive.

| Status          | Meaning                                                                     |
| --------------- | --------------------------------------------------------------------------- |
| `collected`     | the result is whole and is of this job; `readings` has each model's outcome |
| `refused`       | the files are damaged, or are of another job; `reason` says what was wrong  |
| `failed`        | BOINC gave up on the unit                                                   |
| `pending`       | submitted, with no result yet                                               |
| `uncertain`     | left at `submitting`                                                        |
| `not_submitted` | staged only                                                                 |
| `not_staged`    | the page couldn't be sent                                                   |

`control_is_production_text` is `false` when the control differs from production's text, and `null`
when the page list gave no text. Such a page is reported and kept.

What the numbers of a reading mean:

- `seconds` is how long the engine ran. Each time the computer pauses the task adds at most 5
  seconds. Computers differ, so compare models only within a page.
- `peak_rss_kib` is the highest memory use seen. The worker looks about 10 times a second, so the
  true peak can be higher.
- Either is `null` when it isn't known. It is never 0.

A unit that is stopped and started again begins at the control. With five readings at about 70
seconds each, that is up to 6 minutes of work lost.

## Clean up

The assimilator's files and the scans and models in the download tree stay until someone deletes
them. BOINC's `file_deleter` removes only each unit's `trial.json`, because campaigns share the
rest. Each computer also keeps the models it was sent, for its later units.

When a campaign is collected and no unfinished unit of **any** campaign uses them, its
`usnm_trial_scan_<sha256>` and `usnm_trial_model_<sha256>` files can go. Ask for approval first.

## Stop a trial

1. Stop submitting.
2. Cancel the campaign's unsent units.
3. Put the version [on hold](app-release.md#held-versions). `app-version-hold.php` refuses while
   unfinished units are pinned to it.

Targeted units that stay unsent are settled with `boinc/scripts/targeted-stranded.py`. It needs
`--any-name` for these names.

No production data has to be undone.
