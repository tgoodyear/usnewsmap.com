# How much of the damaged German press is Fraktur, and what a Fraktur reader recovers

**Status:** measured · **Date:** January 2027 · **Measured on:** the frozen Fraktur pilot sample (`ocr/fraktur-pilot`, 1,300 pages, spec `fraktur-pilot-v2`) · **Code:** `scripts/fraktur-pilot/read_pages.py`, `scripts/fraktur-pilot/score.py` · **Issues:** #325

**In short.** Of the damaged German pages from the 1850s to the 1910s, 97.7% are printed in Fraktur (952 of 1,000 sampled pages, 95% interval 94.5 to 99.3%). On those pages `deu_latf` finds 1.41 times as many known words as `deu` (1.40 to 1.42). Blackletter also occurs on the damaged Danish and Finnish pages, and a Fraktur reader finds more known words on them. None of the 100 Lithuanian pages is in blackletter, and a Fraktur reader makes them worse. Known words are not accuracy, and no person checked a page.

## The question

The October 2026 language analysis put forward an explanation for the many damaged German pages: they are printed in Fraktur, and a reader trained on roman type misread them. Nobody had checked the typeface of a sampled page. Two things were to be measured:

1. The share of the damaged German pages (1850s to 1910s) that is printed in Fraktur, and how much text Tesseract's Fraktur model `deu_latf` finds there that its roman model `deu` does not.
2. Whether blackletter also occurs on the damaged Danish, Finnish and Lithuanian pages, and whether a Fraktur reader helps with it.

No person checked a page for this note. All evidence is automatic, except for one look at a small set of windows by an AI assistant. That look is not a human label.

## What we did

**This section, the scripts and the tests were committed before any page of the sample was read.** The rule was not changed afterwards. One step was added after a first try on six pages, before any reading was looked at: Tesseract stops with a floating-point error on many of these JPEG 2000 files when it opens them itself (#455), so the scans are now decoded before they reach it.

### Pages

The sample is the one frozen in `ocr/fraktur-pilot`: 1,000 German, 100 Danish, 100 Finnish and 100 Lithuanian pages, drawn by decade and title. It covers pages whose Library of Congress (LoC) text has a damage score of 0.25 or more, whose language was detected and not mixed, and whose scan we held. Every share below is a share of those pages, not of all pages in the language. Each scan is checked against the sha256 in `pages.jsonl` before it is read. Every page counts with its design weight, the eligible pages of its stratum divided by the selected ones.

### Three signals for the typeface

Each page is cut in a grid of 5 by 6 cells. The middle of each cell gives one window of at most 1,000 by 1,000 pixels at the scan's own resolution, so a page has 30 windows. Each window gets three signals:

| Signal             | What it looks at                                                                                                                         | Blackletter when                                                                                                          | Roman when       |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ---------------- |
| Script detector    | The image: Tesseract 5.5.0, `--psm 0`                                                                                                    | It names `Fraktur`                                                                                                        | It names `Latin` |
| Type-group net     | The image: the DenseNet-121 of `ocrd_typegroups_classifier` 0.5.0, trained on early printed books, averaged over 9 patches of 224 pixels | Fraktur, Schwabacher, Textura, Bastarda and Rotunda outweigh Antiqua and Italic, and the seven together hold at least 0.5 | The reverse      |
| The paired readers | The reading: known words of 4 letters or more whose box is centred in the window                                                         | The Fraktur reader has at least 10, and at least 1.25 times the roman reader's                                            | The reverse      |

A known word is in the `wordfreq` 3.1.1 list of the page's language (up to 100,000 words) or among the 30,000 most frequent English words.

A window is blackletter or roman when at least two of the three signals say so, and undecided otherwise. A page with fewer than 6 decided windows is **undecided**. On the others, the blackletter share of the decided windows decides: 0.8 or more is **Fraktur**, 0.2 or less is **Latin**, and anything between is **mixed**.

### The two readings

| Pages                       | Roman model         | Fraktur reader | Second Fraktur reader |
| --------------------------- | ------------------- | -------------- | --------------------- |
| German                      | `deu`               | `deu_latf`     | none                  |
| Danish, Finnish, Lithuanian | `dan`, `fin`, `lit` | `frak2021`     | `script/Fraktur`      |

All runs use Tesseract 5.5.0 with `--psm 3 --dpi 300`, as the pilot's plan does, on whole pages. Pillow decodes each scan to grey pixels first, and both readers get the same PNG. The plan had `deu_latf` as the Fraktur reader for the three other languages too. Its character set has no æ, ø or å. `frak2021` has æ but not ø or å, and no Fraktur model we know of writes them, or most of the Lithuanian letters. For these three languages all diacritics are therefore removed from both outputs and from the word lists before words are looked up. Nothing is removed for German, whose letters both models write.

### What counts as a gain

A page is a **gain** when the Fraktur reader finds at least 10 known words and at least 1.25 times the roman reader's, and its error score is also lower. It is a **loss** when the same holds the other way round, and **about the same** otherwise. The error score is:

- German: `lm_oov` of the repository's reference-free measure `qe-v1` (`ocr/qe`), which adds the cost of the text under a character language model to the share of words outside the lexicon. Neither reader uses it. `qe-v1`'s own pair decision is not used, because its omission guard is a second count of known words and would agree by construction.
- Danish, Finnish, Lithuanian: the share of words outside the list, without diacritics. `qe-v1` has no Lithuanian. Its Danish and Finnish language models count a missing ø or å as an error, so their score is reported and not used.

The size of the gain is the weighted total of known words from the Fraktur reader divided by the roman reader's. The weighted median of the page ratios, the out-of-lexicon share and Tesseract's word confidence are given beside it. Confidence is not comparable between two models and decides nothing. None of this is accuracy, and LoC's text is not scored.

The readers' signal helps to call a page Fraktur, so a gain on the pages called Fraktur is partly built in. The gain is therefore also given for the pages that the two image signals alone call Fraktur, and for all pages.

A Fraktur reader **helps** a language's blackletter pages if the whole 95% interval of the known-word ratio on them is above 1.

### Intervals

Shares have 95% Clopper-Pearson intervals with Kish's effective sample size in place of the page count. Ratios, medians and means have percentile intervals from 2,000 Rao-Wu bootstrap draws within strata (seed 325). Undecided pages and failed runs are counted and shown, never dropped without a number.

### A machine-assisted look

One window from each of 120 pages (60 German, 20 of each other language) is drawn by hash from the windows that at least one signal called, put on numbered sheets, and labelled by an AI assistant that sees only the picture: blackletter, roman, both, or cannot tell. The labels are then compared with each signal and with the combined call.

## What we measured

All 1,300 scans matched their sha256. Every page was read by both or all three of its readers, 2,900 readings in total, and none failed. Six readings on four pages of one German title passed the 30-minute limit and were repeated with a limit of 100 minutes. `deu`, `deu_latf`, `dan`, `fin`, `lit` and `frak2021` are the files pinned in `ocr/engines/tesseract/models.lock`. `script/Fraktur` is not pinned there and comes from the same `tessdata_best` commit (sha256 `29a867a25f1b00a5e9827356582515619d5102688bc1d14015789c78941116ee`).

In the tables, pages are plain counts and percentages are weighted. Brackets hold 95% intervals, and n_eff is the effective sample size. The full tables are in [`results.json`](../../ocr/fraktur-pilot/results/results.json), and the result of each page is in [`pages.tsv`](../../ocr/fraktur-pilot/results/pages.tsv).

### Typeface

| Sample                   | Pages | n_eff | Fraktur                 | Latin                   | Mixed                  | Undecided           |
| ------------------------ | ----- | ----- | ----------------------- | ----------------------- | ---------------------- | ------------------- |
| German, 1850s to 1910s   | 1,000 | 196   | 952: 97.7% [94.5, 99.3] | 9: 0.4% [0.0, 2.7]      | 19: 1.1% [0.1, 3.7]    | 20: 0.8% [0.1, 3.2] |
| Danish, 1860s to 1910s   | 100   | 27    | 32: 63.0% [42.2, 80.8]  | 60: 24.2% [9.8, 44.6]   | 6: 10.6% [2.1, 28.7]   | 2: 2.2% [0.0, 16.8] |
| Finnish, 1900s and 1910s | 100   | 84    | 47: 49.5% [38.4, 60.7]  | 30: 28.0% [18.8, 38.9]  | 21: 20.5% [12.5, 30.8] | 2: 1.9% [0.1, 7.6]  |
| Lithuanian, 1910s        | 100   | 58    | 0: 0.0% [0.0, 6.2]      | 99: 99.8% [93.5, 100.0] | 0: 0.0% [0.0, 6.2]     | 1: 0.2% [0.0, 6.5]  |

**German.** Applied to the 44,318 eligible pages, 97.7% is about 43,300 pages. Counting only the 980 decided pages gives 98.5% [95.5, 99.7]. The two image signals alone, which do not use the readings, give 96.6% [93.0, 98.7], with 38 pages undecided. Each decade is high, and the 1910s are the only one below 99%:

| Decade | Fraktur pages | Share                | n_eff | Pages with a gain | Share               | Known words, `deu_latf` over `deu` |
| ------ | ------------- | -------------------- | ----- | ----------------- | ------------------- | ---------------------------------- |
| 1850s  | 141 of 143    | 99.9% [92.0, 100.0]  | 46    | 133               | 99.1% [90.6, 100.0] | 1.40 [1.39, 1.42]                  |
| 1860s  | 143 of 143    | 100.0% [90.9, 100.0] | 39    | 135               | 97.3% [86.2, 99.9]  | 1.35 [1.34, 1.37]                  |
| 1870s  | 139 of 143    | 99.5% [87.3, 100.0]  | 30    | 127               | 87.9% [70.7, 96.9]  | 1.38 [1.35, 1.39]                  |
| 1880s  | 134 of 143    | 99.7% [89.7, 100.0]  | 36    | 133               | 97.5% [86.0, 100.0] | 1.34 [1.33, 1.36]                  |
| 1890s  | 140 of 143    | 99.9% [91.4, 100.0]  | 42    | 140               | 99.9% [91.4, 100.0] | 1.39 [1.37, 1.41]                  |
| 1900s  | 137 of 143    | 99.9% [90.4, 100.0]  | 38    | 128               | 93.1% [79.8, 98.8]  | 1.44 [1.41, 1.46]                  |
| 1910s  | 118 of 142    | 93.7% [81.8, 98.8]   | 43    | 123               | 94.4% [82.8, 99.1]  | 1.44 [1.40, 1.47]                  |

**Danish.** The typeface goes with the title. All 15 pages of _Stjernen_ (`2019270503`, 1880s and 1890s) are Fraktur, and so are 13 of 20 pages of _Danskeren_ (`sn86086559`, 1890s to 1910s) and 4 of 7 of _St. Paul Tidende_ (`sn90059649`, 1900s and 1910s). None of the 58 pages of _St. Croix Avis_ (`sn84037526`) is: 57 are Latin and one is undecided. In the look described below, several windows of this title held English text, so some of its pages in the Danish sample may not be Danish. Three _Danskeren_ pages of the 1910s, which count for a large part of the weight, are Latin.

**Finnish.** Title `2011260133` is Latin (28 of 30 pages, 2 undecided). The other two are mostly Fraktur: 25 of 32 pages of `sn83025242`, with 7 mixed, and 22 of 38 of `sn93060356`, with 14 mixed and 2 Latin.

**Lithuanian.** No page is Fraktur or mixed. With an effective sample of 58 pages, up to 6.2% could still be.

### What the Fraktur readers find

| Pages      | Reader against the roman model | Called  | Pages | n_eff | Gain                    | Loss                   | Known words, ratio | Out of lexicon |
| ---------- | ------------------------------ | ------- | ----- | ----- | ----------------------- | ---------------------- | ------------------ | -------------- |
| German     | `deu_latf` / `deu`             | All     | 1,000 | 196   | 919: 94.9% [90.8, 97.5] | 0: 0.0% [0.0, 1.9]     | 1.40 [1.39, 1.41]  | 0.34 / 0.51    |
| German     | `deu_latf` / `deu`             | Fraktur | 952   | 190   | 902: 96.3% [92.5, 98.5] | 0: 0.0% [0.0, 1.9]     | 1.41 [1.40, 1.42]  | 0.34 / 0.51    |
| Danish     | `frak2021` / `dan`             | Fraktur | 32    | 19    | 11: 38.1% [17.4, 62.6]  | 0: 0.0% [0.0, 17.3]    | 1.21 [1.18, 1.24]  | 0.40 / 0.51    |
| Danish     | `script/Fraktur` / `dan`       | Fraktur | 32    | 19    | 15: 49.3% [26.2, 72.5]  | 0: 0.0% [0.0, 17.3]    | 1.25 [1.23, 1.28]  | 0.38 / 0.51    |
| Danish     | `frak2021` / `dan`             | Latin   | 60    | 5     | 0: 0.0% [0.0, 52.6]     | 12: 6.9% [0.0, 60.1]   | 0.85 [0.84, 0.87]  | 0.36 / 0.24    |
| Finnish    | `frak2021` / `fin`             | Fraktur | 47    | 37    | 33: 78.6% [62.0, 90.3]  | 0: 0.0% [0.0, 9.5]     | 1.38 [1.33, 1.42]  | 0.45 / 0.60    |
| Finnish    | `script/Fraktur` / `fin`       | Fraktur | 47    | 37    | 14: 26.0% [13.0, 43.0]  | 0: 0.0% [0.0, 9.5]     | 1.18 [1.14, 1.21]  | 0.53 / 0.60    |
| Finnish    | `frak2021` / `fin`             | Mixed   | 21    | 17    | 1: 7.7% [0.4, 31.0]     | 0: 0.0% [0.0, 19.3]    | 1.13 [1.06, 1.20]  | 0.46 / 0.52    |
| Finnish    | `frak2021` / `fin`             | Latin   | 30    | 30    | 0: 0.0% [0.0, 11.6]     | 5: 16.9% [5.8, 35.0]   | 0.90 [0.87, 0.92]  | 0.34 / 0.27    |
| Lithuanian | `frak2021` / `lit`             | All     | 100   | 58    | 0: 0.0% [0.0, 6.2]      | 44: 59.8% [46.0, 72.5] | 0.76 [0.74, 0.78]  | 0.54 / 0.42    |
| Lithuanian | `script/Fraktur` / `lit`       | All     | 100   | 58    | 0: 0.0% [0.0, 6.2]      | 70: 86.0% [74.4, 93.8] | 0.74 [0.73, 0.75]  | 0.56 / 0.42    |

**German.** The weighted mean page has 1,528 known words in the `deu_latf` reading and 1,090 in the `deu` reading. `deu_latf` finds more known words on each of the 952 Fraktur pages, and the lower `lm_oov` on 947 of them. The result does not depend on the readers' own signal: on the 934 pages that the two image signals alone call Fraktur, the ratio is also 1.41 [1.40, 1.42], with a gain on 886 (96.3% [92.5, 98.5], n_eff 187). On the 9 Latin pages the ratio is 0.95 and no page gains, but one page holds nearly all the weight, so this is no more than an example. The 19 mixed pages have a ratio of 1.13 [1.11, 1.25] and an effective sample size of 3.

**Danish and Finnish.** By the rule, both Fraktur readers help on blackletter pages in both languages: every interval of the ratio is above 1. On the pages the image signals alone call Fraktur, the ratios are 1.20 [1.16, 1.23] with `frak2021` and 1.25 [1.23, 1.27] with `script/Fraktur` for Danish (32 pages, n_eff 21), and 1.36 [1.31, 1.40] and 1.17 [1.14, 1.20] for Finnish (52 pages, n_eff 41). On Latin pages the same readers find fewer known words than the roman model, so the reader has to be chosen by page or by title, not by language. For Danish the better of the two was `script/Fraktur`, for Finnish `frak2021`. The rule did not provide for a test between them.

**Lithuanian.** There is nothing for a Fraktur reader to help with, and both lose known words.

**Time.** On one of the project's servers, one reading of a German page took 147 seconds on average with `deu_latf` and 150 with `deu`, one thread each, while other work ran on the same machine.

### How far the typeface call can be trusted

The three signals agree with each other on most windows that two of them called:

| Pair                               | German, 1,000 pages      | Danish, 100 pages      | Finnish, 100 pages     |
| ---------------------------------- | ------------------------ | ---------------------- | ---------------------- |
| Script detector and type-group net | 23,338 of 24,586 (94.9%) | 1,886 of 1,963 (96.1%) | 1,813 of 1,932 (93.8%) |
| Script detector and readers        | 16,324 of 17,047 (95.8%) | 619 of 683 (90.6%)     | 993 of 1,074 (92.5%)   |
| Type-group net and readers         | 17,231 of 17,401 (99.0%) | 791 of 833 (95.0%)     | 1,054 of 1,095 (96.3%) |

In the machine-assisted look, an AI assistant labelled 120 windows from the picture alone, before any result was read: 64 blackletter, 41 roman and 15 with both. The combined call had an answer for 86 of the 105 windows with one typeface, and all 86 agreed with the label. It had no answer for 8 blackletter and 11 roman windows. Of the 15 windows with both, it called 10 blackletter and 1 roman, and 4 had no answer. Alone, the script detector named the other typeface in 6 of these 105 windows, the type-group net and the readers in none. The labels are in [`look.tsv`](../../ocr/fraktur-pilot/results/look.tsv). This is a small check by a machine, not by a person, and its 120 windows are not weighted.

## What the evidence cannot show

- **Accuracy.** Known words and `lm_oov` say that one reading looks more like German than another. They do not give a character error rate. That needs transcribed pages, and there are none for this sample.
- **Other pages.** The sample holds damaged pages with a detected language and a scan we held. The shares do not apply to undamaged pages, and the sample ends in 1919, so it cannot test whether the lower damage of the 1920s comes from a move to roman type.
- **Cause.** Fraktur is nearly everywhere on the damaged pages and a roman reader does worse on it, which fits the explanation. To show that Fraktur causes the damage in LoC's text, the share on undamaged pages of the same titles and years would be needed.
- **Small effective samples.** The Danish shares rest on four titles and an effective 27 pages, and their intervals are wide. The 9 Latin and 19 mixed German pages are too few to say much about such pages.
- **Interval width.** In the bootstrap, a stratum read whole adds no sampling error, which is right because none of its pages were left out. This covers every stratum with one page (20 of 160 German ones, 1 of 13 Danish). The other strata have at least four sampled pages, and the bootstrap treats them as if they came from a very large set of pages. The intervals of the ratios are therefore slightly too wide, not too narrow.
- **The undecided.** Roman windows were left without a call more often than blackletter ones in the look (11 of 41 against 8 of 64), so the undecided and mixed pages may hold some more roman type. Even if all 48 German pages not called Fraktur were Latin, the Fraktur share would stay at 97.7%.
- **Letters.** No Fraktur reader used here writes ø or å. The Danish and Finnish counts ignore diacritics, so they do not show the loss of these letters, which would matter in search.

## What is left

- A re-read of damaged German pages from before 1920 can take Fraktur as the default, with a check by page or title for the exceptions. One title, `sn90053038`, has no Fraktur page in the sample (6 Latin, 1 undecided). This note compares `deu_latf` with `deu` only. It does not compare the other Fraktur readers on German pages, and it does not choose a model or start a run.
- For Danish and Finnish, the typeface follows the title closely enough to choose the reader by title, with a check by page for the titles that mix.
- Lithuanian pages of the 1910s need no Fraktur reader.
