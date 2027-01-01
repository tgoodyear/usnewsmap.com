# How much of the damaged German press is Fraktur, and what a Fraktur reader recovers

**Status:** rule written, pages not read yet · **Date:** January 2027 · **Measured on:** the frozen Fraktur pilot sample (`ocr/fraktur-pilot`, 1,300 pages, spec `fraktur-pilot-v2`) · **Code:** `scripts/fraktur-pilot/read_pages.py`, `scripts/fraktur-pilot/score.py` · **Issues:** #325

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

Not run yet.

## What is left

Not written yet.
