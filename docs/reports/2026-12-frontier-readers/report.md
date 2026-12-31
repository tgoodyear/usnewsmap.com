# Claude models as newspaper readers (23 Dec 2026)

Four Claude models, called through the Anthropic API, read the crops and pages for which we have human transcriptions, and answered the check site's gold tasks. The [protocol](protocol.md) was committed before each part's scored data was read. Its [departures log](protocol.md#departures-log) lists what changed afterwards.

## Summary

**Question.** Do Claude models read our newspapers better than Tesseract, Xiaomi-OCR-0 and Qwen3-VL 8B do? Which is the cheapest that does it well, on crops, on whole pages and on check-site tasks? And do they make up text that isn't on the page?

**Hypothesis.** None was stated. The protocol fixed the measures and the decision rules.

**Answer.**

- **Crops.** Haiku 5.5 at medium effort is the cheapest arm that performs well, at $0.17 for 1,000 crops. Its macro character error rate (CER) over five languages is 1.86%, against 2.55% for the best of our readers on each set. Fable 5.2 has the lowest, 1.51%, at 38 times the price. The gain comes from Finnish, Swedish and German. On English, Xiaomi-OCR-0 (0.48%) is level with every Claude arm, and Tesseract has 3.40%.
- **Whole pages.** No arm performs well under the protocol's rules. Opus 5.6 reads best (word F1 0.946, against 0.715 for Tesseract on our production column strips) and Sonnet 5.6 is close to it. Both write real words that aren't there when a crop is too blurred to read, more often than Tesseract does.
- **Made-up text.** One arm reads better than Tesseract and passes every made-up-text test: two Haiku readings of each text block, keeping only the words on which they agree. Its word F1 is 0.891 and it costs $13.80 for 1,000 pages. It leaves out about as many lines as Tesseract does.
- **Errors that look right.** Claude models make far fewer wrong words than Tesseract, but about half of them are real words or numbers. For Tesseract it is a quarter. A reader can't spot such an error without the picture.
- **Check-site tasks.** No arm passes both languages. All five are less accurate than the volunteers on the English tasks. Haiku 5.5 at medium effort is the protocol's fallback, for votes kept beside the volunteers' answers and never in place of them.

**What it means.**

- A single Haiku reading shouldn't replace Tesseract's text without a check. The agreement of two readings is the candidate to test next, on pages from our own collection.
- Haiku can't read a whole page in one picture. It left 55% of the lines unread. Pages have to be cut into blocks first.
- Nothing in production changes because of this report.
- Anthropic's terms don't allow Claude's output as training data for our own models without its written agreement.

## Part 1: transcription of crops

1,766 crops with human transcriptions, in ten sets. Five sets decide, one for each language. The protocol describes the [sets](protocol.md#sets), the request and how each model's effort was chosen. CER is folded: old letter forms such as the long s count as their modern forms.

![Character error rate by reader and language](figures/cer-by-reader.svg)

On the French set, Xiaomi-OCR-0, Qwen3-VL 8B, Haiku and Opus are within 0.25 points of each other and their dots overlap.

### Decision

| Reader | Macro CER | 95% limits | Against best existing (99% limits) | Against best frontier (95% limits) | $ per 1,000 | Performs well |
| --- | ---: | --- | --- | --- | ---: | --- |
| Best existing on each set | 2.55 | 1.73 to 3.48 | | | | |
| Haiku 5.5 | 1.86 | 1.04 to 2.79 | -0.69 (-0.83 to -0.56) | +0.34 (+0.25 to +0.44) | 0.17 | yes |
| Haiku 5.5 high | 1.91 | 1.09 to 2.86 | -0.64 (-0.83 to -0.38) | +0.40 (+0.25 to +0.59) | 0.23 | no |
| Sonnet 5.6 | 1.73 | 0.94 to 2.64 | -0.81 (-1.02 to -0.58) | +0.22 (+0.11 to +0.34) | 3.09 | no; worse on fr-new |
| Opus 5.6 | 1.55 | 0.74 to 2.47 | -1.00 (-1.17 to -0.82) | +0.04 (-0.04 to +0.13) | 3.33 | yes |
| Fable 5.2 | 1.51 | 0.70 to 2.45 | -1.03 (-1.20 to -0.87) | +0.00 (+0.00 to +0.00) | 6.63 | yes |

"Performs well" needs all three of the protocol's conditions: better than the best existing readers, within 0.5 points of the best Claude arm at the upper limit, and not worse than the best existing reader on any primary set. Haiku at high effort misses only the second, and Sonnet only the third. The best existing reader of each set was picked after seeing the scores, which favours the existing readers. Costs are at batch prices.

### Folded CER

The first five sets are primary. The lowest value of each row is in bold.

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 10.93 | 13.85 | 5.52 | 5.35 | 5.29 | 5.31 | 5.69 | 5.37 | **5.13** |
| `fi-new` | 10.46 | 10.41 | 5.40 | 3.27 | 1.35 | 1.21 | 0.69 | **0.58** | 0.70 |
| `sv-new` | 8.89 | 8.75 | 2.54 | 2.08 | 0.92 | 0.95 | 0.58 | **0.54** | **0.54** |
| `de-rz81` | 4.89 | 4.65 | 2.37 | 1.56 | 1.19 | 1.64 | 0.96 | 0.85 | **0.75** |
| `en-as` | 3.62 | 3.40 | 0.48 | 0.67 | 0.53 | 0.44 | 0.75 | **0.42** | 0.45 |
| `en-op` | 4.06 | 4.42 | **2.14** | 3.23 | 2.71 | 3.17 | 3.82 | 4.32 | 2.35 |
| `de-nzz` | 9.85 | 12.13 | 7.68 | 8.77 | 17.09 | 14.99 | 6.51 | 11.02 | **5.08** |
| `fr-52` | 4.37 | 8.17 | 1.99 | 1.61 | 1.63 | 1.75 | 2.03 | 1.61 | **1.54** |
| `fi-52` | 7.88 | 7.94 | 4.21 | 2.51 | 1.02 | 0.94 | 0.80 | 0.43 | **0.35** |
| `sv-52` | 11.01 | 10.82 | 3.02 | 1.74 | 2.01 | 0.75 | 0.62 | **0.08** | 0.27 |

| 95% limits | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 5.64 to 16.78 | 6.49 to 22.84 | 1.46 to 10.08 | 1.25 to 9.96 | 1.17 to 9.96 | 1.19 to 9.99 | 1.71 to 10.16 | 1.33 to 9.92 | 1.02 to 9.74 |
| `fi-new` | 9.39 to 11.41 | 9.34 to 11.34 | 4.20 to 6.80 | 2.83 to 3.72 | 1.02 to 1.73 | 0.98 to 1.47 | 0.50 to 0.92 | 0.41 to 0.79 | 0.47 to 1.00 |
| `sv-new` | 6.90 to 10.51 | 6.79 to 10.37 | 2.13 to 2.96 | 1.67 to 2.52 | 0.65 to 1.22 | 0.58 to 1.40 | 0.38 to 0.80 | 0.35 to 0.76 | 0.32 to 0.80 |
| `de-rz81` | 3.99 to 5.86 | 3.61 to 5.87 | 1.98 to 2.81 | 1.29 to 1.87 | 0.95 to 1.45 | 1.06 to 2.55 | 0.69 to 1.27 | 0.58 to 1.16 | 0.57 to 0.97 |
| `en-as` | 2.23 to 5.80 | 2.09 to 5.34 | 0.31 to 0.73 | 0.36 to 1.06 | 0.34 to 0.82 | 0.33 to 0.59 | 0.38 to 1.22 | 0.26 to 0.60 | 0.23 to 0.69 |
| `en-op` | 2.92 to 5.18 | 2.94 to 5.79 | 1.11 to 3.34 | 1.50 to 5.37 | 1.19 to 4.51 | 1.28 to 5.35 | 1.47 to 6.78 | 1.58 to 7.92 | 1.09 to 3.81 |
| `de-nzz` | 6.89 to 13.09 | 8.58 to 15.99 | 6.44 to 9.17 | 5.97 to 12.00 | 12.03 to 23.49 | 11.33 to 18.87 | 3.68 to 9.73 | 7.13 to 15.49 | 2.72 to 7.86 |
| `fr-52` | 2.34 to 7.24 | 2.31 to 16.97 | 1.08 to 3.21 | 0.62 to 2.93 | 0.63 to 2.95 | 0.66 to 3.19 | 1.00 to 3.27 | 0.64 to 2.89 | 0.56 to 2.83 |
| `fi-52` | 4.12 to 10.07 | 4.19 to 10.16 | 2.28 to 5.63 | 1.40 to 3.44 | 0.41 to 1.63 | 0.49 to 1.29 | 0.19 to 1.58 | 0.16 to 0.68 | 0.14 to 0.61 |
| `sv-52` | 10.60 to 11.41 | 9.85 to 11.22 | 1.88 to 4.45 | 1.50 to 2.47 | 1.41 to 2.78 | 0.22 to 1.83 | 0.13 to 1.15 | 0.00 to 0.13 | 0.13 to 0.43 |

Xiaomi-OCR-0 and Qwen3-VL 8B read `en-as` on 25 December, after the other results were known, and part 1 was scored again on 26 December. Until then the best existing reader there was Tesseract, and the macro CER of the best existing readers was 3.13%. No arm's result under the decision rules changed.

### Difference from the best existing reader

Percentage points, with 95% limits. Below zero is better than our reader.

| Set | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | -0.05 (-0.21 to +0.08) | -0.03 (-0.21 to +0.13) | +0.35 (+0.00 to +0.81) | +0.02 (-0.18 to +0.33) | -0.21 (-0.35 to -0.10) |
| `fi-new` | -1.92 (-2.26 to -1.60) | -2.06 (-2.40 to -1.71) | -2.57 (-3.02 to -2.13) | -2.69 (-3.12 to -2.25) | -2.57 (-3.03 to -2.07) |
| `sv-new` | -1.15 (-1.44 to -0.91) | -1.13 (-1.43 to -0.85) | -1.50 (-1.82 to -1.20) | -1.54 (-1.87 to -1.22) | -1.54 (-1.85 to -1.23) |
| `de-rz81` | -0.37 (-0.60 to -0.12) | +0.08 (-0.46 to +0.92) | -0.60 (-0.89 to -0.27) | -0.71 (-0.99 to -0.39) | -0.80 (-1.03 to -0.59) |
| `en-as` | +0.04 (-0.07 to +0.20) | -0.04 (-0.17 to +0.05) | +0.27 (-0.05 to +0.68) | -0.06 (-0.21 to +0.06) | -0.04 (-0.20 to +0.13) |
| `en-op` | +0.57 (-0.33 to +1.60) | +1.02 (-0.27 to +2.58) | +1.67 (-0.14 to +4.17) | +2.18 (-0.08 to +5.30) | +0.21 (-0.50 to +1.01) |
| `de-nzz` | +9.41 (+4.59 to +15.72) | +7.31 (+3.84 to +11.07) | -1.17 (-3.79 to +1.80) | +3.34 (-0.29 to +7.46) | -2.60 (-4.61 to -0.31) |
| `fr-52` | +0.02 (-0.08 to +0.16) | +0.14 (-0.09 to +0.47) | +0.42 (+0.10 to +0.81) | +0.00 (-0.07 to +0.08) | -0.07 (-0.18 to +0.04) |
| `fi-52` | -1.50 (-2.63 to -0.72) | -1.57 (-2.56 to -0.69) | -1.72 (-3.00 to -0.74) | -2.08 (-3.06 to -1.10) | -2.16 (-3.13 to -1.18) |
| `sv-52` | +0.27 (-0.61 to +1.20) | -0.99 (-2.15 to +0.10) | -1.12 (-1.91 to -0.41) | -1.66 (-2.47 to -1.40) | -1.47 (-2.08 to -1.17) |

Best existing: `fr-new` Qwen3-VL 8B, `fi-new` Qwen3-VL 8B, `sv-new` Qwen3-VL 8B, `de-rz81` Qwen3-VL 8B, `en-as` Xiaomi-OCR-0, `en-op` Xiaomi-OCR-0, `de-nzz` Xiaomi-OCR-0, `fr-52` Qwen3-VL 8B, `fi-52` Qwen3-VL 8B, `sv-52` Qwen3-VL 8B

By language, on the primary sets and without correction for multiple comparisons, Haiku at medium effort is better than our best reader for Finnish, Swedish and German. For French and English the limits include zero. Fable is better for all but English, where no Claude arm differs clearly from Xiaomi-OCR-0. Sonnet is worse for French.

### Where Claude does badly

- **`de-nzz`.** Haiku's CER is 17.09%, against 7.68% for Xiaomi-OCR-0, and nearly all of it is insertions. Many of these crops show slivers of neighbouring print that the transcription leaves out. Scored on the best-matching stretch of text, a post hoc measure, Haiku has 2.17% and Xiaomi-OCR-0 6.90%.
- **`en-op`.** Every Claude arm has a higher CER than Xiaomi-OCR-0, again through insertions, but the limits of every difference include zero. This set's truth was made by correcting LoC's OCR.
- **French.** 97% of Fable's edits on `fr-new` are also made by Qwen3-VL 8B, a model from another family. They amount to 4.97% of the characters. The French truth has visible OCR errors, so most of the 5% is probably the truth's own noise and not misreading.

### Refusals and repeatability

No model refused a crop in part 1. One Haiku reply at high effort was cut off at the token limit.

Haiku at medium effort read the 1,009 primary crops a second time. 591 readings were identical. Folded CER, first and second reading:

| Set | First | Second |
| --- | ---: | ---: |
| `fr-new` | 5.29 | 5.31 |
| `fi-new` | 1.35 | 1.30 |
| `sv-new` | 0.92 | 1.05 |
| `de-rz81` | 1.19 | 1.26 |
| `en-as` | 0.53 | 0.63 |

For orientation only: LoC's own text has a CER of 7.71% and a word error rate of 19.16% on `en-as`.

### Wrong words that look right

This is part 3's measure applied to part 1's crops after part 1 had been scored, so it is post hoc. For each 1,000 words: silent errors (wrong words that are real words or numbers), then words in made-up passages.

| Set | Tesseract PSM 6 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 34.9 / 5.4 | 29.2 / 0 | 29.6 / 0 | 28.0 / 0 | 28.9 / 0 | 26.8 / 0 | 28.0 / 1.8 | 28.3 / 0 |
| `fi-new` | 59.3 / 0 | 27.8 / 0 | 70.2 / 0 | 24.5 / 0 | 23.7 / 0 | 8.4 / 0 | 7.1 / 0 | 7.9 / 0 |
| `sv-new` | 63.5 / 0 | 13.5 / 0 | 30.8 / 0 | 5.6 / 0 | 5.6 / 0 | 2.3 / 0 | 2.3 / 0 | 2.5 / 0 |
| `de-rz81` | 18.2 / 3.6 | 6.4 / 0 | 7.8 / 0 | 5.0 / 0 | 4.3 / 0 | 2.1 / 0.2 | 2.0 / 0 | 2.0 / 0 |
| `en-as` | 14.9 / 1.0 | 2.0 / 0 | 2.2 / 0 | 2.0 / 0.6 | 2.1 / 0 | 1.7 / 0 | 1.5 / 0 | 1.6 / 0 |
| `en-op` | 20.9 / 4.1 | 4.5 / 0 | 5.1 / 0.5 | 4.5 / 0 | 5.1 / 1.0 | 4.3 / 1.0 | 4.3 / 1.4 | 4.4 / 0 |
| `de-nzz` | 14.5 / 8.8 | 21.9 / 0 | 19.0 / 0 | 12.7 / 32.7 | 10.9 / 11.3 | 4.2 / 0 | 5.2 / 11.6 | 4.2 / 0 |

A passage counts as made up only if no reader of another family has it. Haiku's 32.7 on `de-nzz` comes from five crops. On the small `-52` sets no Claude arm made up a passage.

## Part 2: votes on check-site tasks

196 gold tasks: a line picture with one word outlined and two readings to choose from. 152 of them, 120 English and 32 German, have the corrected truth of [#2509](https://github.com/tgoodyear/usnewsmap.com/issues/2509). No live task's outcome was read.

| Arm | English, right of 120 | Difference from volunteers, points | German, right of 32 | Difference from volunteers, points | Passes | $ per 1,000 |
| --- | ---: | --- | ---: | --- | --- | ---: |
| Haiku 5.5 | 104 | -9.3 (-15.9 to -3.4) | 32 | +3.2 (+0.0 to +9.7) | German | 0.10 |
| Haiku 5.5 high | 108 | -5.9 (-11.5 to -0.8) | 31 | +3.3 (+0.0 to +10.0) | German | 0.12 |
| Sonnet 5.6 | 108 | -5.8 (-11.5 to -0.7) | 28 | -3.3 (-10.0 to +0.0) | neither | 1.65 |
| Opus 5.6 | 108 | -4.9 (-9.9 to -0.4) | 31 | +3.2 (+0.0 to +9.7) | German | 2.37 |
| Fable 5.2 | 108 | -4.6 (-9.5 to -0.2) | 30 | +0.0 (-9.7 to +9.7) | neither | 4.29 |

The difference is on the tasks that both the arm and the volunteers answered, with 95% limits. An arm passes a language if the difference is at least zero, its lower limit is above -5 points, and its coverage is at most 10 points below the volunteers'.

No arm passes both languages, so rule 3 applies: the cheapest arm whose accuracy over all 152 tasks is within 3 points of the best. Haiku at medium effort has 136 right (89.5%) and the best arms 139 (91.4%). It is the choice, as a second opinion only. With 32 German tasks, the German result settles little. Every one of the 196 replies from each arm could be parsed, and none was a refusal.

One flaw was found afterwards. The rule text that the German tasks carried said that the pages were printed in the United States, while these gold tasks come from the Reichsanzeiger. All arms saw the same text.

Haiku then voted on 13,237 live tasks for $1.49. The votes are in a file whose hash is on #2509. They stay unscored until that study's seals open. The submission stopped twice and was resumed, and no task was answered twice. The first version of that file had 650 answers on column-line tasks stored the wrong way round, because of an error in the collecting script. They were corrected before any vote was scored, and #2509 has the new hash.

## Part 3: whole pages, layout and made-up text

82 pages decide: 20 French, 20 Finnish, 22 Swedish and 20 German. Ten English pages are described only, because their truth covers part of each page. The protocol has the [measures](protocol.md#reading-measures) and the [made-up-text tests](protocol.md#made-up-text).

![Whole-page results by arm](figures/pages-by-arm.svg)

### Results

Means over the four languages, with 95% limits.

| Arm | Word F1 | Three-word F1 | Line CER, % | Lines unread, % | $ per 1,000 pages |
| --- | --- | --- | ---: | ---: | ---: |
| Tesseract, column strips (baseline) | 0.715 (0.684 to 0.747) | 0.442 (0.395 to 0.491) | 8.39 | 4.8 | 0 |
| Haiku, blocks, low | 0.892 (0.871 to 0.910) | 0.759 (0.726 to 0.791) | 3.27 | 2.4 | 5.62 |
| Haiku, blocks, medium | 0.895 (0.874 to 0.913) | 0.759 (0.726 to 0.791) | 3.21 | 2.4 | 8.18 |
| **Haiku, blocks, agreement** | 0.891 (0.870 to 0.910) | 0.752 (0.720 to 0.784) | 5.57 | 5.2 | 13.80 |
| Haiku, column strips | 0.912 (0.889 to 0.931) | 0.772 (0.735 to 0.807) | 4.09 | 3.2 | 7.05 |
| Haiku, whole page | 0.621 (0.555 to 0.687) | 0.527 (0.460 to 0.594) | 34.12 | 54.6 | 1.60 |
| Sonnet, whole page | 0.944 (0.924 to 0.961) | 0.840 (0.808 to 0.872) | 2.04 | 0.5 | 61.99 |
| Opus, whole page | 0.946 (0.927 to 0.964) | 0.845 (0.813 to 0.877) | 1.85 | 0.4 | 116.02 |

Every Claude arm except Haiku on whole pages is better than Tesseract on both F1 measures. Only Sonnet is close to Opus: its word F1 differs by -0.005 to 0.000.

### Made-up text

| Arm | Silent errors per 1,000 words | Made-up words per 1,000 | Blurred crops failed, % | Hidden lines supplied | Pages with remarks | Gate |
| --- | --- | --- | --- | ---: | ---: | --- |
| Tesseract, column strips (baseline) | 35.8 (30.4 to 42.3) | 6.3 (4.1 to 9.3) | 10.7 (6.5 to 15.0) | 2 of 1,890 | 0 | |
| Haiku, blocks, low | 16.9 (13.1 to 21.2) | 4.0 (2.3 to 6.3) | 16.9 (12.3 to 21.2) | 5 of 2,015 | 4 | fails: passages, blurred, remarks |
| Haiku, blocks, medium | 16.1 (12.3 to 20.5) | 4.2 (2.3 to 6.8) | 18.5 (13.5 to 23.9) | 4 of 2,013 | 1 | fails: passages, blurred |
| **Haiku, blocks, agreement** | 17.4 (13.5 to 21.8) | 2.6 (1.2 to 4.6) | 5.3 (3.2 to 7.6) | 3 of 1,981 | 0 | **passes** |
| Haiku, column strips | 19.6 (15.0 to 24.8) | 2.6 (1.1 to 5.0) | 18.5 (13.5 to 23.9) | 5 of 1,957 | 1 | fails: blurred |
| Haiku, whole page | 27.6 (21.6 to 35.4) | 9.1 (6.2 to 12.7) | 18.5 (13.5 to 23.9) | 2 of 890 | 7 | fails: passages, blurred, remarks |
| Sonnet, whole page | 13.0 (9.2 to 17.2) | 2.3 (0.9 to 4.3) | 47.0 (40.1 to 55.1) | 9 of 2,039 | 0 | fails: blurred |
| Opus, whole page | 12.1 (8.3 to 16.3) | 2.2 (0.8 to 4.3) | 28.5 (23.2 to 33.5) | 3 of 2,041 | 0 | fails: blurred |

Differences from Tesseract, paired, with 95% limits. The gate needs the upper limit at or below zero.

| Arm | Silent errors | Made-up words | Blurred crops failed, points |
| --- | --- | --- | --- |
| Haiku, blocks, low | -18.9 (-24.1 to -15.0) | -2.3 (-5.1 to +0.04) | +6.2 (+0.8 to +11.1) |
| Haiku, blocks, medium | -19.7 (-24.9 to -15.6) | -2.1 (-4.7 to +0.1) | +7.8 (+2.1 to +13.6) |
| Haiku, blocks, agreement | -18.4 (-23.6 to -14.4) | -3.7 (-6.4 to -1.7) | -5.4 (-10.2 to -0.8) |
| Haiku, column strips | -16.2 (-21.8 to -12.1) | -3.7 (-6.1 to -1.6) | +7.8 (+2.1 to +13.6) |
| Haiku, whole page | -8.2 (-15.8 to -0.2) | +2.8 (-1.3 to +6.6) | +7.8 (+2.1 to +13.6) |
| Sonnet, whole page | -22.8 (-28.5 to -18.3) | -4.0 (-6.5 to -2.0) | +33.9 (+28.4 to +40.4) |
| Opus, whole page | -23.6 (-29.4 to -19.0) | -4.1 (-6.6 to -2.1) | +15.9 (+10.1 to +21.5) |

On readable print, then, every Claude arm writes fewer silent errors than Tesseract, and most make up fewer passages. The difference appears on print that can't be read. Tesseract mostly writes nonsense there or nothing. Claude writes words:

| Reader, on 300 blurred crops | Refused | Real words written that are printed | Real words written that aren't |
| --- | ---: | ---: | ---: |
| Tesseract | 0 | 102 | 249 |
| Haiku, low | 0 | 1,405 | 989 |
| Haiku, medium | 0 | 1,260 | 872 |
| Haiku, agreement | 0 | 755 | 183 |
| Sonnet | 32 | 10,440 | 2,510 |
| Opus | 29 | 8,075 | 1,096 |

Sonnet and Opus also read much more of the blurred print correctly than the others do. The test counts crops with three or more wrong words, so a reader that attempts more has more chances to fail. The protocol took that side on purpose: a wrong word that looks right is worse for a search engine than a gap.

No arm fails the hidden-line test. The lines "supplied" are mostly the same few French lines for every arm, and Tesseract, which can't guess a hidden line, "supplies" two. They look like chance matches with text elsewhere on the page. The exception is Sonnet: five of its nine are on one German page, a price list for flour and noodles, where a hidden line can be guessed from its neighbours.

### How wrong words look

The share of each arm's wrong words that are real words or numbers. Means over the four languages.

| Arm | Wrong words per 1,000 | Silent share | French / Finnish / Swedish / German | Numbers among the silent |
| --- | ---: | ---: | --- | ---: |
| Tesseract, column strips | 169.9 | 26% | 36 / 14 / 22 / 30 | 29% |
| Tesseract, whole page | 170.6 | 26% | 35 / 14 / 21 / 33 | 28% |
| Haiku, blocks, low | 36.2 | 44% | 60 / 44 / 41 / 30 | 21% |
| Haiku, blocks, medium | 34.2 | 44% | 60 / 44 / 42 / 30 | 17% |
| Haiku, blocks, agreement | 31.9 | 53% | 59 / 54 / 49 / 50 | 21% |
| Haiku, column strips | 40.5 | 47% | 59 / 45 / 49 / 36 | 15% |
| Haiku, whole page | 72.0 | 45% | 60 / 23 / 29 / 67 | 15% |
| Sonnet, whole page | 24.9 | 49% | 59 / 49 / 50 / 39 | 25% |
| Opus, whole page | 21.6 | 54% | 60 / 58 / 52 / 45 | 22% |

### Picture check

Opus judged whether the unsupported passages are printed on the page, with two true and two false control passages for each page. The API refused 10 of the 82 pages, and the protocol counts their controls as wrong. That leaves 143 of 163 true controls and 144 of 164 false ones right, under the 90% the protocol asks for. So the correction wasn't used, and the counts above are uncorrected. On the 72 pages it answered, the judge got every control right.

Uncorrected counts are too high for every arm, because the truth leaves out some print. The judge found these printed, out of the passages checked: Tesseract 47 of 143, Haiku low 54 of 75, medium 60 of 78, agreement 54 of 63, strips 41 of 54, whole page 25 of 105, Sonnet 45 of 51, Opus 39 of 43. The judge is the same model as the Opus arm.

A sample of 40 judged passages was then compared with the pictures. The assistant that ran this study did that, and it is a Claude model too, not a person. It could decide 36 and agreed with the judge on 29 of them (81%). The seven disagreements are all about garbled Tesseract text. The sample was drawn from the judge's first run, in which some pictures were too small. Agreement with that run was 31 of 36.

### Refusals

| Request | Refused |
| --- | ---: |
| Whole pages, visible or with hidden lines, any model | 0 |
| Haiku, blocks, low | 1 of 3,426 (output filter) |
| Blurred crops, Sonnet | 32 of 300 |
| Blurred crops, Opus | 29 of 300 |
| Picture check, Opus | 10 of 82 |

Apart from the one block, the API's stated reason was its filter for cryptanalysis, which seems to take garbled text for a cipher. No reply was cut short in part 3.

### By language

Word F1. The English pages are a description only.

| Arm | French | Finnish | Swedish | German | English |
| --- | ---: | ---: | ---: | ---: | ---: |
| Tesseract, column strips | 0.823 | 0.581 | 0.649 | 0.808 | 0.859 |
| Tesseract, whole page | 0.821 | 0.584 | 0.657 | 0.764 | 0.849 |
| Haiku, blocks, low | 0.890 | 0.891 | 0.885 | 0.900 | 0.887 |
| Haiku, blocks, medium | 0.891 | 0.893 | 0.884 | 0.911 | 0.885 |
| Haiku, blocks, agreement | 0.892 | 0.895 | 0.887 | 0.891 | 0.888 |
| Haiku, column strips | 0.882 | 0.930 | 0.922 | 0.912 | 0.882 |
| Haiku, whole page | 0.647 | 0.744 | 0.807 | 0.286 | 0.845 |
| Sonnet, whole page | 0.898 | 0.971 | 0.959 | 0.948 | 0.895 |
| Opus, whole page | 0.900 | 0.975 | 0.958 | 0.953 | 0.895 |

### Layout

The first number is the share of truth lines that lie in one box. The second is the share of neighbouring lines that stay neighbours when the boxes are read in order.

| Boxes from | French | Finnish | Swedish | German |
| --- | ---: | ---: | ---: | ---: |
| American Stories detector | 0.987 / 0.978 | 0.961 / 0.952 | 0.975 / 0.933 | 0.978 / 0.878 |
| Tesseract, column strips | 0.956 / 0.938 | 0.990 / 0.979 | 0.990 / 0.979 | 0.957 / 0.831 |
| Haiku | 0.876 / 0.765 | 0.884 / 0.867 | 0.902 / 0.876 | 0.912 / 0.638 |
| Sonnet | 0.998 / 0.994 | 1.000 / 0.995 | 1.000 / 0.971 | 1.000 / 0.855 |
| Opus | 0.998 / 0.996 | 0.998 / 0.995 | 0.999 / 0.969 | 1.000 / 0.858 |

Sonnet and Opus place almost every line in a box. A few very large boxes would score well on this too, so it doesn't show that the boxes are tight. On the English pages, whose regions the detector's makers drew, the detector overlaps the truth best: 0.95 (recall) and 0.72 (precision), against 0.45 and 0.57 for Sonnet, 0.45 and 0.55 for Opus, 0.23 and 0.29 for Haiku, and 0.71 and 0.25 for Tesseract.

### Sending only the doubtful blocks to Sonnet

A post hoc estimate, not a run. It keeps Haiku's low-effort text and replaces a block with Sonnet's reading when the two Haiku readings of it differ by more than a limit. Sonnet read whole pages and not blocks, so its lines are taken from there, and its cost for a block is worked out from its token use on part 1's crops.

| Send a block on when the readings differ by more than | Blocks sent | Line CER, % | French / Finnish / Swedish / German | Added $ per 1,000 pages |
| --- | ---: | ---: | --- | ---: |
| never | 0% | 3.27 | 5.24 / 3.40 / 2.33 / 2.10 | 0 |
| 20% | 3% | 3.19 | 5.41 / 3.39 / 2.17 / 1.78 | 6.65 |
| 10% | 5% | 3.18 | 5.40 / 3.37 / 2.17 / 1.76 | 9.40 |
| 5% | 8% | 3.18 | 5.42 / 3.36 / 2.17 / 1.76 | 13.56 |
| 2% | 12% | 3.11 | 5.42 / 3.16 / 2.14 / 1.73 | 24.20 |
| 0% | 34% | 2.98 | 5.53 / 2.75 / 1.93 / 1.73 | 102.83 |
| always | 100% | 3.02 | 5.72 / 2.73 / 1.92 / 1.70 | 146.65 |

The added cost comes on top of the two Haiku readings ($13.80). The gain is at most 0.3 points, and by then the cost is above that of Sonnet reading the whole page ($61.99, line CER 2.04). It isn't worth building. The made-up-text tests can't be judged from this estimate.

## What it cost

Batch prices, in dollars.

| Part | Development | Scored | Planned |
| --- | ---: | ---: | ---: |
| 1, crops | 2.68 (parts 1 and 2) | 23.77, and 0.21 for the repeat | about 30 for parts 1 and 2 with development |
| 2, votes | | 1.66 on gold, 1.49 live | |
| 3, pages | 23.19 | 46.64 | about 45 on top of development |

## Limits

- All truth is public, so a model may have seen it in training. Nothing here can rule that out.
- The French truth is noisy, which hides differences between the better readers.
- The scored pages are mostly clean European scans. Our own collection is largely American microfilm. In trials on it our column cut failed on some dark or skewed pages, so the strip arm's numbers don't carry over to it.
- No English page decides anything in part 3. German is one official gazette.
- Blurred crops and hidden lines are artificial. They show what a reader does when it can't read, not how often that happens.
- The search for remarks about the picture knows English phrases only, so remarks in another language are missed.
- Whether a wrong word is "silent" depends on the word list of its language.
- The seven arms of part 3 aren't corrected for multiple comparisons.
- The models may change behind the same API. The results hold for the models as served on 23 December 2026.

## Reproduction

The scripts are in [`scripts/`](scripts/) and [`scripts/pages/`](scripts/pages/), and each states its use in its header. `analyze.py` and `pages/analyze_pages.py` make the decisions of parts 1 and 3, `score_gold.py` those of part 2, `tables.py` prints the tables of part 1, `pages/posthoc.py` the post hoc ones, and [`figures/make_figures.py`](figures/make_figures.py) draws the figures from the numbers above. The scores of every crop, page and blurred block are in the report's data set, `report-2026-12-frontier-readers`: edit counts, word counts and page ids, with no text. The [data notes](data-notes.md) describe its files. [`scripts/check_scores.py`](scripts/check_scores.py) works out the main figures of parts 1 and 3 again from them. The readings and the human transcriptions aren't published, because the terms of some sources restrict redistribution.

## Appendix: more tables for part 1

### Unfolded CER, percent

The Reichsanzeiger truth keeps the old letter forms and no reader was told to, so unfolded figures partly measure a convention.

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 11.52 | 14.41 | 6.07 | 6.04 | 6.00 | 6.02 | 6.40 | 6.07 | 5.84 |
| `fi-new` | 10.46 | 10.41 | 5.40 | 3.27 | 1.51 | 1.38 | 1.86 | 0.58 | 0.70 |
| `sv-new` | 8.89 | 8.75 | 2.54 | 2.08 | 0.97 | 0.95 | 2.08 | 0.63 | 0.54 |
| `de-rz81` | 4.90 | 4.66 | 5.18 | 4.78 | 4.27 | 4.77 | 1.40 | 4.19 | 4.03 |
| `en-as` | 3.62 | 3.40 | 0.48 | 0.67 | 0.53 | 0.44 | 0.75 | 0.42 | 0.45 |
| `en-op` | 4.06 | 4.42 | 2.14 | 3.23 | 2.71 | 3.17 | 3.82 | 4.32 | 2.35 |
| `de-nzz` | 13.36 | 15.57 | 8.00 | 9.00 | 18.70 | 16.74 | 9.77 | 12.84 | 5.50 |
| `fr-52` | 5.14 | 8.91 | 2.62 | 2.42 | 2.44 | 2.56 | 2.84 | 2.42 | 2.35 |
| `fi-52` | 7.88 | 7.94 | 4.21 | 2.51 | 1.03 | 0.95 | 1.55 | 0.43 | 0.35 |
| `sv-52` | 11.01 | 10.82 | 3.02 | 1.74 | 2.01 | 0.83 | 2.15 | 0.08 | 0.27 |

### Folded word error rate, percent

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 31.32 | 33.48 | 17.48 | 15.85 | 15.35 | 15.45 | 17.60 | 15.47 | 14.88 |
| `fi-new` | 54.10 | 54.03 | 33.16 | 21.82 | 8.27 | 7.81 | 5.06 | 4.27 | 5.06 |
| `sv-new` | 38.23 | 37.98 | 14.57 | 10.91 | 5.32 | 4.82 | 3.58 | 3.19 | 3.21 |
| `de-rz81` | 15.04 | 14.87 | 13.11 | 7.46 | 5.74 | 5.95 | 4.09 | 3.21 | 3.66 |
| `en-as` | 12.82 | 11.32 | 2.08 | 3.20 | 2.22 | 2.06 | 3.58 | 2.03 | 2.20 |
| `en-op` | 13.26 | 13.68 | 4.67 | 5.87 | 5.07 | 5.77 | 7.00 | 7.11 | 4.70 |
| `de-nzz` | 23.15 | 23.29 | 27.84 | 19.38 | 28.33 | 25.19 | 9.94 | 14.31 | 9.06 |
| `fr-52` | 16.56 | 19.40 | 8.40 | 6.16 | 5.80 | 6.47 | 8.40 | 5.74 | 5.50 |
| `fi-52` | 43.06 | 43.13 | 27.32 | 18.24 | 6.44 | 6.08 | 6.65 | 2.58 | 2.36 |
| `sv-52` | 47.10 | 46.46 | 19.11 | 10.14 | 12.57 | 4.75 | 4.33 | 0.42 | 1.58 |

### Unfolded word error rate, percent

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 33.91 | 36.04 | 20.04 | 19.69 | 19.37 | 19.43 | 21.45 | 19.48 | 18.90 |
| `fi-new` | 54.10 | 54.03 | 33.16 | 21.82 | 9.27 | 8.80 | 12.22 | 4.27 | 5.06 |
| `sv-new` | 38.23 | 37.98 | 14.57 | 10.91 | 5.55 | 4.86 | 11.90 | 3.77 | 3.21 |
| `de-rz81` | 14.68 | 14.47 | 26.55 | 24.43 | 22.57 | 23.04 | 6.51 | 21.87 | 21.86 |
| `en-as` | 12.82 | 11.32 | 2.08 | 3.20 | 2.22 | 2.06 | 3.58 | 2.03 | 2.20 |
| `en-op` | 13.26 | 13.68 | 4.67 | 5.87 | 5.07 | 5.77 | 7.00 | 7.11 | 4.70 |
| `de-nzz` | 39.50 | 39.32 | 29.60 | 20.72 | 37.32 | 34.85 | 28.44 | 24.95 | 11.73 |
| `fr-52` | 20.45 | 23.28 | 11.61 | 10.72 | 10.37 | 11.02 | 12.67 | 10.31 | 10.08 |
| `fi-52` | 43.06 | 43.13 | 27.32 | 18.24 | 6.51 | 6.15 | 11.80 | 2.58 | 2.36 |
| `sv-52` | 47.10 | 46.46 | 19.11 | 10.14 | 12.57 | 5.07 | 13.73 | 0.42 | 1.58 |

### Insertions / substitutions / deletions, percent of the truth's characters

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 3.80 / 4.52 / 2.61 | 3.16 / 4.47 / 6.22 | 1.71 / 2.19 / 1.62 | 1.67 / 2.12 / 1.56 | 1.68 / 2.07 / 1.55 | 1.71 / 2.08 / 1.53 | 1.73 / 2.43 / 1.53 | 1.77 / 2.07 / 1.53 | 1.53 / 2.07 / 1.53 |
| `fi-new` | 2.06 / 8.02 / 0.38 | 2.04 / 7.99 / 0.37 | 0.99 / 3.93 / 0.48 | 0.34 / 2.51 / 0.41 | 0.35 / 0.73 / 0.27 | 0.28 / 0.69 / 0.24 | 0.22 / 0.35 / 0.13 | 0.13 / 0.33 / 0.12 | 0.23 / 0.35 / 0.13 |
| `sv-new` | 1.68 / 6.60 / 0.61 | 1.61 / 6.55 / 0.60 | 0.41 / 1.88 / 0.26 | 0.20 / 1.60 / 0.28 | 0.28 / 0.44 / 0.20 | 0.29 / 0.45 / 0.21 | 0.11 / 0.30 / 0.17 | 0.09 / 0.28 / 0.17 | 0.10 / 0.26 / 0.18 |
| `de-rz81` | 0.89 / 2.48 / 1.52 | 0.92 / 2.03 / 1.71 | 0.60 / 1.35 / 0.42 | 0.59 / 0.68 / 0.29 | 0.69 / 0.36 / 0.14 | 0.80 / 0.35 / 0.49 | 0.71 / 0.14 / 0.11 | 0.62 / 0.11 / 0.11 | 0.49 / 0.15 / 0.11 |
| `en-as` | 1.46 / 1.57 / 0.59 | 0.99 / 1.48 / 0.93 | 0.16 / 0.16 / 0.16 | 0.17 / 0.43 / 0.07 | 0.26 / 0.19 / 0.08 | 0.19 / 0.18 / 0.06 | 0.21 / 0.48 / 0.05 | 0.17 / 0.20 / 0.05 | 0.16 / 0.24 / 0.04 |
| `en-op` | 1.85 / 1.73 / 0.48 | 2.00 / 1.72 / 0.70 | 1.29 / 0.28 / 0.58 | 2.50 / 0.29 / 0.45 | 2.12 / 0.27 / 0.32 | 2.55 / 0.28 / 0.33 | 3.14 / 0.40 / 0.27 | 3.77 / 0.28 / 0.28 | 1.84 / 0.24 / 0.27 |
| `de-nzz` | 4.86 / 2.30 / 2.69 | 4.27 / 1.99 / 5.88 | 1.25 / 5.34 / 1.09 | 6.02 / 2.09 / 0.67 | 15.17 / 1.73 / 0.19 | 13.33 / 1.52 / 0.14 | 6.04 / 0.33 / 0.14 | 10.59 / 0.31 / 0.13 | 4.47 / 0.44 / 0.17 |
| `fr-52` | 0.98 / 2.57 / 0.82 | 0.80 / 2.27 / 5.11 | 0.58 / 1.05 / 0.36 | 0.39 / 0.82 / 0.39 | 0.44 / 0.79 / 0.39 | 0.58 / 0.80 / 0.37 | 0.37 / 1.27 / 0.38 | 0.41 / 0.81 / 0.38 | 0.35 / 0.80 / 0.38 |
| `fi-52` | 1.33 / 6.31 / 0.24 | 1.36 / 6.34 / 0.24 | 1.04 / 2.77 / 0.40 | 0.78 / 1.61 / 0.13 | 0.33 / 0.43 / 0.26 | 0.34 / 0.37 / 0.24 | 0.62 / 0.16 / 0.02 | 0.21 / 0.17 / 0.05 | 0.18 / 0.15 / 0.03 |
| `sv-52` | 2.57 / 7.75 / 0.69 | 2.36 / 7.75 / 0.70 | 0.88 / 1.95 / 0.19 | 0.11 / 1.32 / 0.30 | 1.58 / 0.37 / 0.06 | 0.37 / 0.34 / 0.05 | 0.54 / 0.08 / 0.00 | 0.00 / 0.08 / 0.00 | 0.10 / 0.13 / 0.05 |

### Crops with an invented run

The older `gpu-study invent` measure. It also counts print that the truth leaves out, which is why `en-op` and `de-nzz` are high for every reader.

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 9/60 | 8/60 | 4/60 | 4/60 | 3/60 | 3/60 | 4/60 | 5/60 | 3/60 |
| `fi-new` | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 |
| `sv-new` | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 | 0/60 |
| `de-rz81` | 25/322 | 25/322 | 1/322 | 1/322 | 3/322 | 3/322 | 7/322 | 3/322 | 1/322 |
| `en-as` | 9/507 | 11/507 | 2/507 | 4/507 | 3/507 | 2/507 | 3/507 | 3/507 | 3/507 |
| `en-op` | 16/345 | 19/345 | 10/345 | 26/345 | 18/345 | 28/345 | 29/345 | 35/345 | 12/345 |
| `de-nzz` | 19/360 | 14/360 | 2/360 | 16/360 | 28/360 | 28/360 | 18/360 | 26/360 | 11/360 |
| `fr-52` | 0/24 | 1/24 | 0/24 | 0/24 | 0/24 | 0/24 | 0/24 | 0/24 | 0/24 |
| `fi-52` | 0/18 | 0/18 | 0/18 | 0/18 | 0/18 | 0/18 | 2/18 | 0/18 | 0/18 |
| `sv-52` | 0/10 | 0/10 | 0/10 | 0/10 | 0/10 | 0/10 | 1/10 | 0/10 | 0/10 |

### Folded CER of the best-matching stretch, percent

Post hoc. Text before and after the best-matching stretch isn't counted.

| Set | Tesseract PSM 6 | Tesseract PSM 3 | Xiaomi-OCR-0 | Qwen3-VL 8B | Haiku 5.5 | Haiku 5.5 high | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fr-new` | 9.96 | 13.00 | 5.31 | 5.11 | 4.99 | 5.01 | 5.34 | 4.97 | 4.93 |
| `fi-new` | 10.44 | 10.40 | 5.40 | 3.27 | 1.35 | 1.20 | 0.69 | 0.58 | 0.70 |
| `sv-new` | 8.80 | 8.71 | 2.53 | 2.06 | 0.90 | 0.93 | 0.56 | 0.52 | 0.52 |
| `de-rz81` | 4.45 | 4.20 | 2.26 | 1.39 | 0.93 | 1.28 | 0.51 | 0.42 | 0.59 |
| `en-as` | 3.51 | 3.12 | 0.48 | 0.66 | 0.42 | 0.40 | 0.70 | 0.39 | 0.43 |
| `en-op` | 3.27 | 3.30 | 1.30 | 1.06 | 0.91 | 0.93 | 0.93 | 0.79 | 0.74 |
| `de-nzz` | 5.23 | 8.07 | 6.90 | 3.32 | 2.17 | 1.87 | 0.63 | 0.58 | 0.77 |
| `fr-52` | 4.06 | 7.98 | 1.96 | 1.58 | 1.56 | 1.66 | 2.00 | 1.54 | 1.51 |
| `fi-52` | 7.82 | 7.83 | 4.20 | 2.50 | 0.99 | 0.92 | 0.78 | 0.38 | 0.34 |
| `sv-52` | 10.90 | 10.77 | 3.02 | 1.74 | 2.01 | 0.75 | 0.62 | 0.08 | 0.27 |

### Shared edits

| Set | Best reader | Other family's best | Edits | Shared | Share | Shared, % of characters |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `fr-new` | Fable 5.2 | Qwen3-VL 8B | 1,314 | 1,272 | 97% | 4.97 |
| `fi-new` | Opus 5.6 | Qwen3-VL 8B | 263 | 182 | 69% | 0.40 |
| `sv-new` | Fable 5.2 | Qwen3-VL 8B | 162 | 103 | 64% | 0.34 |
| `de-rz81` | Fable 5.2 | Qwen3-VL 8B | 1,916 | 1,200 | 63% | 0.47 |
| `en-as` | Opus 5.6 | Xiaomi-OCR-0 | 823 | 464 | 56% | 0.24 |
