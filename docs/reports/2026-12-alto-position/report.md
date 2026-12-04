# Word positions: our ALTO against LoC's, and the gold pages (2 Dec 2026)

Work item 3 of [#1438](https://github.com/tgoodyear/usnewsmap.com/issues/1438): run `usnm-ocr-survey alto-position` on real pages that have both our reading and LoC's, and on the gold set. The plan was fixed on the issue before the run: a least IoU of 0.5 is the primary threshold, 0.3 and 0.7 are sensitivity only, agreement with LoC's ALTO is reported as agreement and never as accuracy, accuracy comes only from the newest frozen gold set, and word Parquet is written only for the pages scored.

## Summary

**Question.** When our readers and LoC's OCR read the same page, how many words do they put in the same place, how often do those words carry the same text, and do the two put the words in the same order? And on pages with a human transcription, how accurate is each?

**Hypothesis.** None was stated. The plan fixed the thresholds and what may be called accuracy, not an expected result.

**Answer.**

- On a seeded sample of 1,178 Tesseract re-read pages (`ocr-local`), 47.3% (95% limits 43.3 to 51.4) of LoC's words have a word of ours on the same spot at IoU 0.5, and 47.6% (44.2 to 51.2) of those pairs carry the same text. These pages were chosen for re-reading because LoC's text looked damaged, so low agreement is expected and says nothing about which reading is right.
- Where both found words, the order agrees: the median page has a Kendall tau of 0.812, and on the median page 97.6% of the pairs of matched words that are neighbours in LoC's order come in the same order in our file. That is an order check, not an adjacency check: other words of ours may sit between the two.
- The Japanese pages (`ocr-ja`) can't be scored this way. Our Japanese ALTO has one box per vertical line and LoC's has one per word, so 1.8% of LoC's words match and the figure measures the difference in units, not the readings.
- On the 10 gold pages (`en-as`), Tesseract and LoC agree far more: 82.7% (69.2 to 93.2) of LoC's words matched at IoU 0.5, 82.6% of them with the same text. Against the human transcriptions, LoC's ALTO has a CER (character error rate) of 7.7% over the 507 crops and a whole-page Tesseract reading clipped to the same crops has 8.9%.
- The threshold matters for the matched share and little for the text. On the gold pages the matched share of LoC's words is 93.4%, 82.7% and 66.2% at 0.3, 0.5 and 0.7, while the same-text share among matched words stays at 81.7%, 82.6% and 83.1%. So on those pages most pairs that 0.5 drops and 0.3 keeps are the same word with boxes of different tightness. The threshold stays the maintainer's decision; this run does not change the default.

**What it means.**

- `alto-position` works on production pages: all 1,378 sampled pages scored. The first scoring left out 12 pages whose LoC files are in the CCS namespace; they were scored in a second pass (below).
- The matched share is not a quality measure for the re-read campaign. It mixes box tightness, missed regions and real disagreement, and LoC is not the reference.
- Still open: line-level ALTO needs its own comparison; the gold pages have no production ALTO; this is a sample, not every page with both readings.

## Data and method

### Inputs

| Input                        | Version                                                                                                                                                                                                                                                                                                                          |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Code                         | commit `f1ff1232` of this branch (main at `e9c0f677` plus `--min-iou`), rustc 1.100.1                                                                                                                                                                                                                                            |
| `usnm-ocr-survey` binary     | SHA-256 `4138d19b6591891af25b5090355664ce98f0a8cabe674d119fe528ed66ee7362`; second scoring: commit `998ceca2`, SHA-256 `58b41c5607b73ee728ad410292bf4274cdb162f8b717cdde0aa65d97be8b5f20`                                                                                                                                                                                                                                                       |
| `usnm-ocr-worker` binary     | SHA-256 `b714c23da96a2840957da1254b184257ade510b3e4d0b460a236e677c6964a25`                                                                                                                                                                                                                                                       |
| Our ALTO                     | `curated/ocr-local/alto` and `curated/ocr-ja/alto` in the lake, as they stood on 2 Dec 2026                                                                                                                                                                                                                                      |
| LoC's ALTO                   | the bulk OCR archives (`<batch>.tar.bz2`), 3,016 archives                                                                                                                                                                                                                                                                        |
| Page to archive              | the per-batch `loc-alto-stats` Parquet                                                                                                                                                                                                                                                                                           |
| Selection                    | [`selection.tsv`](selection.tsv), 1,378 pages, SHA-256 `03cc21a3392b6607ecbc59b2a864c63113247b9571de7145026fe41d90815453`, seed 1438                                                                                                                                                                                             |
| Gold set                     | `en-as`, frozen 13 Nov 2026 ([record](../2026-11-reader-comparison/report.md#english-held-out-set-en-as)): `manifest.jsonl` SHA-256 `eafddeb411ae59af4ebab968b673f1705732a44fe7983b0d9ceeaa3e7ae86f50`, `crops.jsonl` `37f188de2831edffb08b895e25417d35b6f32f0143acc6345db4d8c97a2b7dae`. The script checks both before scoring. |
| Tesseract for the gold pages | 5.5.0 (Leptonica 1.84.1), `eng` from tessdata_best, SHA-256 `8280aed0782fe27257a68ea10fe7ef324ca0f8d85bd2fd145d1c2b560bcb66ba`, `--psm 3 --dpi 300`, one thread                                                                                                                                                                  |

Everything was read from read-only mounts on the dev node. Nothing was written to the lake and no production service was touched.

### Sample

When the pages were drawn, `curated/ocr-local/alto` held our reading of 143,178 pages, all of them with LoC ALTO, spread over 1,364 archives; `curated/ocr-ja/alto` held 12,786 pages in 7 archives. Scoring all of them means decompressing about 1 TB of archives on a shared node, so the run is a sample:

- `ocr-local`: 100 draws of an archive, with replacement, with probability proportional to the number of pages in it that have both readings; 12 pages drawn uniformly per draw (all of them where the archive has fewer). That gave 1,178 pages from 69 archives. Three draws had fewer than 12 pages (1, 3 and 10).
- `ocr-ja`: 200 pages drawn uniformly, from 6 archives.

The seed is 1438. A page that is in several archives is taken from the last by name, and where we have several readings of a page the newest by stamp is used. Of the `ocr-local` pages, 964 were read by volunteer hosts and 214 by our own nodes, between October and December 2026. The directory was still growing during the run, so a rerun of the `select` step gives a different draw; `selection.tsv` is the draw that was scored. In its file names the reader's name is replaced by `volunteer` or `node`; the page and the stamp still identify the reading.

### Scoring

For each page, `alto-position --reference LOC.xml --hypothesis OURS.xml --min-iou X` at 0.5, 0.3 and 0.7. The tool pairs word boxes one to one, greedily by IoU, after putting both files in the same frame ([method](../../ocr/gold-set.md)). `--min-iou` is new in this branch; the default is unchanged at 0.5.

The columns:

- **LoC words matched**, **our words matched**: share of each side's words that got a partner.
- **Same text**: share of matched pairs whose text is equal.
- **CER in matched words**: character edits between the paired words over LoC's characters in them.
- **Position WER**: (different text + LoC words with no partner + our words with no partner) over LoC's words. It can pass 100%.
- **Kendall tau**, **adjacent in order**: over matched words, how far our file order agrees with LoC's. Adjacent in order is, for one page, the share of pairs of matched words next to each other in LoC's order whose words come in the same order in our file, with any number of our words between them. Both are computed for each page and the tables give the median over pages, not a share of all words.
- **Text-order CER**: our whole text against LoC's whole text, each in its file order, with no use of position. It does not depend on the threshold.

Rates are pooled: sums over all pages, then the ratio. The 95% limits are from 2,000 resamples (seed 1438) of the draws for `ocr-local`, since pages from one archive are alike, and of pages for `ocr-ja` and `en-as`. Sensitivity rows have no limits.

Word Parquet (`usnm-ocr-worker loc-alto-words`) was written for the 1,378 pages only. The command takes whole archives, so the script first repacks the selected pages' `ocr.xml` into one small archive per batch: 75 Parquet files, 6,877,098 words, no page left out and none failed.

### Gold pages

`en-as` is the 10 hand-transcribed Chronicling America pages of the American Stories gold set, cut into 507 crops. It is the newest frozen set on main. Our production ALTO does not hold these 10 pages, so Tesseract was run on the set's page images on the dev node with the pinned model above. That is the production engine with an `eng` model from the lake, not production output.

Two things were scored:

- Agreement: `alto-position` between that Tesseract ALTO and LoC's, as for the sample.
- Accuracy: `alto-crop --text-is-reference` for each crop, once on LoC's ALTO and once on the Tesseract ALTO, against the transcription. `alto-crop` takes the words whose centre is in the crop's box, so the IoU threshold plays no part. The gold set has text per crop and no word boxes, so there is no accuracy figure for positions.

## Results

### Agreement with LoC's ALTO

Agreement, not accuracy. The row in bold is the primary threshold.

| Pages       | Least IoU | Pages scored |  LoC words matched |  Our words matched |          Same text | CER in matched words |            Position WER | Median Kendall tau | Median adjacent in order | Text-order CER |
| ----------- | --------- | -----------: | -----------------: | -----------------: | -----------------: | -------------------: | ----------------------: | -----------------: | -----------------------: | -------------: |
| `ocr-local` | **0.5**   |        1,178 | 47.3% (43.3 to 51.4) | 56.8% (52.7 to 60.6) | 47.6% (44.2 to 51.2) | 30.1% (27.1 to 33.1) | 113.5% (107.8 to 119.0) |              0.812 |                    0.976 |          65.4% |
| `ocr-local` | 0.3       |        1,178 |              59.0% |              70.8% |              41.3% |                37.8% |                  100.0% |              0.807 |                    0.969 |          65.4% |
| `ocr-local` | 0.7       |        1,178 |              37.7% |              45.3% |              53.3% |                25.2% |                  125.4% |              0.825 |                    0.974 |          65.4% |
| `ocr-ja`    | **0.5**   |          200 |   1.8% (1.2 to 2.6) |   1.5% (0.9 to 2.3) | 12.2% (5.0 to 21.3) | 76.1% (65.3 to 86.3) | 216.2% (180.5 to 291.9) |              0.782 |                    0.800 |         286.7% |
| `ocr-ja`    | 0.3       |          200 |               6.8% |               5.8% |               3.3% |               122.3% |                  211.2% |              0.757 |                    0.799 |         286.7% |
| `ocr-ja`    | 0.7       |          200 |               0.6% |               0.5% |              35.8% |                47.2% |                  217.4% |              0.756 |                    0.764 |         286.7% |

`ocr-local`: 6,846,602 words of LoC's and 5,702,813 of ours on the scored pages. Pages differ widely: the share of LoC's words matched at 0.5 is 7.5%, 22.7%, 48.4%, 68.8% and 83.3% at the 10th, 25th, 50th, 75th and 90th percentile of pages.

`ocr-ja`: 30,461 words of LoC's and 36,011 boxes of ours. A box of ours is a whole vertical line (for example 192 by 2,516 pixels), so it can't reach IoU 0.5 with a word. These rows are kept to show that, and should not be read as agreement between the readings.

**Not scored.** None. The first scoring refused 12 `ocr-local` pages, all from one draw (title `sn90059522`, 1884 to 1885): LoC's files for them use the namespace `http://schema.ccs-gmbh.com/ALTO`, which the reader did not accept then. It does since [#2276](https://github.com/tgoodyear/usnewsmap.com/pull/2276). The `score` step was run again on 4 Dec 2026 with the reader built at commit `998ceca2` of this branch, which has that change, on the same selection and the same extracted files. The 12 pages scored, and the rows of the other 1,366 pages came out identical to the first scoring at all three thresholds. The `ocr-local` figures in this report are from the second scoring, over all 1,178 pages; with the 12 pages left out the matched share of LoC's words at 0.5 was 46.7% (42.5 to 50.9).

**Is the frame the same?** A check outside the tool, on the `ocr-local` sample: the page aspect ratio of LoC's file and ours is within 1% on 98% of pages. On 145 pages, the median offset from a LoC word to the nearest word of ours is between −0.05 and 0.02 LoC word heights across and between 0.00 and 0.04 down (10th to 90th percentile of pages), so there is no steady shift. The median word box of LoC's is between 0.82 and 1.45 times the height of ours, and between 0.79 and 1.28 times the width. The script for this check is not in the repository.

### Gold pages: Tesseract against LoC's ALTO

Agreement, not accuracy.

| Pages   | Least IoU | Pages scored |  LoC words matched |  Our words matched |          Same text | CER in matched words |        Position WER | Median Kendall tau | Median adjacent in order | Text-order CER |
| ------- | --------- | -----------: | -----------------: | -----------------: | -----------------: | -------------------: | ------------------: | -----------------: | -----------------------: | -------------: |
| `en-as` | **0.5**   |           10 | 82.7% (69.2 to 93.2) | 80.7% (66.9 to 94.1) | 82.6% (74.3 to 88.9) |   6.9% (3.5 to 11.4) | 51.4% (25.7 to 79.3) |              0.967 |                    0.994 |          28.5% |
| `en-as` | 0.3       |           10 |              93.4% |              91.1% |              81.7% |                 8.2% |               32.8% |              0.966 |                    0.994 |          28.5% |
| `en-as` | 0.7       |           10 |              66.2% |              64.6% |              83.1% |                 6.5% |               81.2% |              0.968 |                    0.994 |          28.5% |

The lowest page has a tau of 0.32 (`sn89055091`) and the next 0.60 (`sn83040592`).

### Gold crops: accuracy against the transcriptions

507 crops, 194,649 reference characters, none failed.

| Reader                                     |  CER |   WER | Median crop CER | Crops with no words |
| ------------------------------------------ | ---: | ----: | --------------: | ------------------: |
| LoC's ALTO                                 | 7.7% | 19.2% |            1.7% |                   4 |
| Tesseract, whole page, clipped to the crop | 8.9% | 19.6% |            1.0% |                   8 |

LoC's row reproduces the LoC column published for `en-as` (7.71%, 19.16%, median 1.72%). Tesseract reading each crop on its own scored 3.40% there, so the whole-page reading clipped to crops is worse in total than reading the crops, though its median crop is better than LoC's. The cause was not looked into; 8 crops where the whole-page reading has no words are part of it.

## Limits

- **A sample.** 1,378 of about 156,000 pages with both readings. The `ocr-local` sample is clustered in 69 archives; the limits allow for that.
- **Not a random sample of the corpus.** `ocr-local` holds the pages the re-read campaign has reached, worst first by LoC's damage rate ([#1415](https://github.com/tgoodyear/usnewsmap.com/issues/1415)). Agreement on the rest of the corpus may be higher; this run can't say.
- **Agreement is not accuracy.** A word of ours with no partner may be a region LoC missed, or the reverse. Only the gold crops say which reading is closer to the print, and they are 10 English pages.
- **Japanese.** Line boxes against word boxes; the rows are not usable. A comparison of lines, or of characters inside lines, is needed.
- **CCS namespace.** 12 sampled pages have LoC files in this namespace. The share of LoC's archives that use it is not known from this run.
- **Gold pages are not production output.** Same engine, run on the dev node on the set's JPEGs.
- **Greedy matching.** Each word takes its best free partner; a word LoC split in two and we read as one gives at most one match.
- **`en-op`** (frozen 12 Nov, 18 pages) was not run: the plan names the newest frozen set only.

## Reproduce

The script is [`scripts/alto_position_run.py`](scripts/alto_position_run.py). It needs Python 3.11 with `pyarrow`, the two release binaries, and for the gold step `tesseract`. `$LAKE`, `$ARCHIVES` and `$STATS` are the read-only mounts, the gold paths are where the frozen set is kept, and `$WORK` is a scratch directory.

```sh
cargo build --release -p usnm-ocr-survey -p usnm-ocr-worker
S=docs/reports/2026-12-alto-position/scripts/alto_position_run.py
SEL=docs/reports/2026-12-alto-position/selection.tsv

# A new draw (different pages as the directory grows; skip both lines to score the committed draw).
SEL="$WORK/selection.tsv"
python3 $S --step select --out "$SEL" --seed 1438 --draws 100 --per-draw 12 --ja-pages 200 \
  --ours-local "$LAKE/curated/ocr-local/alto" --ours-ja "$LAKE/curated/ocr-ja/alto" --locstats "$STATS"

python3 $S --step extract --work "$WORK" --selection $SEL --archives "$ARCHIVES" --workers 4
target/release/usnm-ocr-worker loc-alto-words --archives "$WORK/words-archives" --out "$WORK/words" --workers 4
python3 $S --step score --work "$WORK" --selection $SEL --survey-bin target/release/usnm-ocr-survey \
  --ours-local "$LAKE/curated/ocr-local/alto" --ours-ja "$LAKE/curated/ocr-ja/alto" --workers 4
python3 $S --step gold --work "$WORK" --survey-bin target/release/usnm-ocr-survey \
  --gold-set "$GOLD_SET" --gold-root "$GOLD_ROOT" --provenance "$PROVENANCE" --page-images "$PAGE_IMAGES" \
  --tessdata "$TESSDATA" --manifest-sha256 eafddeb411ae59af4ebab968b673f1705732a44fe7983b0d9ceeaa3e7ae86f50 \
  --crops-sha256 37f188de2831edffb08b895e25417d35b6f32f0143acc6345db4d8c97a2b7dae --workers 4
python3 $S --step tables --work "$WORK"
```

`tables` prints the three tables above from what the `score` and `gold` steps wrote under `$WORK`. `extract` removes the small archives of batches the selection does not have and the words table an earlier call left under `$WORK`, so a second selection in the same `$WORK` is not mixed with the first. `gold` stops if a page image's SHA-256 is not the `page_image_sha256` the frozen manifest gives for it.
