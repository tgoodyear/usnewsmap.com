# Data notes: Claude models as newspaper readers

The data isn't kept in the repository. It is in the release [`data-report-2026-12-frontier-readers-20261229-1d9bc10`](https://github.com/tgoodyear/usnewsmap.com/releases/tag/data-report-2026-12-frontier-readers-20261229-1d9bc10), which holds the scores behind parts 1 and 3 of the [report](report.md). It has numbers and ids only: no reading, no transcription and no picture. The [source-rights notice](../report-data-rights.txt) names the sources.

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
- `text_lines`, `unread`: lines of the truth, and how many weren't read. Lines under 15 characters or three words are left out.
- `words`: words of the truth on those lines that were read, less two for each line, because the words at its ends can be parts of words. It is the denominator of the silent-error rate, not the length of the reading.
- `silent`: wrong words on those lines that are real words, or numbers. `number`: the numbers among them. `visible`: the other wrong words.
- `truth`: words in the truth. `made_up_words`: words in passages that match nothing in the truth or in another family's readings and that read as language, before any picture check. `remarks`, `remark_words`: remarks about the picture. `untruthed`: words in passages that match nothing in the truth but that another family of readers also has. They aren't in `made_up_words`, so this isn't a total of unmatched words.
- `cover`, `lines`, `succ`, `pairs`: counts for coverage and reading order. They are blank for the arms and pages that have no boxes.

## What to know before using it

- The arms are named as in the scripts: `tess-cut` is Tesseract on column strips, `tess-whole` Tesseract on the whole page, `as-low` and `as-medium` Haiku on blocks, `agree` the agreement of two Haiku readings, and `strips` Haiku on column strips.
- Rates in part 3 are worked out for each language first and then averaged over the four languages. Pooling all rows gives different numbers.
- The ten English pages (`lang` is `en`) decide nothing, because their truth covers part of each page.
- `loc` rows in `crops.csv` cover `en-as` only. The truth of `en-op` was made by correcting the Library of Congress text, so it can't score that text.
- The judge declined 10 of the 82 pages. Those rows aren't answers: `printed` is 0 for the readers' passages and the printed controls, and 1 for the controls that aren't printed, so both kinds of control count as wrong.
