# Whether a CUDA and a Vulkan reading of one Qwen unit validate

**Status:** measured. No rule or setting changed, and the CUDA class stays closed · **Date:** 31 December 2026 · **Measured on:** one 25-crop `usnm_qwen` 8B job read three times on one Windows computer with an RTX 2060 SUPER, outside the BOINC client: twice with the CUDA build, once with the Vulkan build · **Code:** `crates/usnm-boinc/src/qwen/validate.rs`, `crates/usnm-ocr-contract/src/{qwen,boinc}.rs`, `boinc/images/bridge/usnm_qwen_{check,compare}` · **Issues:** #2314

## The question

The CUDA and Vulkan builds of `usnm_qwen` don't always write the same text. BOINC can give the two results of one unit to one host of each kind. Does the validator accept such a pair as readily as two results from the same build?

## What decides

- **Which results can be paired:** any two of the same unit, from two different hosts. Homogeneous redundancy is off for `usnm_qwen` (`boinc/project/project.xml`), and `nvidia_cuda_8b` and `nvidia_vulkan_8b` accept the same units while both are open. Nothing keeps the two builds apart.
- **What the validator compares:** `usnm_qwen_compare` runs `usnm-boinc qwen compare` on the pair. The default rule, `strict-v1`, needs the same job and engine, the same outcome, each crop read by both results or by neither, and a word-bag Dice of at least 0.5 on every crop. One failing crop fails the unit. `crop-consensus-v2`, which an operator can turn on, needs a character similarity of 0.7 on each crop it judges ([quality.md](../boinc/apps/quality.md)).
- **What it ignores:** the device and the plan class. They go to the pair log only. The `engine` hashes come from the job, so they are the same for both builds.

## What we did

We ran `usnm-boinc` built from commit `965c43b7` through the unmodified `usnm_qwen_check` and `usnm_qwen_compare` scripts. Each pair ran in both orders, under `strict-v1`, `strict-v2` and `crop-consensus-v2` with the default `unit` verdict, and under `strict-v1` and `crop-consensus-v2` with the `page-v1` verdict.

A finished result has three files: `readings.json`, `result.json` and `diag.txt`. The first two were kept from the runs and `diag.txt` was not. A one-line stand-in took its place, and `result.json` got the stand-in's size and checksum. The validator checks that file's checksum and doesn't compare its content. `readings.json` is byte for byte what the app wrote, and its checksum still matches.

## What we measured

All 30 comparisons were accepted: three pairs, two orders, five settings. The order made no difference to any value.

| Pair                    | Crops | Dice of 1.0 | Lowest Dice (0.5 needed) | Similarity of 1.0 | Lowest similarity (0.7 needed) |
| ----------------------- | ----: | ----------: | -----------------------: | ----------------: | -----------------------------: |
| CUDA run 1 + CUDA run 2 |    25 |          25 |                      1.0 |                25 |                            1.0 |
| CUDA run 1 + Vulkan     |    25 |          24 |                    0.969 |                23 |                          0.993 |
| CUDA run 2 + Vulkan     |    25 |          24 |                    0.969 |                23 |                          0.993 |

Two crops differ between the builds. In one, Vulkan broke "International" at the end of a line and CUDA did not, so three of the 97 words in the two readings have no match. In the other, a dot leader has one dot more. The Dice doesn't count dots, and the similarity falls to 0.996.

The same scripts refuse wrong results. These were made from the Vulkan result and compared with CUDA run 1, with the checksums redone except in the last row:

| Change to the result                                      | `strict-v1`, `unit`        | `crop-consensus-v2`, `unit` |
| --------------------------------------------------------- | -------------------------- | --------------------------- |
| One crop holds another crop's text, each in turn          | refused, 25 of 25          | refused, 25 of 25           |
| One crop is blank                                         | refused                    | refused                     |
| One crop loses the second half of its words, each in turn | accepted, 25 of 25         | refused, 25 of 25           |
| Text changed, checksum not redone                         | refused, checksum mismatch | refused, checksum mismatch  |

A replaced crop scored a Dice of 0.04 to 0.26 and a similarity of 0.18 to 0.30. A halved crop scored a Dice of 0.65 to 0.70, above the 0.5 floor, and a similarity of 0.39 to 0.56, below the 0.7 floor. This gap in `strict-v1` is the same for every build.

The `page-v1` verdict accepts a unit when at least half of its pages agree, and each crop of this job counts as a page. With 1 or 12 wrong crops of 25 the unit passed, and the wrong ones were recorded as not agreed. With 13 it was refused.

`a_cuda_and_a_vulkan_result_of_one_unit_validate_in_both_orders` in `validate.rs` keeps the two differing crops and a wrong one as a regression test.

## What this doesn't show

- **How often mixed pairs fail.** 25 English crops of one job can't give a rate, and none came near a floor. The hard cases are Yiddish and looping readings, and this set has neither. In the [November measurement](2026-11-01-qwen-cross-vendor-validation.md) 96 of 606 Yiddish pairs passed the strict rule, against 193 of 218 in other languages.
- **Other cards.** Both builds ran on one computer. In BOINC the two results always come from two hosts, so the card can differ as well as the build. An earlier test in #2314 on 192 Cherokee crops found the build and the card to matter about equally: CUDA and Vulkan wrote the same text on 170 crops on one A5000, and CUDA on a T4 and a V100 matched CUDA on the A5000 on 168 and 169. Those outputs were not run through the validator here.
- **BOINC itself.** No task has gone through a BOINC client with the Windows CUDA build.
- **The rule in production.** The scripts read it from an operator file, which we did not check.

## What is left

- Run a task through a BOINC client on Windows with the CUDA build.
- When a CUDA class is open, compare the refusal rate of CUDA and Vulkan pairs with that of same-build pairs. The validator's pair log records the device and plan class of both results.
- A CUDA version for volunteers needs the maintainer's approval.
