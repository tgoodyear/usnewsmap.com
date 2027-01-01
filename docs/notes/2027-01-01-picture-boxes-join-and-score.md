# Picture boxes on pages, and who finds the pictures

**Status:** measured, nothing shipped. No index field, filter or store changed · **Date:** 1 January 2027 · **Measured on:** the 3,274,561 Newspaper Navigator boxes at revision `e2e585824cdd28d52755c481dca69ed0bfa992a1`, the curated pages of `pages-v20261120-1`, and the 712 validation images of Beyond Words · **Code:** `crates/usnm-ingest/src/pictures/{join,score}.rs`, [04 §4.11](../design/04-data-sources-and-ingestion.md#411-pictures-1102), [operations](../operations/pictures.md) · **Issues:** #1102

## The question

A `picture=` filter needs each box on a page we can search. Newspaper Navigator names a box's scan by batch, title, reel, issue and frame. Our pages are named by title, date, edition and page number (`seq`). The frame is not the `seq`, so a box can be put on a page only when something says which page the frame is. For what share of the boxes do we know that today, and does anything we already hold say it for the rest?

The second question is which source finds pictures: the Newspaper Navigator boxes, the ALTO we hold from LoC, or the ALTO our own engines write.

## What we did

1. Staged the 36 parts of boxes again at the pinned revision. Every downloaded file and every part has the SHA-256 in `scripts/pictures/newspaper-navigator-baseline.lock.json`.
2. Ran `usnm-ingest pictures-join` with one placements file, the scan fetcher's index of 1,379,114 lines. The curated parts were reduced to their key columns first, with every row kept.
3. Ran `usnm-ingest pictures-score` on `val_20_percent.json`, with the image that shares a scan with the training split taken out, as the baseline does. The Navigator boxes were keyed to images by batch, title, date, edition, reel and frame.
4. Looked for the page number of a frame in files we already hold: issue METS and the file name inside LoC's ALTO.

No request went to LoC.

## Boxes on pages

We know the page for **123,810 of 3,274,561 boxes, 3.8%**. They are on 85,460 pages.

| Class               |     Boxes |  Share | What we know                                                   |
| ------------------- | --------: | -----: | -------------------------------------------------------------- |
| `page`              |   123,810 |  3.78% | The page                                                       |
| `same_batch_day`    | 2,968,795 | 90.66% | Title and day, in the batch version the box was found in       |
| `other_version_day` |   159,828 |  4.88% | Title and day, in another version of the batch                 |
| `other_batch_day`   |     4,828 |  0.15% | Title and day, in another batch                                |
| `not_curated`       |    16,735 |  0.51% | We hold no page of that title on that day                      |
| `unplaced`          |       565 |  0.02% | The batch name, `ncu_frankenver01`, has no version we can read |

Title and day alone place 3,133,451 boxes, 95.7%. That is not enough for a filter on pages.

| Kind         |     Boxes | On a page | Share |  Pages | `same_batch_day` | `other_version_day` | `other_batch_day` | `not_curated` | `unplaced` |
| ------------ | --------: | --------: | ----: | -----: | ---------------: | ------------------: | ----------------: | ------------: | ---------: |
| Photo        | 1,543,525 |    63,463 |  4.1% | 41,555 |        1,375,319 |              92,523 |             3,456 |         8,723 |         41 |
| Illustration |   798,475 |    19,063 |  2.4% | 15,883 |          734,322 |              38,863 |               781 |         5,044 |        402 |
| Comic        |   526,319 |    27,142 |  5.2% | 20,130 |          488,224 |               9,240 |               314 |         1,342 |         57 |
| Cartoon      |   206,054 |     5,173 |  2.5% |  5,004 |          188,727 |              10,856 |               129 |         1,134 |         35 |
| Map          |   200,188 |     8,969 |  4.5% |  8,435 |          182,203 |               8,346 |               148 |           492 |         30 |

Of the 1,379,114 placement lines, 124 could not be read and none was inconsistent. After merging, 1,377,943 scans have one page, 1,377,529 of them in the curated version of their batch, and 1,034 pairs were left out because a scan had two pages or a page had two scans.

Why the rest have no page:

1. **The scan isn't in the index, because we never fetched it.** 2,968,795 boxes, 94.2% of those without a page. The few scans left out above are in this count too. The curated store has the title-day in the same batch version, so what is missing is the number of the page.
2. **LoC reissued the batch after 2020.** 159,828 boxes in 128 batches. We hold another version, and the join doesn't assume that a frame means the same scan in both.
3. **We don't hold the title-day.** 16,735 boxes in 39 batches.

## Page numbers in files we already hold

Yes, for part of the rest. Two kinds of file we already hold give the page number of a frame, and neither needs a request to LoC.

**Issue METS.** LoC's METS lists an issue's pages with the JP2 of each, and `mets_pages` in `crates/usnm-ocr-worker/src/batch.rs` already reads it. We hold the METS of 59,145 of the 855,588 issues that have boxes. Those issues have 418,504 boxes, 12.8% of all.

We read 3,042 of these files, every held file of 54 batches taken in random order, and compared them with the scan index:

- All 12,389 pages that are in both have the same scan in both.
- All 27,215 boxes in the issues read at the time of the count have their frame in the METS.
- A second run of `pictures-join`, with the pages of these 3,042 files as extra placements, raised `page` from 123,810 to 142,576 boxes and added no conflict.

**The file name in LoC's ALTO.** `sourceImageInformation/fileName` is the frame in some batches. We compared it with the scan index on up to two pages a batch, 2,289 pages in 1,207 batches:

| File name                                  | Pages | Same number as the frame |
| ------------------------------------------ | ----: | -----------------------: |
| Only a number (`0007.tif`, `././0007.tif`) | 1,527 |                    1,526 |
| A number after a directory path            |   516 |                      372 |
| Anything else (`0013b.tif`)                |   246 |                        0 |

A bare number was the frame on all but one page, so we use bare numbers. A number after a path was the frame on 372 of 516 pages, and the name alone doesn't show which ones, so we leave those out. We found this rule in these pages. On 68 validation images with a bare name and enough caption words to check, the words were on the same page each time. In a second sample of 3,346 random pages, two from each of 1,673 batches, 2,022 pages (60.4%) had a bare number, and the two pages of a batch always agreed on whether the number was bare.

| Source of the page number                 |    Boxes on a page | Share | How sure                                                                                                                             |
| ----------------------------------------- | -----------------: | ----: | ------------------------------------------------------------------------------------------------------------------------------------ |
| Scan index, today                         |            123,810 |  3.8% | Counted by the join                                                                                                                  |
| Scan index and all held METS              |      about 421,000 | 12.9% | Projected: every box of an issue whose METS we hold. We read 3,042 of the 59,145 files, and all 27,215 boxes checked had their frame |
| Scan index, held METS and bare ALTO names | about 1.54 million |   47% | Estimated from 1,043 batches, 95% interval 43% to 51%                                                                                |

The estimate resamples whole batches, weights them by their boxes, and takes a box as placed when its batch has bare names and the curated version of its batch has the title-day. Boxes in batches LoC has reissued count as not placed.

About half of the boxes would still lack a page number. Two leads for them, neither tested at scale:

- **One known page can be enough for an issue.** The frame minus the page number is the same for the whole issue in 207,163 of the 212,034 issues (97.7%) with two or more pages in the scan index, and in 2,867 of the first 3,038 METS files read (94.4%).
- **The caption words say which page a box is on.** They are LoC's OCR under the box. We looked for the words of a validation image's boxes in the ALTO of each page of its issue. For 270 images with neither a usable METS nor a bare name, one page clearly had them. Where we could check against a METS or a bare name, the words agreed in all 78 checks.

## Who finds the pictures

`val_20_percent.json` has 712 images. One shares its scan with a training image and 19 were added after 1 December 2019, which leaves 692 annotated pages with 1,358 picture boxes. Matching is one to one at IoU 0.5, geometry only.

| Source              |          Pages | Annotated | Predicted | Matched | Precision | Recall |
| ------------------- | -------------: | --------: | --------: | ------: | --------: | -----: |
| Newspaper Navigator |        all 692 |     1,358 |       726 |     590 |     81.3% |  43.4% |
| Newspaper Navigator | 456 with input |       988 |       726 |     590 |     81.3% |  59.7% |
| LoC's ALTO          |        all 692 |     1,358 |         0 |       0 |      none |   0.0% |
| LoC's ALTO          | 435 with input |       930 |         0 |       0 |      none |   0.0% |
| Our engines' ALTO   |   1 with input |         1 |         1 |       0 |      0.0% |   0.0% |

- **Newspaper Navigator.** The result equals the [geometry-only baseline](../reports/2026-10-29-beyond-words-baseline.md), 590 matches of 726 predictions, so the scorer and the keying of its input agree with the separate Python tool. A floor of 0.5 and no floor give the same result, because the dataset has no lower-scored box on these pages.
- **LoC's ALTO names no pictures.** We found the ALTO of 449 of the 712 images, 435 of them among the 692 scored pages. None of the 449 has an `Illustration` block. We also read the ALTO of all the pages we hold from the 652 issues these images come from, 9,622 pages, and found no `Illustration` block there either. Precision has no value because there are no predictions.
- **Our own engines read only one of these pages.** That says nothing about their precision or recall. We have our own ALTO for 14 pages of the 652 issues, and all 14 have `Illustration` blocks written by Tesseract. On five of them the only block covers the whole page. The other nine have 18 to 138 blocks each, 735 in all, and 500 of those cover less than 0.1% of the page. These blocks need filtering by size before anyone uses them as pictures.

An unmatched prediction is not shown to be wrong, because Beyond Words has only the pictures its volunteers marked.

## What is left

- **Don't build a `picture=` filter on today's 3.8%.** It would leave out 96 of every 100 boxes, and which ones it kept would depend on which scans we happened to fetch.
- **Raise the share first.** Read the held METS and the bare ALTO names into a placements file and run the join again. The result would replace the 47% estimate with a count.
- **Then test the caption words** on issues whose pages are known, and use them with the fixed difference inside an issue for the other batches.
- **The maintainer decides** whether the share reached that way is enough for a filter, and whether to ask LoC for the remaining file lists.
- **Score our own engines on more pages.** One page is no measurement. Reading the scored Beyond Words pages with each engine would give one.

This note is wrong if bare ALTO names turn out not to be the frame in batches the sample missed.
