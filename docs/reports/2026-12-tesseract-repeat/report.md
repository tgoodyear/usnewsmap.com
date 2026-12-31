# Tesseract read twice: 900 newspaper regions

We ran the same Tesseract program twice on the same 900 newspaper regions, on the same computer. All 900 came out the same both times: the text, the word boxes and the confidence of every word.

This measures repeatability, not accuracy. It wasn't preregistered: the two runs are the starting point of a set we plan to read again every month, and the comparison is a count of files that differ.

## Method

- **Regions.** 900 blocks of text, one from each of 900 pages: 600 English, and 300 in 21 other languages. They were cut from Chronicling America scans once, and both runs read the same picture files. The set was drawn and frozen before the first run.
- **Reader.** Tesseract 5.5.0 (Debian package `5.5.0-1+b1`, Leptonica 1.84.1), with one model or pair of models for each language. The `model` column names it. `frak2021`, `yidj2` and the rest are the ones in [`ocr/engines/engines.toml`](../../../ocr/engines/engines.toml).
- **Command.** `OMP_THREAD_LIMIT=1 tesseract <picture> <out> -l <model> --psm 6 --dpi 300 -c tessedit_create_txt=1 -c tessedit_create_tsv=1`. Each region was a separate process, and several ran at once.
- **Computer.** One machine with an Intel Xeon Gold 6246, which has AVX-512. The second run started when the first had finished, on 29 December 2026.
- **Comparison.** The words, boxes, line numbers and confidences come from Tesseract's TSV output, which gives confidences to six decimals.

## Result

|                                  | Regions |
| -------------------------------- | ------: |
| Read in both runs                |     900 |
| Same text                        |     900 |
| Same words, boxes and line order |     900 |
| Same confidence for every word   |     900 |

Together the regions hold 440,436 characters and 80,372 words as Tesseract read them.

With no difference in 900 regions, the 95% upper limit on the share that would differ is about 0.3% (three in 900).

## What it doesn't show

- **Other processors.** The same program can differ slightly between processor types. On 33 pages read on two processors, one with AVX-512, the text and boxes matched, and on two of the pages one word's confidence differed in its last digit. In another case one patch of junk characters was split differently.
- **Other builds.** Our Windows and Linux builds of Tesseract 5.5.0 differ more: by 0.8% to 8.0% of characters on ten of 12 pages, and by 32% and 63% on two pages that both read badly. The [native OCR notes](../../boinc/apps/native-ocr.md) have both comparisons.
- **Whole pages.** These are single blocks of text, so Tesseract didn't have to find the columns.

## Data

The data isn't kept in the repository. It is one file, `regions.csv`, in the release [`data-report-2026-12-tesseract-repeat-20261229-56aa037`](https://github.com/tgoodyear/usnewsmap.com/releases/tag/data-report-2026-12-tesseract-repeat-20261229-56aa037). It has one row for each region: its number, language and model, the size of its picture in pixels, and for each run (`_1` and `_2`) the number of characters and words, and the SHA-256 of the text, of the words with their boxes and line numbers, and of the confidences. The languages are MARC codes. The rows are in a shuffled order.

The file has no text, picture or page name. The regions belong to a test set that other readers will be measured on, so we don't say which pages they come from.

To fetch the file into `data/` and count the matches again:

```sh
scripts/ops/data-assets.sh --fetch --set report-2026-12-tesseract-repeat
python3 docs/reports/2026-12-tesseract-repeat/scripts/check_repeat.py
```
