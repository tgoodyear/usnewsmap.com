# Pictures

Part of the [operations guide](README.md).

## Newspaper Navigator's picture boxes

`usnm-ingest pictures` ([04 §4.11](../design/04-data-sources-and-ingestion.md#411-pictures-1102), #1102) writes Newspaper Navigator's boxes of photographs, illustrations, maps, comics and cartoons to the curated store, one row per box, keyed by the scan the box was found on and with its crop URL on tile.loc.gov. It is the first part of the picture layer. The [join report](#join-report) reads the table; the search field and filter and the crops in the hit list come later (#1102).

1. **The revision.** `--revision` is required and is the full 40-character commit SHA of [`biglam/newspaper-navigator`](https://huggingface.co/datasets/biglam/newspaper-navigator) (CC0), in lower case; a branch or tag is refused, because it would not pin the data. The one #1102 was triaged against is `e2e585824cdd28d52755c481dca69ed0bfa992a1`. A later revision is a separate run with its own path.
2. **Where.** On an on-prem node, as a detached unit. It downloads about 1.4 GB of Parquet (the cartoons file alone is 71 MB for 206,054 rows) one file at a time into `$USNM_WORK_DIR/pictures` (default: `usnm-ingest` in the system temp directory), each under a name of its own (revision, file and a random part) so runs can share the directory, hashes and reads the file it opened, deletes each once read, and holds about one part of 100,000 rows in memory. The command takes the top-level options every `usnm-ingest` command takes; it reads nothing from `--reference` and keeps no state, but the binary wants both an empty directory and a state file:

   ```sh
   systemd-run --unit usnm-pictures --nice 19 \
     /usr/local/bin/usnm-ingest --state-file /var/lib/usnm-pictures/state.json \
     --curated <curated directory or container URL> --reference <empty directory> \
     pictures --revision e2e585824cdd28d52755c481dca69ed0bfa992a1
   journalctl -u usnm-pictures
   ```

   Files already on the node are read with `--from-dir <directory>`, which holds one directory per config (`cartoons`, `comics`, `illustrations`, `maps`, `photos`) with the config's `*.parquet` files in it, as `huggingface-cli download` lays them out; a link to a file, as in a Hugging Face cache snapshot, counts as the file, and one that points at nothing fails the run. Without it the run lists each config's files at the revision (`/api/datasets/biglam/newspaper-navigator/tree/{revision}/{config}`) and fetches them from `resolve/{revision}/…`, checking each against the SHA-256 and size the Hub lists for it. `--hub-url` points that at another host, for a copy of its responses.

   A curated directory on the node needs no grant. The Azure `curated` container takes the writes only from an identity with a create-only grant on `pictures/`; nothing has one yet, and adding it is an infrastructure change of its own, so the first run writes to a directory.

3. **What it writes.** Under `pictures/newspaper-navigator/{revision}/{attempt}/` in the curated store, all create-only:
   - `{kind}-{nnnn}.parquet`, `kind` being `cartoon`, `comic`, `illustration`, `map` or `photo`: at most 100,000 rows each, numbered consecutively within a kind, and never spanning two input files. The columns are `kind`, `lccn` (lower case), `date`, `edition`, `batch`, `reel`, `frame`, `score`, `box` (four numbers, as the dataset gives them), `caption_words`, `predicted_type`, `page_url` and `crop_url`.
   - `provenance.json`, last. It marks the attempt finished and holds the revision, the licence, the tool's version and commit, every input file with its size, SHA-256 and rows, each kind's parts with their SHA-256, bytes and rows, and the counts below, per kind and in total.

   Attempts are numbered from `0001`. A run that stops leaves its parts without a `provenance.json`; they are ignored, and the next run starts the next attempt. They can be deleted by hand; nothing reads them. A revision that already has a finished attempt of the current schema version is not read again: the run says so and exits, and it writes a new attempt only after a schema change. The report is JSON on stdout (revision, attempt, rows by kind, and the path of the provenance).

4. **What to check.** In `provenance.json`:
   - `rows` by kind against the dataset's counts: photos 1,543,525, illustrations 798,475, comics 526,319, maps 200,188, cartoons 206,054, 3,274,561 in all. A shortfall means a file was missed.
   - `quality`, whose counts say how much of the data the rules fit. Expect small numbers, and none for `frame_differs_from_page_seq_num`, which would mean `page_seq_num` is not the frame after all:

     | Count                             | Rows that                                                                                                                                |
     | --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
     | `unplaced_rows`                   | have no complete scan identity (no scan in `page_url`, or no `batch`) or no `crop_url`, whatever the reason (what the stop below counts) |
     | `batch_missing`                   | have an empty `batch`: an incomplete identity, so also in `unplaced_rows`                                                                |
     | `page_url_unplaced`               | have a `page_url` that is not `…/{lccn}/{reel}/{issue}/{frame}.jp2`: no identity                                                         |
     | `crop_url_missing`                | have no crop URL                                                                                                                         |
     | `crop_url_unplaced`               | have a crop URL of a shape the rewrite does not place, such as an image id with no frame: no `crop_url`                                  |
     | `crop_url_mismatch`               | have a crop URL of another scan or batch than the row's `page_url` and `batch`: no `crop_url`                                            |
     | `box_unusable`                    | have a `box` that is not four finite numbers                                                                                             |
     | `score_missing`                   | have no finite `score`                                                                                                                   |
     | `page_seq_num_missing`            | have no `page_seq_num`                                                                                                                   |
     | `frame_differs_from_page_seq_num` | have a `page_seq_num` other than the frame in `page_url`                                                                                 |
     | `without_crop_by_batch`           | are in `crop_url_unplaced` or `crop_url_mismatch`, by batch (`(none)` for a row without one), to see which batches                       |

5. **When it stops.** If more than 1% of a kind's rows have no complete scan identity or no crop URL, the run stops with an error naming the counts, logs the 20 batches with the most rows without a crop URL, and writes no `provenance.json`. That means the shapes of `page_url` and `prediction_section_iiif_url` read here do not fit this data. Look at the batches, fix the reader, and run again; `--max-unplaced-pct` raises the limit to write the attempt anyway and read the counts in its provenance. A file that is not Parquet, lacks one of the columns read (`batch`, `box`, `ocr`, `page_seq_num`, `page_url`, `predicted_type`, `prediction_section_iiif_url`, `score`) or has a column of a type the reader does not know fails the run with the file named.

Licence and credit: the dataset is CC0, and the paper places the dataset, the model and the code in the public domain. The credits page needs a section for data sources (#372 built it for OCR engines and models) before the picture layer is shown on the site; that is part of #1102 and not done here.

## Join report

`usnm-ingest pictures-join` (#1102) reports how the boxes of a revision's newest finished attempt meet the curated pages: counts by class, in total, by kind and by batch, never rows. It reads the state, each curated batch's `counts.json`, the curated parts (without their text) of the batches that the placements' scans are in, stopping at a batch's last part or once all of its placed pages are found, and the scan columns of the attempt's parts (not the boxes, captions or URLs). It writes only the report file `--out`, which must not exist yet, and asks LoC nothing. Stdout has the logs, which are JSON, so the report is kept out of it.

1. **Placing a box on a page.** A box is keyed by its scan and a page by `page_key`, and a frame is not a `seq` ([04 §4.11](../design/04-data-sources-and-ingestion.md#411-pictures-1102)). So the report puts a box on a page only through a scan whose page is known. Each `--placements` file is JSON Lines; a line names a page's `doc_id` and the `iiif_base` of the scan fetched for it (`https://tile.loc.gov/image-services/iiif/service:ndnp:{awardee}:batch_{batch}:data:{lccn}:{reel}:{issue}:{frame}`). A scan fetcher's prefetch index (`index-{tag}.jsonl`, [prefetched scans](onprem-ocr.md#prefetched-scans-368)) has such lines. Other fields are ignored, and `--placements` can be repeated. The same scan and page pair on several lines counts once. Some are counted and left out:
   - `unreadable` (lines): the line has no `doc_id` or no `iiif_base` of that shape, with `{awardee}` the batch name's first `_` token;
   - `inconsistent` (lines): the `doc_id` is of another title, date or edition than the scan's issue directory;
   - `conflicting` (distinct pairs, after duplicate lines are merged): a scan has two pages, or a page has two scans.

   Without placements, no box is put on a page and the report holds only the title-day classes.

2. **Classes.** Each row gets the first class that fits:

   | Class               | The row                                                                                                 |
   | ------------------- | ------------------------------------------------------------------------------------------------------- |
   | `page`              | is on a placed scan whose page is in the curated version of the batch the row was detected in           |
   | `same_batch_day`    | is not on such a page, but that batch version is curated with the title-day: its page is probably there |
   | `other_version_day` | has another version of its batch curated with the title-day: LoC reissued the batch after 2020          |
   | `other_batch_day`   | has only another batch curated with the title-day                                                       |
   | `not_curated`       | has no curated batch with pages of its title that day                                                   |
   | `unplaced`          | has no full scan identity, or a batch with no `_verNN`                                                  |

3. **Running it.** It takes the top-level options every `usnm-ingest` command takes and needs read access to the state and the curated store. `--pictures` names the store `pictures` wrote to, when that was not the curated store; the first run wrote to a directory on its node. Memory holds the placements, the curated title-days (a few million) and one part of 100,000 rows.

   ```sh
   usnm-ingest --state-file <state> --curated <curated directory or container URL> \
     --reference <empty directory> \
     pictures-join --revision e2e585824cdd28d52755c481dca69ed0bfa992a1 \
     --pictures <directory pictures wrote to> \
     --placements <scans>/index-full.jsonl \
     --out <new file>.json
   ```

4. **What it checks.** The attempt must be the current schema version. Each part's size, SHA-256, row count and kind must be what `provenance.json` records, it must be under the attempt's directory, and the row totals by kind and overall must match. Any difference stops the report, as does a curated part that a placed batch lists but the store lacks, when it is reached. The `--out` file is created first, so an existing one stops the command at once, and it is removed if the report stops.
5. **What it writes.** JSON with `revision`, `attempt`, `curated_batches`, `curated_title_days`, `placements` (`files`, `lines`, `placed`, `unreadable`, `inconsistent`, `conflicting`) and `placements_on_curated_pages`. A placement makes `page` rows only if the curated version of the scan's batch holds its `doc_id`: a page of an edition or `seq` that version lacks leaves its rows `same_batch_day`. Then `total` (`rows` and a count per class), `pages` (distinct pages with a `page` row), `kinds` (the same per kind, each with its `pages`) and `batches` (the classes per batch directory in the dataset, `(none)` for a row without one). In `batches`, `other_version_day` points at batches LoC reissued after 2020, and `not_curated` at title-days the curated store lacks.

**Limits.** `counts.json` is by day, not by edition, so the day classes don't tell a day's editions apart. `same_batch_day` doesn't show that the box's page is curated, or which page it is, only that its batch version has pages of the title that day. Only scans whose pages were fetched can be placed exactly. Placing the rest needs each issue's file list (frame → `seq`), which is not in the curated store. Over all 3,274,561 boxes, a run on 1 January 2027 with the scan fetcher's whole index put 3.8% on a page, and 95.7% had only a title and a day ([note](../notes/2027-01-01-picture-boxes-join-and-score.md)). The issue METS and LoC ALTO we already hold give the page number for part of the rest. Asking LoC for the remaining file lists is a request budget for the maintainer to decide. The report stores no join: the index field and `picture=` filter are later steps of #1102 that need the maintainer's sign-off and a full rebuild.

## Region scorer

`usnm-ingest pictures-score` (`pictures::score`, #1102) scores predicted picture regions against the verified picture boxes of Beyond Words, page by page and in total. It reads local files only, fetches nothing, asks LoC nothing and changes no store. The report is a new file, `--out`, which must not exist; it is removed if the run fails. The first run on real data was on 1 January 2027, over the 692 pages the [baseline](#verified-beyond-words-baseline) scores: Newspaper Navigator matched 590 of 726 predictions, the same as the baseline's geometry-only result. LoC's ALTO had no `Illustration` block on the 435 of those pages it was found for, and only one of the pages had been read by our own engines ([note](../notes/2027-01-01-picture-boxes-join-and-score.md)).

It is separate from the [Python baseline](#verified-beyond-words-baseline), which scores the retained Newspaper Navigator parts by scan identity at a fixed 0.5 score threshold, class-aware and geometry-only. The scorer here takes boxes already keyed by page and also scores ALTO `illustration` blocks, which the Python tool does not. It compares geometry only, because ALTO has no picture classes.

```sh
usnm-ingest --curated <directory> --reference <empty directory> --state-file <state> \
  pictures-score \
  --annotations val_20_percent.json \
  --alto-dir <directory of {image id}.xml> \
  --navigator <boxes>.jsonl \
  --iou-threshold 0.5 --min-score 0 \
  --out <new file>.json
```

1. **Annotations.** `--annotations` is a Beyond Words COCO file (`train_80_percent.json` or `val_20_percent.json` of [`biglam/loc_beyond_words`](https://huggingface.co/datasets/biglam/loc_beyond_words), the files the baseline above pins). It reads `images` (`id`, `width`, `height`), `annotations` (`image_id`, `category_id`, `bbox`, `iscrowd`) and `categories` (`id`, `name`). A `bbox` is `[x, y, width, height]` in pixels of its image. Only `Photograph`, `Illustration`, `Map`, `Comics/Cartoon` and `Editorial Cartoon` count; `Headline`, `Advertisement` and crowd annotations are left out and counted. Images whose `date_captured` (month/day/year) is after 1 December 2019 are left out with their annotations and counted, as the baseline does, because their boxes were not verified. An unknown category, an annotation on an image that is not listed, a repeated image id, an image without a positive size or a readable `date_captured`, or a box with no area stops the run. The scorer does not apply the baseline's split check: which of the two files to score, and whether to drop scans shared with training, is the caller's choice.
2. **ALTO.** `--alto-dir` must be a directory, and holds `{image id}.xml` for the pages to score, read with `usnm_alto` as the stored ALTO is (pixels, or a unit that needs no dpi). Each `Illustration` element in the document's own ALTO namespace (foreign XML under `Tags`, including another ALTO version's elements, is not counted) is a predicted box, scaled by the page's own width and height. One that is not written with numeric `HPOS`, `VPOS` and a positive `WIDTH` and `HEIGHT` is counted as unusable and does not stop the run: the reader would give it the whole page, or refuse the file. A page with no file counts as having no input. A file that is not ALTO stops the run, naming the file.
3. **Newspaper Navigator.** `--navigator` is JSON Lines with `page` (an image id), `box` (`[x0, y0, x1, y1]` as fractions of the page, the dataset's own convention) and optionally `score`; other fields are ignored. A line with no score counts as 1. A box that is not four numbers, or a score that is not a number (`null` included), is counted as unusable and does not stop the run; a line that is not JSON, or has no `page`, does. `--min-score` drops boxes below a score; the default scores them all. Lines for pages that are not in the annotations are counted and left out. The scorer reads no scan identity, so turning a Navigator row's scan into the Beyond Words image id of the same scan is the caller's step.
4. **Matching.** Boxes are fractions of their page, clipped to it; a box with no area left is counted as unusable and not scored. Predictions are taken highest score first (ALTO has no score, so in file order), each matching the unmatched annotation it overlaps most if the IoU is at least `--iou-threshold` (default 0.5, above 0 and at most 1), one to one. The report states both settings.
5. **What it writes.** `iou_threshold`, `navigator_min_score`, `matching`, `annotations` (images, images with pictures, picture annotations, and the images and annotations left out) and `sources`, with `alto` and `newspaper-navigator` for the inputs given. Each source has `input` (pages with and without input, predictions read, below the score floor, unusable, and off the annotated pages), `total` over every annotated page, `on_pages_with_input` over the pages the source has input for, and `pages` by image id. A tally holds `annotated`, `predicted`, `matched`, `unmatched_predictions`, `unmatched_annotations`, `precision` (matched over predicted) and `recall` (matched over annotated), each ratio empty when its denominator is 0. Each page also says whether it `has_input`.

**Limits.** This is annotation agreement at one IoU, not average precision. An unmatched prediction is not shown to be false: Beyond Words covers the pictures its volunteers marked. A page with no input has unknown coverage, not proven absence of pictures; `total` counts its annotations as missed, and `on_pages_with_input` shows recall without them. Neither source's class is compared.

## Verified Beyond Words baseline

`scripts/pictures/beyond_words.py` evaluates the retained Newspaper Navigator predictions, not an OCR engine, against the verified classes of the canonical Beyond Words validation split. It does not fetch anything, train or tune a model, join frames to page sequence numbers, or change a store.

Use Python 3.12 with `scripts/pictures/requirements.txt` installed (now PyArrow 26.0.1). A full run on 30 December 2026 over all 3,274,561 rows and 36 parts gave the same output file, byte for byte, with 26.0.1 as with 23.0.1, and 23.0.1 reproduces every metric, exclusion and hash of the original PyArrow 20 run. Retain the two metadata files `data/train_80_percent.json` and `data/val_20_percent.json` from [`biglam/loc_beyond_words` at `6c7f5fb3c60f02d9fe925cfc14aa7008f6c89099`](https://huggingface.co/datasets/biglam/loc_beyond_words/tree/6c7f5fb3c60f02d9fe925cfc14aa7008f6c89099/data). Only those JSON files are needed, about 7 MB; do not download the image archive or image Parquet. Their pinned SHA256s are checked before scoring; their Git blobs also match the canonical LibraryOfCongress/newspaper-navigator files.

The evaluator defaults to the bundled `scripts/pictures/newspaper-navigator-baseline.lock.json`, the independently verified finished provenance with SHA256 `2caffb480c70a8b21d77cffafc3366620e25adc0be009bd9233611c21ebc625c`. Its input and derived-part hashes bind this measurement to the recorded source artifact; a caller cannot substitute another provenance by supplying its own hash. `--provenance` accepts only an identical copy. A fresh ingest with different metadata or parts needs a separately reviewed baseline update, not a caller-selected trust pin. The part hashes also depend on the version of the `parquet` crate that wrote them: the pinned parts come from 60.0.0, and 60.2.0 writes other bytes for the same rows, which the evaluator refuses. To make the pinned parts again, build `usnm-ingest` at commit `3841b19f` and let it write to an empty store from the dataset's Parquet files:

```sh
usnm-ingest --curated <new curated directory> --reference <empty directory> --state-file <state> \
  pictures \
  --revision e2e585824cdd28d52755c481dca69ed0bfa992a1 \
  --from-dir <directory of the dataset's Parquet files>
```

Then run the evaluator:

```sh
python3 scripts/pictures/beyond_words.py \
  --curated /var/lib/usnm-pictures/curated \
  --annotations /var/lib/usnm-pictures/beyond-words \
  --out /var/lib/usnm-pictures/beyond-words-baseline.json
```

The output is create-only. Every curated part's bytes, hash and row count are checked, as are per-kind and total counts; the exact hashed bytes are passed to Arrow. Only local files are read, about one part at a time; the actual one-CPU run used a 3 GiB cap. Unit tests include real tiny Parquet parts and require the pinned dependency; CI installs it before `scripts/ci/run-unit-tests.py`.

The split stays at 2,846 training and 712 validation images. Training/validation image-id overlap is an error; physical scan overlap is excluded even when the ids differ. Drop pages added after 1 December 2019, unverified headline/ad classes, and crowd annotations. Identity includes batch version, LCCN, date, edition, reel and frame. Newspaper Navigator boxes are normalized XYXY; COCO boxes are pixel XYWH. Coordinates are clipped to the page. A predeclared 0.5 prediction threshold and confidence-greedy one-to-one IoU at least 0.5 are used, both class-aware and geometry-only.

Report the results as **annotation agreement, not AP**. Unmatched predictions are not proven false; a scan without a retained prediction has unknown detector coverage, not proven absence of pictures. Verified-annotation recall includes those coverage-unknown scans. This baseline does not fulfill the engine `illustration`/text-loss evaluation, full curated-page join, ads, credits, rebuild or UI acceptance gates of #1102.

### Actual source-only baseline, 29 October 2026

The [retained result](../reports/2026-10-29-beyond-words-baseline.md) comes from an actual one-CPU run over all 3,274,561 curated rows and 36 hash-verified parts, not a fixture or a model rerun. The portable evaluator completed in 36.402 seconds and reproduced every metric, exclusion and hash of the independently run baseline.

The split checks leave 692 eligible validation scans with 1,358 verified picture boxes: 19 post-cutoff scans and one physical training overlap are excluded. There are retained predictions on 456 scans; the other 236 have unknown coverage and are not dropped from scoring. At the fixed threshold there are 726 predictions, with 564 class-aware matches (annotation precision 77.69%, verified-annotation recall 41.53%) or 590 geometry-only matches (81.27% and 43.45%). These are not the original detector's published AP, and none of them measures an OCR engine's layout or lost text.
