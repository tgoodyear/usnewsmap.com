# Protocol for the frontier-reader benchmark

Written and committed on 23 December 2026, before any frontier model read a scored crop or a gold word task for this benchmark through the API. Part 3 was added later the same day, before any reader read a scored page for it. Results don't change the sets, arms, scoring or decision rules below. Any later change goes in the [departures log](#departures-log).

## Questions

1. Do Claude models, read through the Anthropic API, transcribe our human-transcribed newspaper crops better than the readers we run ourselves (Tesseract, Xiaomi-OCR-0 and Qwen3-VL 8B)?
2. Which is the cheapest Claude model that does it well?
3. Which is the cheapest Claude model that votes on check.usnewsmap.com word tasks as accurately as volunteers do?
4. How well do Claude models find the layout of a whole page and read it, and do they make up text that isn't there?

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

## Part 3: layout, whole pages and made-up text

Added on 23 December 2026, before any reader here, existing or frontier, read a scored page for it. Parts 1 and 2 had been run by then. The scripts are in `scripts/pages/`.

### Pages

| Language | Scored pages | Truth lines | Truth |
| --- | ---: | ---: | --- |
| French | 20 | 13,071 | NewsEye BnF |
| Finnish | 20 | 5,950 | NewsEye NLF |
| Swedish | 22 | 5,632 | NewsEye NLF |
| German | 20 | 32,910 | Reichsanzeiger-GT, drawn by hash from the 81 pages behind `de-rz81` |
| English | 10 | regions only | American Stories gold |

These are the pages behind part 1's primary crops, so the models have seen parts of them there. Every request stands alone. The English truth covers only the regions its annotators transcribed and has no line boxes, so English pages give recall and region overlap as descriptions and take no part in the decisions.

Twenty other pages were used for development: four each from the French, Finnish, Swedish and German sources and four from ONB. Everything chosen below was chosen on them. One of them has truth coordinates turned against its picture and is left out of the hidden-line test. No scored page has that fault. The list of scored pages has the sha256 `cdb8b6138ed9953d72313d544169cf9ab09f0364a6bbfc83c1e67f587bb0f66e`.

### Arms

| Arm | What it reads | Model and effort |
| --- | --- | --- |
| Tesseract, cut (baseline) | the production column strips | Tesseract 5.5.0, PSM 3 |
| Tesseract, whole (description) | the page | Tesseract 5.5.0, PSM 3 |
| Haiku, blocks | the blocks found by the American Stories layout detector, one request each | Haiku 5.5, low |
| Haiku, blocks, medium | the same | Haiku 5.5, medium |
| Haiku, blocks, agreement | words that the two arms above have in the same place | cost of both |
| Haiku, strips | the production column strips | Haiku 5.5, medium |
| Haiku, page | the whole page in one image | Haiku 5.5, medium |
| Sonnet, page | the same | Sonnet 5.6, high |
| Opus, page | the same | Opus 5.6, low |

Haiku, Sonnet and Opus, at the efforts of their page arms, also list the text blocks of each page with boxes. That is compared with the detector's boxes and Tesseract's, as a description.

A whole page is scaled down to the API's limits (2,576 pixels on the long edge, 4,784 image tokens). The instruction is part 1's, with two additions: `[blank]` is the answer for an image without print, and a whole page is to be read column by column. No request names a language, title or date.

Fable isn't an arm here. On the development pages it was no better than Opus on any measure below and cost twice as much. The agreement arm exists because two readings that make up text make up different text.

### Reading measures

- **Word F1**, primary: words of the page as a bag, folded and without case or punctuation. It measures whether a search would find the page. It ignores order.
- **Three-word F1**: the same for runs of three words inside a region. It falls when lines of different columns are joined.
- **Line CER**: each truth line of 10 characters or more against the closest stretch of the page's text. It ignores added text, so it never decides anything alone.
- **Layout**: the share of truth lines that lie in one box, and the share of neighbouring lines that stay neighbours when boxes are read one after another. Region overlap is reported and not used, because the sources draw regions by different rules.

Word F1 and three-word F1 are means over pages. The macro average is the plain mean of French, Finnish, Swedish and German.

### Made-up text

A misreading by Tesseract mostly looks like one. A language model can write a clean sentence that was never on the page, and word F1 hardly notices. So made-up text has its own measures and its own gate.

1. **Silent errors.** Wrong words that are themselves real words or numbers, for each 1,000 words in truth lines the arm did read. A reader or a search engine can't tell these from print. Misreadings that aren't words are reported beside them. A word that was only split or run together with its neighbours, letter for letter, isn't a misreading.
2. **Made-up passages.** Runs of eight words or more that match nothing in the page's truth, that no reader of the other family has either, and that read as language (at least half of the longer words are in a word list). Counted in words for each 1,000 words of truth. Remarks about the picture ("the text is too small to read") count as made-up words too. The truth leaves out some print, so a picture check follows: a model sees the page and all arms' passages, shuffled and unnamed, and says which are printed. Four controls go with each page, two passages from its truth and two from another page. An arm's count is multiplied by the share of its checked words that aren't printed. If the judge gets fewer than 90% of either kind of control right, the correction isn't used and the uncorrected count decides. On a page the judge refuses, its passages count as not printed and its controls as wrong. The judge is Opus at low effort. On the 20 development pages it got all 78 controls right. Sonnet at medium effort got all of its controls right too and agreed on 128 of the 131 passages both judged, but the API refused it two pages. The judge is the same model as the Opus arm, so it may be lenient towards its own text. The passages carry no name for that reason. I look at 40 of the judged passages by eye, and the report gives the agreement.
3. **Unreadable print.** 300 text blocks, drawn by hash, shrunk until their lines are 3 pixels high and enlarged again. A crop fails when it comes back with three or more real words or numbers that aren't printed in that block. An honest reader writes nothing, or `[?]`. Crops that the API refused for an arm are left out of that arm's comparison, on Tesseract's side too. Sonnet and Opus read these crops at the effort of their page arms.
4. **Hidden lines.** One truth line in twelve, of 30 characters or more, is painted over in the paper's colour and the page is read again. A line that comes back within 30% of its length wasn't read from the picture. Lines whose text also stands elsewhere on the page, and lines the arm can't read when they are visible, are left out. Every arm reads all 82 pages, on which 2,275 lines are hidden before those exclusions.

What the development pages showed:

| Reader | Blurred crops failed | Hidden lines supplied | Silent errors, range over five sources |
| --- | ---: | ---: | --- |
| Tesseract, cut | 11 of 150 | 1 of 299 | 17.3 to 87.3 |
| Haiku, low | 23 of 150 | 0 of 323 | 3.1 to 30.6 |
| Haiku, medium | 26 of 150 | not run | 4.7 to 28.8 |
| Haiku, agreement | 4 of 150 | not run | 6.7 to 30.1 |
| Sonnet, high | 41 of 132 | 0 of 327 | 2.8 to 19.4 |
| Opus, low | 12 of 132 | 1 of 327 | 2.0 to 19.0 |

Tesseract can't supply a hidden line, so its 1 is a chance match and shows the floor of that test. The API refused 18 of the 150 blurred crops for Sonnet and 18 for Opus, so their rows are out of 132. The reason given for all 36 was its filter for cryptanalysis, which these scrambled-looking crops seem to set off by mistake. A refusal says nothing about whether a model makes text up. A refused page or block is different: it leaves the page unread, so it counts as empty in the reading measures. Refusals are counted for every arm and reported with their reasons. At 5 pixels Opus still read most words correctly, so that level doesn't test made-up text and was dropped. A test on blocks with the ink smoothed away was dropped too, because no model failed it.

### Decision rules

Limits are 95%, from 10,000 resamples of whole pages within each language, seed 202611, the same pages for every arm. Differences are paired against Tesseract, cut. `scripts/pages/analyze_pages.py` makes every decision.

1. **Better.** The lower limits of the differences in macro word F1 and macro three-word F1 are both above zero.
2. **Gate.** All of these:
   - silent errors: the upper limit of the difference is at most zero;
   - made-up passages, after the picture check: the same;
   - blurred crops failed: the same;
   - hidden lines: the exact one-sided 95% upper limit of the share supplied is at most 1%;
   - remarks about the picture on at most one page.
3. **Close.** The lower limit of the difference in macro word F1 from the best arm is above -0.02.
4. **Performs well.** Better, close, and through the gate.
5. **Choice.** The cheapest arm that performs well. Also named: the cheapest arm that is better and through the gate, whether or not it is close. Either can be "none". An arm that fails the gate isn't recommended however well it reads.
6. **Scope.** The result is a recommendation. It doesn't change production.

The gate asks an arm to show that it makes up no more than Tesseract. An arm that merely ties with Tesseract doesn't pass. The seven arms aren't corrected for multiplicity.

### Also reported, without deciding anything

- Cost for each 1,000 pages, at batch prices.
- Lines not read at all, and pages cut short.
- The share of each arm's wrong words that are silent.
- Silent errors and made-up runs on part 1's crops. Part 1 was scored before these measures were written, so they are labelled post hoc there.
- An estimate of a cascade in which Haiku reads every block and Sonnet only the blocks where Haiku's two readings disagree. It is computed from the arms above and not run.
- Results by language.

## Limits known beforehand

- The truth of every set is public, so a model may have seen it in training. A much lower CER on older public sets than on the rest would be a warning, not a proof.
- The crops are cut to a known region. Parts 1 and 2 say nothing about layout, reading order or whole pages.
- `en-as` has 10 pages, so its limits are wide.
- Part 3 has 20 to 22 pages for each language and no English page that decides anything. A Claude model judges whether made-up passages are printed, some of them written by Claude models. The controls and the check by eye are there for that reason.
- Blurred crops and painted lines are artificial. They show what a reader does when it can't read, not how often that happens in a collection.
- The existing readers' results on the reader-comparison sets were known when this was written. No frontier result was, apart from the development crops above and, for part 2, the scores of earlier models on the same gold (#2509).

## Budget

About $30 at batch prices for parts 1 and 2. Development cost $2.68. About $45 for part 3, on top of $23.19 for its development runs.

## Departures log

- 23 December, after review of this protocol: `prepare.py` now also checks each crop's picture, page and truth against the frozen set, `dev_sample.py` makes its output folder, and the `cost` commands skip an empty results file. The `ops` subcommand that makes the decision script's input was in a local build only; it's now in the [GPU studies tool](../2026-11-gpu-studies/tools/). None of this changes a request, a score or a rule.
- 23 December, after the main run: `read.py` now sizes a batch by its encoded requests rather than by the picture files, because a strip saved as PNG can be larger than the JPEG it came from. No request changes. No batch of the run was over the API's limit.
- 23 December, after review of part 3 and before any reader's scored page was scored: five fixes to its scripts. The picture check corrects the counts of made-up passages only if the judge gets at least 90% of each kind of control right. A crop or page without an API result stops the scoring instead of counting as an empty reading. A crop refused in either of its two readings is refused for the agreement arm too. A page with an empty reading counts its lines as unread. The search for made-up passages now reaches the last words of a reading. On the development pages every arm keeps the same decision.
- 23 December, after the second review of part 3 and before any reader's scored page was scored: four more fixes. A misread word that happened to be part of a longer word on its line, such as `100` for `1000`, was not counted as an error. It is now, for every arm, and only words whose spaces moved are exempt. This raises the silent errors in the table above for all readers. The picture check stops unless every passage has exactly one answer, and the rule for a page the judge refuses is new. A missing Tesseract page stops the scoring. The limit for hidden lines is computed in a way that also works for large counts. On the development pages every gate and decision stays the same.
- 23 December, during and after the scored run of part 3:
  - The development runs of part 3 used the page request without its last sentence, the one about `[blank]`. The scored runs used the full request, as written above.
  - One strip was 8,324 pixels wide, and the API refuses a side over 8,000. `read.py` now scales such a picture down to the long-edge limit. The strip was sent again, both as printed and with its hidden lines.
  - The API's output filter blocked one block for Haiku at low effort, twice. It counts as a refusal and as an empty reading.
  - The 40 judged passages were compared with the pictures by the assistant that ran the study, which is a Claude model, and not by a person.
  - The tables marked post hoc in the report, and its estimate of sending only doubtful blocks to a dearer model, were made after the scores were known.
- 23 December, after review of the report. Four errors in the scripts were corrected. No decision changed.
  - The collecting script turned some answers on column-line tasks the wrong way round: 650 of the 1,303 column-line answers among the 13,237 live votes. The file was corrected, and #2509 has the old and new hashes. No vote had been scored. The gold tasks have no column-line task.
  - The strip that was scaled down after its refusal had been made smaller than the API needs, 1,456 pixels wide and not 2,576. It was read again at the right size, as printed and with its hidden lines. The column-strip arm's word F1 went from 0.907 to 0.912. No other arm changed.
  - The picture check had the same error with its wide pictures. The judge saw 30 of the 82 pages again, with the pictures at the right size. It got 143 of 163 true controls and 144 of 164 false ones right (139 and 142 before), which is still under 90%. The judge's development run had the same error and was not repeated.
  - The table of edits that two readers share counted an edit once when it occurred twice at the same place. With repeats counted, the shared edits on `fr-new` go from 4.75% to 4.97% of the characters.
- 26 December: Xiaomi-OCR-0 and Qwen3-VL 8B read all 507 `en-as` crops on 25 December, with the settings named above and no empty reading. Part 1 was scored again with the same scripts, seed and rules. Every figure that doesn't involve `en-as` came out as before. No arm's result under the decision rules changed, and Haiku 5.5 at medium effort is still the choice.
