# Trial readings of new Tesseract models

A trial reads the same page scans with one or more new Tesseract models on volunteers' computers,
to find out whether a model is better than production's `eng`. Its results are for study only.

One workunit is one page. One computer reads the page with `eng` from the worker's image (the
control), then with each new model, using the same engine and the same options. A difference
between two readings of a page is then a difference between the models, not between computers.

Trials use the app `usnm_ocr`, in [a batch of their own](#batch-7301), with one result per page.
Each unit is pinned to one app version. Its name is `usnm_trial_<sha256 of the job>`.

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
- Every trial unit is in [batch 7301](#batch-7301), which nothing else uses. Its results go to
  `results/7301`, a directory that no production step opens.
- `trial collect` has no option for a store, a ledger or a trust file, nor for another directory of
  results. It reads only its own campaign's names in `results/7301`, and marks every row
  `"use": "study"`.
- The controller's key can't start the trial steps. An operator starts them.

Workers built before trials existed don't know `trial.json` and fail such a unit without a reading.
The version pin means they aren't sent one. `usnm_ocr_native` is another app: it gets no trials,
and its worker refuses the file. So a computer that only runs the native app, as most Windows
computers do, takes no part.

A volunteer gets normal credit for a trial. A model that fails is part of the result and doesn't
fail the unit. A control that fails does fail the unit, and BOINC then sends it again, at most 4
times in all. A unit sent to one computer only is
[never sent again](#units-for-one-computer).

### Batch 7301

The number is `BATCH` in `crates/usnm-ocr-contract/src/trial.rs`, and every place below has it too.
`test_trials_have_a_batch_of_their_own` in `boinc/project/test_config.py` fails when one of them
differs, or when another app or plan class takes the number.

| Where                                                    | What it does with batch 7301                                            |
| -------------------------------------------------------- | ----------------------------------------------------------------------- |
| scheduler (`patch-server-apple-gpu.py`)                  | sends it with plan class `docker` only; other plan classes never get it |
| batch inventory (`batch-inventory.py`)                   | leaves it out of each app's counts, and doesn't open `results/7301`     |
| queue monitor (`feed_collect.py`)                        | counts it neither as queued work nor as a sign of a submit              |
| server status page (`patch-status-trials.py`)            | leaves it out of each app's unsent and in-progress counts               |
| results of a new app version (`app-version-outcomes.py`) | counts it neither for nor against the version                           |
| hold of an app version (`app-version-hold.php`)          | counts its unfinished units apart; only production's stop a hold        |
| work per computer (`throughput-collect.py`)              | leaves it out of each computer's `usnm_ocr` results and run times       |

Production's controller takes its backlog from the batch inventory, so a trial never looks like one.

Some numbers still include trials, because they are about all the work computers did: the status
page's totals for the whole project, credit, and the activity reports (`work-volume.py`, the pipeline
and work summary pages, and the weekly export).

### Units with several pages

The worker can also read `trial_bundle.json`: one unit with up to 32 pages, each read by `eng` with
production's settings first and then by up to eight other combinations of a model and a variant. A
variant is a named set of the engine's settings. No command stages, submits or collects such a unit
yet. Workers from before this format fail one without a reading, and a slot that holds both kinds of
job is refused.

The types and limits are in `crates/usnm-ocr-contract/src/trial_bundle.rs`. The result says how each
page ended:

| Page             | Why                                                                                  |
| ---------------- | ------------------------------------------------------------------------------------ |
| `read`           | `eng` read it. Each other reading is `ok`, `failed` or `not_read`                    |
| `control_failed` | `eng` failed on it, so nothing else was read                                         |
| `bad_scan`       | the scan is not the one the job names, is cut short, or is damaged                   |
| `not_read`       | the budget, the deadline, the output limit, memory, a kill, or three starts ended it |

Only `failed` says something about a model. `not_read` says that the computer had no time or memory
for it, and the page can be sent again. A reading is also `not_read`, with the reason `undecoded`,
when the worker could not decode the scan to [prepare it](#prepared-pages). The unit fails when
`eng` failed wherever it was tried, also when other pages were not read.

The worker judges a scan as `trial stage` does, so a JPEG without an end-of-image marker at its end
is a `bad_scan`. When `eng` fails on a page, the worker also tries to decode the scan, and a damaged
scan is a `bad_scan` too. A scan that is only too large for the worker's decoder, or uses a feature
the decoder lacks, stays `control_failed`. It checks for free memory before it loads a scan. When a
page runs out of time or memory after `eng` has read it, the finished readings are returned and the
rest are `not_read`.

A unit that is stopped goes on with the reading it was at.

### Prepared pages

The setting `preparation` names what the worker makes of a page before Tesseract reads it. Every
variant has to give it, and the control always has `none`.

| `preparation` | What Tesseract gets                                                                         |
| ------------- | ------------------------------------------------------------------------------------------- |
| `none`        | the scan itself                                                                             |
| `flat80`      | the page divided by its paper's grey, so that 80 percent of that grey and more is white     |
| `wolf`        | black and white by Wolf's threshold, k = 0.5, in a window of 51 by 51 pixels                |
| `clahewolf`   | the same after CLAHE, which evens out the contrast: clip limit 2, tiles of about 128 pixels |
| `bilateral`   | the page smoothed but not across edges: 5 pixels wide, sigma 35 in grey and 3 in space      |

A form is an 8-bit grey picture with the scan's size in pixels, so its boxes need no mapping.
Tesseract reads a black and white form as it reads any other picture, so `binarisation` applies to
it too. The forms were compared with those that OpenCV 5.1 makes of the same grey pixels, on two
pictures made for the test, of 300 by 260 and 40 by 30 pixels. There `flat80`, `wolf` and
`clahewolf` are the same to the pixel, and `bilateral` is at most one grey level off. The worker's
own decoder can also give a pixel one level more or less than OpenCV's.

The form is not returned. The reading has its sum instead, in `preparation`:

- `sha256` is over the width and the height, each as 4 bytes with the lowest first, and then one
  byte for each pixel, row by row from the top.
- `seconds` is the time to decode the scan and make the form. Each time the computer pauses the task
  adds at most 5 seconds. The reading's own `seconds` leave this time out, and the unit's
  `engine_seconds` include it.

A form that isn't ready by the last time a reading may start is given up. That reading and the rest
of the unit are then `not_read`, with the reason `deadline`.

The worker keeps one form at a time and makes it again when it is needed later. So put readings with
the same `preparation` next to each other in the job. They then share one form, with the same
`seconds`.

### Measures of a page

With `measure_pages` in the job, each page also has `measures` of its grey scan, made once before the
readings. They are null when the page was not loaded, is a `bad_scan`, or could not be decoded or
measured in time.

| Measure      | What it is                                                                                  |
| ------------ | ------------------------------------------------------------------------------------------- |
| `capital`    | the height of capitals in pixels, or null with fewer than 15 letter-like parts              |
| `letters`    | the number of connected parts that look like a letter                                       |
| `paper`      | the median grey of the paper, 255 being white                                               |
| `unevenness` | the standard deviation of the paper's grey                                                  |
| `ink_share`  | the part of the pixels that is ink: darker than 0.8 of the mean of the 101 by 101 around it |
| `contrast`   | the mean grey of everything but ink, less that of ink                                       |
| `stroke`     | the mean width of a stroke in pixels: twice the ink, divided by the pixels along its edge   |

The paper is the page without its letters: a closing by a disc of three capitals' height (61 to 201
pixels), then a Gaussian blur with a sigma of half that.

### Platforms

A trial reaches only the platforms where a `usnm_ocr` version that can read `trial.json` is live.
Every unit is pinned to one version number, so that number must be live there. A platform where it
is on hold, or was never published, gets no units.

Trial units without a target can still cost such a platform production work. The scheduler looks up
an app's version once for each request and keeps the answer. If the first `usnm_ocr` unit it comes to
is pinned to a version the computer can't get, the answer is that there is none, and the computer
gets no `usnm_ocr` work in that request. This can happen on each request for as long as such units
wait to be sent. A unit sent with `TRIAL_TARGET_HOST` is offered to that computer only, so it has no
effect on others.

So `trial-submit` sends no unit without a target unless the version you pin is live on every platform
that has a live container version of `usnm_ocr`. It names the platforms that are missing.
`TRIAL_ALLOW_MISSING_PLATFORMS=1` sends all the same. With either setting the version must be live
on one platform at least.

Which platforms are live changes with each release. The project's `apps.php` page lists the newest
live version of each platform under each app, without the versions on hold. 1.16 on that page is 116
in `TRIAL_APP_VERSION_NUM`.

## Before the first trial

1. Build the `usnm_ocr` container app from a commit that has trials, with the next unused version
   number. A build made earlier can't read them.
2. Sign it and [publish it on hold](app-release.md#held-versions) for every platform that has the
   live version.
3. Build the server's base image and the server image from such a commit, and roll the server. Until
   then there are no `trial-submit` and `trial-collect` steps, and the scheduler never sends a unit
   of batch 7301. For a unit sent with `TRIAL_TARGET_HOST` its log says
   `App version for assigned WU not found`. Other units stay unsent with no line in the log.
4. Take the version through the [version checkout](version-checkout.md), including the
   `min_version` check, so that production units pinned to the live version stay loaded.
5. Release the version on every container platform that has the live version, before any trial
   without a target. When it has to stay on hold on one of them, [that platform's computers can lose
   production work](#platforms). Send trials only with `TRIAL_TARGET_HOST` then. If units without a
   target are needed all the same, ask for approval of that loss first, then set
   `TRIAL_ALLOW_MISSING_PLATFORMS=1`, keep few units open (`TRIAL_MAX`, `TRIAL_MAX_UNFINISHED`), and
   watch that the platform's computers still get
   `usnm_ocr` work. If they don't, [cancel the unsent units](#cancel-a-campaigns-unsent-units).
6. Check that the database has no workunit in the batch yet. This must print 0:

   ```sql
   SELECT COUNT(*) FROM workunit WHERE batch = 7301;
   ```

## Send a model

### 1. Stage

The page list has one JSON object per line:

```text
{"doc_id":"sn00000000_1900-01-01_ed-1_seq-1","scan":"keep/BATCH/sn00000000/1900-01-01/1/1.jp2","production_text_sha256":"SHA256"}
```

- `doc_id` names the page's files: at most 128 letters, digits, `_` and `-`.
- `scan` is a path under a directory of `--scans`. For a kept scan it starts with `keep/` or
  `buffer/`. The scan is a JP2 or a JPEG.
- `production_text_sha256` is the sha256 of the text production has for the page, when it is known.
  Collection then says whether the control is the same text. It can be left out.

`trial stage` runs by hand, where the scans can be read. It writes nothing to the scans. `--scans`
takes one directory or several, separated by colons, and the first that holds a scan is used. A scan
may be a link into another of these directories. A link that leads anywhere else is not followed, and
the page isn't staged.

```sh
docker run --rm --network none --entrypoint cat WORKER_IMAGE@sha256:DIGEST \
  /opt/tessdata/models.lock > models.lock
usnm-boinc trial stage --root CAMPAIGN_DIR --scans SCANS_DIR --pages pages.jsonl \
  --model news_a=news_a.traineddata --model news_b=news_b.traineddata \
  --campaign news-models-1 --engine-image sha256:DIGEST --engine-models-lock models.lock \
  --engine-base sha256:AMD64_DIGEST --engine-base sha256:ARM64_DIGEST --max-pages 100
```

`--engine-image` is the digest of the worker image in the app version that will read the pages. A
submit with a version that runs another image sends nothing.

`--engine-models-lock` is the `models.lock` of that same image. The first command above takes it out
of the image. The control's checksum is read from it, and not from the list built into the
`usnm-boinc` that stages, which can be of another commit. `trial submit` can't check the file against
the image: an app version's files name the image's digest, but no model's checksum. The worker checks
it, and refuses a job whose control isn't its own. With the file of an image whose `eng` is another
one, every unit fails, and the first pages sent to [the project's own computers](#2-submit) show that.

`--engine-base` is the Tesseract image the worker image was built on, exactly as the worker image
records it in `USNM_TESSERACT_IMAGE`. That is a different image for amd64 and arm64, so give the
option once for each. Read both from the configs of the published worker image, or from
`boinc/project/gold-engine-platforms.json` when it lists the worker. A worker refuses a job that
doesn't name its own base: with only the amd64 one, every unit that goes to an arm64 computer fails.

A campaign has 1 to 8 models of at most 64 MiB each. A model's name is 1 to 32 of `a-z`, `0-9` and
`_`, and can't be `eng`.

`campaign.json` then holds what is needed to make the same units again: a checksum made for this
staging alone (`instance`), the engine, the control and its checksum, the checksum of the
`models.lock` it came from, each model's checksum, each page's scan, checksum and unit name, and the
settings of every submit. The models are copied to `models/`.

`instance` is part of every unit's name. A campaign staged again under the same name makes other units
and never takes the first one's results.

A page whose scan is missing, empty, too large, cut short, or neither a JP2 nor a JPEG isn't staged.
(A JPEG is cut short when it has no end-of-image marker at its end.) It is listed in `campaign.json`
with the reason, and the command prints how many there are. When no page can be sent, the command
fails and writes no `campaign.json`.

### 2. Submit

The campaign must be in `trial/CAMPAIGN` on the project's share. First send a few pages to the
project's own computers, one computer for each kind of processor:

```sh
boinc/scripts/onprem-step.sh --env prod --target bridge --step trial-submit \
  --var TRIAL_CAMPAIGN=news-models-1 --var TRIAL_APP_VERSION_NUM=VERSION \
  --var TRIAL_MAX=3 --var TRIAL_TARGET_HOST=HOST --wait-mins 30
```

Compare the control with production's text, and look at the seconds, the processor time and the peak
memory of each reading. A large float model may need more memory than the 1536 MiB the unit declares.

Then send at most 24 units without a target, and check that at least 2 computers returned some.
After that, send chunks of about 500. Before each chunk, check that production's queue and completed
count haven't fallen. Production's refill doesn't count trial units, but the computers that read
them do less production work meanwhile.

`TRIAL_PRIORITY` can't be above 0, the priority of the bulk work, and is 0 when it isn't given. Use -1
or lower for a large trial, so that the bulk work goes first.

Both trial steps take the same lock as production's submit, so only one of them runs at a time. When
another step has it, a trial step ends at once and changes nothing, unless the host sets a wait. Add
`--lock-wait-secs N`, at most 1200, to wait that long for it. The wait counts toward `--wait-mins`
and must be shorter. Production's own steps are held up in the same way while a trial step runs.

#### Limits

Before it copies anything, the step adds up what it is about to send. It sends nothing at all when
one of these would be passed:

| Limit                                                            | Value  | Stricter with          |
| ---------------------------------------------------------------- | ------ | ---------------------- |
| trial files in the download tree, from every campaign, with this | 20 GB  | `TRIAL_MAX_GB`         |
| free space that the copy must leave there                        | 150 GB | `TRIAL_MIN_FREE_GB`    |
| unfinished trial units, from every campaign, with this           | 1,200  | `TRIAL_MAX_UNFINISHED` |

A GB is 1,000,000,000 bytes. A variable can only make its limit stricter: a looser value is refused.
The step also checks the free space again before each page, because other work uses the same disk.
A campaign whose scans come to more than 20 GB needs a [clean-up](#clean-up) between its chunks.

The counts come from files, not from BOINC's database:

- A trial file is any file in the download tree whose name starts with `usnm_trial_`. A scan or a
  model that is there already, or that two pages share, is counted once. BOINC looks for a file in
  one directory of the tree, which follows from its name. A copy in any other directory counts too,
  and the file is still copied to its own.
- A unit is unfinished when its job file, `usnm_trial_<sha256>_json`, is in the download tree, or
  this campaign has a marker for it, and `results/7301` has no file of it. The assimilator writes
  one for each unit that ends, also for one that failed or was cancelled.

#### Scans

The step looks for the scans in the directories that the host's `kept-scans` file lists, or in
`/project/handoff-scans` when the host has no such file. `TRIAL_SCANS` names others, separated by
colons, as the step's container sees them.

A page is sent from the first directory that has the staged file, also when another one has a changed
file under the same path. It isn't sent when no directory has the staged file, or when the download
tree has a file under the scan's or the job's name with other bytes. Nor is it sent when its scan
goes missing or changes while the step is copying, unless another of the directories has the staged
file by then.
The step sends the other pages, prints each such page with the reason, and then fails. Running it
again tries those pages again. When an error stops the step, it prints what it sent and left out
until then. The step never replaces a file in the download tree: find out where the one it names
came from, and remove it when no unfinished unit uses it. A wrong file under a model's name stops
the step, since every page needs the model.

Running the step again sends only pages that haven't been sent. `submitting` is written in the
page's directory before the unit is made, and becomes `submitted` after. A page left at
`submitting` is skipped until a person looks for its unit name on the server. Delete the marker if
the unit isn't there, or rename it to `submitted` if it is.

#### Units for one computer

BOINC makes no second result for a unit sent with `TRIAL_TARGET_HOST`. When its only result fails,
or the computer never asks for it, the unit stays open and the page stays `pending`. Settle it with
[`boinc/scripts/targeted-stranded.py`](../server/batch-scheduler.md#stranded-targeted-workunits-of-other-apps-1944):
`settle --app usnm_ocr --any-name` cancels such units, and the page is then `failed` in the next
collection. It also takes every other stranded unit of `usnm_ocr` that was sent to one computer, so
read the preview and its list before `--apply`. A unit the computer never asked for is on the list
only after its deadline of 3 days. Look at the preview now and then: the batch inventory's count of
stranded units leaves trials out.

### 3. Collect

```sh
boinc/scripts/onprem-step.sh --env prod --target bridge --step trial-collect \
  --var TRIAL_CAMPAIGN=news-models-1 --wait-mins 30
```

It reads `results/7301` and writes `out/<doc id>/<model>.txt` and `.xml` (ALTO) for each reading,
with `eng` for the control, and `out/index.jsonl` with one line per page. It can be run again as
more results arrive. `out/campaign.sha256` says which campaign the index is of: a campaign that was
staged again with other pages or models is refused there, and needs an `out` of its own.

A file of a result that is there and can't be read stops the step, and the old index stays. Run it
again when the disk or mount works.

The index is written at the end. A collection that runs out of time leaves the old one as it was,
but keeps the readings it has written, and the next one doesn't write them again. For a campaign of
thousands of pages give more `--wait-mins`, and remember that it has the [lock](#2-submit) all that
time.

| Status          | Meaning                                                                     |
| --------------- | --------------------------------------------------------------------------- |
| `collected`     | the result is whole and is of this job; `readings` has each model's outcome |
| `refused`       | the files are damaged, incomplete or of another job; `reason` says which    |
| `failed`        | BOINC gave up on the unit, or it was cancelled                              |
| `pending`       | submitted, without a whole result yet, or a failed unit for one computer    |
| `uncertain`     | left at `submitting`                                                        |
| `not_submitted` | staged only                                                                 |
| `not_staged`    | the page couldn't be sent                                                   |

A page whose result is whole is `collected` even when the assimilator also marked the unit as one
without output files. It leaves that mark when it was stopped after it had moved the files and had to
do the unit again. Once collected, the page stays `collected` when the files have been removed and
only the mark is left.

A result is three files, and the assimilator moves them to `results/7301` one after the other. When
it can't move one, it tries for some seconds, goes on without it, and leaves no mark. So a page with
one or two of its files is `pending` until an hour after the last of them came, and `refused` from
then on. In both cases `reason` names the files that are there. When the missing file is found and
put in `results/7301` under its name, the next collection takes the result.

When a reading failed, its `.txt` and `.xml` from an earlier collection are removed.

A `refused` or `failed` page isn't sent again in its campaign. To try it again, stage it in a new
campaign.

`control_is_production_text` is `false` when the control differs from production's text, and `null`
when the page list gave no text. Such a page is reported and kept. `engine_base` is the Tesseract
image that read the page. The amd64 and the arm64 build can read a page differently, so a control
that differs isn't a fault by itself. `host_id` is the number of the computer that read the page, as
its BOINC client gave it, and `null` when it gave none. Use it to check that a page sent twice was
read on two computers. Publish no result by computer.

What the numbers of a reading mean:

- `seconds` is how long the engine ran. Each time the computer pauses the task adds at most 5
  seconds. Computers differ, so compare models only within a page.
- `peak_rss_kib` is the highest memory use seen. The worker looks about 10 times a second, so the
  true peak can be higher.
- `cpu_seconds` is the processor time, user and system together, that the engine's own process used,
  to a hundredth of a second. A pause adds nothing to it, and other work on the computer adds little.
  Computers still differ in speed.
- Each is `null` when it isn't known. It is never 0. `cpu_seconds` is known only on Linux, which
  every job container runs.

A unit that is stopped and started again begins at the control. With five readings at about 70
seconds each, that is up to 6 minutes of work lost.

## Bundles

Trials send one page per unit, and each scan is copied to the download tree. Production can send 2
to 32 pages in one unit, and with `USNM_BUNDLE_FROM_ORIGINALS=1` it does so without such a copy:
submit writes a recipe, and the web server joins the kept scans on each download
([ocr-bundles.md](ocr-bundles.md#bundles-from-the-originals)). Trials don't have this. They would
need:

- **A new job format.** `trial.json` names one page. A bundle's would list its pages, each with its
  offset, size and sha256 in one joined input, and the engine, the control and the models once.
- **A new worker, and so a new app version.** It would read each page with the control and then with
  each model, and keep the finished pages when it is stopped. A page that can't be read, or whose
  control fails, would be recorded and wouldn't fail the others.
- **Bounds for the whole unit.** The time, disk, deadline and output sizes are now set for one page.
  With five readings at about 70 seconds each, 32 pages are more than 3 hours of work.
- **A recipe from `trial submit`.** The host needs the setup for production's recipes, and the server
  must be able to open every scan where it is kept. The web server and the front proxy join only
  files named `<64 hex digits>_pages`. The query in ocr-bundles.md that lists files for
  `bundle-pages restore` finds only production's units (`usnm_ocrb_`), so it would have to find these
  too.
- **Scans that stay in place until the unit is over.** Now a trial needs the kept scan only until
  submit.
- **Collection by page.** One result would hold many pages. Each needs its own row in `index.jsonl`,
  and a page without a reading has to be sent again without the others.
- **Another limit on unfinished work.** 1,200 units would be up to 38,400 pages, so the
  [limit](#limits) would have to count pages.

The models would still be files in the download tree, each stored once.

## Clean up

The assimilator's files and every input file in the download tree stay until someone deletes them.
The project's `file_deleter` runs with `--preserve_wu_files`, so it removes none of a unit's input
files.

Each computer also keeps the models it was sent, for its later units. Its BOINC client may delete a
model 4 weeks after it was last sent a unit with it (`sticky_lifetime` in the input template), so
there is nothing to clean up on the computers. A later unit downloads the model again.

Collect the campaign once more before you remove anything. A page that is `collected`, `refused` or
`failed` keeps its line in `out/index.jsonl` in later collections, when its files are no longer on
the server. That file is then the only record of it, so don't delete it. Without its line, the page
would be `pending` again.

When a campaign is collected and none of its units is unfinished, its `usnm_trial_<sha256>_json`
files can go. Keep its files in `results/7301` until then, and for as long as the campaign has pages
to send: without them [the step](#limits) takes its finished units for unfinished ones. Its
`usnm_trial_scan_<sha256>` and `usnm_trial_model_<sha256>` files can go when no unfinished unit of
**any** campaign uses them. BOINC writes an `.md5` file beside each of the three kinds: remove it
with its file. A copy that was killed leaves a file with one of these names and `.tmp` and a few
characters after it. It can go when no submit is running. Ask for approval first.

These commands list the scans and models that no unfinished unit uses. They delete nothing, and write
three lists. Run them in the project directory on the server, with GNU `grep`, while no submit is
running:

```sh
ls results/7301 | grep -oE '^usnm_trial_[0-9a-f]{64}' | sort -u > ended.txt
find download -name 'usnm_trial_*_json' | grep -vFf ended.txt | xargs -r cat |
  grep -oE '[0-9a-f]{64}' | sort -u > in-use.txt
find download | grep -E '/usnm_trial_(scan|model)_[0-9a-f]{64}$' | grep -vFf in-use.txt > free.txt
```

`free.txt` is the list, without the `.md5` files. A file is left off it when its checksum is in the
job file of any unit without a file in `results/7301`. So the list is right only while the job files
of all unfinished units are in the download tree. Don't use it when a command printed an error. A
page that is sent later gets its scan and its models copied again.

## Stop a trial

1. Stop submitting.
2. [Cancel the campaign's unsent units](#cancel-a-campaigns-unsent-units). Units that a computer has
   already can finish, and their results can be collected.
3. If the version itself is at fault, put it [on hold](app-release.md#held-versions).
   `app-version-hold.php` refuses while production units are pinned to it. Trial units don't stop it,
   so that a release that fails its checks can always be held again. It prints how many there are as
   `stranded_trial_workunits`. They get no more results while the version is on hold, so cancel them
   too.

No production data has to be undone.

### Cancel a campaign's unsent units

Cancel each unit by its name. Never use `cancel_jobs` with two ID numbers: it cancels every unit
between them, and production's units are there too.

1. Write the names of the campaign's units to a file, from its `campaign.json`:

   ```sh
   jq -r '.pages[].workunit' CAMPAIGN_DIR/campaign.json | sort > campaign-units.txt
   ```

2. List the trial units that no computer has and that have no result. This query only reads. Save its
   output, without a heading, as `open-units.txt`:

   ```sql
   SELECT w.name FROM workunit w
   WHERE w.batch = 7301 AND w.error_mask = 0 AND w.canonical_resultid = 0
     AND w.assimilate_state = 0
     AND NOT EXISTS (
       SELECT 1 FROM result r WHERE r.workunitid = w.id
         AND (r.server_state = 4 OR (r.server_state = 5 AND r.outcome = 1)))
   ORDER BY w.name;
   ```

   `server_state` 4 is a result in progress. 5 with `outcome` 1 is one that succeeded.

3. Keep the names that are in both, and look at how many there are:

   ```sh
   grep -Fxf campaign-units.txt open-units.txt > cancel-units.txt
   wc -l cancel-units.txt
   ```

4. Ask for approval of that list. Then, in the project directory on the server:

   ```sh
   while read -r unit; do bin/cancel_jobs --name "$unit" < /dev/null || break; done < cancel-units.txt
   ```

If a computer is sent a unit between steps 2 and 4, its work on that page is lost. So do them one
right after the other. The cancelled pages are `failed` in the next collection. This also settles
units sent to one computer.
