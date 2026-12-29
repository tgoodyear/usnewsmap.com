# Training Tesseract on German black-letter newspapers (24 Nov 2026)

Tesseract's stock model for German black letter, `frak2021`, misreads about one character in ten on German newspapers. We trained it further on newspaper lines and tested it on newspaper titles it had never seen. The plan and its decision rule were posted in [issue #2127](https://github.com/tgoodyear/usnewsmap.com/issues/2127) before any test page was read.

## Result

The test set has 115 pages from 18 titles: 26,314 lines and 1,215,730 characters. Each model read it once.

| Model | Character error rate |
| --- | ---: |
| Stock `frak2021` | 10.21% |
| **Trained on real newspaper lines** | **4.62%** |
| Trained on real lines and synthetic ones | 4.96% |

- **Training on real lines passed.** Its error rate is 5.59 points below the stock model's (95% interval 3.17 to 8.95), and lower on all 18 titles.
- **Synthetic lines failed.** They were made from letters cut out of printed pages. Adding them raised the error rate by 0.35 points (0.11 to 0.62).

The [result comment](https://github.com/tgoodyear/usnewsmap.com/issues/2127#issuecomment-7130309126) has the decision rule applied step by step.

## Method

- **Training pages.** 531 pages of the _Kölnische Zeitung_ from Chronicling Germany, and every page of Reichsanzeiger-GT (101), the NZZ black-letter set (167) and the Austrian newspapers of NewsEye (161). Another 17 pages of the _Kölnische Zeitung_ were used to choose the checkpoint.
- **Test pages.** Pages of Chronicling Germany from 1830 to 1933, from every title but the _Kölnische Zeitung_.
- **Reading.** Tesseract 5.5.0, one line at a time, on lines cut out with the dataset's own line positions.
- **Scoring.** Edits over characters, pooled over all lines. Old letter forms, quotation marks, dashes and spaces are made the same in both texts first. The intervals come from drawing the titles again 2,000 times.

## Limits

- All test titles were printed in Germany. The result doesn't show how the model does on German newspapers printed in the United States.
- The lines were cut at the positions given in the dataset, so errors in finding lines aren't counted.
- Most reference text was made by a machine and then corrected. 94 of the 115 test pages were still marked as in progress, and the training pages come from the same project. On the 21 finished pages, the rates are 14.97% for the stock model and 8.98% for the trained one.
- 15 test lines have characters that `frak2021` can't write. They count against every model.

## Data

The data isn't kept in the repository. The release [`data-report-2026-11-fraktur-training-20261229-1d9bc10`](https://github.com/tgoodyear/usnewsmap.com/releases/tag/data-report-2026-11-fraktur-training-20261229-1d9bc10) holds the scores in one file, `lines.csv`, with a row for each of the 26,314 lines: `title`, `page`, `line`, `chars` (characters in the reference) and the edits of each model (`edits_stock`, `edits_trained` and `edits_trained_synthetic`). It has no text. The pages are from Chronicling Germany (Schultze et al. 2025, CC BY-NC 4.0); the [source-rights notice](../report-data-rights.txt) has the terms.

```sh
scripts/ops/data-assets.sh --fetch --set report-2026-11-fraktur-training
python3 docs/reports/2026-11-fraktur-training/scripts/check_scores.py
```

The script prints the table above and the rates of each title.
