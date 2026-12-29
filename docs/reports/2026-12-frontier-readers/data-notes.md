# Data notes: Claude models as newspaper readers

The data set `report-2026-12-frontier-readers` holds the scores behind parts 1 and 3 of the [report](report.md). It has numbers and ids only: no reading, no transcription and no picture. The [source-rights notice](../report-data-rights.txt) names the sources.

To fetch it into `data/` and work out the main figures again:

```sh
scripts/ops/data-assets.sh --fetch --set report-2026-12-frontier-readers
python3 docs/reports/2026-12-frontier-readers/scripts/check_scores.py
```

## Files

| File | One row for each | Columns |
| --- | --- | --- |
| `crops.csv` | reader and crop, part 1 | `chars` and `edits` are folded, `unfolded_chars` and `unfolded_edits` are not. CER is `edits` over `chars`, pooled over a set. |
| `repeat.csv` | crop read twice by Haiku at medium effort | `identical` is 1 if both readings are the same text. |
| `pages.csv` | arm and page, part 3 | See below. |
| `picture-check.csv` | passage shown to the judge | `words` in the passage; `printed` is 1 if the judge said it is on the page. The two `control` arms are passages known to be printed or not. |
| `blurred.csv` | arm and blurred block | `words` written; `right` and `wrong` are real words that are and aren't printed; `made_up` is 1 if the block failed; `remark` is 1 for a remark about the picture; `refused` is 1 if the model declined. |
| `hidden-lines.csv` | arm and page | `hidden` lines, and how many of them the reader `supplied`. |
| `layout.csv` | way of finding blocks, and page | Counts for finding blocks and for reading order. |
| `cost.csv` | arm | Dollars for 1,000 pages. |

## Columns of `pages.csv`

- `wr`, `wp`, `wf`: word recall, precision and F1. `tr`, `tp`, `tf`: the same for runs of three words.
- `ie`, `in`: edits and characters for the line CER, blank on English pages.
- `text_lines`, `unread`: lines of the truth, and how many weren't read.
- `words`, `visible`, `number`, `silent`: words written, and the wrong ones by kind.
- `truth`: words in the truth. `made_up_words`: words in passages that match nothing in the truth and read as language, before any picture check. `remarks`, `remark_words`: remarks about the picture. `untruthed`: words in all passages without a match, readable or not.
- `cover`, `lines`, `succ`, `pairs`: counts for coverage and reading order. They are blank for the arms and pages that have no boxes.

## What to know before using it

- The arms are named as in the scripts: `tess-cut` is Tesseract on column strips, `tess-whole` Tesseract on the whole page, `as-low` and `as-medium` Haiku on blocks, `agree` the agreement of two Haiku readings, and `strips` Haiku on column strips.
- Rates in part 3 are worked out for each language first and then averaged over the four languages. Pooling all rows gives different numbers.
- The ten English pages (`lang` is `en`) decide nothing, because their truth covers part of each page.
- `loc` rows in `crops.csv` cover `en-as` only. The truth of `en-op` was made by correcting the Library of Congress text, so it can't score that text.
- The judge declined 10 of the 82 pages. Its answers there are recorded as not printed.
