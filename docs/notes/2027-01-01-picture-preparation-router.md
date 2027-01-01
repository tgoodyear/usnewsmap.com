# Choosing a picture preparation from the picture: rules, PCA and embeddings

**Status:** measured on cut-out text blocks only, not yet on whole pages, not shipped · **Date:** January 2027 · **Measured on:** 7,200 English text blocks, one block per page, from 1,006 newspaper titles, read with Tesseract · **Code:** kept outside the repository, checksums [below](#where-the-numbers-come-from) · **Issues:** none

**Read this first.** Every accuracy figure here comes from single text blocks that were cut out before Tesseract saw them. Only the timings near the end come from full pages. Volunteers' computers and our own read whole pages, where Tesseract has to find the columns itself. We have not yet tested whether any of these results hold there.

## The question

Before Tesseract reads a page, the picture can be changed: the paper evened out, the contrast raised, the ink cut to pure black and white. Each change helps some pictures and damages others. We wanted to know whether the picture itself says which change to use, and whether that takes a few written rules, a PCA or a neural embedding.

The alternative is to read the block several ways and let the readings vote. That costs more computing, so there is a second question: can the picture say which blocks deserve the extra readings?

## What we did

Each block was read as the plain grey picture and in several prepared forms:

- **flat80:** each pixel divided by its local background, with everything above 80% of the background turned white.
- **wolf:** Wolf's local black-and-white threshold.
- **clahewolf:** local contrast raised, then Wolf's threshold.
- **bilateral:** smoothing that keeps edges.
- **flat** and **close2:** a background correction without the white cut-off, and the removal of very small dark marks. They were offered to the routers but are not in the vote.

The vote of five combines grey, clahewolf, flat80, wolf and bilateral.

We then tried four ways of describing a block:

- **Rules:** one or two cut-offs on measures such as paper grey and stroke width, chosen on 1,000 blocks and tested on the other 6,200.
- **Hand measures:** about two dozen numbers, including paper grey, contrast, unevenness, noise, sharpness, stroke width, letter height, skew, specks and share of ink, plus the decade. They went into boosted trees, a linear model, or a PCA of 8 parts with a linear model.
- **Patch PCA:** a PCA of 16 × 16 pixel patches, learned without labels and pooled over the block.
- **DINOv2-small:** a general image embedding, from four crops of 224 pixels at the scan's own size, reduced by PCA.

The learned methods were scored by 10-fold cross-validation, with all blocks of a newspaper title kept in the same fold.

## What we measured

All figures are changes in character distance from the plain grey reading, in percentage points. Minus is better. Grey itself is at 23.70%. Brackets are 95% intervals over titles.

**Picking one form for each block**

| Method                                                            | Change                   |
| ----------------------------------------------------------------- | ------------------------ |
| flat80 on every block                                             | +0.85 [+0.27, +1.44]     |
| Two-cut-off rule (on the 6,200 test blocks)                       | −0.71 [−0.95, −0.47]     |
| Hand measures, PCA 8, linear                                      | −0.82 [−1.06, −0.60]     |
| Patch PCA, trees                                                  | −1.10 [−1.35, −0.83]     |
| Hand measures, trees                                              | −1.34 [−1.62, −1.06]     |
| DINOv2, PCA 32, trees                                             | −1.34 [−1.58, −1.10]     |
| Hand measures, patch PCA and DINOv2, two models averaged          | −1.51 [−1.77, −1.26]     |
| The same, with the grey reading's confidence and word count added | −1.60 [−1.86, −1.34]     |
| **Vote of five on every block, no router**                        | **−3.12 [−3.43, −2.83]** |

**Choosing which blocks get the five readings**

| Chosen by                                     | Share of the vote's gain kept, with five readings on 40% / 50% / 60% of the text |
| --------------------------------------------- | -------------------------------------------------------------------------------- |
| Confidence and word count of the grey reading | 65% / 75% / 85%                                                                  |
| Hand measures                                 | 71% / 80% / 87%                                                                  |
| DINOv2, PCA 32                                | 72% / 83% / 88%                                                                  |
| Hand measures and confidence                  | 77% / 85% / 91%                                                                  |
| Everything                                    | 78% / 86% / 92%                                                                  |

### What worked

- **The vote.** It gained in every group we cut the blocks into, from −5.66 on the fifth with the lowest confidence to −0.62 on the fifth with the highest. In the preregistered test on 6,200 of these blocks it gained −3.15 [99%: −3.59, −2.75] in characters. Word positions improved too: the share of word boxes whose left or right edge cuts through ink fell by 1.25 points [99%: 1.04, 1.47].
- **Picture measures do carry a signal.** flat80 gains 2.31 points on the fifth with the darkest paper and 2.44 on the fifth with the most ink. It loses 6.01 on the fifth with the thinnest strokes and 8.66 on the fifth with the least ink.
- **A very simple rule works, a little.** "Use flat80 where the median grey is 204 or darker and strokes are at least 1.62 pixels wide" picked 33% of the test blocks and gained 2.34 points on those.
- **Deciding when to spend readings.** Confidence and the hand measures together keep 85% of the vote's gain with five readings on half the text. That is three readings on average instead of five, or 40% fewer.

### What did not work

- **Replacing the vote with one well-chosen form.** The best router reached about half of the vote's gain. Even choosing with the answer in hand gives only −4.30 over five forms, and part of that is luck: choosing the same way among three nearly identical grey readings already gives −0.84.
- **Cutting the hand measures down with PCA.** Eight parts with a linear model did worse than the trees on the full measures, by 0.52 points [0.35, 0.70].
- **Embeddings as a replacement for the measures.** DINOv2 matched the hand measures and did not beat them (difference 0.00 [−0.14, +0.15]), at 0.82 processor-seconds a block. Patch PCA is nearly free, at 0.008 seconds, but was 0.24 points worse [0.10, 0.39]. Adding both to the hand measures gave 0.17 points [0.06, 0.28], and about one point more of the vote's gain when choosing where to vote.
- **Skew and decade as guides.** Neither changed much about which form was best. Skew was only measured up to 3 degrees.

### What the numbers don't show

- The reference is a stored reading of each block by a Claude model, not text checked by people. A separate check of the vote on 852 pictures from 28 pages with human text showed no harm. That is too few pages to rank methods.
- The router analysis was exploratory. Many cuts and 15 variants were looked at, so small differences between methods are not findings. The gain-kept shares have no intervals.
- Word positions were measured for the vote, not for the routers.
- Typeface was not labelled, so we can't say whether it matters.

## Where the numbers come from

The scripts, inputs and printed results are kept by the project and are not published, because they hold stored model readings or depend on them. These are the first 16 digits of each file's SHA-256, so a copy can be matched to this note.

| File                                         | SHA-256            |
| -------------------------------------------- | ------------------ |
| Block list, first 1,000: `screen.jsonl`      | `0ef8e8d0bf70cbbc` |
| Block list, other 6,200: `confirm.jsonl`     | `defcd8f64efd9a61` |
| Preparations: `prep.py`                      | `17c1b03d8cbe2f70` |
| Picture measures, script: `feat.py`          | `6525f49eacb7009c` |
| Picture measures, values: `feat.clean.jsonl` | `477f96ecaa98fa99` |
| Distances per block: `e.pkl`                 | `7274ef8e2219abf7` |
| Groups and routers, script: `analyse.py`     | `e806819b8abfcc74` |
| Groups and routers, output: `result.txt`     | `6ca75bbfaefe916d` |
| Rule, script: `rule.py`                      | `83d949e61c1a7e02` |
| Rule, output: `result-rule.txt`              | `3d8c980bfa6c2d3d` |
| Embeddings, script: `emb.py`                 | `73e7ca680d22799f` |
| Embeddings, values: `emb.npz`                | `bc154bcfb73a8a17` |
| Comparison, script: `embcmp.py`              | `ec68b75214f20778` |
| Comparison, output: `result-emb.txt`         | `5a4854f0828785f3` |

## Outcome

Nothing changes in how pages are read, and nothing is decided until the same forms and the same vote have been tested on whole pages.

On cut-out blocks, sending each block to one chosen form was clearly weaker than the vote. The best arrangement we found there was to read once in grey, then let a small tree model decide from the picture measures and that reading's confidence where to add the other four readings and vote. An embedding added too little to be worth its cost in that router. It may still help to find kinds of page that the hand measures miss.

Whole pages can go differently for three reasons:

- Tesseract finds the layout again in each prepared picture, so two readings can split the columns in different places. The words are then harder to line up for the vote.
- Wolf's threshold uses the darkest pixel and the largest contrast of the whole picture. A black border or a photograph can shift it for every column.
- flat80 uses one letter height for the whole picture, and a page has many.

Time is not the obstacle. On a full page, preparing the pictures took 11 to 14 seconds (6 pages), against about 137 seconds for the five readings (3 pages). The volunteer's computer could make each prepared picture, read it and throw it away.

## What is left

- Test the forms and the vote on whole pages first. The choice of where to vote comes after that.
- If the gain holds, train a router on new labels, from the agreement between two other readers. This project does not train models on Claude's readings, so the labels used here stay study data.
- Compute paper grey, unevenness and stroke width for stored pages. The stored quality features already include skew, blur, contrast, noise, ink density and line height.

The findings would not carry over to real pages if the vote's gain shrinks there. The saving from choosing where to vote also has to hold with the new labels.
