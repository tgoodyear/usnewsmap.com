# Protocol for the frontier-reader benchmark

Written and committed on 23 December 2026, before any frontier model read a scored crop or a gold word task for this benchmark through the API. Results don't change the sets, arms, scoring or decision rules below. Any later change goes in the [departures log](#departures-log).

## Questions

1. Do Claude models, read through the Anthropic API, transcribe our human-transcribed newspaper crops better than the readers we run ourselves (Tesseract, Xiaomi-OCR-0 and Qwen3-VL 8B)?
2. Which is the cheapest Claude model that does it well?
3. Which is the cheapest Claude model that votes on check.usnewsmap.com word tasks as accurately as volunteers do?

## Part 1: transcription

### Sets

The frozen sets of the [reader comparison](../2026-11-reader-comparison/protocol.md) and the American Stories gold pages of the [ALTO position report](../2026-12-alto-position/). `scripts/prepare.py` checks the hashes in their freeze records before it writes anything. 1,766 crops in all.

| Set | Language | Crops (pages) | Truth | Role |
| --- | --- | ---: | --- | --- |
| `fr-new` | French | 60 (20) | NewsEye BnF | Primary |
| `fi-new` | Finnish | 60 (20) | NewsEye NLF | Primary |
| `sv-new` | Swedish | 60 (22) | NewsEye NLF | Primary |
| `de-rz81` | German | 322 (81) | Reichsanzeiger-GT | Primary |
| `en-as` | English | 507 (10) | American Stories gold, two annotators | Primary |
| `en-op` | English | 345 (18) | Overproof, corrected from LoC's OCR | Secondary |
| `de-nzz` | German | 360 (167) | NZZ ground truth | Secondary |
| `fr-52`, `fi-52`, `sv-52` | French, Finnish, Swedish | 24 (8), 18 (6), 10 (4) | NewsEye | Secondary |

`en-op` is secondary because its truth was made by correcting LoC's text, so an error the corrector missed favours any reader that shares it. LoC's text isn't compared with anything on `en-op`. On `en-as`, whose truth was typed without it, LoC's text is shown as a description.

### Readers

Existing readers, with outputs that already exist or are made without seeing these results:

- Tesseract 5.5.0 at PSM 6 and PSM 3, from the reader comparison and the ALTO position report.
- Xiaomi-OCR-0 (request version 5, `x08-full`) and Qwen3-VL 8B (request version 3, `q8b-cap`), the production settings, from the 1 December run. Both still have to read `en-as`. The Compute Coordinator runs them there with the same settings. If they aren't done when the frontier arms are, `en-as` is scored against Tesseract alone, the report says so, and the comparison is repeated when they arrive.

Frontier arms, each a model at one effort level, through the Message Batches API:

| Arm | Model ID | Effort |
| --- | --- | --- |
| Haiku 5.5 | `claude-haiku-5-5` | medium |
| Haiku 5.5, high effort | `claude-haiku-5-5` | high |
| Sonnet 5.6 | `claude-sonnet-5-6` | high |
| Opus 5.6 | `claude-opus-5-6` | low |
| Fable 5.2 | `claude-fable-5-2` | low |

Every arm gets the same request (`scripts/read.py`): one crop and one instruction, which is the production Qwen prompt word for word. The request names no language, title or date. A crop taller than 2,576 pixels, the API's limit, goes as consecutive strips in one request, cut at the row with the least ink, with one added sentence saying that they are parts of one column. Wider crops are left to the API to scale down (at most 20 crops of `de-rz81`).

### How the efforts were chosen

On 50 development crops, 10 each in English (BLN600), German (ONB), French, Finnish and Swedish (NewsEye), drawn by `scripts/dev_sample.py` from pages that are in none of the scored sets. The rule: the lowest effort whose pooled folded CER is within 0.2 points of that model's best. Folded CER on the development crops, in percent:

| Model | low | medium | high |
| --- | ---: | ---: | ---: |
| Haiku 5.5 | 2.79 | 2.66 | 2.57 |
| Sonnet 5.6 | 2.84 | 3.18 | 2.38 |
| Opus 5.6 | 2.11 | 2.12 | 2.11 |
| Fable 5.2 | 2.19 | 2.21 | 2.04 |

Haiku at high effort is a second arm because it costs so little that the extra output hardly matters. The development crops aren't used for anything else.

### Scoring

- The scorer is `gpu-study` from the GPU studies ([tools](../2026-11-gpu-studies/tools/)), with its gold-set normalization. **Folded CER is primary**: long s, the double hyphen and the superscript e count as their modern forms on both sides. The Reichsanzeiger truth keeps the old letter forms and no reader is told to, so unfolded CER would measure a convention. Unfolded CER and WER are reported too.
- Pooled over reference characters, with 95% limits from resampling whole source pages. `scripts/analyze.py` draws 10,000 resamples, seed 202611, the same pages for every reader. Its CERs were checked against `gpu-study score` on Tesseract's outputs.
- The macro average is the plain mean of the five primary sets' CERs.
- A refusal, a cut-off reading or an unreadable reply is scored as returned, and as empty if nothing came back. Such replies are counted. A request that failed in the API without an answer is sent again.
- Invented text: `gpu-study invent`, by reader and set.
- Insertions, substitutions and deletions, by reader and set.
- Correlated truth errors: on each primary set, how often the two best readers of different families make the same edit against the truth. That is a description of how much of the CER may be the truth's own noise. The French truth carries visible OCR errors, so its CER has a floor that no reader can beat.
- Repeatability: the chosen arm reads the primary sets a second time, and the report gives the change in CER.
- Cost: tokens billed, at batch prices, for each 1,000 crops.

### Decision rules

1. **Best existing reader.** For each primary set, the existing reader with the lowest folded CER on it. This is picked after seeing the scores, which favours the existing readers.
2. **Performs well.** An arm performs well when all three hold:
   - its macro CER is below the best existing readers' macro CER, with the upper limit of the paired difference below zero at the 99% level (95% shared over five arms);
   - the upper 95% limit of its macro CER's difference from the best frontier arm is under 0.5 points;
   - it isn't worse than the best existing reader on any primary set, that is, no set where the lower 95% limit of the difference is above zero.
3. **Choice.** The cheapest arm that performs well. If none does, the report says so and names no choice.
4. **Per language.** A frontier arm is better than the existing readers for a language when the upper 95% limit of the difference on its primary set is below zero. These five comparisons per arm aren't corrected for multiplicity and are labelled so.
5. **Scope.** The result is a recommendation. It doesn't change production.

## Part 2: votes on check-site word tasks

### Tasks and truth

The 196 gold word tasks of #2509's Amendment 3: 120 English (`tess-loc-gold-v1`) and 76 German (`rz-controls-v1` and `-v2`). Amendment 4 corrected their gold by eye, which leaves 152 (120 English, 32 German). All of it is already unsealed. No live task, volunteer answer or outcome is read for this part, and the seals of #2509 stay as they are.

### Arms

Haiku 5.5 at medium and high effort, Sonnet 5.6, Opus 5.6 and Fable 5.2 at medium. Each request is one task (`scripts/votes.py`): the line picture with the word outlined, the word's own picture, the two readings, and the check site's rules for the language. Which reading is called `a` is set by a hash of the task's id. A reply that can't be parsed counts as `unsure`.

### Rules

1. **Passes.** An arm passes a language by Amendment 3's rule: on the tasks both answered, its accuracy minus the volunteers' is at least 0, the lower 95% bootstrap limit of that difference is above -0.05, and its coverage is no more than 10 points below the volunteers'. Scored by Amendment 4's script on the corrected gold.
2. **Choice.** The cheapest arm that passes both languages.
3. **If none passes both.** The cheapest arm whose accuracy, pooled over the 152 tasks with every unanswered task counted as wrong, is within 3 points of the best arm's. It is then used for votes that are kept beside the volunteers' answers and never in place of them, and the report says that it didn't pass.

The gold has 152 tasks in two languages, so a difference of a few points between arms isn't settled by it. It says nothing about the check site's other languages.

### Afterwards

The chosen arm votes on every live task. Votes go to files, are hashed, and stay unscored until #2509's seals open. They are never written to the check site's database.

## Limits known beforehand

- The truth of every set is public, so a model may have seen it in training. A much lower CER on older public sets than on the rest would be a warning, not a proof.
- The crops are cut to a known region. This says nothing about layout, reading order or whole pages.
- `en-as` has 10 pages, so its limits are wide.
- The existing readers' results on the reader-comparison sets were known when this was written. No frontier result was, apart from the development crops above and, for part 2, the scores of earlier models on the same gold (#2509).

## Budget

About $30 at batch prices for parts 1 and 2. Development cost $2.68.

## Departures log

- 23 December, after review of this protocol: `prepare.py` now also checks each crop's picture, page and truth against the frozen set, `dev_sample.py` makes its output folder, and the `cost` commands skip an empty results file. The `ops` subcommand that makes the decision script's input was in a local build only; it's now in the [GPU studies tool](../2026-11-gpu-studies/tools/). None of this changes a request, a score or a rule.
- 23 December, after the main run: `read.py` now sizes a batch by its encoded requests rather than by the picture files, because a strip saved as PNG can be larger than the JPEG it came from. No request changes. No batch of the run was over the API's limit.
