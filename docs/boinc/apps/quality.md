# OCR quality on BOINC

Issues: [#522](https://github.com/tgoodyear/usnewsmap.com/issues/522), [#533](https://github.com/tgoodyear/usnewsmap.com/issues/533), [#559](https://github.com/tgoodyear/usnewsmap.com/issues/559). Two apps estimate, for every page and with no transcription, how accurate and complete each of our texts is and what the scan looks like. `usnm_quality` (CPU) compares the texts; `usnm_qwen` (GPU, with a CPU fallback) adds a vision-language reading of sampled crops as one more reader. Both ship as native executables (no container runtime needed) and as container versions; see [App versions and plan classes](#app-versions-and-plan-classes). The [transcription post-training pilot](../../notes/2026-10-16-boinc-transcription.md) reuses `usnm_qwen` for held-out public-gold inference. Other apps: [boinc/README.md](../README.md), [boinc-assessment.md](../../notes/2026-10-16-boinc-assessment.md).

Status: implemented and tested locally; new split-payload releases are UNVERIFIED on the live server and volunteer hosts.

## Repeatable German comparison report (#926)

`boinc/scripts/german-quality-report.py` replaces the external experiment's `perpage.py`, `order.py` and the reporting part of `crops.py`, reusing the collector's metrics. Standard-library Python, offline:

```bash
python3 boinc/scripts/german-quality-report.py \
  --sample german-sample.jsonl \
  --pages pages.jsonl --crops crops.jsonl \
  --reader loc --reader ours-tesseract --reader tess-deulatf \
  --max-crops-per-page 12 --out german-report.json
```

`--sample` is the frozen `quality sample` JSONL (`doc_id`, `lang=deu`), kept apart from results (a labelled retrospective run may use the original **input** cohort; deriving it from result rows hides missing pages). `--pages` and `--crops` are the collector's tables exported to JSONL unchanged. `--max-crops-per-page` must match the plan's `k_crops`, which is only an upper bound: unused crop capacity is **not missing work**, and unobserved staged crops stay unknown without the staging manifests. Name every expected reader, including `loc` or `loc-hist` for reference counts; use `--crop-reader surya` for a crop-only reader.

The create-only report binds sample, exports and reporter source by SHA-256 and gives per-title/year and per-page word-bag Dice, CER/WER and crop CER/Dice against the VLM. These are **model agreement, not human CER or calibrated accuracy**, and crop scores keep the collector's normalization, not old `crops.py`'s. Rules:

- Distinct comparator models and distinct sources of one reader (`by_source`) are never pooled; model IDs like `qwen3-vl-8b-q4km` are metadata, **not file digests**.
- Conflicting page job IDs are rejected; both may be absent in older exports, but one known and one unknown are not the same job. Crop rows must match the page's job, source, rectangles and strata, or they are **unverified** and excluded.
- Absent reader rows are **unknown outcomes** (failed and timed-out units emit none), so keep a separate unit-outcome inventory. The collector keeps completed whitespace-only readings and exports `vlm_reading_present` (not used in scoring or hats); legacy null text without it is **ambiguous**.
- Means use only rows with known nonempty reference counts (`vlm_reference_chars`/`vlm_reference_words` for crops, nullable Int64); older exports have **unknown denominators**. Summaries are unweighted; reader `total_ms` is kept as reported, not summed into a campaign duration; `loc-hist` self-scores are dropped when `loc` is present. Layout and hat-derived accuracy metrics are omitted.
- Languages are reported per reader row; a historical `und` score is not relabelled German.

This is reporting only, **not `build_units.py` or a finished 100-page benchmark**: stage with the native `quality sample`, `texts-export`, `stage` and `collect`, and never copy our ALTO to `loc.xml` as LoC's layout (the external script did); curated LoC text without original ALTO needs an explicitly provenanced native path.

To close #926: freeze about 100 pages across titles, years and layouts (with #925's reading-order cases), pin native app, model and llama artifacts independently of Docker identities, keep source and input hashes and measured wall/CPU/memory, rerun and review missing coverage. The 12-page, one-title reproduction proves only the reporting path; accuracy claims need human-labelled crops.

## What a unit is

### usnm_quality

One page per workunit. The host checks every input's checksum before running, and the unit always writes all three outputs. Floats are rounded to six decimals and the computation is single-threaded over ordered maps, so two hosts' records are identical bytes.

| File                    | Contents                                                                                                                                                                                                                                                                                                                               |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `page.jpg` (in)         | full-size IIIF JPEG                                                                                                                                                                                                                                                                                                                    |
| `loc.xml` (in)          | LoC's ALTO; used for features and crops                                                                                                                                                                                                                                                                                                |
| `texts.json` (in)       | `quality::Texts`: `{"page": {"width", "height"}, "readers": [{"name", "source", "text", "regions": [{"box": [x0, y0, x1, y1], "kind", "legibility"}], "alto": false}]}`; every reader the job names once, same source; every reader's text (LoC's too) comes from here                                                                 |
| `places.txt` (in)       | the campaign's, one sticky file for all units, `usnm_quality_places_<sha256>`                                                                                                                                                                                                                                                          |
| `qe.bin` (in)           | only in units whose job has `qe`: the quality measure's resource file for the job's language (`usnm_core::qe`, [ocr/qe](../../../ocr/qe/README.md)), one sticky file per language, `usnm_quality_qe_v1_<sha256>`, template `usnm_quality_qe_in`                                                                                        |
| `quality.json` (in)     | `usnm_ocr_contract::quality::Job`: `v` (1), `id` (sha256 of the fields), `doc_id`, `language`, `group`, `inputs` (`page`, `alto`, `texts`, `places`, each `{bytes, sha256, source}`), `engine {image}`, `readers` (`[{name, source}]`, report order), `function_words`, `crop_seed`, `k_crops`                                         |
| `result.json` (out)     | `quality::ResultManifest`, <= 256 KiB: `v`, `job_id`, `engine`, `outcome` (`ok`, `timeout`, `failed`, `unit_error`), `unit_error`, `page {image, layout}`, `readers`, `hat`, `legibility`, `timings {decode_ms, features_ms, text_ms, total_ms, cpu_ms, peak_rss_kib}`, `host`, the other outputs' checksums and sizes, `completed_at` |
| `confusions.json` (out) | reader name to its top 50 confusion pairs, <= 256 KiB                                                                                                                                                                                                                                                                                  |
| `diag.txt` (out)        | <= 64 KiB                                                                                                                                                                                                                                                                                                                              |

Per reader in `result.json`: `name`, `source`, `chars`, `words`, `est_cer` (clipped at 0), `est_cer_raw`, `est_cer_low_bound_note`, `completeness`, `precision`, `findable_content`, `findable_places` (`content_found`, `content_total`, `places_found`, `places_total`), and `pairs` against every other reader: `cer_a` (this reader as hypothesis), `cer_b`, `cer_sym` (edits over mean length), `char_edits`, `chars_a`, `chars_b`, `wer_a`, `wer_b`, `word_edits`, `words_a`, `words_b`, `dice`. Rates without a denominator are null.

With `qe.bin`, each reader of a page in the job's `qe.language` also has `qe`: `version`, `resources` (the file's sha256), `words`, `known3`, `chars`, `no_words`, `oov`, `charlm_bpc` and `lm_oov` (`usnm_ocr_contract::quality::QeReport`), part of the canonical record. Old app versions refuse a job with `qe` (unknown field), so stage with `--qe-dir` only once every `usnm_quality` app version reads it.

### usnm_qwen

One page per workunit.

- `qwen.json` (`usnm_ocr_contract::qwen::Job`): `v`, `id`, `doc_id`, `language`, `group`, `input`, `crops` (`[{id, box, stratum, loc_text}]`, <= 64; the quality unit's crops, LoC's words in visual line order), `engine {image, llama, models: [{name, file, mmproj, min_gpu_mb}], weights}`, `prompt_version`, `gpu_timeout_secs`, `cpu_timeout_secs`, `max_tokens_per_1000px2`, and optionally `model` (the one model of `engine.models` the unit must be read with). Plus `page.jpg`.
- Pre-cut units (#2089, `qwen stage --bundle-size N --precut png|jpeg`): `v` is 2 and the job also has `precut {input, snippets: [{bytes, offset, sha256}]}`. `page.jpg` then holds one image per crop, end to end in the order of `crops`, each the size of its crop's box, and `precut.input` is its size and checksum; `input` and each bundle page's slice still name the page images, which the unit doesn't carry, and `membership.json` is unchanged. `png` is the supported format: its snippets are lossless, so the model reads the same pixels. `jpeg` (quality 90) is experimental and not for production units: its snippets are smaller and a second lossy encoding, and it stays experimental until the equivalence test recorded on #2089 passes (paired crop CER against `png` on the #968 independent group, same build, model and prompt version 3, 1,000 bootstrap draws, upper 95% limit of the JPEG minus PNG difference at most +0.10 points). A bundle whose snippets would not be smaller than its pages is staged as a version 1 bundle. `qwen benchmark-stage --crops-per-page` makes pre-cut units too, from the sample's own image files unchanged (`precut.input.source` is `precut:original`). App versions from before pre-cut units refuse them (unknown version and field), so stage with `--precut` only once every dispatchable `usnm_qwen` app version reads them. Not used with `--page-mode`. `qwen stage --precut` refuses a root that has an `audit.json`, the file the refill controller (`boinc/scripts/qwen-auto-cohort.py`) reads: the controller binds a unit's shipped bytes to its page images and admits version 1 jobs only, and it refuses a pre-cut unit by name if one reaches it. Stage pre-cut units into a root no controller campaign names.
- `readings.json` (`qwen::Readings`): `v`, `job_id`, `outcome`, `device`, `model`, `prompt_version`, `readings: [{id, text, tokens, ms}]`, `diag`.
- `result.json` (`qwen::ResultManifest`): outcome, device, model, times, crops read, host, checksums of the other two. Plus `diag.txt`.
- Outcomes: `ok`, `timeout` (crops read so far kept), `failed`, `no_gpu` (GPU version, no visible GPU), `unit_error`.

`prompt_version` fixes the whole request:

| Version | Encoding                                                                                   | Loop guard |
| ------- | ------------------------------------------------------------------------------------------ | ---------- |
| 1       | llama.cpp default: native resolution, one token per 32x32 px (about 200-400 tokens a crop) | none       |
| 2       | `llama-server --image-min-tokens 1024` (Qwen-VL's minimum); crop upscaled to it            | none       |
| 3       | as 1                                                                                       | `stop`     |
| 4       | as 2                                                                                       | `stop`     |
| 5       | as 1; Xiaomi-OCR-0's request (below)                                                       | none       |

On #529 version 2 raised image-checked Yiddish words from 23% to 59% and left English, Serbian and repeated-print crops as they were. The loop guard (Study 5's `stop` rule) streams the request, checks `tail_repetition` every eight tokens from the twelfth, and on a hit closes the connection (which stops llama-server), keeping the text before the repeated run plus one period. Cut readings, including printed repeats at a natural end, record the raw digest and length and `repetition_loop_guard_cut`; `tokens` is then the count of text events (`loop_guard.stream_deltas`, `completion_tokens_reported` empty). Versions 3 and 4 need app version 1.17; older versions refuse them.

Version 5 is Xiaomi-OCR-0 (#1776) as Study 9 read with it: the prompt `Extract the text in the image.` before the image, thinking off, a 16,384-token context and at most 2,048 output tokens a crop, whatever its area. Only a job pinned to a Xiaomi-OCR-0 model reads with it, and such a job reads with nothing else.

**Model pins.** A job's `model` names the model it must be read with (`xiaomi-ocr-0-q8`, `qwen3-vl-8b-q4km` or `qwen3-vl-2b-q8`). Jobs without one keep their identity and the plan class's choice. With one, `usnm_qwen` reads with that model's files or fails the unit (`model_pin_refused` in its `USNM_QWEN_FAILURE` report); it never falls back to another model, and a Qwen class never reads a Xiaomi-OCR-0 unit. The `_x08` classes read pinned Xiaomi-OCR-0 units only and are closed: the four GPU classes (`apple_gpu_x08`, `nvidia_vulkan_x08`, `intel_vulkan_x08`, `amd_vulkan_x08`) take batch 108 only, and the CPU class `mt_x08` takes [batch 110 only](#xiaomi-ocr-0-on-the-cpu-mt_x08). `native-qwen-cohort.php --plan-class x08 --root NAME [--root NAME ...] [--apply]` opens the four GPU classes over the workunits of named Xiaomi-OCR-0 roots at once (#1867). The range runs from the roots' first workunit to their last, and the helper refuses it if any other batch-108 workunit lies inside. The #968 benchmark roots (`bench-968-x08-*`) open this way. The root of any other study (`<study>-x08`) also needs `--study`; its readings are for the comparison only and are never imported or published. A production root (`x08-*`) also needs `--production`. That switch stays off until the BOINC replicate is collected and scored: Xiaomi's BOINC CER must match the local evaluation container run within noise on the nine sets, with no blank-output cluster on any host class. `--plan-class x08 --stop` closes the four, and `--plan-class x08-cpu` does the same for `mt_x08` alone. The plan-policy refresh keeps an x08 range of any length. `qwen stage --model NAME` pins a root's jobs (version 5 by default for Xiaomi-OCR-0, whose engine lists it alone), and a root refuses a page staged for another reader, so 8B and 2B can be staged on the same crops in two roots (#968). `qwen submit --target native-xiaomi` sends them with `templates/usnm_qwen_x08_in`; Xiaomi-OCR-0's GGUF and projector are in `weights.lock` from 1.20 (served from R2 like the Qwen files, [Qwen model files on R2](../server/onprem.md#qwen-model-files-on-r2)). Xiaomi-OCR-0 is a benchmark reader only: no production feed or refill pins it. The validator never pairs a Xiaomi-OCR-0 result with another model's.

`qwen stage --prompt-version` and `qwen_submit.py --prompt-version` choose it (default 1). `qwen_submit.py` defers a chunk (exit 75, READY kept) while any dispatchable app version can't read the version, and refuses a second version in one root. The feed stages 3, and 4 for Yiddish ([Request versions on the feed](#request-versions-on-the-feed)).

The refill reads `qwen-nonenglish-v1` unless `CAMPAIGN_ARGS` in its env names roots as `--campaign NAME:VERSION` (repeatable; each needs an `audit.json`, which can start as `{}`). Bundled roots (`qwen stage --bundle-size` above 1) are bound a bundle at a time (unit, `membership.json`, each page's job, image slice, quality record, provenance, sample) and only if every page's language is admitted. `--max-admissions` and `--max-inflight-per-host` count units. A unit passed over for its language is bound once that language is admitted. Admitted languages: Yiddish and Serbian, plus repeatable `--cohort-language LANG`, capped by the feed's budget.

Under versions 1 and 2 readings are kept as read. `diag.txt` holds each crop's generation record (`generation_v1/<crop>`, schema 2, or 3 with `loop_guard`) with `tail_periodic_repetition` (output ends in a run repeated three or more times over at least 30 characters) and `repetition_loop_at_token_budget` (that run also hit the budget; printed text can repeat, a looping model runs out of tokens). The readings' `diag` gives `loop_guard` (`stop`/`none`), `repetition_loop_crops` (names, or a count if they don't fit), `repetition_loop_crop_bits` (hex, always complete; bit `i % 8` of byte `i / 8` is crop `i`) and `image_min_tokens`.

## The estimator

Everything is in `crates/usnm-ocr-quality`, a library with no BOINC in it.

- `align`: edit script with backtrace in linear space (Hirschberg; a full table under 2^18 cells), fixed tie order. Texts are normalised as the gold set does (`usnm_ocr_survey::text::normalize`); character edits use the bit-parallel distance, word edits whitespace-split words, word-bag Dice lower-case alphanumeric tokens.
- `agreement`: two readers with no third (#962): the hat's pair, word-bag cover each way and length ratio, versioned. `usnm-ingest ocr-agreement` runs it for LoC against American Stories ([Text agreement](../../ocr/text-agreement.md)).
- `hat`: `d_ij = e_i + e_j` by least squares (normal equations, Gaussian elimination with partial pivoting); with three readers `e_A = (d_AB + d_AC - d_BC) / 2`. Estimates clipped at 0 (raw kept), residual is the RMS of `d_ij - e_i - e_j`, fewer than three readers or too few pairs gives nulls. The unit solves on whole-page `cer_sym` (hat version 1); `collect` re-solves as [version 2](#the-page-hat-version-2-962) and writes that into `pages.parquet`.
- `consensus`: tokens normalised, whitespace-split, edge punctuation stripped, case-folded; word-level alignment of every reader pair links occurrences, and components spanning at least two readers are consensus words. Completeness: share of consensus words a reader has. Precision: share of its tokens that are consensus occurrences. Substitutions against a missing consensus word feed the confusion counts.
- `findability`: content words have four or more letters and are not function words; places are `places.txt` tokenised the same way, matched as consecutive sequences. Rate: share of the consensus's distinct content words (and places) the reader contains.
- `confusion`: per disagreeing word pair, consecutive non-matching alignment steps merged (`rn` for `m` is one), top 50 per reader.
- `features`: on a grey copy downscaled by an integer factor to <= 1,024 px long side: skew (-3 to 3 degrees in 0.1 steps, maximising projection-profile variance; positive descends right), blur (3x3 Laplacian variance), contrast (95th less 5th percentile), noise (mean absolute 3x3 median residual), bleed-through (share in the middle third of grey between ink and background modes), ink density (share below Otsu). From ALTO: blocks, lines, words, median line height, columns (x-centre clustering with a gap of half the median block width), mean word confidence.
- `crops`: the gold set's recipe (`scripts/ocr-survey/crops.py`): a line of >= 4 words spanning >= 600 px; box from its left and top less 15 px to its right (<= 1,600 px from the left) plus 15 px, down to 6% of page height below the line's top. Six strata (block word-confidence terciles by top/bottom half); `k` crops (12 by default) round-robin over strata, each shuffled by SplitMix64 from the seed.
  - **Width rule (`qwen stage --crop-rule`).** `fixed-600`, the rule above, is the default, and Surya collection recuts with it. `block-share-60` keeps a line of >= 4 words whose word boxes span >= 60% of its `TextBlock`'s width instead of 600 px. That's Science's rule (26 November 2026) for 7 to 8 column papers, whose column lines stay under 600 px even on a full-size scan: on the 1,432 held French pages, every page with cached ALTO (1,303) has 12 or more candidates under it, against none of the 9 French canary pages under `fixed-600`. A root holds one rule: `qwen stage` writes any rule but the default to `<root>/crop-rule` on its first run and refuses another later, and refuses to switch a root that already holds default-rule pages. The rule is for `usnm_qwen` units, which carry their crops; the gold set and `crops.py` keep `fixed-600`.
- `report`: the record, its JSON Schema (`report::schema()`), the rounding.

Unit legibility is `1 - min est_cer` (`basis: page-hat`). The crop-level estimate and the join with `usnm_qwen` readings happen in `quality collect`, since the apps run on different hosts. UNVERIFIED: how far page- and crop-level estimates agree.

## Dual native and container distribution

### The `boinc_finish_called` contract for native binaries

Stock BOINC restarts a task that exits `0` without `boinc_finish_called` in its slot and aborts it after 100 such exits with `ERR_TOO_MANY_EXITS` (`client/app_control.cpp`). Our Rust binaries (`crates/usnm-quality-app`, the native `usnm_qwen` driver) meet the contract without the C++ API or `samples/wrapper`:

- Page and control files carry `<copy_file/>`, so the slot holds real files. Native Qwen's sticky GGUFs are the exception: slot `<soft_link>` aliases to the shared project cache.
- The binary writes `fraction_done` (`0o644`) while running.
- After flushing all outputs and setting `fraction_done` to `1.000000\n`, it atomically writes `boinc_finish_called` (`0\n`) and exits `0`.

### Native `usnm_quality` (`crates/usnm-quality-app`)

Depends only on `usnm-ocr-quality` and the contract types in `usnm-ocr-contract` (no `tokio`, `reqwest`, `arrow`/`parquet`, `rustix`, `usnm-store`). `.github/workflows/boinc-quality-native.yml` builds it `--locked` for `x86_64-pc-linux-gnu` (`x86_64-unknown-linux-musl`, static), `aarch64-unknown-linux-gnu` (`aarch64-unknown-linux-musl`, static), `arm64-apple-darwin` (`aarch64-apple-darwin`), `x86_64-apple-darwin` and `windows_x86_64` (`x86_64-pc-windows-msvc`, static C runtime, checked to import only Windows's own DLLs), runs the golden determinism test on each, and uploads `usnm_quality_<ver>_<platform>[.exe]` plus `SHA256SUMS`. On container hosts (`x86_64-pc-linux-gnu__docker`) it runs in the worker image (`boinc/apps/Containerfile`) under `boinc/apps/job.toml` (1 CPU, 1.5 GiB).

### Native and container `usnm_qwen` (`boinc/apps/qwen/llama.lock` and `<sticky/><no_delete/>` models)

1. **Native driver.** Starts `llama-server` on `127.0.0.1`, ephemeral port (`--no-webui --ctx-size 8192 --seed 42 --temp 0`; `--n-gpu-layers 99` on Metal and CUDA, `0` on `mt`), polls `/health`, posts each crop as a PNG data URL to `/v1/chat/completions`. `boinc/apps/qwen/llama.lock` pins the `llama.cpp` tag (e.g. `b11630`) and per-platform archive URLs and SHA-256s (`macos-arm64`, `macos-x64`, `win-cuda-12.4-x64`, `ubuntu-x64`, `ubuntu-arm64`), verified before staging and signed with the version.
   - Weights are not in app versions. Model and projector (8B: `Qwen3VL-8B-Instruct-Q4_K_M.gguf` 4.68 GiB + `mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf` 0.70 GiB; 2B: `Qwen3-VL-2B-Instruct-Q8_0.gguf` 1.71 GiB + `mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf` 0.41 GiB) are staged in `download/` as `usnm_qwen_model_<sha256>` with Apache-2.0 `LICENSE` and `NOTICE`. The templates (`boinc/apps/usnm_qwen_8b_in`, `boinc/apps/usnm_qwen_2b_in`) mark them **`<sticky/>`** (a host downloads them once) and **`<no_delete/>`** (`file_deleter` never unlinks them).
   - The on-prem server serves them outside Azure, with the four Qwen model files redirected to R2 at `models.usnewsmap.com` ([Qwen model files on R2](../server/onprem.md#qwen-model-files-on-r2)); from Azure they cost about $0.50 of egress per new 8B volunteer.
2. **Container image** (`boinc/apps/qwen/Containerfile`, `weights.lock`, `NOTICE`): on `ghcr.io/ggml-org/llama.cpp:server-cuda` at `sha256:b0baccbe2e00b5d74e63f85f9f023c93d61d0f329475269e1e7002e87eb875ea` (build 11610, `0.6.0-dev`), no Python. **Separate payloads**: `QWEN_MODEL=2b` (default) holds only the 2B Q8_0 pair, `QWEN_MODEL=8b` only the 8B Q4_K_M pair; `USNM_QWEN_MODEL` and the image label name the payload (the full `weights.lock` lists what is allowed, not installed). Both keep the pinned CUDA base (with CPU backends), immutable Hugging Face revisions and SHA-256 checks. The 8B image refuses a missing or too-small GPU rather than fall back to CPU; smaller NVIDIA GPUs can use the native 2B class.
   - `.github/workflows/boinc-qwen.yml` builds and checks both; a PR touching only the crates or their embedded files outside `boinc/apps/qwen/` builds 2b alone, since 8b shares its `usnm-boinc` build (#1585). Only a manually authorized run on `main` publishes `ghcr.io/tgoodyear/usnm-boinc-worker:qwen-2b-<commit>` and `:qwen-8b-<commit>`, each a **different digest**. Releases use anonymous digest-pinned pulls and signed wrapper, Dockerfile and job files; release preflight checks the anonymous config metadata against the plan class's model, base, weights identity and compressed-size envelope.

### Model file checks and the verified-file record (#1722)

Before reading, native `usnm_qwen` checks the chosen model and projector against `weights.lock` (`verify_weights` in `crates/usnm-qwen-app/src/locks.rs`). A pinned unit whose files fail the check is refused with `model pin refused` (`resolve_pinned`). Hashing the 8B pair costs about 30 s per task on a CPU without SHA extensions ([profile](https://github.com/tgoodyear/usnewsmap.com/issues/1722)), so after a full hash matches, the app writes a record beside the file and skips the hash while the record still describes it (`crates/usnm-qwen-app/src/verified.rs`).

**The record.** `<file>.usnm-verified`, next to the file the slot entry resolves to, after following symlinks (for the sticky GGUFs, the copy in the project directory), so every slot that links the same file shares one record. JSON with `v` (1), `file` (the name in `weights.lock`), `pin` (the digest `weights.lock` gave), `sha256` (the digest computed) and the file's `dev`, `ino`, `size`, `mtime_ns` and `ctime_ns`. It is written with a temporary file and a rename, and only when all of these hold:

- the full hash equals the pin;
- the file's identity was the same before and after the read, through the open handle and through the path;
- the file last changed at least 3 s (`RACY_MARGIN`) before the hash began, so a rewrite in the same timestamp tick can't leave the same identity behind;
- the platform and filesystem are on the trusted list below.

A failed write leaves no record and the task goes on. A full hash that does not match removes any record already beside the file, so a file found bad by a forced hash is never skipped afterwards. Because that removal can fail, no record is used from a directory the process cannot delete it from (a read-only mount, or permissions changed since).

**A cache hit** needs every one of these; anything else is a full hash with the old code path and the old error message:

- the platform is Linux or macOS and the file is on ext4, XFS, Btrfs, ZFS or F2FS (Linux) or APFS or HFS+ (macOS);
- the record is a regular file (not a symlink), at most 4 KiB, readable, and parses with no unknown fields;
- `v` is 1, `file` is the logical name being checked, `pin` equals the digest in the current `weights.lock`, and `sha256` equals `pin`;
- all five identity fields equal the file's current ones;
- the record's own mtime is at least 3 s after the file's later of mtime and ctime.

`USNM_QWEN_FULL_HASH=1` (or `true`, `yes`) hashes every file on every check; unset, the record is used. Each check adds a line to the `weights check` section of `diag.txt`, by logical name and never by path: `<file>: cache hit (<ms> ms)`, or `<file>: full hash, <why the record wasn't used>, record <written | not written: reason> (<ms> ms)`.

**Threat cases.**

| Case                                                                                             | What catches it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| File rewritten in place with the same size and its mtime restored (`touch -r`, `utimes`)         | Setting mtime moves ctime, which no unprivileged process can set on Linux or macOS. The record's `ctime_ns` no longer matches.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| File replaced by rename, or deleted and recreated                                                | New inode, and a new ctime. If the inode number is reused, ctime is the creation time, which differs unless the clock was set back to the same nanosecond.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Rewrite within the same timestamp tick (1 s on HFS+, one kernel clock tick on ext4)              | No record is written for a file changed less than 3 s before its hash, and a record less than 3 s newer than the file is refused.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Truncated or partly downloaded file                                                              | A partial file never passes a full hash, so it never gets a record. A good file truncated later changes size and ctime.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Record copied from another slot or another file                                                  | `dev` and `ino` name a different file, and `file` must be the logical name being checked.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `weights.lock` pin changed since the record (a new app version)                                  | `pin` must equal the current digest; otherwise the file is hashed and refused if it doesn't match the new pin.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Record corrupt, truncated, oversized, a directory, a symlink, an unknown version or extra fields | Full hash.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Clock moved forward or back                                                                      | A file whose mtime or ctime is in the future gets no record. A record older than the file's last change is refused. A clock set back cannot make a changed file's ctime match the old one except by nanosecond coincidence on a file of the same size and inode.                                                                                                                                                                                                                                                                                                                                                                           |
| FAT, exFAT, FUSE, NFS, SMB, overlay                                                              | Not on the trusted list: always a full hash. FAT and exFAT have no change time and synthesise inode numbers; network and FUSE filesystems report whatever the server or daemon says; overlay copies files up.                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Bytes changed through a writable shared mapping (`mmap` `MAP_SHARED`) after the hash             | The kernel updates mtime and ctime when a clean page is first written through a mapping, but not on later stores to a page that is already dirty. On disk filesystems writeback cleans and write-protects the page within the dirty expiry (30 s by default), so the next store moves the timestamps again; stores between the hash and that writeback are not seen. tmpfs never writes back, so it is not on the trusted list. Making such a mapping needs write access to the model file, and the same process can write a record beside it, so this falls under "anyone who can write the record" below rather than opening a new hole. |
| Windows                                                                                          | Always a full hash, and no record is written. Stable Rust exposes no change time or file index on Windows, and any user who can write the file can set its last-write time with `SetFileTime`. NTFS keeps a change time (`FILE_BASIC_INFO.ChangeTime`) and file IDs, so Windows could be added later through the Win32 API.                                                                                                                                                                                                                                                                                                                |
| macOS                                                                                            | APFS and HFS+ keep a ctime the user can't set. HFS+ has 1 s timestamps, which the 3 s margin covers. `st_dev` can change between mounts of an external volume; that only causes a miss.                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

**What the record does not protect against.** Anyone who can write the record can write the model file, and anyone with root can also change ctime (by setting the clock or editing the filesystem) or replace the `usnm_qwen` binary itself; the hash never defended against the host's own administrator, and quorum-two validation on distinct hosts is what stands against a dishonest host. Silent on-disk corruption that leaves size and timestamps alone (a bad sector) is no longer caught at the start of every task, only on the next full hash; results read with a damaged model still have to agree with another host's to validate. As before, the app checks the file by path and `llama-server` opens it by path afterwards, so a file swapped between the two is not caught; the record doesn't widen that window.

## App versions and plan classes

Plan classes are in `boinc/project/plan_class_spec.xml`. Since 2 November 2026 the live `usnm_qwen` versions are GPU only (`nvidia_vulkan_8b`, `nvidia_vulkan_6gb_8b`, `amd_vulkan_8b`, `intel_vulkan_8b`, `apple_gpu_8b`). The table lists the platforms each class can be released for; on Windows, `amd_vulkan_8b`, `nvidia_vulkan_8b` and `nvidia_vulkan_6gb_8b` have live versions. "All five" platforms: `x86_64-pc-linux-gnu`, `aarch64-unknown-linux-gnu`, `arm64-apple-darwin`, `x86_64-apple-darwin`, `windows_x86_64`. Every 8B class runs `Q4_K_M`, every 2B class `Q8_0`; GPU classes take 2 host CPUs unless noted.

| App            | Kind        | Plan class              | Platforms             | Requirements                                                                                                                                                           |
| -------------- | ----------- | ----------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `usnm_quality` | `native`    | _(default CPU)_         | all five              | `crates/usnm-quality-app`, 1 CPU                                                                                                                                       |
| `usnm_quality` | `container` | `docker`                | all five              | `boinc/apps/job.toml`: 1 CPU, 1.5 GiB, no swap                                                                                                                         |
| `usnm_qwen`    | `native`    | `apple_gpu_8b`          | `arm64-apple-darwin`  | `<gpu_type>apple</gpu_type>`, `min_metal_support` 1, >= 7,000 MB unified RAM (~8 GiB Mac)                                                                              |
| `usnm_qwen`    | `native`    | `nvidia_cuda_8b`        | Linux x86_64, Windows | `<gpu_type>nvidia</gpu_type><cuda/>`, CUDA 12+, compute capability >= 5.0, >= 7,000 MB GPU RAM                                                                         |
| `usnm_qwen`    | `native`    | `intel_vulkan_8b`       | Linux x86_64, Windows | `<gpu_type>intel</gpu_type><opencl/>`, Vulkan, >= 7,000 MB GPU RAM and 7,000 MiB free; integrated GPUs use about 8.6 GB host RAM ([Intel GPUs](intel-gpu.md))          |
| `usnm_qwen`    | `native`    | `nvidia_vulkan_8b`      | Linux x86_64, Windows | BOINC CUDA detection, Intel's pinned Vulkan runtime, >= 7,000 MB GPU RAM and 7,000 MiB free                                                                            |
| `usnm_qwen`    | `native`    | `nvidia_vulkan_6gb_8b`  | Linux x86_64, Windows | 5,500 to 6,999 MB GPU RAM (`max_gpu_ram_mb`, patched scheduler) and 5,120 MiB free, 24 GPU layers, CPU projector, no fallback; about 13x slower than full offload      |
| `usnm_qwen`    | `native`    | `amd_vulkan_8b`         | Linux x86_64, Windows | AMD/ATI OpenCL detection, Vulkan, >= 7,000 MB and 7,000 MiB free; [automatic admission](amd-gpu.md) after signed publication and promotion, hardware unverified (#885) |
| `usnm_qwen`    | `native`    | `nvidia_vulkan_2b`      | Linux x86_64          | Closed (#1234): >= 4,500 MB GPU RAM and 4,096 MiB free (estimates), BOINC >= 8.2.9, 2B fully on GPU                                                                    |
| `usnm_qwen`    | `native`    | `nvidia_cuda_2b`        | Linux x86_64, Windows | `<gpu_type>nvidia</gpu_type><cuda/>`, CUDA 12+, compute capability >= 5.0, >= 3,000 MB GPU RAM                                                                         |
| `usnm_qwen`    | `native`    | `mt`                    | all five              | CPU, `min_ncpus` 4, `max_threads` 8, 2B                                                                                                                                |
| `usnm_qwen`    | `native`    | `mt_x08`                | all but ARM Linux     | Closed (#1776): CPU, Xiaomi-OCR-0, batch 110 only, BOINC >= 7.16, `min_ncpus` 2, `max_threads` 4, 3 GiB                                                                |
| `usnm_qwen`    | `container` | `docker_mt_2b`          | Linux x86_64          | `boinc/apps/qwen/job-cpu.toml`: 2B, `--cpus` from the thread count (4–8), 6 GiB, no swap                                                                               |
| `usnm_qwen`    | `container` | `docker_nvidia_cuda_8b` | Linux x86_64          | `boinc/apps/qwen/job-gpu.toml`: 8B, `--gpus all`, 2 CPUs, >= 7,000 MB GPU RAM, compute capability >= 6.0, 6 GiB, no swap                                               |

### Xiaomi-OCR-0 on the CPU (`mt_x08`)

`mt_x08` is for computers that get no GPU work. It reads the same Xiaomi-OCR-0 crop jobs as the GPU classes, with the same model files and request version 5, and it is closed: no version is released for it.

- **Kept apart from GPU readings.** Its units are batch 110 and the four GPU classes take batch 108, so a CPU and a GPU never read copies of one unit. The results land in `results/110`. Every result also records the device (`cpu`) and the engine build.
- **Submitting.** `usnm-boinc qwen submit --target native-xiaomi-cpu`. A workunit is named by its job, so a job already sent with `--target native-xiaomi` can't be sent again with this one. The campaign feeds still submit to batch 108.
- **Collecting.** A run reads one Xiaomi-OCR-0 folder for a root, so send a root's units all to batch 110 or all to 108. Units sent to the other batch stay without a reading. `quality_results.py --hold --qwen-xiaomi-batch 110` reads `results/110` for every root it names, so collect CPU roots in a run of their own. `quality_results_partial.py` reads `results/110` for a root whose `submit-batch` file holds `110`. `qwen submit` doesn't write that file, so write it by hand before the first partial pass. Without the option or the file both scripts read `results/108`.
- **Opening it.** `native-qwen-cohort.php --project PATH --plan-class x08-cpu --root NAME` (preview, then `--apply`) opens it over a root's units, with `--study` for a study's root, and `--project PATH --plan-class mt_x08 --workunit ID` over one unit. `--project PATH --plan-class x08-cpu --stop --apply` closes it. The GPU group `x08` doesn't open it. A window that an earlier `x08` range left on `mt_x08` survives a restart; close it once with `--stop`.
- **Unit size.** The app stops at the job's `cpu_timeout_secs`, counted over all its runs and without the time BOINC has it suspended (app versions up to 1.23 count from the start of each run, suspended time included). Production sample bundles hold at most 256 crops, page-mode units up to 1,024 regions, and both at most 14,400 seconds; versions up to 1.23 refuse more. Later versions accept sample bundles of up to 2,048 crops and 28,800 seconds, which only `qwen benchmark-stage --crops-per-page` makes use of; `qwen submit` refuses such a unit without `--large-units` (`QWEN_LARGE_UNITS=1` in the bridge step).
- **Limits.** `submit` sets the runtime estimate (by crop), 3 GiB of memory and a seven-day deadline. `create_work` lets a template's limits replace its options, so `usnm_qwen_x08_cpu_in` names none of them. The template is installed with the app version.
- **Page mode** doesn't use it (see [page mode](#xiaomi-ocr-0-page-mode-held-assembly-judging-and-cost-1998)).

**Measured (llama.cpp b12084, `Q8_0`, Intel Xeon Gold 6246 at 3.30 GHz, a server busy with other work, so elapsed times are high).** 32 page-size crops, each read at every thread count:

| Threads | Mean s a crop | Median | Longest | CPU s a crop | Peak memory | Same text as the GPU reading |
| ------- | ------------- | ------ | ------- | ------------ | ----------- | ---------------------------- |
| 1       | 65.3          | 41.8   | 285.1   | 65           | 2,551 MiB   | 25 of 32                     |
| 2       | 41.9          | 26.9   | 172.4   | 83           | 2,548 MiB   | 26 of 32                     |
| 4       | 30.2          | 18.3   | 203.9   | 112          | 2,539 MiB   | 25 of 32                     |
| 8       | 19.5          | 13.9   | 75.4    | 152          | 2,536 MiB   | 26 of 32                     |

No reading is less than 95% similar to the GPU reading of the same crop. The runs at different thread counts agree with each other on 26 to 30 of the 32 crops, so two CPU copies don't always agree exactly either. The runs at 1 and 2 threads shared the server with the 612-crop run below, the other two did not.

The 612 crops of [study 9](../../reports/2026-11-gpu-studies/report.md) (360 of them short Neue Zürcher Zeitung crops), read once at 4 threads: 4.7 s a crop on average, 2.1 s median, 99 s at most, 19 CPU seconds, 2,629 MiB at peak, none empty and none cut off. Character error rate against the study's references:

| Reader                             | All 612 | NZZ (360) |
| ---------------------------------- | ------- | --------- |
| llama.cpp b12084, CPU (this run)   | 4.4%    | 8.0%      |
| llama.cpp b12084, Vulkan GPU       | 4.6%    | 8.0%      |
| llama.cpp CUDA, RTX 3090           | 4.3%    | 7.3%      |
| llama.cpp b8799, CPU (the study's) | 5.8%    | 13.6%     |
| Tesseract                          | 9.0%    | 13.4%     |

The CPU and Vulkan readings from b12084 are the same text, apart from spacing, on 554 of the 612, at least 98% similar on 593, and under 95% on 6. CPU against CUDA is the same on 220 and under 95% on 132, which is what Vulkan against CUDA gives too (221 and 131).

Peak memory is `llama-server` alone with its prompt cache off (`--cache-ram 0 --ctx-checkpoints 0`, which the app sets on the CPU). With the default cache it was 2,959 MiB after 21 crops and still growing.

### NVIDIA userspace in an LXC

Native apps need no Docker. Prerequisite: the host operator has already passed the NVIDIA character devices through to an NVIDIA-equipped Debian/Ubuntu LXC. Run inside the LXC, **not on Proxmox**:

```sh
python3 boinc/scripts/setup_nvidia_lxc.py                 # show the userspace package plan
sudo python3 boinc/scripts/setup_nvidia_lxc.py --apply    # install it
sudo python3 boinc/scripts/setup_nvidia_lxc.py --check-only  # diagnose without APT changes (also .run installs)
```

It matches userspace packages to the **host kernel driver** in `/proc/driver/nvidia/version` down to the patch version (Ubuntu's branch-suffixed packages, NVIDIA's unversioned Ubuntu 590+ packages, Debian's separate Vulkan/EGL ICD packages), installs the Vulkan loader, diagnostics and runtime libraries, pins them, and verifies `nvidia-smi`, `libcuda.so.1` and a hardware Vulkan device **as `boinc`** (`--boinc-user NAME` for another non-root account). `nvidia-smi`'s CUDA version is driver compatibility, not an installed toolkit; `nvcc` is not needed.

It never installs kernel drivers, creates devices or changes their permissions, adds repositories or changes BOINC preferences; it refuses to mix runfile and package installs and stops if no exact package set exists. Use the container distribution's packages or the [official NVIDIA repository](https://docs.nvidia.com/datacenter/tesla/driver-installation-guide/ubuntu.html#network-repository-enablement-amd64), never a repository for another distribution. After a host driver update rerun it (it updates `/etc/apt/preferences.d/usnm-nvidia-lxc`), then restart `boinc-client` at a checkpoint to load the repaired libraries and group membership. Passing proves userspace readiness only; signed app publication, client-version admission, model memory limits and successful GPU results are separate.

### Native 8B dispatch windows

Native Intel and NVIDIA Vulkan classes share batch-8 inputs; publish signed Linux versions with the same locked Vulkan bundle first. `boinc/scripts/native-qwen-cohort.php --project PATH --plan-class shared_8b --workunit FIRST --workunit-end LAST` (preview, then `--apply`) opens a shared window over at most ten contiguous native-8B workunits, each unaccepted with two unsent replicas and quorum two. It closes other classes in its scope and pauses the NVIDIA container batch-18 queue without changing its input format or aborting assigned work, so NVIDIA fetches from the same bounded native pool as Intel instead of the older container version. `--stop --apply` closes it, leaving AMD and 6 GB windows alone. It changes eligibility only. With DB credentials in a separate tmpfs project, pass `--db-project PATH` with its `config.xml` and private `html/inc` copy; policy and journal stay under `--project`, and credentials never go on the shared filesystem. Run one-off queue operators with the committed single-replica bridge configuration.

**6 GB profile** (`nvidia_vulkan_6gb_8b`): partial offload for NVIDIA cards with 5,500 to 6,999 MB, on BOINC 8.2.9 or newer (`nvidia_vulkan_8b` and `amd_vulkan_8b` accept 8.2.4, the other 8B classes 8.2.11). The app needs 5,120 MiB free, offloads 24 layers and keeps the projector on the CPU. One [8.2.9 run](https://github.com/tgoodyear/usnewsmap.com/issues/1234#issuecomment-6537940240) read all 12 crops at 3,725 MiB peak GPU memory. On an RTX 2060 SUPER the Windows build read 25 of 25 crops, 23 identical to Linux Vulkan and 3 character edits in 7,217, at a median 24.6 s per crop against 1.8 s fully offloaded (about 13 times slower). So the class's `<max_gpu_ram_mb>6999</max_gpu_ram_mb>` keeps it below `nvidia_vulkan_8b`'s 7,000 MB floor, and a card that can run the full 8B class never gets the 6 GB version. Stock BOINC ignores `max_gpu_ram_mb`; the base image's scheduler patch (`boinc/scripts/patch-server-gpu-ram-cap.py`) adds it. The class ships closed. An operator opens it to all Qwen work with `native-qwen-cohort.php --project PATH --plan-class nvidia_vulkan_6gb_8b --general` (preview, then `--expected-policy-sha256` and `--apply`), which refuses while the live scheduler lacks the patch; the marker `usnm-nvidia-6gb-general-admission-v1` survives restarts, and `--plan-class nvidia_vulkan_6gb_8b --stop --apply` closes it ([app release](app-release.md)). One fresh pair at a time still works: preview `--plan-class nvidia_vulkan_6gb_8b --workunit ID --fresh-pair --admit-until UNIX` and apply with its `--expected-policy-sha256`. This needs a pristine ordinary quorum-two pair and enforces distinct-host validation, rechecked under the policy lock. The deadline does not close the window: schedule the class's `--stop --apply` for it. Shared refills, the operator stop and server restarts keep either mode, and its stop leaves other classes alone. Do not alter quorum or result state to force a pass.

**2B NVIDIA profile** (`nvidia_vulkan_2b`, #1234): closed, BOINC >= 8.2.9, own window (`--plan-class nvidia_vulkan_2b --workunit ID`, then `--stop`) for batch-2 work from `usnm-boinc qwen submit --target native-2b`. No signed version until a maintainer releases one ([app release](app-release.md#linux-nvidia-2b-nvidia_vulkan_2b)).

The server patch disables app-ID-only version memoization when plan classes have workunit restrictions, so a paused batch can't block later eligible work. A no-work reply mentioning 15,360 MB can come from the separate training app; the native 8B classes still need 7,000 MB. Server startup keeps existing Qwen admission fields (including a paused container pool) while refreshing image-owned batch, resource and client requirements; change windows with the cohort operator, not a restart.

### Registering and releasing

`boinc/scripts/install.py` takes `--kind container` (default) or `--kind native --binary <FILE>`. `create_work` bounds (UNVERIFIED): `usnm_quality` 1e12 flops estimated, 1e14 bound, 1.5 GiB; `usnm_qwen` 1e13, 1e16, 6 GiB. Register apps and platforms on the on-prem host (`boinc/scripts/onprem-step.sh --env prod --target bridge --step register-apps --wait-mins 15`), then release with `boinc/scripts/boinc-app-release.sh` ([docs/boinc/apps/app-release.md](app-release.md)), adding `--onprem-host HOST --onprem-ct ID` for prod:

```sh
# Container versions:
boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.0 --signing-host <host>
boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version 1.0 --plan-class docker_mt_2b \
  --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:<qwen-2b-digest> --signing-host <host>
boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version 1.1 --plan-class docker_nvidia_cuda_8b \
  --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:<qwen-8b-digest> --signing-host <host>

# Native usnm_quality binary (from .github/workflows/boinc-quality-native.yml artifacts):
boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.1 --kind native \
  --platform arm64-apple-darwin --binary /path/to/usnm_quality_1.1_arm64-apple-darwin \
  --binary-sha256 <sha256> --signing-host <host>
```

## Qwen disk admission and cold-cache acceptance (#559)

[`boinc/apps/qwen/disk-policy.json`](../../../boinc/apps/qwen/disk-policy.json) is the versioned policy for submission, release checks, host preflight and tests. **GiB = 1,073,741,824 bytes.** The scheduler always advertises the cold bound, since a present image or tag does not prove every shared layer is complete; this deliberately over-reserves per concurrent unit.

| Target (`qwen submit --target`) | Payload                         | Cold `rsc_disk_bound`, bytes (GiB) | Warm incremental disk envelope                |
| ------------------------------- | ------------------------------- | ---------------------------------- | --------------------------------------------- |
| `container` (default)           | CPU 2B only                     | 34,359,738,368 (32)                | 2 GiB slot/workspace; no new image layers     |
| `container-8b`                  | GPU 8B only                     | 51,539,607,552 (48)                | 2 GiB slot/workspace; no new image layers     |
| `native-2b`                     | sticky 2B model + native bundle | 12,884,901,888 (12)                | up to 4 GiB: app bundle slot copy + workspace |
| `native-8b`                     | sticky 8B model + native bundle | 19,327,352,832 (18)                | up to 4 GiB: app bundle slot copy + workspace |

Warm figures assume the **exact digest-qualified payload is resident**, are incremental and exclude a 2 GiB free-space reserve; warm hosts still need the cold bound free. Nothing prunes volunteers' caches, so extra retained revisions use more disk.

Model bytes (LFS metadata matching `weights.lock`): 2B **2,279,480,352** (model 1,834,427,296 + projector 445,053,056), 8B **5,780,074,528** (5,027,784,800 + 752,289,728); the pinned CUDA base's compressed layers are **2,592,304,104 bytes** (manifest `sha256:cb7f872937c65952258e5670d8c1da7bae7394aef50c1c90a8bb251bde46c32e`). Native and container paths share model bytes, not filesystem overhead. [Measured image sizes](#split-image-disposable-docker-acceptance) are below.

Envelopes (conservative, **not measured**): compressed image <= base compressed + selected GGUF bytes + 512 MiB overhead; unpacked <= 8 GiB base + GGUF bytes + 512 MiB. Cold container admission covers compressed storage **plus two unpacked copies** (extraction and copy overlap), 2 GiB workspace and 2 GiB reserve, rounded to 32 and 48 GiB; CI fails rather than publish an image over it. Native cold admission covers one model set, **two copies of a native app bundle bounded at 2 GiB** (cache plus slot; `install.py` rejects larger), 2 GiB workspace and 2 GiB reserve. Native templates soft-link GGUFs from the shared project cache instead of copying them into slots; revisit the bounds if that changes.

The scheduler rejects `rsc_disk_bound > disk_available` (`sched/sched_check.cpp::check_disk`) and subtracts the bound per dispatched unit; the old 2 GiB selection criterion is gone, and BOINC disk preferences and quota must allow the bound. The managed rootless-Podman preflight checks free disk on slots, image graph storage and extraction scratch **before any pull**, and requires all three on BOINC's filesystem so scheduler reports reflect runtime use: the managed profile puts graph storage and image-copy scratch under the BOINC data directory and rejects a separate mount. A cached image does not bypass the check. Startup pull budget: 30 minutes inside a 40-minute service startup, not an inference deadline. Manual Docker installs need equivalent co-location and free-disk checks before enabling work; the server cannot inspect a remote Docker store.

### Activation and acceptance (operator authorization required)

1. Build and publish **both** split images with the reviewed manual workflow on `main`, keeping the anonymous manifest and config check and the signed release procedure. Release CPU with the 2B digest and `docker_mt_2b`, GPU with the 8B digest and **new** `docker_nvidia_cuda_8b`; never reuse one digest. The release script refuses legacy dual-model images and old GPU plan classes.
2. Roll out the server's batch routing, plan-class XML, bridge and templates **before** submitting: batch 12 CPU container, 18 GPU container, 2 native 2B, 8 native 8B. Legacy work keeps batch 1's `docker_mt`/`docker_nvidia_cuda`, which cannot get batch 12 or 18 units. Retire old Qwen versions through the reviewed release process; do not reset nodes or rewrite queued workunits, which keep their old bounds and must drain or be handled explicitly by the operator.
3. Stage separate CPU and GPU campaigns with each image digest, the base digest and the lock's weights identity from the build summary. GPU submits with `--target container-8b` (bridge `--var QWEN_TARGET=container-8b`); `container` is CPU. Native targets keep their model-specific sticky templates, and the workunit engine identity carries the campaign image digest. Benchmark NOTICE inputs keep the container target's batch and bound; native benchmark targets fail before submission (no native NOTICE/model templates yet).
4. On a **disposable runner**, `qwen_cold_cache.py` streams a locally built image into a new isolated Docker daemon, store and network namespace, without pulling, pruning or touching the existing daemon. CI artifacts `qwen-disk-2b`/`qwen-disk-8b` record image ID, local gzip bytes (not registry compressed bytes), unpacked size, graph `du`, filesystem delta and peak, warm increment and load time, and assert bounds and exact GGUF membership (do not sum shared-layer `du`). The build also checks all three error outputs and runs the synthetic 2B CPU reading under the released memory, swap, PID and isolation limits. Native fake-model and loopback tests cover shared aliases and outputs.
5. Live acceptance needs authorized publication and rollout plus an eligible >=7 GB NVIDIA host: anonymous cold pull, all three outputs, upload and validation, a warm repeat, and an insufficient-disk host rejected before selection or pull. Record digest, platform, runtime, storage driver, free bytes per filesystem before/after/peak, and transfer/extraction, model load and inference times **separately**.

Cold transfer and extraction are startup overhead; the historical ~513-second acceptance must not calibrate per-crop inference or FLOPS. `load_ms`, `engine_ms` and per-crop timings keep their meaning.

## Diagnostics

Both runners write `diag.txt` as the Surya worker does: from `init_data.xml` only client version, app version, plan class, GPU type and device number, CPU count and memory bound (never the account key or host name); container runtime and whether rootless; cgroup limits and memory. `usnm_qwen` adds NVIDIA device nodes, variables, driver, `nvidia-smi` output, how each model file was checked (`weights check`, [above](#model-file-checks-and-the-verified-file-record-1722)), the chosen model and llama-server's lines; `usnm_quality` adds the job's readers and timings. A unit that cannot run (checksum mismatch, missing or different engine build) returns `unit_error` with the reason and no record.

## Redundancy and validation

Both apps: `min_quorum` 2, `target_nresults` 2, at most 4 results. Daemons are in `boinc/apps/daemons.xml` and `boinc/images/server/lib.sh`, wrappers in `boinc/images/bridge/`. `script_validator` runs:

- `usnm_quality_check` (`usnm-boinc quality check`): shape, sizes, UTF-8, checksums of `confusions.json` and `diag.txt`, record consistent with outcome. Every result is copied to `<project>/quality/seen/<result>/`.
- `usnm_quality_compare` (`usnm-boinc quality compare`): same job, engine and outcome, and equal canonical records (keys sorted, floats to six decimals, without host, timings, time and diagnostics). Every compare call goes to `<project>/quality/pairs.jsonl` with the verdict and, if different, which part differs. A pair compared again appears again, in either order; `quality summary` lists each unordered pair of a unit once, as first logged, and counts units (#1857).
- `usnm_qwen_check` (`usnm-boinc qwen check`): shape, sizes, checksums of `readings.json` and `diag.txt`, readings against the result (count, device, model, outcome). It also applies the **empty-return guard** (#1919) to every plan class: a finished (`outcome` `ok`) result in which more than 10% of the counted crops read empty is invalid, on its own, before any comparison. See [Empty-return guard](#empty-return-guard-1919). Every checked result, not only the canonical one, is kept in `<project>/qwen/seen/<uploaded-result-manifest-name>/` before validation succeeds, as a complete fsynced directory: `capture-v1.json` binds upload names, byte counts and SHA-256s (including exact `result.raw.json` and versioned generation sections in `diag.txt`), and `readings-metrics-v1.json` holds per-reading uncertainty/repetition/token metrics, not accuracy. Legacy normalized `result.json` files are completed with the raw manifest and receipt; replay never overwrites mismatches. Capture/storage conflicts return transient exit **3** (deferred, volunteer not marked invalid); malformed science fails non-transiently. Source-image/damage measurements are unavailable until the offline `candidates` join. Quorum, thresholds, canonical selection and deletion are unchanged, and JSON formatting an older validator already normalized can't be recovered.
- `usnm_qwen_compare` (`usnm-boinc qwen compare`): same job and engine, both read the page or neither, and per crop both read or neither with word-bag Dice at least the threshold: 0.5 (`PROBE_MIN_DICE`) until the probe measures it, which rejects only unrelated text. Every pair goes to `<project>/qwen/pairs.jsonl` with per-crop Dice and both hosts' devices and models. The log has a line per compare call, not per pair: when a unit gets a third or fourth result the validator compares its earlier pairs again, in both orders, and logs each call (#1857). A reader identifies a pair by `job_id` and the unordered `a.result` and `b.result`, keeps the first line of each, and counts agreement per unit, never per row. `qwen summary`, `quality summary` and `surya summary` all read the log this way, through one shared reader that parses each line on its own, so a line whose write stopped part-way is passed over without hiding the rows around it. The line's `wordless` lists crops neither reading has a letter or digit in (Dice 1.0 regardless), with `id`, `identical` (equal once whitespace is collapsed) and `looped` (loop-guard bit or a trailing repeated run, as `crop-consensus-v2` marks it), for measurement only ([#1463 note](../../notes/2026-11-04-qwen-wordless-crops.md)).

### Empty-return guard (#1919)

A host class can return `outcome` `ok` with a large share of blank readings (`intel_vulkan_8b`, unit `c87c2359`: 134 of 248 readings empty), which the pair rules treat as an inconclusive pair, not a bad result. `usnm-boinc qwen check` now judges that in the init step, so such a return is invalid whatever the other replica says.

- **Empty** means the reading's text has nothing left after trimming whitespace (0 tokens, as the analysis counted). A **looped** crop (the result's `repetition_loop_crop_bits` bit, or a repeated run ending the text) is counted apart and is never empty.
- **Excluded crops.** A crop whose LoC text (`loc_text` in the unit's `qwen.json`) is blank too is left out of both the empty count and the crops counted, since a blank reading of a blank crop is right.
- **Rule.** Invalid when `empty * 100 > counted * 10`: exactly 10% passes, 11% does not. No crops counted passes. It applies to a result with `outcome` `ok` only; timeouts, failures and unit errors keep their own handling, and a benchmark bundle result (never a LoC page) is not guarded because its readings are measured elsewhere.
- **Where LoC's text comes from.** The validator sees only a result's three files, so `usnm_qwen_check` passes `--project` and the check asks the project's `bin/dir_hier_path` for the unit's `<job id>_qwen_json`, requiring the job id to match the result's. For a bundle the job's flattened crop ids (`<doc_id>:<crop id>`) are the readings' ids. `--job FILE` names the file directly. **Limit:** if the file is missing, unreadable or another job's, nothing is excluded and every empty reading counts, so a page with many LoC-blank crops can then be judged invalid too eagerly. The log line says which (`loc_text=known` or `unknown`).
- **Evidence.** The result is copied to `qwen/seen/` before it is judged, so an invalid return stays on record. An invalid return is exit 1 (not the transient exit 3).
- **Log.** One line per guarded result in `script_validator_usnm_qwen.log`: `usnm_qwen_check: empty-guard job=<12 hex> model=... device=... crops=N empty=E looped=L loc_blank_excluded=B counted=C loc_text=known|unknown verdict=ok|invalid`.

**Vouching.** Where `page-v1` settles a bundle whose pair has text-versus-empty crops (WU 54155, 39% empty; WU 52781, 21%), the pair's crop-state record says `agree: false`. `consensus::vouched` no longer falls back to the strict every-crop vouch for such a result: its `agree` crops are vouched, and a crop judged `disagree` (and any other not `agree`) is not. The guard is what keeps such a return from being canonical at all.

The guard sits in the check, not the compare rule, so it holds under `strict-v1`, `strict-v2` and `crop-consensus-v2`, and for every plan class, because the validator is per app.

### Bundle pages

For a bundle unit the rule also runs per page (`<doc_id>:` crop prefix) when both results finished (`ok`): the pair line gains `pages`, and with `--pages` (`<project>/qwen/pages` in the bridge wrapper) each page's verdict and readings go to `<pages>/<job_id>/<doc_id>/<pair>.json` (`page_agreed` or `page_disagreed`, `accuracy_established: false`). An all-blank page is not agreed. Under the default bundle verdict (`unit`) the unit still needs every page, so a bundle with one disagreeing page stays inconclusive in BOINC while its agreed pages are kept for `quality collect --qwen-pages` (#1435).

**Page-level verdicts (`page-v1`, #1435).** With `--bundle-verdict page-v1` (the wrapper passes it while `<project>/qwen/bundle-verdict` holds `page-v1`), a bundle pair whose results both finished settles the unit when both read the same crops (as many as each says the unit has), every page's record was written and at least half of the pages (and at least one) agreed. The pair then passes: BOINC makes the unit canonical, credits both results and sends no third replica, and the pair writes `<pages>/<job_id>/unit-verdict.json` (the pair's result names and each page's verdict, `accuracy_established: false`; the first settling pair keeps it). The page ledger still decides each page: `quality collect --qwen-pages` joins only a settled bundle's `accepted` pages, never its canonical result's reading of a disagreed page. `qwen stage --page-records <pages>` (`--qwen-page-records` on `quality-ship.sh`) packs a page that every one of its bundles settled without accepting it (`disagreed`, or `pending` when no record of it counts) into a new bundle with a fresh pair, within what is left of the run's `--max-pages` after its new pages, so a run publishes no more pages than it was admitted for; a page is packed into at most two bundles (`MAX_PAGE_ATTEMPTS`), so it gets one retry, like the single third replica the [tie-breaker note](../../notes/2026-11-05-qwen-yiddish-tiebreak-policy.md) found settles a minority of disputes. A pair under half, a page record that can't be written, or a result that did not finish leaves the unit's own rule in force, so it gets more replicas as before. Yiddish is staged single-page, so the `yid:1` tie-breaker stop never meets a bundle. Removing the file restores `unit`; a binary that does not know `--bundle-verdict` keeps `unit` too.

### The crop-consensus rule

`usnm-boinc qwen compare --rule crop-consensus-v2` judges crop by crop (default `strict-v1`). A crop is `looped` if either side loops, `no_text` if neither side has a letter or digit, `disagree` if only one side has text, else `agree` when character similarity (`1 - edits / longer length`, whitespace collapsed, Hebrew points ignored, readings unchanged) is at least 0.7. A pair agrees when no crop disagrees and `agree` crops are over half of the crops with text and hold at least 100 characters; a page with no text agrees, as under the strict rule. Results that did not both finish keep the strict verdict. The pair log gains `rule`, `basis`, `strict_reason`, `crop_states`. `--crop-states <dir>` (required) keeps each pair's states at `<dir>/<job_id>/<pair>.json` (record version 2, `basis` `crop-consensus-v2` or `strict-v1`, `readings_sha256` naming both results); if the record can't be written the strict verdict stands, so a result accepted without a record was accepted crop for crop. A pair vouches only for its `agree` crops, and `quality collect --qwen-crop-states <dir>` joins only those (#1434). Evidence: [validation note](../../notes/2026-11-01-qwen-cross-vendor-validation.md), [floor check against human transcriptions](../../notes/2026-11-04-crop-consensus-floor-check.md) (reproduced by `usnm-boinc qwen grounded`).

**`strict-v2` (#1463).** The strict rule where a crop with no letter or digit on either side is neutral: it neither fails nor vouches. A pair agrees only if at least one crop with a word on some side passed the Dice floor; under `page-v1` a page that agreed only on wordless crops no longer agrees and leaves the unit inconclusive, so the pages' own count (at least half) decides it and writes the settlement marker. Results that did not both finish keep the strict verdict. Loop-flagged crops are not read under this rule; `crop-consensus-v2` handles them (#1463 closed on that basis). Off by default: the wrapper uses it when `<project>/qwen/validator-rule` holds `strict-v2`, needs a `usnm-boinc` and wrapper from this change, and keeps no crop states, so the collector joins every crop of a canonical result as under `strict-v1`. Page records are keyed by the pair, not the rule: a pair already compared under `strict-v1` and compared again under `strict-v2` finds its page records differ, reports "already holds another record", and does not settle by pages; the unit's own rule then decides. That only affects pairs compared before the switch. The pair log gains `"rule": "strict-v2"`. Removing the file restores `strict-v1`.

Proposal, not adopted: [per-crop settlement](qwen-per-crop-settlement.md) (#1963) would have let a pair validate with some disagreeing crops and re-issued those crops. `crop-consensus-v2` stands as described here.

**Turning the crop rule on and off.** The wrapper reads `<project>/qwen/validator-rule`: `crop-consensus-v2` turns the rule on for the next pair; removing the file or writing `strict-v1` turns it off, with no restart. A `usnm-boinc` beside the wrapper's target overrides the image's, so a build newer than the server image can validate: install wrapper and binary in one directory and point `bin/usnm_qwen_compare` at it. Every server start and every bridge step (each `quality-stage`, so each shipped chunk) relinks `bin/` to the image's wrapper (`boinc/images/server/lib.sh`), so such a link lasts only until the next step. Between image rolls, put the wrapper and the binary in the running server container's `/usr/local/lib/usnm-boinc/` instead, where the relinked `bin/` entry points; recreating the container restores the image's. Order: run every Qwen collector with `--qwen-crop-states <project>/qwen/crop-states` first (`CROP_STATES_ARGS` on `usnm-qwen-results.service`, `QWEN_CROP_STATES` on the bridge's `quality-collect`), then add the rule file; a collector without it joins every crop of a canonical result. Turning the rule off keeps the records, and results accepted under it still join only their vouched crops.

### Stopping tie-breakers by language and request version (#1477)

When a Qwen first pair disagrees, the validator raises `target_nresults` and the transitioner sends a tie-breaker, up to `max_total_results` 4. For Yiddish request version 1 a tie-breaker rarely settles the unit ([replica cost note](../../notes/2026-11-04-qwen-replica-cost.md), [tie-breaker policy note](../../notes/2026-11-05-qwen-yiddish-tiebreak-policy.md)), so `boinc/scripts/qwen-tiebreak-policy.py` stops them for named groups: `<project>/qwen/tiebreak-policy.json` (`{"schema": 1, "stop_tiebreakers": [{"language": "yid", "request_version": 1}]}`) or `--stop-tiebreakers yid:1` (repeatable). With neither, nothing changes. The language is the unit's language set as `qwen-replica-cost.py` labels it, matched exactly (`yid` does not match `heb+yid`).

A unit is settled once its first pair has disagreed: no canonical result or error, at least two inconclusive returns, no replica running, nothing waiting for the validator, not due for the transitioner. Settling is one transaction under row locks (`SELECT … FOR UPDATE`, then a recheck): unsent replicas become OVER/DIDNT_NEED (as `cancel_job` does), `max_total_results` = result count, `error_mask |= 8` (too many total results), `transition_time` now. The transitioner then marks the returns NO_CHECK and assimilates with no canonical result, as for a capped unit; the page keeps its Tesseract readings and the router still reads Yiddish with `yid`. Units with a running replica, or not lockable within 5 s, wait for a later pass. No image change is needed. No new Yiddish v1 units are made, so repeat until `plan` reports nothing. Settled units count as error workunits in `qwen_submit.py`'s source status and leave the feed's `unresolved_native` count (freeing room under `--max-unresolved`). A settled unit can't be reopened; re-reading its page needs a new unit.

CI fixtures `boinc/scripts/db-tls/full.py` (server daemons, MariaDB) and `boinc/scripts/db-tls/mysql84.py` (production's MySQL, no daemons) cover row-locked units, running replicas and a concurrent `mark_as_sent`, and check that `mark_as_sent` then matches no row for a cancelled replica, so a stale feeder cache can't send it; with no daemons in the second, the first production run is bounded to one unit.

Run as root on the BOINC host after the #1449 server-image roll (`<onprem-ct>` is the BOINC server container's ID):

1. `plan` (read-only: one `READ ONLY` transaction of `LIMIT`-bounded `SELECT`s):

   ```sh
   pct exec <onprem-ct> -- podman exec -i usnm-boinc-server python3 - plan \
     --since 2026-10-21T00:00:00Z --until 2026-11-06T00:00:00Z --stop-tiebreakers yid:1 \
     < boinc/scripts/qwen-tiebreak-policy.py
   ```

2. `settle` with the same arguments and no `--apply` previews units and replicas to cancel.
3. Apply under the project mutex with an append-only journal (prior state, every unit settled or skipped), starting with `--max-units 1`. After the transitioner's next pass, check its returns are NO_CHECK (`validate_state` 3) and `assimilate_state` is 1 or later, then raise the bound (for example `--max-units 500`).

   ```sh
   pct exec <onprem-ct> -- flock -x -w 120 /run/usnm-boinc-step.lock podman exec -i usnm-boinc-server python3 - settle \
     --since 2026-10-21T00:00:00Z --until 2026-11-06T00:00:00Z --stop-tiebreakers yid:1 \
     --apply --max-units 1 --journal /project/usnmocr/qwen/tiebreak-journal.jsonl \
     < boinc/scripts/qwen-tiebreak-policy.py
   ```

### Sending a stranded sibling first

`usnm_qwen` has `target_nresults` 2 and one result per host per workunit. One host that takes most Qwen work takes one copy of a unit and is barred from the other, so the sibling stays UNSENT for days: every result has priority 0, and the few other hosts' requests go to fresh first copies. Stock BOINC sends the higher `result.priority` first.

`boinc/scripts/qwen-sibling-priority.py` raises it. It selects `usnm_qwen` results in UNSENT whose workunit has another result that was sent (IN*PROGRESS or OVER, `sent_time` above 0), once the oldest such sibling was sent at least `--min-age-hours` ago (6 by default; 0 is allowed), and sets their `priority` to `--priority` (10) where it is lower. It never lowers a priority, never raises a negative one (Xiaomi batches are created at -1 on purpose, so production work enters the feeder first) and never touches another app. A rerun finds nothing new. A table in the project database, `usnm_qwen_sibling_boost` (created on the first real run, so the DB user needs `CREATE`), records each result this step raised, the priority it replaced, the priority it set and its workunit's first send, and only those are ever put back. The record commits in the same transaction as the rows it describes, so it can't drift from them. `--max-raised` (50) bounds this step's outstanding boosts, so siblings the dominant host can't take don't fill the app's share of the feeder cache and fresh copies keep their room. Each run, first, forgets boosts that were sent or whose priority is no longer the one this step set. Then a boost still unsent `--give-up-hours` (72, the delay bound) after its workunit's first copy went out has no host taking it, so its old priority is put back where it is still the one this step set, and its place is freed; siblings that old are not raised. Last, it raises new siblings into the free room, each only from the priority it was selected at, and records only the updates that took. Runs are serialized by a MySQL named lock (`GET_LOCK`), so a manual run and the timer can't both fill the bound; the one that finds it held logs `skipped` and changes nothing. `--priority` must be positive. To catch up siblings older than the delay bound, raise `--give-up-hours` in the service itself (a drop-in) for as long as the catch-up should last, since a run with the default puts back every boost past it; removing the drop-in returns to the default. `--max` caps a run (500, oldest first) and `--dry-run` selects and reports without writing. It reaches the database as the other server-side scripts do: `config.xml`'s `db*\*`settings, the DB TLS files,`MySQLdb`, and the `app`row named`usnm_qwen`, so it runs in the server container. Each run prints one JSON line: `skipped`, `forgotten`, `gave_up`, `restored`, `already_raised`, `selected`, `updated`, `oldest_age_hours`, and the settings. The feeder reads results into its cache in priority order, so a raised result is sent once the cache refills.

Deploy, as root on the BOINC host (nothing is enabled by default):

1. `podman exec -i usnm-boinc-server python3 - --dry-run < boinc/scripts/qwen-sibling-priority.py` and check `selected`.
2. `install -m 0644 boinc/scripts/onprem/usnm-qwen-sibling-priority.service boinc/scripts/onprem/usnm-qwen-sibling-priority.timer /etc/systemd/system/`, with the service's `StandardInput=file:` path pointing at the checkout, then `systemctl daemon-reload`.
3. `systemctl start usnm-qwen-sibling-priority.service` once and read `journalctl -u usnm-qwen-sibling-priority`, then `systemctl enable --now usnm-qwen-sibling-priority.timer`. The timer runs hourly at nice 10 and is `Persistent=true`; `timeout 100s` inside the container ends a stalled run before systemd's 120 s, so runs never overlap.

To stop, `systemctl disable --now usnm-qwen-sibling-priority.timer`. Raised results keep their priority, which is harmless: it only orders sends. `usnm_qwen_sibling_boost` lists them with the priority each had, if they should be put back by hand.

## CLI subcommands

### usnm-boinc quality

- `sample`: stratified `sample.jsonl` from the prefetch manifest (`--manifest`, `--out`, `--pages` 500, `--min-per-stratum` 2, `--seed`, optional `--title-languages` JSON of LCCN to MARC codes, `--with-as` doc ids with American Stories text, `--pages-file` restricting the draw to listed doc ids).
- `function-words`: `<out-dir>/<lang>.txt`, the top `N` (100) alphabetic words of four or more letters from the embedded wordfreq list (`usnm_core::lang::wordlist`) per repeatable `--lang` (`--top`, `--out-dir`).
- `texts-export`: reads American Stories Parquet (`curated/american-stories/pages/<lccn>/<year>-<nnn>.parquet`) and the newest published (`curated/ocr-local`) or pending (`--out-url`) overlay per page (`--pages`/`--doc-id` or `--sample`), writing `<out-dir>/<doc_id>.json` (`texts.json` minus LoC's text, which `stage` fills from `loc.xml`) and `<out-dir>/<doc_id>.ours.xml` when our ALTO exists (`--curated-url`, `--out-url`, `--out-dir`).
- `stage`: units under `<root>/units/<doc_id>/` (or `<root>/pages/<doc_id>/` packed into `<root>/units/bundle-<idx>-<first_doc_id>/` when `--bundle-size > 1`) plus `<root>/places.txt`. Flags: repeatable `--page group:lang:doc_id:batch[+batch...]` or `--sample` (`--group` default `sample`), `--root`, `--engine-image`, `--texts-dir`, `--scans-dir`, `--places` (`.txt` or catalog `places.json`, deduplicated), `--function-words` or `--function-words-dir`, `--readers` (`loc,as`), `--surya-texts` (`surya collect` export, joins as `ours-surya` when named, #968), `--crop-seed` 522, `--k-crops` 12, `--gap-secs` (min 3, default 5), `--max-pages` 20, `--bundle-size` (1 to 500; `1` on CLI, `300` in `bridge-job.sh` for ~10–15 minute workunits), `--batch-cache`, `--scan-archive`. Scans: `<doc_id>.jpg`/`.xml` in `--scans-dir` with no network; else `crates/usnm-boinc/src/scans.rs` tries the scan archive when `--scan-archive` is set (`keep/<batch>/<lccn>/<date>/<edition>/<seq>.jpg`, checked against its `sha256`) and then `tile.loc.gov` through the page's batch (`--batch-cache` caches batch manifest and issue METS on the storage service), one request at a time `--gap-secs` apart, inside the host pacer when `USNM_LOC_GLOBAL_PACER` names the scan fetcher's state file ([LoC budgets](#ocrs-prefetch-manifests-1055)). Never `www.loc.gov`'s item API. It parses `loc.xml` for page dimensions and LoC's text, merges `<texts-dir>/<doc_id>.json` (normalizing reader `source` and region `"box"`/`"rect"`, copying `.ours.xml`) and writes `page.jpg`, `loc.xml`, `texts.json`, `quality.json`.
- `submit`: `<root>/units/` to `create_work` (`--root`, `--project`, `--max-units` 100), copying `places.txt` once to `download/usnm_quality_places_<sha256>` and each unit's inputs into the download hierarchy, with write-ahead `submitting`/`submitted` markers.
- `local-unit`: a unit from local files (`--page`, `--alto`, `--texts`, `--places`, `--function-words`, `--dir`, `--engine-image`, `--crop-seed` 522, `--k-crops` 12) for `usnm-boinc work --dir <dir>`.
- `check`: `--init_script` (`--files <result.json> <confusions.json> <diag.txt>`, optional `--keep <dir>`).
- `compare`: `--compare_script` (`--files <r1...> --files2 <r2...>`, optional `--log <pairs.jsonl>`).
- `collect`: joins canonical `usnm_quality` (`--root`, `--spool`), `usnm_qwen` (`--qwen-root`, `--qwen-spool`, `--qwen-crop-states`, `--qwen-pages`) and optional `usnm_surya` crop results (`--surya-root`, `--surya-spool`; reader `surya`, #968) for `--campaign`. With a Qwen reading it recomputes the crop-level hat (`legibility.basis` `crop-hat+qwen`). Writes `pages.parquet`, `crops.parquet`, `summary.md` to `--out-dir`, to `--curated-url` under `audit/quality/<campaign>/`, or to both (the upload first). With `--out-dir` and a Qwen root it also writes `qwen-coverage.json` ([The Qwen coverage record](#the-qwen-coverage-record-2407)). A bundle's page sizes come from its `dims.json` when it has one, so its `page.jpg` can be pruned after collection ([Unit copies](#unit-copies-1743)).
  - `--qwen-crop-states`: only vouched crops join; others keep rows without the reading, with `vlm_crop_state` `strict-v1`, `agree`, `looped`, `no_text` or `unjudged`. Records are part of the row-cache keys.
  - **Word boxes in `crops.parquet`:** the vision-language and Surya readings have no positions of their own, so each of their rows gets LoC's word boxes where the words match (`usnm_alto::align`). `word_boxes` is JSON, `[[word, x0, y0, x1, y1], …]`: the word's place in `text`, counted from 0 between white space, and its box in the same pixels as the crop's. `box_share` is the share of words matched (under 0.4 no word gets a box), `box_reader` the software whose boxes they are, and `box_source` is always `aligned`: they are borrowed, so never score the reader's own word placement on them. The columns are null in other readers' rows, where LoC's ALTO has no box for each word, and in older exports.
  - `--qwen-pages` (#1435, `/project/usnmocr/qwen/pages`): a bundle with no canonical result joins each page `page-ledger` calls `accepted` (`vlm_crop_state` `page-strict-v1`), using the first agreeing record by file name and the side whose result name sorts first, which must have finished and name its device (the two names must differ). The bundle's other pages keep rows without a reading. A canonical result, once present, wins. Only bundles' cache keys change.
- `page-dims`: writes `dims.json`, the page sizes collect uses, into bundle units packed before stage wrote it (`--root`, repeatable `--unit`, `--max-units`, `--dry-run`, `--check`, `--decode`; [Unit copies](#unit-copies-1743)). Prints a JSON summary and fails if any unit failed.
- `rehat`: recomputes page hat versions 1 and 2 from a staging root's texts (`--root`, `--out` JSON lines, `--min-readers` 3, `--threads`) with no results or scans, to compare the versions on a still-staged campaign.
- `rescore` (#1079): reruns the text part of single-page units (`slot::text_analysis`, what the unit runs minus image and ALTO) from corrected LoC texts, no volunteer work. Flags: `--campaign`, `--root` (staging root), `--spool` (canonical results), `--loc-texts` (JSON lines `{"doc_id", "text"}` replacing `loc-hist`), `--places`, `--out-dir` (new, outside the root), `--threads`. Keeps image/layout features; writes `<out-dir>/units/<doc_id>/{quality.json, texts.json}` (which `rehat` reads) plus `pages.parquet` and `summary.md` with hat version 2. Bundles, units without results and pages without LoC text are counted and skipped.
- `calibrate`: see [Calibration](#calibration).
- `estimate`: offline over a page directory (`--dir`, `--out`, `--places`, `--function-words`, `--crop-seed` 522, `--k-crops` 12, repeatable `--reader NAME=PATTERN` for `<dir>/sample/{images,alto,loctext}`); with `readings.json` it verifies the originating `qwen.json` (or `readings/<page>.qwen.json`) and joins its crops. Writes per-page `result.json`, `confusions.json`, `crops.jsonl` and aggregate `pages.jsonl`, `crops.jsonl`.
- `summary`: reads `<root>/units/`, `--seen` (`<project>/quality/seen`) and `--pairs` (`<project>/quality/pairs.jsonl`) and prints a Markdown table.

`stage` stops with `HOLD` on an exported `loc` or `loc-hist` text equal to an ocr-local reason label (`bulk`, `user`, `priority`, `missing`, `empty`, `short`, `garbled`, `mixed`). Merged `ocr-local/pages` schema v2 calls the queue reason `ocr_reason`; `loc_text` and `reason` are deprecated aliases, never LoC's text, and readers validate the schema version and reject conflicting labels, historical parts included; node exchange and Japanese schemas are unchanged. Export LoC's text from the curated LoC page's `text`. v1-wave6's 10,000 pages were staged with `loc-hist` as `bulk` from the legacy column; #1079 has the repair.

### The page hat, version 2 (#962)

Whole-page `cer_sym` counts reading order and missing text as edits, and LoC (ALTO block order), American Stories (article order) and Tesseract (its own segmentation) differ mostly in order and coverage. Version 2 (`usnm_ocr_quality::page_hat`, `VERSION` 2) solves the same `d_ij = e_i + e_j` on `local_cer_sym` from [agreement v1](../../ocr/text-agreement.md): edits over the characters the local alignment placed, in any order. A pair falls back to whole-page `cer_sym` (basis `page`) when nothing placed or neither reader has half its characters placed in the other (`MIN_MATCHED` 0.5). Each reader's `matched` is the mean share of its characters placed in the others' texts (coverage, not error).

No app version is needed: `collect` rebuilds the unit's inputs from `texts.json` (`slot::reader_inputs`, LoC's ALTO text for an empty LoC text) and solves version 2. In `pages.parquet`, `hat_version` says which hat `est_cer`, `est_cer_raw`, `hat_determined`, `hat_residual` and `legibility_ceiling` hold; the unit's values are in the `_v1` columns; `matched` and `hat_pairs_json` (per pair `a`, `b`, `basis`, `d`, `cer_sym`, `local_cer_sym`, `matched_a`, `matched_b`) are new. No `hat_version` column means version 1. A page keeps version 1 (counted as `hat_v1_kept`; `rehat` counts `no_alto`) when `texts.json` is unreadable, or its LoC text is empty or `none` and `loc.xml` is missing, empty or unparseable.

The `usnm_quality` database ([scripts/onprem/quality/README.md](../../../scripts/onprem/quality/README.md)) keeps the same split: `unit_pages` (`hat_version`, 1 for older rows, `_v1` values, `hat_pairs`), `reader_scores` (`est_cer_v1`, `est_cer_raw_v1`, `matched`), `page_summary` and `page_quality_joined` (`hat_version`). `build-quality-assessment-db.py` reports only the newest version present; older rows keep the unit's estimate in `est_cer_v1` with hat columns cleared, so no mean blends versions. The crop-level hat stays on `cer_sym`, since a crop box is in line order for every reader.

### usnm-boinc qwen

- `stage`: cuts the same crops from each staged `usnm_quality` unit in `--quality-root` (its `page.jpg`, `loc.xml`, `crop_seed`, `k_crops`) with no LoC request, writing `<root>/units/<doc_id>/{page.jpg, qwen.json}`, or `<root>/pages/<doc_id>/` packed into `<root>/units/bundle-<idx>-<first_doc_id>/` when `--bundle-size > 1`. Flags: `--root`, `--engine-image`, `--engine-llama`, `--engine-weights`, `--gpu-timeout-secs` (14400), `--cpu-timeout-secs` (7200), `--max-tokens-per-1000px2` (4), `--max-pages` (20), `--bundle-size` (1 on CLI, `16` in `bridge-job.sh`; at most 32 pages and 256 crops), `--page-records <dir>` (with bundles: pack again each page `page-v1` settled as disagreed, once; [Bundle pages](#bundle-pages)). Bundles:
  - `membership.json`, written before `qwen.json` and never changed, lists per page its page unit, job id, `qwen.json` sha256, page sha256 and slice of the bundled `page.jpg`.
  - A run holds `<root>/.bundle-lock` from staging to its last bundle and claims each bundle directory, so a concurrent run fails.
  - Deadlines are per-page deadline times pages, at most 14,400 s; `submit` scales `rsc_fpops_est`/`rsc_fpops_bound` by pages (`1e13`/`1e16` a page).
  - A bundle closes before `qwen.json` would pass 512 KiB (the read limit) or the longest possible `readings.json` would pass 4 MiB (`STAGE_MAX_READINGS`, at about 16 KiB a crop), so about 250 crops: 25 pages of 10, and `STAGE_MAX_BUNDLE_CROPS` (256) close to it. The contract's own limits are higher, for benchmark units: 4 MiB for `qwen.json` and 36 MiB for `readings.json`, which is also the upload limit in `boinc/apps/usnm_qwen_out`. The upload handler enforces the limit of the template each unit was created with (2 MiB before #1435, then 4 MiB).
  - A run's last bundle, if under half of `--bundle-size` pages and of 256 crops, waits under `pages/` with a `held` marker (the time it was first held) for the next run's pages, up to `--max-hold-secs` (21,600, six hours; 0 publishes at once). `qwen_submit.py` counts a held page as processed.
  - A page too large alone gets a `too_large` marker and is not published; its job stays beside the marker as its disposition (`rejected-qwen.json` if its own `qwen.json` is too large, the page unit's `qwen.json` under `pages/` if only its one-page bundle is).
  - Different engine, deadline or token settings go in separate bundles. A bundled root refuses `--bundle-size 1`.
  - Workers check every page before loading the model, then decode one page at a time, so a bundle needs only its largest page's memory.
- `submit`: hands `<root>/units/` to `create_work` (`--root`, `--project`, `--max-units` default 20) with write-ahead `submitting`/`submitted` markers.
- `local-unit`: a unit from `--image` and `--alto` (or `--synthetic`, a built-in two-line block-capitals page) into `--dir` (`--engine-image`, `--engine-llama` default `USNM_QWEN_LLAMA_IMAGE`, `--engine-weights` default `USNM_QWEN_WEIGHTS`, `--crop-seed` 522, `--k-crops` 12, `--timeout-secs` 1800, `--max-tokens-per-1000px2` 4).
- `probe`: runs `/app/llama-server --version` and checks each model and projector in `usnm_boinc::qwen::default_models()` exists under `/opt/qwen/models`, printing sizes without loading.
- `check`: `--init_script` (`--files <readings.json> <result.json> <diag.txt>`, optional `--keep <dir>`).
- `compare`: `--compare_script` (`--files <r1...> --files2 <r2...>`, `--min-dice` 0.5, `--log <pairs.jsonl>`, `--rule strict-v1|strict-v2|crop-consensus-v2`, `--crop-states <dir>` required with `crop-consensus-v2`, `--pages <dir>`, `--bundle-verdict unit|page-v1`, `page-v1` needing `--pages`).
- `grounded`: measures `crop-consensus-v2`'s floor offline against human transcriptions (`--refs` JSON Lines `{id, source, lang, ref}`, repeatable `--reader NAME=PATH` and `--pair A:B`, `--legibility <reader>`, `--good-cer` 0.10, `--bad-cer` 0.50, `--floor` (default the rule's), `--seed`, `--out`, `--crops`): crops under the floor, crop states, treatment of pairs where both or one reading match, and a shuffled control. CER leaves Hebrew points out of both sides.
- `replay`: measures validator rules offline on retained results (`--seen <project>/qwen/seen`, `--model` `qwen3-vl-8b-q4km`, `--seed` 1420, `--controls` 2000, `--out <report.json>`): every rule on every replica pair, pairs that must fail, a third replica's check of what a pair vouched for, and each crop metric's separation of true from shuffled pairs.
- `page-ledger`: `--root`, `--pages`; one JSON line per bundle page with its job id and checksum from `membership.json` and a status: `accepted` (some pair agreed), `disagreed` (every pair so far differed), `pending` (no pair yet) or `membership_invalid` (`membership.json` missing, mismatched, or naming a page unit whose `qwen.json` changed; no page kept). Records not naming that job and page, or not holding exactly the page's staged crops once on each side, are ignored. `accepted` means two hosts agree, not that the reading is right.
- `summary`: reads `<root>/units/`, `--seen` and `--pairs` and prints a Markdown table.
- `candidates --job <qwen.json> --page <page.jpg> --candidate <seen/result-a> <seen/result-b> ... --out <report.json>`: offline audit of up to 16 retained results of one single-page job. After verifying input hash, job/engine/prompt identity, model membership and crop IDs, it reports per candidate the text, manifest, host metadata and hashes, with per-crop pixel features, pairwise CER/WER/Dice, LoC comparisons, damage counts, uncertainty and repetition markers and token-budget saturation. Missing and empty readings stay distinct. Pair metrics use NFC, joined line-end hyphens and collapsed whitespace; `validator_dice` uses the validator's unmodified word bags. Unsupported language models and zero denominators stay null, not zero damage; LoC is another fallible reader. Output is **noncanonical**: not an input to `quality collect`, and it changes neither validation nor admission. Keep the original `seen` files; selected results don't prove database completeness.

The GPU budget (`--gpu-timeout-secs`, four hours) is application runtime for the whole page, not a BOINC task limit; the old 30-minute default discarded nearly finished pages on slow GPUs. The contract accepts 60–28,800 s, `qwen stage` and page mode at most 14,400 (shorter budgets stay available for bounded experiments), separate from BOINC's report deadline and resource bounds. Timeouts are part of the job identity: never edit submitted inputs; stage a new identity to retry and keep the original evidence.

GPU workers (`usnm_qwen` and `usnm_surya` container workers, `usnm-qwen-app`) set `CUDA_CACHE_PATH` and `MESA_SHADER_CACHE_DIR` to `/var/tmp/usnm-gpu-cache-<uid>` (mode 0700), falling back to the temp directory and then the task's scratch or slot directory if that path is not a private directory of the worker's user. Native hosts keep compiled kernels between workunits; containers (read-only root, own `/tmp` tmpfs) for one.

**WU21128.** All three platforms used the full 1,304-token budget on one crop (AMD and Intel looping a word, Apple emitting 643 `[?]`). `candidates` flags token-budget exhaustion, duplicate lines, uncertainty-only and empty readings regardless of agreement, and records the longest identical-token run; no unflagged output is labelled accepted, and the source itself can repeat lines. The native request (`crates/usnm-qwen-app`) uses temperature 0, seed 42, `top_p=1` and 4 tokens per 1,000 crop pixels, with no repetition penalty, and versions 1 and 2 have no stop rule. A larger budget could prolong a loop. Do not lower the Dice floor to accept repetition, shared hallucinations or agreed `[?]`; accuracy needs independent image-grounded transcriptions stratified by language and legibility.

## Running a campaign

### Local smoke test without LoC or BOINC

```sh
# A quality unit from local files, then the unit, then the validator's check.
usnm-boinc quality local-unit --page page.jpg --alto loc.xml --texts texts.json --places places.txt \
  --function-words function-words.txt --dir u
usnm-boinc work --dir u
usnm-boinc quality check --files u/result.json u/confusions.json u/diag.txt
# The same computation over a directory of pages, without staging.
usnm-boinc quality estimate --dir pages --out out --places places.txt --function-words function-words.txt
# A qwen unit from a page and its ALTO (the crops are cut here); inside the image, work then reads it.
usnm-boinc qwen local-unit --image page.jpg --alto loc.xml --dir q --engine-llama sha256:... --engine-weights sha256:...
```

### Server campaign through handoff-job.sh and bridge-job.sh

A quality campaign lives under `$SHARE_DIR/quality/<QUALITY_CAMPAIGN>` and a Qwen campaign under `$SHARE_DIR/qwen/<QWEN_CAMPAIGN>` (names 1 to 41 characters of `[a-z0-9-]`) for both `boinc/images/server/bridge-job.sh` and the hand-off steps (`boinc/images/bridge/handoff-job.sh`, on the on-prem host since prod's Azure hand-off job was retired on 6 November 2026). UNVERIFIED against a live server. Prod's bridge steps have run on the on-prem host since 21 October 2026: run each `boinc/scripts/start-boinc-bridge.sh --env prod --step <step>` below as `boinc/scripts/onprem-step.sh --env prod --target bridge --step <step>` with the same `--var` and `--wait-mins` (required) arguments ([boinc-onprem.md](../server/onprem.md)).

1. **Export page texts (`handoff-job.sh`, `HANDOFF_STEP=texts-export`).** Runs `boinc/scripts/texts-export-onprem.sh` on an on-prem host with `curated` at `/srv/curated`; only `ocr-local` overlays and their ALTO come from `CURATED_URL` (logged as `curated_bytes`). It runs `usnm-boinc quality texts-export` for `--doc-id` pages or a `--sample` under `quality-samples/` in `HANDOFF_URL` and uploads `<doc_id>.json` (and `.ours.xml`) under `texts/`:

   ```sh
   boinc/scripts/texts-export-onprem.sh --settings /etc/usnm/texts-export.env \
     --usnm-boinc /usr/local/bin/usnm-boinc --american-stories-root /srv/curated --sample v1.jsonl
   ```

   `--settings` holds `HANDOFF_URL`, `CURATED_URL`, `COSMOS_ENDPOINT`, `REFERENCE_URL`, `OUT_URL` and the host's Arc identity endpoints; that identity needs read on curated's `ocr-local/` and the writer role on the hand-off container. Build `usnm-boinc` with `cargo build --release -p usnm-boinc --locked`.

2. **Stage quality units (`BRIDGE_STEP=quality-stage`).** When `HANDOFF_URL` is set, pulls `texts/` into `$SHARE_DIR/quality/<QUALITY_CAMPAIGN>/texts` and, for a relative `QUALITY_SAMPLE`, `quality-samples/` into `<campaign>/samples/`; writes `<campaign>/function-words` for `QUALITY_LANGS` (ISO 639-3, comma-separated), then runs `quality stage`. Variables: `QUALITY_PAGES` (`group:lang:doc_id:batch[+batch...],...`) or `QUALITY_SAMPLE` (default `<campaign>/sample.jsonl`, `QUALITY_GROUP` default `sample`), `QUALITY_READERS` (`loc,as,ours-tesseract`), `QUALITY_PLACES` (`<campaign>/places.txt`), `QUALITY_ENGINE_IMAGE` (`sha256:<worker-digest>`), `QUALITY_MAX` (100), `QUALITY_BUNDLE_SIZE` (`300`, max `500`; a 300–500 page bundle runs 10–15 minutes with per-page checkpointing). Scans come from `SCAN_ARCHIVE_URL` (`--scan-archive`) first, then `tile.loc.gov` (`--batch-cache`):

   ```sh
   boinc/scripts/start-boinc-bridge.sh --env prod --step quality-stage \
     --var QUALITY_CAMPAIGN=v1-wave5 \
     --var HANDOFF_URL=https://stusnmoffapzy.blob.core.windows.net/boinc-handoff \
     --var QUALITY_SAMPLE=v1-wave5.jsonl --var QUALITY_GROUP=v1-wave5 \
     --var QUALITY_ENGINE_IMAGE=sha256:<worker-digest> \
     --var QUALITY_LANGS=eng --var QUALITY_BUNDLE_SIZE=300 \
     --var QUALITY_MAX=5000 --wait-mins 45
   ```

3. **Stage Qwen units (`BRIDGE_STEP=qwen-stage`).** Cuts the crops from `$SHARE_DIR/quality/<QUALITY_CAMPAIGN>` into `$SHARE_DIR/qwen/<QWEN_CAMPAIGN>` with no LoC fetch:

   ```sh
   boinc/scripts/start-boinc-bridge.sh --env prod --step qwen-stage \
     --var QUALITY_CAMPAIGN=v1-probe --var QWEN_CAMPAIGN=v1-probe \
     --var QWEN_ENGINE_IMAGE=sha256:<qwen-digest> \
     --var QWEN_ENGINE_LLAMA=sha256:b0baccbe2e00b5d74e63f85f9f023c93d61d0f329475269e1e7002e87eb875ea \
     --var QWEN_ENGINE_WEIGHTS=sha256:969266d1c24656977e06a6efacae04deac6d5093c77227fe55ac28975035cddd \
     --var QWEN_MAX=20 --wait-mins 15
   ```

   A crop whose source text passes 8192 UTF-8 bytes is never truncated: the page gets the `too_large` terminal marker naming each oversized crop, with the candidate kept as `rejected-qwen.json` beside its `loc.xml`, `quality.json`, `page.jpg` and `sample.json`; no `qwen.json` is published, and other pages continue within `--max-pages`. Repeats keep that evidence, and the feed remembers rejected documents without counting them as submitted. Other schema errors fail closed.

   `qwen_submit.py` stages with a sibling `usnm-boinc-stage` when installed (`--stage-binary` to choose, `--qwen-stage-binary` on `quality-ship.sh`, which passes it to every `qwen_submit.py` call that admits pages: preflight, prepare and publish, and the held-page calls) and by default submits version 1 with `usnm-boinc` and versions 3 and 4 with the staging binary, since a pre-#1437 server image refuses them; `--submit-binary` (`--qwen-submit-binary` on `quality-ship.sh`) sets one for all ([One submit binary and one collector](#one-submit-binary-and-one-collector-1449)). `--transaction` always uses the staging binary and refuses `--submit-binary`. `--bundle-size` (1 to 32, default 1) sets pages per native unit ([Bundled native units](#bundled-native-units-1435)). Install only approved hash-bound artifacts, at an idle boundary under the normal project lock.

4. **Submit (`BRIDGE_STEP=quality-submit`, `qwen-submit`).** Two results per workunit (`QUALITY_MAX` 500, `QWEN_MAX` 20); invalidates `$PROJ/html/cache/f2/server_status.php_job_status` so `https://boinc.usnewsmap.com/server_status.php` shows the new queue (uncached: `?counts=1`):

   ```sh
   boinc/scripts/start-boinc-bridge.sh --env prod --step quality-submit \
     --var QUALITY_CAMPAIGN=v1-probe --var QUALITY_MAX=500 --wait-mins 15
   boinc/scripts/start-boinc-bridge.sh --env prod --step qwen-submit \
     --var QWEN_CAMPAIGN=v1-probe --var QWEN_MAX=20 --wait-mins 15
   ```

   A sample bundle over 256 crops, or any unit over 512 KiB of `qwen.json` or a 14,400 second limit, stops the step unless `QWEN_LARGE_UNITS=1` is set. Set it only once every app version that takes the target's batch is after 1.23. The container targets refuse such a unit either way.

   `QWEN_TARGET` (default `container`) picks the app, as `qwen submit --target` does. A native target's app version needs shared model files of several GiB. On the BOINC host, `onprem-step.sh --step qwen-submit` with such a target first runs the step `qwen-models` (`qwen submit --models-only`) without the step lock: it checksums the staged files, copies in any that are missing when the image has them, and writes their sizes, inodes, mtimes and ctimes to `models-checked.json` in the campaign root. Only then does it wait for the step lock, and the submission (`QWEN_MODELS_PRECHECKED=1`, `--models-prechecked`) compares those four values instead of reading the files. A file that differs, or has no record, is checksummed under the lock as before, and a missing or wrong one stops the submission before its first workunit. The check counts against `--wait-mins`. If it fails, or another campaign's check holds `usnm-boinc-models.lock` for longer than the lock wait (`--lock-wait-secs`, by default no wait), the step fails with nothing submitted and without taking the step lock; run it again once the other check has ended or the files are right. Only a server image from before the step still checks them under the step lock, after a warning. `--what-if` shows whether the check would run.

   The submission no longer walks the download tree to make it readable: a unit's inputs, the model files and any new directory are readable by everybody before their names appear there. A model file staged earlier that not everybody can read, or a closed directory above it, is opened up when it is used again. It still opens up `$PROJ/templates`.

5. **Validator summaries (`BRIDGE_STEP=quality-summary`, `qwen-summary`).** Read `<project>/quality/{seen,pairs.jsonl}` and `<project>/qwen/{seen,pairs.jsonl}` and write `<campaign>/summary.md`:

   ```sh
   boinc/scripts/start-boinc-bridge.sh --env prod --step quality-summary --var QUALITY_CAMPAIGN=v1-probe
   boinc/scripts/start-boinc-bridge.sh --env prod --step qwen-summary --var QWEN_CAMPAIGN=v1-probe
   ```

6. **Collect (`BRIDGE_STEP=quality-collect`).** Joins assimilated `usnm_quality` (`QUALITY_SPOOL`), optional `usnm_qwen` (`QWEN_CAMPAIGN`, `QWEN_SPOOL`) and optional `usnm_surya` crop (`SURYA_CAMPAIGN`, `SURYA_SPOOL`, #968) results into `<campaign>/out/{pages.parquet,crops.parquet,summary.md}`, with `qwen-coverage.json` beside them when the campaign has a Qwen root. With `QUALITY_CURATED_URL` it uploads the three there under `audit/quality/<QUALITY_CAMPAIGN>/` and writes the same files, with the coverage record, to `<campaign>/curated-out/` instead of `out/`:

   ```sh
   boinc/scripts/start-boinc-bridge.sh --env prod --step quality-collect \
     --var QUALITY_CAMPAIGN=v1-probe --var QUALITY_SPOOL=/project/usnmocr/results/0 \
     --var QWEN_CAMPAIGN=v1-probe --var QWEN_SPOOL=/project/usnmocr/results/0 --wait-mins 15
   ```

7. **Multi-shard campaigns (`boinc/scripts/boinc-quality-campaign.py`).** Splits large campaigns into shard archives for parallel Container Apps executions, reports progress and restores the bridge job. Azure server only (`"server": "azure"`); on-prem has no wave job:

   ```sh
   python3 boinc/scripts/boinc-quality-campaign.py prepare --campaign v1-wave6 --manifest sample.jsonl --out-dir /tmp/wave6 --count 10000 --shards 20
   python3 boinc/scripts/boinc-quality-campaign.py status --campaign v1-wave6 --shards 20
   python3 boinc/scripts/boinc-quality-campaign.py restore --env prod
   ```

### On-prem feeder (v1-wave10 on)

On-prem, quality units are fed from the feeder container's host with no Azure call and no LoC request (#962; the Azure wave runner was `boinc/scripts/quality_corpus_runner.py`). In the commands on this page, `<scans>`, `<second-scan-store>`, `<boinc-bulk>`, `<loc-bulk-ocr>` and `<alto-cache>` stand for storage paths. `<bulk-dataset>` is the name of the ZFS dataset mounted at `<boinc-bulk>`, not a path. The real names and paths are in the private operations repository, with the scripts that make the mounts and the host trust.

1. **Feeder** (`boinc/scripts/onprem/quality-feed/quality_feed.py`, `usnm-quality-feed.service`, in the batch container). `select` picks unstaged pages from the scan server's `/index/full.jsonl`, worst damage first. `run` reads each scan (checked against the index size and sha256), makes the worker's grey q75 `page.jpg`, writes an empty ALTO (the scan fetcher is the only LoC client), and takes LoC's text, American Stories and `ocr-local` from the read-only `/srv/curated` mount. Our reading of a page is the newest one that no file under `ocr-local/revoked/` withdraws, and only that reading's ALTO goes with it; a file there that can't be applied stops the run. A file that names `hosts` withholds every BOINC reading its other selectors match, because the feeder can't look a reading's host up. Holds in `quality.boinc_page_holds` are not read. It writes 500-page chunks (`--chunk-pages`, max 500) and waits while `MAX_PENDING` (8) are unshipped; a chunk becomes one bundle, or two past the 1 GiB `MAX_BUNDLE_SCAN`. Busy rounds recheck every 15 s, idle ones sleep `--every-secs`.
2. **Shipper** (`quality-ship.sh`, `usnm-quality-ship.timer`, 3 minutes after the last run, up to `MAX_CHUNKS` 30 `READY` chunks a run). Over the host trust it copies a chunk to the server's `/project/quality/<campaign>/incoming/`, runs `quality_receive.py` (files against `SHA256SUMS`, every scan present, so staging never falls back to tile.loc.gov), `usnm-boinc-step quality-stage` with `QUALITY_SCANS_DIR`, then `usnm-boinc quality submit` in the server container. Nothing ships while the server has more than 300 results unsent.
   - Staging holds its own host lock; later steps ignore a unit until its `quality.json` (written last) or `submitted` marker exists. Submit waits up to 30 minutes for the step lock, else exits 75 with the chunk still `READY`. For native Qwen, `qwen_submit.py --phase prepare` (admission, staging, and `qwen submit --models-only`, which checksums the shared model files) runs first with no step lock. The shipper keeps that command's stdin open, and when it closes the preparation stops waiting for the staging lock, or stops after the step it is in, so one whose shipper or ssh client died goes no further (a stage or model copy killed half-way would leave files a retry can't use, and a lost network connection counts only once the server's sshd notices it). Its chunk stays `READY`, and the next run stages what is missing. Only `--phase publish` (admission again, then `qwen submit --models-prechecked`, which accepts a staged model file that has not changed since `prepare` checksummed it, by the record described in step 4, and checksums any other) holds it, for create_work. Admission under the lock reads the queue counts, app versions, free space and the campaign's own units. It leaves out the pages those units were packed from, which `--phase prepare` has read. Reading them again grew with the campaign, and is the likely cause of long holds by a root of 33,000 pages: most of its publications from 24 to 26 Dec 2026 held the lock for 4 to 25 minutes (counted from the lock holds, not profiled). While every submitted unit has a row in the audit receipt (`audit.json`), it reads only the unsent units' jobs; when the two counts differ and there is something to send, it reads every unit, to compare them. It reserves disk space for the files its unsent units ship, on the share and, from the free bytes the shipper read just before, on the container host's thin pool. With nothing unsent it submits nothing, but still checks the units' markers. Right after each publish, for a chunk and for held pages, the shipper runs `--phase verify` with no step lock: it reads every submitted unit, checks the new ones against the database, adds them to `audit.json`, and checks that each page of the chunk has its outcome. It creates no work and needs no admission, so a full queue or disk doesn't stop it. Inside publish the same reads held the lock for 5 minutes or more on a root of 1,917 units. A chunk leaves the outbox only after its verify succeeds. Before each publish, for a chunk or for held pages, the shipper makes the file `.qwen-verify-<root>.<request version>`, which holds its campaign's name, in the outbox directory. Campaigns that ship to one root share that file and must share the outbox directory: a run locks each of its roots (`.qwen-root-<root>.lock`) before it looks at what the root owes and until it ends, and defers with exit 75 while another run has one. If a run stops before the verify, or the verify fails, the next run starts with the verify of that root, before any admission, so a full queue doesn't leave the units unaudited. The chunk then goes its usual way: its publish finds nothing unsent, and the verify after it checks the chunk's pages. That last check does wait for the chunk's admissions. If a verify fails, at the start of a run or after a chunk's publish, nothing more ships to that root in that run, chunks for other roots still go, and the run ends with an error. A subset shipment (`--qwen-subsets`) runs the owed verifies first too, and ships nothing if one fails. The file of a root that is no longer used has to be deleted by hand, after a check of its units; until then every run of the campaign that made the file, or of one that ships to that root, verifies it again. The file is removed when a verify succeeds and no unit of the root was unsent, or when the publish it was made for deferred. A verify counts a unit that is being submitted (its `submitting` marker) as unsent. An earlier run's publish can still be running on the server, or waiting there for the step lock, and may send an unsent unit after the verify has listed them. So after a publish that broke off, each run repeats the verify until the unsent units have gone out, also while the queue is full. One case remains: an earlier publish that is still waiting for the lock after the file is gone could send units that a later run staged and then deferred. They have no receipt until the root's next verify. Verifies can run at once, or beside a publication: each adds its rows under a lock of its own (`.audit.lock` in the root). Only `--inventory` (the feed's picker) also walks every Qwen root's jobs for the pages they hold: on 28 Nov 2026 that walk read about 30,000 jobs over the share in 9 minutes, and inside publish it made holds of up to 48 minutes for a single unit. `qwen_submit.py` passes `--models-prechecked` to the stage binary only, so a `--qwen-submit-binary` naming another one still checksums them under the lock. It skips the `quality-submit` bridge step (whose NFS walk held the lock up to 8 minutes): submit sets file modes and the export fixes owners. A chunk's native staging checks and stages its own pages only (`qwen stage --members`, with `--pack-whole-root` because a bundle may mix chunks and publishing submits the whole root), so under the staging lock it no longer reads every page its campaign ever staged. Its packing still reads every bundle's job there, so that part grows with the campaign. The admission in `--phase prepare` reads every staged job, with no step lock held. The next chunk is received while the current one stages, and that receive ends before the current submit takes the step lock. `--after-submit` keeps scans the next chunk also holds. Packing reads only the run's own pages and bundles (`bundle-<n>-<first page>`); a page already staged in none of them makes it read every bundle once.
   - **The bulk dataset that holds this tree runs with `sync=disabled`** (2 November 2026, maintainer-approved; a 200-page chunk dropped from 30–45 minutes to about 3, #529). Only this dataset changed. A storage-host crash can lose the last seconds of acknowledged writes; ZFS commits transaction groups in order, so what survives is a consistent earlier state. Nothing half-written is submitted: receive rechecks `SHA256SUMS`, staging rechecks earlier units against `quality.json` hashes and restages mismatches, `quality submit` checks every input before `create_work`, and a unit already `submitting` goes to the uncertain-submit check. Revert on the storage host with `zfs set sync=standard <bulk-dataset>`.
3. **Results** go to `usnm_quality` ([scripts/onprem/quality/README.md](../../../scripts/onprem/quality/README.md)); see [Result collection](#result-collection).

```sh
# On the feeder's host, once: the trust and the mounts, with the host trust script and the batch container script of the private operations repository.
<host trust script> --from <feeder-host> --to <server-host>
bash <batch container script> --mounts
# From a checkout: the code and units.
# --host and --ctid: the batch container's host and id. --server-host and --server-ct: the host
# that holds the BOINC server container, and its id. None has a built-in value.
boinc/scripts/onprem/quality-feed/quality-feed-install.sh --campaign v1-wave10 \
  --engine-image sha256:<worker digest> --host <batch-host> --ctid <batch-ct> \
  --scan-server http://<scanfetch-host>:<port> --server-host <onprem-host> --server-ct <onprem-ct>
# In the feeder container: the campaign's page list (the staged list: every doc_id in the share's
# quality/*/units/*/quality.json), then start.
quality_feed.py select --index index-full.jsonl --staged staged-docs.txt --curated /srv/curated \
  --count 500 --out /var/lib/usnm-quality-feed/v1-wave10/pages.jsonl
boinc/scripts/onprem/quality-feed/quality-feed-install.sh --campaign v1-wave10 \
  --engine-image sha256:<worker digest> --host <batch-host> --ctid <batch-ct> \
  --scan-server http://<scanfetch-host>:<port> --server-host <onprem-host> --server-ct <onprem-ct> \
  --enable
```

#### Retention of derived bundle copies

`usnm-boinc quality submit` copies each unit's `page.jpg` into the download tree as `<job id>_page_jpg`, so every bundle image is on the share twice: in `quality/<campaign>/units/bundle-*/` and in `download/`. A bundle image is a JPEG that staging re-encoded from up to 500 scans, often 200 to 800 MB. `file_deleter --preserve_wu_files` keeps the download copy after the workunit is done ([Scans are never deleted](../server/server-and-apps.md#scans-are-never-deleted)). On v1-wave10 this was most of the share's growth, about 55 to 70 GiB a day for each copy in November 2026.

Derived images may be deleted once nothing uses them (11 November 2026). The keep-every-scan rule covers original scans and files fetched from LoC or other hosts, not BOINC's own transcodes. `boinc/scripts/onprem/quality-feed/quality_retention.py` deletes the download copy of a finished bundle. `prune-units` in the same script then deletes the unit's own `page.jpg` once the unit is collected and `dims.json` holds its page sizes ([Unit copies](#unit-copies-1743)). Single-page units are left alone, since their `page.jpg` can be LoC's own JPEG. So are `<id>_loc_xml`, `<id>_texts_json`, `<id>_quality_json`, the places file, the models, `usnm_ocr`'s JP2 inputs (LoC's bytes) and every other app's inputs.

```sh
# In the server container: usnm_quality workunits assimilated, with every result over.
python3 -I quality_retention.py list --out /tmp/quality-retention-eligible.jsonl
# On the storage host, as the share's owner (uid 101000), not root. Dry run first.
setpriv --reuid 101000 --regid 101000 --clear-groups python3 -I quality_retention.py prune \
  --eligible eligible.jsonl --download <boinc-bulk>/download \
  --quality-root <boinc-bulk>/quality \
  --journal journal.jsonl --commit "$(git rev-parse HEAD)" [--delete --max-bytes N]
```

`prune` deletes a listed file only when all of these hold. Otherwise it leaves the file and journals the reason:

- the file is more than an hour old;
- its submitted bundle unit (the `submitted` marker names the workunit) has a `quality.json` with the same job id and pages, and a `page.jpg` of the same size;
- the two files are byte-for-byte the same (a full compare; `--skip-cmp` is allowed only without `--delete`), or are one inode.

With `--delete`, each unlink is journalled before and after, with the commit it ran from. `--max-files` and `--max-bytes` bound a batch, and a file that would pass `--max-bytes` ends it untouched. Run `list` again before each `prune`: `db_purge` drops workunit rows 30 days after their files are marked done, and a file without a row is never listed.

##### Unit copies (#1743)

`quality collect` needs a bundle page's image only for its width and height: the ALTO is scaled to them, and Surya-only crops are cut in those pixels. Stage writes them to `dims.json` beside `quality.json` when it packs a bundle: per page, in bundle order, the doc id, width, height and the sha256 of the page's slice of `page.jpg`, under the bundle's job id. Collect takes a bundle's sizes from `dims.json` whenever the unit has one, and reads `page.jpg` only for bundles without one. The collection key (`collect_cache.rs`, `key_for`) of a bundle with `dims.json` names `dims.json` in place of `page.jpg`, so deleting the image later leaves the key, the cached rows and the loader's frontier as they were. Units without `dims.json` keep `page.jpg` in their key.

Bundles packed before this change get the record from `usnm-boinc quality page-dims`, run in the server container like collect. It reads each page's slice once, checks it against the job's sha256 and takes the size from the JPEG header, without decoding. `--dry-run` writes nothing, `--check` also re-reads units that have a record and requires the same sizes, `--decode` also decodes each page fully and requires the header's size, and `--unit` (repeatable) and `--max-units` limit a run. Each record it writes changes that unit's collection key once, so the partial loader collects and loads the unit again (about two minutes each, [Result collection](#result-collection)). Write records in batches the loader can absorb.

```sh
podman exec usnm-boinc-server /project/ops/quality-results/usnm-boinc quality page-dims \
  --root /project/quality/v1-wave10 --max-units 200 [--dry-run]
```

`quality_retention.py prune-units` deletes `units/bundle-*/page.jpg` when all of these hold, and otherwise leaves it and counts the reason:

- the unit is a submitted bundle and its `page.jpg` is the size `quality.json` gives the page input;
- `dims.json` belongs to this job (version 1, the job id, each page's doc id and slice sha256 in order), and each page's JPEG header, read at its slice, gives the recorded size;
- the unit is fully collected: in the partial loader's state (`/project/ops/quality-results/scoped/<campaign>/` on the server, copied to `--results-root`), `inventory.json` has it `canonical-present` and `frontier.json` has loaded that fingerprint;
- that inventory was written more than two hours after `dims.json`, so the loaded fingerprint is one collect computed with the record in place;
- every page came from the on-prem feeder's hand-off (page source `handoff:scans/<doc_id>.jpg`) and its scan is in the scan index (`--scan-index`), and no page is LoC's own JPEG without a kept original. The feeder passes a small grey JPEG scan through unchanged, so that slice's sha256 is the one the index gives the scan, and such a page's original must be under `keep/` of a `--scan-root` at its indexed size. `buffer/` doesn't count (a choice from when the feeder evicted buffer scans; none is deleted now), and files fetched from LoC are kept. A page fetched from LoC directly, whose source is a URL, keeps its unit, since its bytes may be LoC's under a hash the index doesn't hold. Across the 3,195 v1-wave10 bundles on 11 November 2026, every page came from the hand-off and was in the index; 6,368 of 390,579 pages were passed through, and 513 bundles hold at least one of them without a kept original, so those bundles stay.

The image checks run after the collection checks, so a unit that isn't collected yet costs no image reads. Transcoded pages need no original-scan condition: they are derived data. A `page.jpg` with other hard links (a download copy an earlier version linked) frees nothing and counts zero bytes. `prune` still frees the download copy of a pruned unit, checking it against the size and sha256 in `quality.json` instead of the unit copy.

```sh
setpriv --reuid 101000 --regid 101000 --clear-groups python3 -I quality_retention.py prune-units \
  --quality-root <boinc-bulk>/quality --campaign v1-wave10 \
  --results-root /opt/usnm-quality-retention/run/results \
  --scan-index <scans>/index-full.jsonl --scan-root <scans> --scan-root <second-scan-store> \
  --journal journal.jsonl --commit "$(git rev-parse HEAD)" [--delete --max-units N --max-bytes N]
```

`quality-retention.sh --unit-campaign NAME` copies the campaign's `inventory.json` and `frontier.json` from the BOINC server container into `/opt/usnm-quality-retention/run/results/NAME/` (root's, world-readable), then runs `prune-units` after `prune`, bounded by `--unit-max-bytes` (400 GB by default). The installed timer passes `--unit-campaign v1-wave10`. It needs the collector from #1747 or later at `/project/ops/quality-results/usnm-boinc` (deployed 11 November 2026), because an older collector still reads the image. Add another campaign only once its units have `dims.json` and that collector collects them.

A pruned unit still collects. These no longer work from it and stop with an error that says the image was pruned: `quality submit` (a submitted unit is skipped anyway), `qwen stage` and `surya stage-crops` when they read `units/` because the root has no `pages/`, and `quality estimate` on a unit directory (both `surya stage-crops` and `estimate` check before anything else about the unit). Restaging a page for Surya or Qwen takes its single-page unit in `pages/` (or a fresh stage), not the bundle. `quality rescore` skips bundles and `quality rehat` reads only ALTO and texts, so neither is affected.

**Timer.** `usnm-quality-retention.timer` on the storage host runs `quality-retention.sh` every 6 hours: `list` in the BOINC server container over the host trust, then `prune --delete` as uid 101000 with `--max-bytes` 400 GB a run, at idle I/O priority. Root keeps the code and the list in `/opt/usnm-quality-retention` and writes nowhere uid 101000 can; the journal is `/var/lib/usnm-quality-retention/journal.jsonl`. `prune` leaves single-page units alone: their `page.jpg` can be LoC's own JPEG. Install from a checkout:

```sh
# Code is root's; uid 101000 owns only the journal directory.
install -d -m 0755 /opt/usnm-quality-retention
install -m 0644 boinc/scripts/onprem/quality-feed/quality_retention.py /opt/usnm-quality-retention/
install -m 0755 boinc/scripts/onprem/quality-feed/quality-retention.sh /opt/usnm-quality-retention/
git rev-parse HEAD > /opt/usnm-quality-retention/COMMIT
install -d -o 101000 -g 101000 -m 0750 /var/lib/usnm-quality-retention
install -m 0644 boinc/scripts/onprem/quality-feed/usnm-quality-retention.{service,timer} /etc/systemd/system/
# The unit reads the BOINC server's host and container id from this file; it has no built-in value.
printf 'SERVER_HOST=%s\nSERVER_CT=%s\n' <onprem-host> <onprem-ct> > /etc/usnm/quality-storage-host.env
systemctl daemon-reload && systemctl enable --now usnm-quality-retention.timer
```

#### Result collection

`usnm-quality-results.timer` on the preparation host runs `quality_results_partial.py` two minutes after each pass, with up to 15 s jitter. A pass waits up to 60 s by default (`--step-lock-wait-secs`, 1 to 300) for the server's bridge lock. Under the lock it collects **one submitted unit** (each native call has 150 s, the remote phase 240 s) into immutable `out/{pages.parquet,crops.parquet,summary.md}` plus `coverage.json` (`campaign_complete=false`) under `/project/ops/quality-results/scoped/<campaign>/<unit-key>/snapshots/<snapshot>/`, verifies checksums and job identity, and loads with certificate-authenticated `load.py results`. No pass loads more than one scope, and the host pass lock serializes collection, transfer and loading. One service run makes up to five passes (`--units-per-run`), because each unit's lock, transfer and load round costs about two minutes whatever its size. Each pass takes the bridge lock again, with a 5 s pause between passes so a waiting bridge step gets the lock first. No pass starts after the run has used 10 minutes (`--run-budget-secs`). A busy lock after the first pass ends the run quietly; any other failure still fails it. Guarantees: `<campaign>/out` is never replaced, rows are never deleted, a pending unit loads zero rows, and the cursor advances only after a verified load, so a failure in between repeats the same upserts. A busy bridge retries next tick; no producer is preempted. Collection never submits work or alters quorum, and a successful BOINC result isn't loaded until the loader succeeds. Judge coverage from cursor and load receipts, not timer frequency.

**Frontier.** `--completion-frontier` (on for the ordinary service) spends three of four collections on canonical-present units whose dependency fingerprint has no verified nonempty load and the fourth on a fair visit over all submitted units. Of the three, two go first to units never loaded, when there are any, and the third goes first to a unit loaded before at another fingerprint. Each group keeps its own cursor (`priority_*` for first loads, `reload_*` for reloads), so a unit that keeps failing is retried in turn with its own group only. A collector change, which dirties every unit at once, then delays no first load. `usnm-boinc quality collect --inventory-only --cache ...` computes the fingerprints in a separate scheduling namespace and fails closed past 10,000 QUALITY entries or on any inventory error; `--inventory-unit` rechecks the selected key after collection. The full inventory reads every unit over NFS and took more than 15 minutes for about 2,800 wave10 units (#1655), so it no longer runs inside a pass. The loading service runs with `--no-inline-inventory`, and `usnm-quality-inventory.{service,timer}` (`--refresh-inventory-only`, its own host lock, a due check every 10 minutes) does the refresh, so loading neither stops for it nor holds the host lock the 2-minute ticks queue on. Without that flag a loading run still refreshes inline. At most once an hour (`--inventory-refresh-secs`), before a pass, the driver runs it **without the step lock** under its own budget (`--inventory-budget-secs`, default and service setting 1 hour, at most 2; `INVENTORY_BUDGET_SECS` in `quality-results.env` overrides it) and writes `inventory.json` beside `frontier.json`. A failed or timed-out refresh is reported, the last inventory stays in use, and the next attempt waits for the interval. A pass chooses from that saved inventory, then re-inventories only the chosen unit under the lock. That fresh key replaces the saved entry, and the collection must match it. Units submitted after the last refresh wait for the next one. A pass with no saved inventory, or whose saved inventory names a unit that's no longer submitted, fails closed. The selected-unit inventory, collection and recheck share a 220 s budget inside the 240 s remote limit; each native call gets at most 150 s, keeping 20 s for teardown and writing progress. A collector failure or timeout records scheduling progress first, so one poison result can't pin the priority lane, and its fingerprint stays unacknowledged for a later retry. Inventory and recheck errors abort without advancing either lane. Cold digest warming can still time out; digests kept before the timeout survive the retry (see [Input digests by file identity](#input-digests-by-file-identity)). A native call that runs out of time (the 150 s limit or the 220 s budget's remainder) is not a failure: the remote exits 75 after its lock receipt with a `collection_out_of_time` line naming the unit and step, and the host journals `collection_deferred` and retries next tick. The host counts these per unit in `<state-dir>/<campaign>/out-of-time.json`, a verified load of the unit clears its count, and the third in a row for one unit (`--out-of-time-passes`) fails the run. A collector error still fails it. Every native call first journals `{"phase": "collector_call", "step": ..., "budget_seconds": ...}`, and the collection also writes that line, then the collector's output (what it had printed, on a timeout), to the snapshot's `collector.log`, so a timed-out call leaves a trace. These hints are not validation or completeness.

Operator notes:

- Install the matching collector before the driver; old binaries reject the inventory and cache flags, which blocks loading a stale snapshot. Without `--completion-frontier` the driver keeps its frozen-prefix cursor; don't use the flag for isolated prefix reconciliation. Host `after`/`through` fields stay compatible; frontier state is `scoped/<campaign>/frontier.json`. Never seed or rewrite acknowledgements (`frontier_ack`) by hand; a scheduling namespace change invalidates them, and the first opt-in re-verifies canonical-present units once. Zero-row visits stay pending or failed, not success.
- Whole-campaign collectors must not read these partial directories.
- Acceptance (not shown by offline tests): record installed driver/binary hashes, timer settings, lock admissions and busy exits, inventory and collection durations (with cold warming) and receipt/ack progress. Over at least two hours of ordinary arrivals with real competing producers, measured completion-to-load lag must stay bounded, pending or late-changed units must reach a new verified key, and unchanged jobs must leave the priority lane while fair visits continue. With a fence of N units, revisiting takes at most N+1 fair visits. About eight arriving jobs/hour needs at least 10.7 successful scopes/hour. Keep #962 open until then, and weaken no producer, budget, timer, quorum, floor or lock to pass. (A read-only inventory of 136 units took 10.093 s on 2026-10-28, inside the 120 s gate.)
- The installer records the preparation container in `/etc/usnm/quality-results.env` (`CTID`, which has no default) and enables collection once the loader DSN exists. The six-hour summary timer refreshes ranking views.

**Native Qwen join.** Enable `usnm-qwen-results.{service,timer}` on the preparation host: complete-snapshot `quality_results.py` with one `--native-campaign NAME[=COLLECTOR]` per root, joining batch-0 QUALITY outputs, `/project/qwen/<campaign>` and batch-8 readings in `/project/usnmocr/results/8`. Xiaomi-OCR-0 jobs (batch 108) read only `/project/usnmocr/results/108` (`--qwen-xiaomi-spool`) and every other job only `results/8`, so a page's reading never comes from the other reader (#1776). The partial collector checks that `results/108` is readable, as it does `results/8`; create it before the first run. A root sent to the CPU class uses `results/110` in place of `results/108` ([how](#xiaomi-ocr-0-on-the-cpu-mt_x08)). Set `NATIVE_QWEN_ARGS` (and if needed `ENGINE_IMAGE`) in `/etc/usnm/quality-results-qwen.env`, never in feeder settings. Collectors older than #1437 can't read version 3 or 4 jobs, so those roots name a newer one and `qwen-nonenglish-v1` keeps its own so its cached rows stay ([One submit binary and one collector](#one-submit-binary-and-one-collector-1449)). List a root only once it exists; a failing root doesn't stop the others and the service fails at the end naming it. Readings pending quorum join on a later pass. It waits up to 180 s for the bridge lock (`--step-lock-wait-secs 180`), holding nothing while it waits, and runs only collection under it, never transfer or loading. Exhausted admission is a failed run with no pull or load; real collection errors are not retried as contention. Collection is bounded to 20 minutes a root, the service to 100.

**Holding the bridge lock only to publish (#1817).** A collection reads every unit's inputs to key them and again to check nothing moved, and a cold or changed row cache adds the page-hat computation of every dirty unit, so one run could hold the lock for 17 minutes and the bridge's own steps (native OCR's `submit-remote`, `gold-onboard`, `gold-promote`) timed out at 300 s behind it. The lock is not needed to compute: a row part is named by the hashes of the inputs it was computed from, which are hashed again after the rows are computed, and a part whose inputs were rewritten meanwhile is never found by a later publication. What the lock keeps still is the publication itself: the end-of-run check that every unit's key and the reading inventory are as they were keyed, and the tables written from them. With `WARM_ARGS="--warm-without-lock"` (collector from #1817 on, since older ones reject the flag) each root runs in two steps:

1. **Warm, no lock.** Rounds of `usnm-boinc quality collect --warm-only` under `nice -n 15`, each computing dirty units for up to `--warm-round-secs` (600) and reporting `{"phase":"warm","progress":{"dirty":N,"deferred":bool,...}}` on stderr, repeated while units are deferred, for at most `--warm-budget-secs` (1,500) per root. It stores parts and publishes nothing; a unit rewritten while it was read is skipped and keyed again next round. A failing round fails the root before the lock is taken.
   Warming holds no host lock either: `--warm-lock` (`/run/usnm-quality-results-warm.lock`) keeps two runs of the service apart for the whole run, and the host lock (`/run/usnm-quality-results.lock`, shared with the partial loader) is taken only around each root's publication, so a cold cache's hours of warming don't stop the partial loader. The publication waits up to `--host-lock-wait-secs` (300) for a gap between the loader's runs, and a host lock still taken then defers that root like a held step lock.

2. **Publish, under the lock.** The same collection with `--out-dir`, now finding the parts cached. It starts no new dirty unit after `--locked-compute-secs` (20), and `timeout` ends it after `--locked-timeout-secs` (150) with KILL 30 s later, so the lock is held for at most about 3 minutes whatever the collector does. A run left with dirty units (inputs arrived since the warm) publishes and loads nothing and the service reports the root `deferred`, like a held lock; the next tick warms them without the lock. A warm round, locked collection or load that `timeout` ends at its limit (exit 124) also defers the root (`warm_out_of_time`, `collection_out_of_time`, `load_out_of_time`): parts already stored stay, and the load is idempotent. Each root's run of these is counted in `--state-dir` (`/var/lib/usnm-quality-feed/native-results/<root>.out-of-time.json`), a published root clears it, and the third in a row (`--out-of-time-runs`) fails the root. Exit 124 before the lock receipt, and any other exit, still fail it.

**Leaving an idle root unpublished.** With `--skip-unchanged-secs N`, a root is not published again when its warming computed no unit and its last loaded publication is less than N seconds old and was made from and loaded with the same things: the collector path, the input directories, the server host and container, the batch container and the engine image. The tables would hold the same rows, so the run takes neither the host lock nor the bridge lock for that root and prints `{"phase": "publication_skipped", ...}` and `"unchanged": true`. The record is `<root>.published.json` in `--state-dir`. Every run of the driver takes it away before it collects anything, with or without the flag or the warming, and it comes back only after a load, or after a warm that computed nothing if it is still young enough then and no other run took it meanwhile. So a run that caches rows and then fails or is deferred leaves no record, and the next run publishes. A run that cannot take the record away fails the root before it collects. With a `--state-dir`, a second driver run of the same root is deferred (`root_busy`, exit 75) while one is running. Past N seconds the root is published once whatever the warm found. This picks up a unit whose inputs went back to an earlier state: it finds its old part cached and is not counted as computed. The driver cannot see rows cached by a `--warm-only` run by hand, so remove the record after one. The flag needs `--warm-without-lock` and is refused with `--hold`; without it every run publishes.

The shell that takes the lock stays until the collector exits and prints `USNM_QUALITY_STEP_LOCK_ACQUIRED <time>` and `USNM_QUALITY_STEP_LOCK_RELEASED <time>`; the driver turns them into `{"phase": "step_lock_held", "seconds": N}` in the journal, so the longest hold is `journalctl -u usnm-qwen-results | grep step_lock_held`. The collector's own `{"phase":"collect","progress":{...}}` line gives seconds reading dependencies (`inventory_secs`), keying and computing (`units_secs`) and re-keying before publication (`verify_secs`). Changing the collector still makes every unit dirty ([One submit binary and one collector](#one-submit-binary-and-one-collector-1449)), but the warm now happens without the lock, so a root can be warmed on the new build first (`--warm-only` by hand, as root on the BOINC host) and named only when its next run is clean.

The partial loader (`usnm-quality-results`) takes the lock per unit, waits for it only as long as `--step-lock-wait-secs` allows (`flock -w`, 60 s by default), collects one unit with `--max-dirty-units 1` under a 240 s hard limit, and lets it go before the transfer and load, so it never held the lock for a whole campaign; since #1817 it prints the same acquire and release times, as `USNM_QUALITY_PARTIAL_STEP_LOCK_ACQUIRED` and `_RELEASED`, and the driver journals `step_lock_held`. A bundle unit's first collection in its scope used to hash its large staged files and build the rows of all its pages under the lock, which often passed the 150 s call limit. With `PARTIAL_WARM_ARGS="--warm-without-lock"` in `quality-results.env` (a collector that knows `--digest-cache`; the inventory service takes the same variable) each pass runs in two steps:

1. **Warm, no lock.** `--remote-warm` chooses the unit the pass will choose (the same cursor, saved inventory, progress and acknowledgement, writing none of them), journals `{"phase": "warm_selected", "unit": ...}` and runs that scope's collection with `--warm-only` under `nice -n 15` for at most 600 s (`WARM_SECONDS`). A warm that runs out of time journals `warm_deferred` and defers the pass without asking for the lock; it counts toward the unit's `--out-of-time-passes` like a locked one. A warm that fails journals `warm_failed` and the pass goes on, so the collector's error is reported where it was before.
2. **Collect, under the lock.** The pass as before. Its collection (the same call with `--out-dir`) finds the unit's part, so under the lock it only reads the jobs, checks the inputs' identities and writes the tables. If the pass chose another unit (an inventory refresh landed between the two), that unit is computed under the lock as before and the warmed part is kept for its visit.

Every collector call of the campaign then names one digest directory, `ops/quality-results/scoped/<campaign>/input-digests/` (`--digest-cache`): the full inventory, each scope's warm and locked collection, and the selected-unit inventory and recheck. Each scope's own `parts/` used to keep its own digests, so every new scope read the whole Qwen root again.

#### Input digests by file identity

Every input a key covers (staged files, canonical results and their failure markers, Qwen jobs, results, crop-state and page records, Surya results, and the collector itself) is hashed through one digest index, `index-v2.json` in `<cache>/input-digests/` or the directory `--digest-cache` names. Its entries are keyed by file identity alone: device, inode, size, and mtime and ctime to the nanosecond. A collection opens each input (on NFS an open revalidates the attributes, where a bare stat may answer from the attribute cache), reads its identity, and reads the file only when that identity is not in the index; any change of identity, a same-size rewrite with its mtime put back included, reads it again. A digest is kept only when the identity did not change while the file was read, the ctime has nanoseconds (other filesystems hash every time) and is at least 60 s old, so a rewrite in the same timestamp tick can't leave a stale digest behind. A collection writes what it added every 15 s and when it ends, merged with what other runs wrote meanwhile, so a warm that is killed resumes from there; two runs saving at once can lose one's additions, which are then hashed again, and an identity saved with two digests is dropped. Past 400,000 entries an index keeps only those its last run used. A corrupt index fails closed and is kept; delete it to start over. The `quality-input-digest-v1` receipts earlier collectors wrote beside it are still read (never written), so moving to this build does not hash the staged files again. The digests are the same as before, so a row key does not change with the index, only with the collector build as before.

A collection reads the Qwen and Surya results it joins only when it computes its first dirty unit. A locked publication after a complete warm computes none, so it reads no reading at all: it re-opens and checks each input's identity, re-reads the Qwen jobs (to know their dependencies) and the cached parts, and writes the tables. Before, it read every Qwen job, result and record of the root in full twice, once to key the readings and once to join them, and every unit's canonical result twice, to key it and to check it again before publication, so its time grew with the root. A warming round's `--max-compute-secs` now also stops it keying further units, so a round after a cold cache (the first run of a new build) stops at its budget instead of at its kill, and the next round goes on from the digests kept.

**Collector binary and row cache.** Deploy the collector at `/project/ops/quality-results/usnm-boinc` **before** these units (`QUALITY_COLLECTOR` or `--collector` for another path); do not replace the server's executable or restart the BOINC server container. Row parts are content-addressed (`collected-parts/`, partial scopes under `ops/quality-results/scoped/`), keyed on the collector, staged inputs, canonical outputs and Qwen jobs, so a late reading recomputes the affected rows and Surya changes invalidate all parts. Dependency changes during computation abort publication. `--max-dirty-units` (default 8) bounds recomputation: a pass with deferred units exits nonzero **before** publishing or loading, leaving the previous snapshot intact, so a cold cache takes several ticks. Corrupt parts, digest receipts or digest indexes fail closed and are kept. Every input's SHA-256 is kept in `collected-parts/input-digests/index-v2.json` (or the `--digest-cache` directory), reused while device, inode, size, nanosecond mtime and ctime are unchanged ([Input digests by file identity](#input-digests-by-file-identity)); this needs close-to-open coherence and nanosecond ctime (true of the production NFS mount), and other filesystems fall back to hashing. Measure pass duration after warming before claiming capacity for a larger campaign.

Before relying on digest reuse on a new filesystem, test on that mount (its version alone is not enough) nonzero nanosecond ctime, same-size rewrites with restored mtime, atomic replacement and fresh-open visibility; then verify cold progress, a full publication and load, clean-pass idempotence and late-reading invalidation **before restoring any paused results timer**.

### Counting a Qwen results spool (#1864)

The assimilator writes each `usnm_qwen` result into its batch directory under `results/` and nothing removes it: three files for a unit with a result (`<workunit>__file_readings.json`, `__file_result.json`, `__file_diag.txt`), or one empty `<workunit>_error` or `<workunit>_no_output_files` when BOINC gave the unit up. `boinc/scripts/spool_account.py` reads one batch directory against the campaign roots that stage its units. It reads only, needs only Python and runs on the BOINC host. Since #2008 the batch inventory looks spool files up by job name, so these files don't count toward `USNM_MAX_SPOOL_ENTRIES`.

Name every root whose units ran in the batch, each with the `pages.parquet` its collect last wrote. For a page-mode campaign that is the `ocr_outputs.jsonl` in the held root of its `qwen page-collect`. The count reads the coverage record, `qwen-coverage.json`, beside that table ([The Qwen coverage record](#the-qwen-coverage-record-2407)):

```
python3 boinc/scripts/spool_account.py --spool <project>/usnmocr/results/8 \
    --campaign <project>/qwen/<campaign>=<that campaign's collect --out-dir>/pages.parquet \
    --campaign ... \
    --recorded-path /project=<project>
```

`<project>` is the project directory as the host running the count has it. Collect runs in a container that has the same directory at `/project`, and its record holds the paths it saw there. `--recorded-path /project=<project>` says that the two are one directory, for the campaign root and the spool alike. Without it a record from the container names another root and is a blocker. Leave it out where collect ran under the same paths as the count. It can be given more than once, and the longest directory that holds a recorded path is used.

It prints one JSON line: the files, the units by kind (`with_result`, `gave_up`, `partial`, and `partial_without_give_up` with a sample of names), the files of no staged unit (`unstaged`), the entries that are not `usnm_qwen` spool files (`unrecognised`), and for each campaign its staged units, its files, its newest file and its `coverage`: the record read, when that collect listed the spool (`listed_at`), how many of the campaign's files the record covers (`covered`), and the files it does not cover, by reason with a sample of names (`not_listed`, `changed_since`, `unit_not_accounted`).

`blockers` lists every condition of the archive rule that the spool does not meet. The rule (set on #1864 on 2 Dec 2026) is that a batch's spool may be archived, never deleted, once collect accounts for every file in it, at least 30 days have passed since its last result, and no paused or held campaign still points at it. A blocker is an entry that is not a spool file, a file of no staged unit, a unit with some of its outputs and no give-up file, a newest file younger than 30 days, a campaign with files but no table, no usable coverage record or a file the record does not cover, or a root with a `HOLD` file.

"Collect accounts for a file" is read from the campaign's coverage record (#2407). A file is covered when all of these hold:

- The record is the one of the tables beside it: the SHA-256 of `pages.parquet` (or `ocr_outputs.jsonl`) and of each other table it names is the record's. A record beside other tables covers nothing.
- The record's `qwen_root` is the root given, and the unit's spool in the record is the directory counted, both after `--recorded-path`.
- The record lists the file with the size and modification time it has now. A file it does not list arrived after the listing (`not_listed`), and one with another size or time changed after it (`changed_since`).
- The record says the file's unit is accounted for (`unit_not_accounted` otherwise).

A campaign with files in the spool and no record, a record the count can't read, or a record of other tables or another root is a blocker, with the reason. The record replaces the earlier check that a table was written at least a day after the campaign's newest file, so `published_after_newest` is no longer reported. A unit staged under two of the roots given has to be covered by each root's record.

An empty `blockers` list does not make a spool ready to archive. Limits that remain:

- The count holds no lock. A collect or a new result between the count and a later step is not seen. The archive step lists the spool again under its own lock.
- `quality collect` writes a record only with `--out-dir`. A run with `--curated-url` alone writes none, and a campaign collected only that way stays blocked.
- No record exists for a campaign until a collector with the record has published for it.
- Collect reads a unit's three outputs only when all three are there. A unit with one or two of them and no give-up file is read as having no result (`partial_without_give_up`), and the record never accounts for it.

`usnm_quality` outputs are not counted here: they share batch 0 with `usnm_ocrb` files.

### Archiving a Qwen results spool (#2407)

`boinc/scripts/spool_archive.py` moves one batch directory's files into `--archive-dir`, never part of it. It is a dry run unless `--apply` is given, and `--apply` needs `--expect-files` with the file count of the dry run:

```
python3 boinc/scripts/spool_archive.py --spool <project>/usnmocr/results/8 \
    --campaign <project>/qwen/<campaign>=<that campaign's collect --out-dir>/pages.parquet \
    --campaign ... --recorded-path /project=<project> \
    --feed-campaign <name> [--feed-campaign ...] \
    --archive-dir <archive>/8 [--expect-files N --apply]
```

It runs the count above and is refused while `blockers` is not empty. On top of the count:

- Every campaign given needs its coverage record beside the table given, even a campaign with no file in this spool. A campaign without a table or without a usable record is refused.
- Only files a record covers are planned, with the size and modification time the record lists. A spool file no record covers, or one that changed since the listing, is a blocker. The intent file names the files as the records list them.
- A campaign the scheduled feed collects is refused, on a first run and on a resume. `quality_results.py` and `quality_results_partial.py` (`boinc/scripts/onprem/quality-feed/`) build the batch paths themselves and take no archive path, so they would read the emptied spool. The feed's list is on the host that runs them, where this tool can't read it, so the operator gives it: `--feed-campaign` once for each name in `CAMPAIGN`, `NATIVE_QWEN_ARGS` and `X08_QWEN_ARGS` of its `/etc/usnm/quality-results*.env` files, or `--no-feed-campaigns` when the feed's units are stopped and disabled. An unset variable means the default in the unit file. One of the two is required, and a path in place of a name is refused. A root given through a symlink counts under the name of the link too, and the intent keeps the path as given, so a resume checks it again.
- Before it reads the intent or the receipt, it takes an exclusive lock on `<archive-dir>/.lock` and holds it until the receipt is written. A second run while one holds the lock is refused and reads nothing. It also locks the spool directory itself, so two runs that archive one spool into two archive directories can't both go on. The count and the intent come from listings taken under both locks, and a plan with no file is refused. Only `--apply` creates the lock file. A dry run where it does not exist yet takes no lock and writes nothing, since an `--apply` run creates it before any other file.
- Each file is copied, read back and compared by SHA-256. Then, before the first removal, it syncs `files/`, the archive directory and each of its ancestors up to `/`, as `crates/usnm-boinc/src/qwen/retain.rs` does for retained evidence. A resume does the same before it removes anything more.
- Each file's size and time are read again right before its removal, and the spool is listed once more before the receipt.
- `files/` has to be a directory of its own, not a symlink. A `HOLD` file on a root of the plan is checked again before each removal and before the receipt.

A run stopped half way is resumed with the same arguments. The intent names the files, and a resume is refused while a root of the plan has a `HOLD` file.

What it cannot see, and the operator checks before `--apply`: that the BOINC database holds no unsent or in-progress workunit of the batch, and that every collect that reads the batch directory is stopped. Collect stays stopped until `<archive-dir>/receipt.json` exists, and is then pointed at `<archive-dir>/files`. The feed list given is taken as it is, so the operator also checks that it is the one the feed runs with. A campaign must not go back on the scheduled feed after its spool is archived. A campaign collected only with `--curated-url` has no record, so its spool cannot be archived yet.

### The Qwen coverage record (#2407)

A `collect` run that publishes to `--out-dir` for a campaign with a Qwen root writes `qwen-coverage.json` beside the tables (`crates/usnm-boinc/src/quality/qwen_coverage.rs`). Before the run reads any result, it lists the files of each staged Qwen unit in the spool it reads that unit from. A Xiaomi-model unit is listed from the Xiaomi spool, or not at all when none is configured. The listing takes sizes and modification times and opens no result. The record holds what the run saw and which of it the published tables account for.

- `schema` (1), `campaign`, `qwen_root` and `spools` (the directories, resolved).
- `listed_at` and `listed_at_unix`: when the listing began. The run read every result after that.
- `tables`: the SHA-256 of `pages.parquet` and of `crops.parquet` (for `qwen page-collect`, of `ocr_outputs.jsonl` and of `vlm_page_cost.jsonl`) as published with the record. The record is written after the tables. A record whose digests are not those of the tables beside it belongs to another publication and covers nothing.
- `units`: one entry for each staged unit with a file in its spool, with `workunit`, `spool` (an index into `spools`), `state`, `excluded`, `pages`, `pages_joined`, `accounted` and `files` (each with `name`, `bytes` and `mtime_ns`).
- `counts`: `staged` (every staged unit, with or without a file), `with_result`, `gave_up`, `partial`, `accounted` and `files`.

A unit's `state` is `result` when all three outputs are there, `gave_up` when a give-up file is there without all three outputs, and `partial` when one or two outputs are there with no give-up file.

`accounted` is true in three cases:

- A result whose every page has rows in this publication. Collect looks a page's Qwen readings up when it builds the page's rows. A row part reused from the cache is keyed on the same Qwen files.
- A result the exclusion list drops whole (`excluded`), which collect reads as no result.
- A unit BOINC gave up. `quality collect` writes no dead letter for a Qwen give-up, so the record is where the give-up is written down.

A result whose page has no rows yet is listed with `accounted` false. That is the case of a page whose quality unit is pending or failed, where collect publishes the tables and never looks the Qwen readings up. A `partial` unit is never accounted for.

A reader has to compare each spool file with the record. A file in no unit's `files`, or one whose size or modification time is not the record's, arrived or changed after the listing and is not covered. A file of a unit with `accounted` false is not covered either.

**With `--curated-url`.** The record holds local paths and is read on the host that holds the spool, so it is never uploaded. A run given both `--curated-url` and `--out-dir` uploads the tables first, then writes the same bytes and the record to `--out-dir`. A failed upload leaves no new record. An `--out-dir` that is the upload's own directory in a local store, or is inside it, is refused before anything is read or written, also when it is reached through a symlink. The bridge's `quality-collect` step does this in `<campaign>/curated-out/`.

**`qwen page-collect`** writes the same record into its held root on every run, after its row files. `campaign` is the name of the staging root's directory. A page-mode unit has one page or is a bundle of several. `accounted` is true in three cases:

- Every page of the unit is held from this unit's result: this run wrote each page's `ours.xml`, `blocks.json` and row. When two units hold the same page, it counts only for the one whose text stays held. A bundle with some pages held and others refused has `accounted` false, so its files block the archive.
- The canonical result did not finish, and this run wrote its cost row for every page of the unit. That needs `--seen`. Such a result can contain readings, those of the regions read before it stopped. This publication holds none of that text. It keeps only the cost rows, and the readings stay in the result's own files.
- A unit BOINC gave up.

A result that no agreeing pair judged and a refused page are listed with `accounted` false, since a later compare or a corrected staging copy can still make them collectable. A unit of the root that is not page-mode is counted in `staged` and gets no entry, so its files block the archive as `not_listed`.

What the record does not do:

- A `--curated-url` run without `--out-dir` writes none.
- The digests are those of the row files. The held `ours.xml` and `blocks.json` files are not in the record, so removing or editing them later does not make it invalid.
- `spool_account.py` reads it for its count ([Counting a Qwen results spool](#counting-a-qwen-results-spool-1864)), and `spool_archive.py` moves only the files it covers ([Archiving a Qwen results spool](#archiving-a-qwen-results-spool-2407)).

The listing adds one read of each Qwen job file and five `stat` calls for each staged unit to every publishing run. Its cost on a large campaign has not been measured.

### Sustained non-English Qwen crop feed

The **Temporal singleton is the only Qwen prepare/ship owner**; `usnm-qwen-feed.timer` and `usnm-qwen-ship.timer` stay disabled. Preparation and shipping are separate activities, so a preparation failure never holds READY work. A campaign-local ship lock and the project mutexes serialize consumers and publication. The ordinary quality feeder is unaffected.

Install the helpers from `boinc/scripts/onprem/quality-feed/` at the activity's idle boundary, never alongside a running old shipper:

- `qwen_shipment.py`, then `qwen_feed.py`, `quality-ship.sh`, `quality_receive.py` in `/opt/usnm-quality-feed/qwen-throughput/` (other campaigns' helpers untouched).
- `scan_quarantine.py` in the preparation container's `/opt/usnm-quality-feed/` **before** the matching `quality_feed.py` and `ocr_manifest.py`.
- `archive_alto.py` on the archive host at `/opt/usnm-quality-feed/`.
- `qwen_shipment.py`, then `qwen_submit.py` and `qwen_provenance.py` in the server container at `/project/ops/qwen-feed/`, **before** the matching `quality-ship.sh`.

`qwen_feed.py` and `qwen_submit.py` read their limits from `qwen_shipment.py` and stop with an `AttributeError` beside an older one, so each host gets the module before the scripts that use it.

`quality-ship.sh` passes `--pool-free-bytes` on every `qwen_submit.py` call that admits pages, for a whole chunk or for held pages (subset shipments don't use it). After each publish it calls `--phase verify`, which takes none of the admission flags. Install in this order:

1. The server host's forced-command gate, which is in the private operations repository. On `qwen_submit.py` it must allow `--pool-free-bytes` with values of more than 9 digits (a pool's free bytes usually take 11 to 13), and `--phase verify` with `--campaign`, `--prompt-version` and `--sample`.
2. Stop whatever starts the shipper (its timer or the Temporal worker), and let a run that is going end.
3. On the server, `qwen_shipment.py` and then `qwen_submit.py`.
4. On the feed host, `qwen_shipment.py`, then `qwen_feed.py` and `quality-ship.sh`.
5. Start the shipper again.

Never run an older shipper with the new `qwen_submit.py`: its `--phase publish` no longer audits, so that shipper would remove chunks that nothing has verified. An older gate or an older `qwen_submit.py` refuses the new arguments. Those runs then fail, and the chunks stay `READY` until both are updated; the next run sends nothing twice. To roll back, stop the shipper the same way, restore `quality-ship.sh` and `qwen_submit.py` together, and start it again.

`archive_alto.py` never runs as root. On the archive host it runs as a dedicated unprivileged system account, `usnm-alto` (shell `/bin/sh` so the forced command can run, password locked), which can write only to the ALTO cache (`<alto-cache>`) besides its own home directory, and reads the world-readable bulk archives in `<loc-bulk-ocr>`. The shipper's key is in that account's `~/.ssh/authorized_keys`, not root's, with `restrict` and the forced command `nice -n 19 ionice -c 3 python3 /opt/usnm-quality-feed/archive_alto.py --pages - --archives <loc-bulk-ocr> --out <alto-cache>`. The shipper's `ARCHIVE_HOST` SSH alias, `usnm-qwen-archive`, sets `User usnm-alto`. Check it with an empty request: `printf '' | ssh usnm-qwen-archive` must return the inventory JSON.

The pinned preparation venv suffices; no new packages or LoC clients. SSH destinations need verified host keys, never `StrictHostKeyChecking=no`. `/etc/usnm/qwen-feed.env` on the shipper: `CAMPAIGN` (a new campaign), `SERVER_HOST` and `SERVER_CT` (the host that holds the BOINC server container, and the container's id; neither has a built-in value), `ARCHIVE_HOST`, `SCAN_SERVER`, `ENGINE_IMAGE`, `QWEN_ENGINE_PLAN` (a reviewed `/project/.../plan.json` containing the pinned `engine`), `QWEN_MODELS` (the checksum-pinned shared-model directory, not another copy), `QWEN_MAX_READY` (default 1000 **fresh original replicas**, 500 untouched pairs; not the global unsent count). The feed keeps `--min-free-gb` (default 50 GB) free on the BOINC host's thin pool and share; the producer's outbox has its own floor, `--min-producer-free-gb` (default the same), for both preparing and shipping. Set it for a small outbox: the batch container's is smaller than the 50 GB floor, which kept the feed in `storage_backpressure` from at least 21 November 2026 (#2159). After installing, verify the singleton's real ordinary run and native audit.

Each tick skips documents already in Qwen roots and completed source chunks, picks non-English **available** scans by descending page damage from `quality.page_summary` (`select --damage-dsn-file`), and prepares at most 100 pages. Original ALTO is extracted from the retained bulk archives into `<alto-cache>` (read-only `/srv/locstats` in the preparation container), each XML with a SHA256 receipt naming archive, member and signature, carried in the checksummed source chunks; cached XML and provenance are re-verified on later ticks. Missing ALTO is deferred a day, never synthesised. Extraction yields after 30 minutes per tick (finishing at least one archive); unvisited pages return as `pending` and stay eligible.

#### Held-page GPU campaigns (`held-worst-first-v1`, 26 Nov 2026)

Two listed Xiaomi-OCR-0 campaigns read held pages: `x08-eng-held-worst-first-v1` (English, `--qwen-allow-english`) and `x08-fra-held-worst-first-v1` (French), each its own root, collected by `usnm-qwen-results-x08` (`--hold`; stored only, never in search until its test and #1915 pass).

- **Selection.** Every page in any controller plan's `archived_held` on the controller host (a held scope's settled, archived result), in the language by `quality.page_summary.lang` (MARC `fre` is French), ranked by `damage_rate` descending. Pages held but not yet archived (`held_since`) are left out. The lists are `/etc/usnm/held-worst-first-v1-<lang>-pages.txt` on the producer, each with a `.definition.json` beside it (source, filter, score, date, the controller commit and the list's sha256), and a 25-page canary list (`...-canary25.txt`, the list's first 25) the campaigns start with.
- **Where the tag and selection live.** The tag is in the campaign and root name. The held collector records the campaign in its output directory and `summary.md`, not on each Parquet row, so a row is traced to its selection only through the directory it sits in. The selection itself is the list file and its `.definition.json` (with the list's sha256) on the producer. Any export or copy of these results must carry the campaign name and that definition file, sha256 included, with it. Switching tags uses separate roots: when #2139 lands, new units go to new `held-only-v1` roots, and the `held-worst-first-v1` roots and their results keep their tag. A root never mixes the two.
- **No LoC requests.** Listed held pages are already on disk: the feed reads scans from the scan server and ALTO from the retained archives, never from LoC. Only the scan fetcher fetches from LoC, through the #962 global pacer.

#### Undecodable source scans

A scan must match its indexed bytes and SHA256 before decoding (batch JP2s are also MD5-checked against LoC's bag manifest). That proves the scan server returned what was fetched, not that LoC's file is whole, so a re-fetch can return the same broken bytes. Preparation logs the feeder's stdout even on failure; READY counts are pages written.

**Decoder quarantine** (`--quarantine-decode`, used by Qwen and the CPU `usnm-quality-follow.service`): three known Pillow decode failures (unidentified, truncated, broken stream, with the codec present) on one `(doc_id, batch, batch_version, bytes, sha256)` quarantine that fingerprint as `manual_review`; it is excluded and never re-fetched, while a changed fingerprint is eligible again and a successful preparation resets earlier failures. Network, codec, format and index errors stay retryable. A buffer scan answering 404 (an OCR worker read and deleted it) is skipped as retryable; a missing keep scan is a failure.

**Truncated JP2s.** A header-only check finds a box or tile-part claiming bytes past end of file, or no EOC marker. Such a scan is never decoded or retried and is not a decoder failure: with `--quarantine-decode` it is recorded at once as `source_truncated` (a changed fingerprint is eligible again); without it (`usnm-quality-feed.service`) it goes to `skipped.txt` as `source_truncated: <reason>`. Logs: `source-truncated scans found` per chunk, `source-truncated scans in campaign` with counts per `<batch>_verNN`. A JP2 that reaches EOC but is otherwise malformed still goes to the decoder and the three-failure rule. Existing `manual_review` records are left unchanged. The same check (`usnm_ocr_contract::jp2`, vectors in [`fixtures/jp2-truncation-vectors.json`](../../../fixtures/README.md), #1457) keeps such scans out of all OCR, and the page keeps LoC's text:

- `usnm-ocr-worker prefetch` lists it in `<out>/source-truncated.jsonl` instead of writing it and never asks LoC for that batch version again.
- The on-prem node worker dead-letters it as `permanent` (`source_truncated: LoC's JP2 is cut short: <reason>`).
- The BOINC worker (`usnm_ocr`) fails that page before its engine runs; a bundle's other pages still run.
- The queue-fed controller with `--skip-truncated-scans` dead-letters it before pushing ([A page whose JP2 LoC holds cut short](../server/batch-scheduler.md#a-page-whose-jp2-loc-holds-cut-short-1457)).

State is in `/var/lib/usnm-quality-feed/<campaign>/decode-quarantine.sqlite3`. Inspect read-only (`<batch-ct>` is the batch container's ID):

```sh
pct exec <batch-ct> -- /opt/usnm-quality-feed/venv/bin/python -c \
  'import json,sys; from pathlib import Path; sys.path.insert(0,"/opt/usnm-quality-feed"); from scan_quarantine import quarantined; print(json.dumps([{k:v for k,v in r.items() if k != "manifest_body"} for r in quarantined(Path("/var/lib/usnm-quality-feed/qwen-nonenglish-v1"))], indent=2))'
```

The manifest builder reads `QWEN_QUARANTINE_ROOT` (default `/var/lib/usnm-quality-feed`, an error if missing) and excludes quarantined documents from new non-English acquisition, serialising with quarantine writers through `.decode-quarantine.lock`; keep that file in place while either service runs. A failed PUT releases the lock and is an error. Already queued manifests and independent OCR acquisition are not rewritten or blocked; recovery needs a separately reviewed plan.

**Install and rollback.** At an idle boundary install the quarantine helper and manifest builder first, then `quality_feed.py`, then the CPU follower with matching `qwen_source.py` and `qwen_feed.py`, restarting the follower at a safe boundary and keeping its outbox and state. On rollback keep quarantine state, READY chunks and queued work, and restore the old follower unit before an older feeder (which can't parse `--quarantine-decode` and would retry bad scans again). Keep the new `scan_quarantine.py`: an older one rejects `source_truncated` records and stops the feeders with an error. Restoring the old manifest builder needs that producer paused at an idle boundary and a reviewed recovery plan. An old Qwen controller ignores quarantine.

**Language budget.** Pages are reserved before preparation; a reserved failed fingerprint retries without spending another page. A reserved page later found `source_truncated` is refunded at the next tick (`<name>_budget_refund` in `<name>-budget.json`) if its current scan has that exact quarantine record and it isn't in `done.txt` or `skipped.txt`. A page whose scan LoC replaced stays spent. A fingerprint change after quarantine, or a failure before a retry record persists or between decoding and READY, can still need budget review.

#### Native admission and shipping

The shipper stages native 8B work (12 crops a page, shared models, quorum two, distinct hosts) **before** freeing source inputs. It refuses uncertain submissions, documents duplicated across campaigns, changed hashes, wrong routing or quorum, going past the fresh-replica target (including a per-chunk reservation), or more than `--max-unresolved` unresolved native workunits, running ones included (default 2000, at most 10,000; retries counted separately). A fresh pair is batch 8, quorum and target two, exactly two unsent, unassigned, unvalidated results; retries and other apps never count as fresh. The ordinary non-Qwen shipper's global unsent ceiling is unchanged.

Before transfer it runs the read-only admission helper with `--preflight` and reserves the whole chunk. Under capacity pressure it logs JSON `status=deferred` (phase, reason, counts, limits, audit SHA256) and exits 75, a normal deferral that transfers nothing; admission is checked again under the project mutex before publication. A deferral rewrites no audit. Uncertain `submitting` markers are hard errors (never delete `submitting` to replay work), and changed audited job bytes need explicit reconciliation, never automatic replay. Storage floors: 50 GiB on project, bulk and thin pool, plus 64 MiB per candidate page on the least-free of the project root, `quality/` and `usnmocr/download/`, so a separate bulk mount or NFS quota can't hide behind local free space. The shipper and the server both keep `--min-free-gb` instead when that is above 50. The server can't read the thin pool, so the shipper reads it on the host before each admission and passes its free bytes (`--pool-free-bytes`); admission uses the lower of the pool and the filesystems, and a deferral logs both (`pool_free_bytes`, `free_bytes`). Preparation uses the same reservation to bound its selection. Up to three unshipped chunks are buffered. Native audits stay in `audit.json`, bound to job SHA256.

#### Transactional subset shipment (#1466, opt-in)

`quality-ship.sh --qwen-subsets` (from the Temporal activity, **only after the matching helpers and binary are installed**) ships part of a parent chunk instead of reserving it whole: the oldest parent's remaining sources in sample order, up to the headroom. The default limits are unchanged (1,000 fresh replicas, 2,000 unresolved units, three READY parents, 50 GiB floors, 64 MiB a source). `--min-producer-free-gb`, this host's own floor, works only with `--qwen-subsets`; a whole-chunk run refuses it. A run that finds another one on its campaign or root prints a receipt with `status` `uncertain` and `phase` `ship_mutex`, and exits 75. See [Deeper queues](#deeper-queues) for the most they can be set to.

What it guarantees:

- An immutable manifest, written before transfer, fixes the members (`doc_id,batch,batch_version,bytes,sha256`), input hashes and staging recipe, including the engine/model plan, staging-binary checksum and places bytes (`--recipe-inputs`). Retries reuse it, and the server rechecks the pins before staging, including after a storage deferral; any change to parent bytes, membership, recipe or provenance fails closed.
- `qwen stage`, `qwen submit` and `quality submit` take `--members FILE` (ordered JSON array of doc IDs) and never drain unrelated units. Each transfer uses a unique upload directory that the server verifies and adopts atomically under the host bridge mutex, never overwriting inputs another invocation may use. Every retained native job in the root, selected or not, must use the requested version. The archive receipt must bind both original and prepared ALTO; do not rewrite the receipt. Staged jobs without these bindings are not adopted and, like a quality-stage crash before bindings persist, need explicit reconciliation. LoC provenance is frozen at `quality/<campaign>/texts/<doc_id>.loc-provenance.json` and source bindings at `quality/<campaign>/shipment-quality/<doc_id>.json`.
- Capacity and the container host's thin pool (bounded `lvs`, 64 MiB a page above 50 GiB) are checked under the container mutex, held through publication; `phase=locked_thin_pool` defers.
- An interrupted publication is reconciled against BOINC by workunit identity; missing, duplicate or conflicting history keeps the journal and parent and never clears `submitting`.
- Parent and copies stay until a complete disjoint set of members is acknowledged by native and quality publication; retirement then moves the parent to `retired-parent` and deletes it (`cleaned.json`). A new directory reusing a retired name is kept and rejected; legacy retirement records without incarnation evidence need reconciliation. A parent with a transaction journal is refused by the legacy whole-chunk path, so rollback must drain or reconcile it, not bypass the journal.

Receipts: journals at `<outbox>/.qwen-transactions/<campaign>/<chunk>/`, server evidence at `/project/qwen-shipments/<native-campaign>/<transaction-id>/`. `shipment_invocation` reports `publication_attempted`, `native_acknowledged` and `quality_acknowledged`. **Exit 75 is not a zero-publication receipt**: native success then quality failure is `status=partial`, and `publication_attempted=null` means unknown. Monitor receipts, not exit status. Anything the tool can't reconcile automatically (legacy chunks without provenance, older recipes, crossing bundles) needs an explicit operator reconciliation.

Before enabling (offline tests don't cover these):

- Install reviewed `qwen_shipment.py` beside `qwen_feed.py` and `qwen_submit.py`, the matching `quality-ship.sh`, and a hash-verified `usnm-boinc-stage` with the `--members` options; every transaction Rust command uses it, not an older server-image `quality submit`.
- At an idle boundary confirm writable transaction storage, canonical `places.txt` (or its `v1-wave9` source), guarded app versions, shared pinned models, no conflicting legacy partials, unbound receipts or retirement ownership records, and that each archive receipt satisfies the downstream cohort binder. Keep both feed/ship timers disabled.
- Verify host Python, `pct exec` pipe forwarding, `flock` and the thin pool under the real mutex (the Linux CI rehearsal is not a production proof).
- Run one bounded transaction and check identities, quorum, one-result-per-host, receipts after an interrupted response and all floors; review mutex duration and retirement before expanding.

Ramp from 200 fresh replicas to 1000 only after measured runs show new app-6/batch-8 original jobs, zero uncertain submissions, immutable inputs, phase/rate receipts and post-cleanup floors; 2000 replicas is still 1000 pairs and must fit the unresolved ceiling with existing jobs. Go past 1000 the same way, in steps. The indexed scan ceiling (262,920 pages) is not a count of eligible pages. Report a zero-job hour as zero.

#### Deeper queues

The ready target was first capped at 1,000 results for subset shipments, as the end of that measured ramp. Nothing in the submit step needs so low a cap, but the feeder's slots do limit what hosts can see (below). `qwen_shipment.py` now sets the most a subset feed can ask for: 20,000 ready results and 10,000 unresolved units, which are the same 10,000 pairs. Whole-chunk shipping has no fixed most for the ready target, and the same 10,000 for unresolved units.

- **Set both limits.** Each fresh pair is one unresolved unit, and running units count too. With the default of 2,000 units no feed gets past 4,000 ready results. For a target of 10,000 results, set `QWEN_MAX_READY=10000` and add `--max-unresolved N` to both `QWEN_FEED_ARGS` and `QWEN_SHIP_ARGS`, with N at least 5,000 plus the units that are usually running.
- **A shipment stays the same size.** A chunk holds at most 490 pages, and a subset at most 500. A deep target fills over many runs, so the step lock is held for one shipment at a time.
- **The disk floor is checked for each shipment.** A shipment waits if it would leave less than the floor after its reservation of 64 MiB a page. One of 490 pages reserves about 31 GiB. Before the transfer, that is checked on the share and on the container host's thin pool. The share is checked again under the step lock. A subset shipment also reads the pool again while it holds that lock. A whole chunk reads it before native staging and again after it, just before it asks for the lock. Admission under the lock counts that last reading with the share. That admission reserves the size of every file the unsent units ship when that is more, as bundles can be larger than 64 MiB a page. The run can wait 15 minutes, or until its step window ends, so it does not see a pool that shrinks during that wait or the publication. If the pool is short at either read or in that admission, nothing is published, the chunk stays `READY` and the run exits 75. The pass that publishes held pages reads the pool at the same points, and its admission reserves room for all the unsent units it would publish. The floor does not reserve room for returned results, so watch free space while the queue grows.
- **Two copies into `download/` are not reserved.** Free space can end below the floor by their size. The first preparation after a model change copies the new shared model files, several GiB, so check before such a change that there is room for them. A whole chunk's quality bundle is submitted right after its native units, and no check counts its files.
- **The feeder shows a deep queue a part at a time.** Its 4,096 slots are shared by weight, which gives this app about 2,730 for all its batches together, and a host sees only the jobs in the slots at that moment. `--purge_stale 5` replaces each job that has waited there five minutes with the next ones in the queue. If few jobs are being sent, a queue of 10,000 results takes about 20 minutes to be shown once, and one of 20,000 about 40. A new job can wait that long for its first turn, because the feeder finishes its current read of the queue before it reads again.
- **A target above about 2,730 can leave some hosts idle.** Results are served by priority, then oldest job first, so 10,000 batch 9 results can fill every slot while batch 8 jobs wait behind them. `nvidia_vulkan_6gb_8b` takes only batch 8, so those cards find work only in the minutes when batch 8 has its turn, and a client that got none waits longer before each new request. The same goes for any class that takes one batch, and for a second replica that only a host other than the first may take. Admission can't see this: its `fresh_pairs` still reports a healthy batch 8 queue.
- **Before going past that, check the share.** Add up the targets of every feed of this app, and compare `ready` in the feed's `inventory` line (this app's unsent results in all batches) with its slots. If classes that take one batch are in use, keep the total within the share or re-size the share first ([Feeder visibility](app-release.md#feeder-visibility)). Otherwise raise the target in steps and check that those hosts still get work.

#### Manifest timer

`usnm-qwen-manifest.timer` (preparation container, from `boinc/scripts/onprem/ocr-feed/`) runs `build-quality --non-english` ten minutes after each run, using `SCAN_SERVER` from `/etc/usnm/quality-build.env`, the certificate-authenticated DSN and state in `/var/lib/usnm-ocr-manifest/qwen-nonenglish`; its service lock prevents concurrent runs. When upgrading, let the old feed's inline manifest finish first so two versions never write the checkpoint at once, verify one pass, then enable the timer independently of `usnm-qwen-feed.timer`. It requests missing non-English scans by descending damage with their real language, excluding retained or requested pages; consumed fetch-history entries are re-requested as keep pages, buffer-only `.done` markers are untouched, and confirmed keep scans are cached a day. Only the scan fetcher downloads, under its budget; user OCR keeps priority.

`waiting_for_crop_sources` is **not corpus completion**: deferred archives, inaccessible scans, failed validation and storage backpressure remain. Outputs still need the `quality-collect` join (`QWEN_SPOOL` = native batch-8 results) and archival before any input cleanup.

### Held-only quality pass (#2139)

The quality pass is fetch-bound: `build-quality` leaves out every page already in the scan server's index, so each page it queues needs a LoC fetch, and when LoC pushes back (#2131) `usnm_quality` runs dry while hundreds of thousands of scans sit on disk. `build-quality --held-only` takes the same ranking (`QUALITY_SQL`: pages with no image features and no staging record, worst first, whole issues, round-robin over title and decade) but only pages whose scans are already on the scan server: in its index and still in the keep or buffer set. The fetcher reports them `already_there`, so it makes no LoC request.

- **Tag.** Held pages aren't a random slice of the corpus (earlier waves chose them), so the selection is recorded at every step as `held-only-v1`: the manifest is named `queue-quality-held-<stamp>` and carries the Parquet key `usnm.selection` (`usnm_ocr_contract::prefetch::SELECTION_KEY`; optional, the fetcher ignores it, the columns and `usnm.format` are unchanged); each page line in the pages file carries `"selection": "held-only-v1"`; the pages are staged under the campaign `held-only-v1`; and `quality collect --selection held-only-v1` writes the tag into `pages.parquet`'s and `crops.parquet`'s Parquet metadata and the campaign's `summary.md`. A corpus-level estimate must keep these pages apart or reweight them.
- **Stored only.** The campaign's rows are measurements in `usnm_quality`. Nothing from it enters search until its test and #1915 pass.
- **Pacing.** Its own state (`/var/lib/usnm-ocr-manifest/held-only`) and timer (`usnm-quality-held-build.timer`, hourly), so it never takes the fetch pass's or OCR's turn. It writes no new manifest while fewer than 90% of the last one's pages have a staging record in `usnm_quality` (for up to 2 days); the shipper still holds at 300 `usnm_quality` unsent (`--max-unsent`), which is the target. `HELD_STRATA` (1) and `HELD_MAX_PAGES` (500) in `/etc/usnm/quality-build.env` set its size.
- **Overlap with the follower.** `quality_feed.py follow` stages every indexed page no campaign has staged, in fetch order. Pages it reaches are staged before this pass ranks them (the ranking leaves out staged pages), but `run` doesn't check `usnm_quality`, so don't run both on the same pages at once: run held-only where the follower is stopped, or check `held-only-pages.jsonl` against `quality.staging` before each `run`.

On prod (the batch container; the server steps as in [On-prem feeder](#on-prem-feeder-v1-wave10-on)):

```sh
# 1. The manifest builder and its units (from a checkout).
install -m 644 boinc/scripts/onprem/ocr-feed/ocr_manifest.py /opt/usnm-quality-feed/
install -m 644 boinc/scripts/onprem/ocr-feed/usnm-quality-held-build.{service,timer} /etc/systemd/system/
systemctl daemon-reload
# 2. A dry run, then the first manifest.
/opt/usnm-quality-feed/venv/bin/python /opt/usnm-quality-feed/ocr_manifest.py build-quality --held-only \
  --state /var/lib/usnm-ocr-manifest/held-only --dsn "$(cat /etc/usnm/quality-db/dsn)" \
  --max-pages 500 --scan-server "$SCAN_SERVER" --what-if
systemctl enable --now usnm-quality-held-build.timer
# 3. Stage the tagged pages as the campaign held-only-v1 (repeat after each manifest; done.txt
#    makes it resume).
/opt/usnm-quality-feed/venv/bin/python /opt/usnm-quality-feed/quality_feed.py run --campaign held-only-v1 \
  --pages /var/lib/usnm-ocr-manifest/held-only/held-only-pages.jsonl --curated /srv/curated \
  --scan-server "$SCAN_SERVER" --outbox /var/lib/usnm-quality-feed/outbox \
  --state /var/lib/usnm-quality-feed --max-pending 4 --once
# 4. Ship with a second quality-ship instance whose CAMPAIGN is held-only-v1 (same ENGINE_IMAGE,
#    --max-unsent 300), and collect with `quality collect --campaign held-only-v1
#    --selection held-only-v1 ...` beside the other campaigns' collections.
```

### Full-resolution crops (`crop_res`, #968 A/B, 26 Nov 2026)

Every crop recipe cut its crops from the staged `page.jpg`, and `quality_feed.py page_jpeg` decodes a JP2 over 4,000 px at half size. The #968 A/B read all 1,259 crops of its nine Latin sets with Xiaomi-OCR-0 (request version 5) at both sizes through the BOINC app: pooled CER 7.11% at half resolution and 4.52% at full (−2.60 points, 95% CI −3.13 to −2.11), every set better. The app doesn't resize crops; its limit is about 4,096 image tokens (about 4.2 Mpx). Science's rule: a model's campaigns go full resolution when pooled CER improves by 0.5 points or more. Xiaomi-OCR-0 passed. Qwen 8B's result is on #968.

- **Staging.** `qwen_feed.py --full-res` passes `--full-res` to `quality_feed.py run`, which decodes JP2s at full size (grey, quality 75, as before). The default is unchanged. A page is about 4× the bytes. `qwen stage` already caps a bundle by `MAX_SCAN` (128 MiB) and marks a page that won't fit alone `too_large`, so full-resolution bundles hold fewer pages. Keep `--reserve-mib` at least 64.
- **The root records its resolution.** `quality-ship.sh --qwen-crop-res full` passes `--crop-res full` through `qwen_submit.py` to `qwen stage`, which records it in the root's `crop-res` file. The first run into a fresh root claims it, like `crop-rule`, and a root never mixes the two. A root without the file is a `half` root: every root staged before this change. Set both `--full-res` on the feed and `--qwen-crop-res full` on the ship, or neither.
- **Where the tag lands.**
  - **Crop readings:** `quality collect` writes the root's resolution into `pages.parquet` and `crops.parquet` as the Parquet metadata `usnm.crop_res` and into `summary.md` ("VLM crop resolution"). The per-crop readings live in `crops.parquet`, which isn't loaded into the database. So the collected tables and the roots themselves are the record of which readings are which.
  - **Database:** `load.py results` loads `pages.parquet` into `quality.reader_scores` and copies `usnm.crop_res` onto the VLM readers' page-level rows (`reader_scores.crop_res`); other readers' rows read `half`, which means nothing for them.
  - **Follow-up:** loading per-crop readings with their resolution into the database would need a crop-level table loaded from both collection paths (`quality_results.py` and `quality_results_partial.py`). Nothing reads crop readings from the database yet.
- **The crop rule.** `quality-ship.sh --qwen-crop-rule block-share-60` passes `--crop-rule` to `qwen stage` the same way (#2164). Both flags need a stage binary from this change on, and the server host's forced-command gate must allow `--crop-rule`, `--crop-res` and `--reread-half` on `qwen_submit.py` (the gate is in the private operations repository). `--pool-free-bytes`, which the shipper passes without being asked, needs the same ([install order](#sustained-non-english-qwen-crop-feed)).
- **Page mode** (`qwen stage --page-mode`, #1998) reads whole text blocks, not crops, and claims no root markers, so it refuses `--crop-rule` and `--crop-res`.
- **Older stage binaries.** Unset, no flag is passed, so a feed on an older stage binary is unchanged.

#### Re-reads (`--reread-half`)

Every Qwen root's pages are kept from every other root: the feed skips every page the server inventory lists, and `qwen_submit.py` refuses a page another root holds. A full-resolution root therefore couldn't take a page a half-resolution root already read. `--reread-half` is the one narrow exception:

- **What it allows:** a root staged with `--crop-res full` may take pages that only half-resolution roots hold. That's a root whose `crop-res` says `half`, or one with no file.
- **What stays refused:** pages any full-resolution root holds, pages of the run's own root, and the campaign's own `done.txt`.
- **Where it's set:** on both sides, `qwen_feed.py --full-res --reread-half` (the feed then skips only the inventory's `full_documents`) and `quality-ship.sh --qwen-crop-res full --qwen-reread-half` (passed to every `qwen_submit.py` call that admits pages, so not to `--phase verify`). Each refuses the flag without full resolution.

The re-read's page list comes from the roots themselves:

```sh
qwen_feed.py <the campaign's usual feed args> --write-half-res-pages /etc/usnm/reread-full-pages.txt
```

This writes every page the inventory holds that no full-resolution root holds, held (`--hold`) roots included, because it reads the roots, not the loaded results. A listed campaign (`--pages` that file, `--language`) takes only its own language's pages and orders them by damage as it selects.

**Priority is only partly enforced.** The feed's gate counts the fresh native pairs and unresolved units of its own BOINC batch (8 for request version 3, 108 for Xiaomi-OCR-0), against its `--max-ready` and `--max-unresolved`. So:

- **Same batch:** a re-read with lower limits than the new-work feeds stops preparing while that batch holds more than its limits. It yields to new work there, but only down to its own limits, so the two can still interleave.
- **Different batch:** a re-read isn't held back by new work in another batch at all.
- **Strictly after:** nothing makes a re-read run strictly after new work. That would need a new admission check, which isn't built. To keep re-reads behind new work, give them small limits and a less frequent timer, and pause them when new-work queues are long.

#### Rollout

Every step backs up the file it changes first.

1. **Database (once).** As the schema owner, apply `setup.sql`, which adds `reader_scores.crop_res` with the constant default `half` (no table rewrite; every existing row reads `half`, which is the backfill). Then apply `excluded_qwen_readings.sql`, so `reader_scores_effective`, a `SELECT r.*` view, picks the column up:

   ```sh
   psql "$ADMIN_DSN" -v ON_ERROR_STOP=1 -f scripts/onprem/quality/setup.sql
   psql "$ADMIN_DSN" -v ON_ERROR_STOP=1 -f scripts/onprem/quality/excluded_qwen_readings.sql
   psql "$ADMIN_DSN" -tA -c "SELECT crop_res, count(*) FROM quality.reader_scores GROUP BY 1"   # half only
   ```

2. **Binaries.** The x08 ships stage with `--qwen-stage-binary usnm-boinc`, the server image's own binary. It needs `--crop-res` and `--crop-rule`, so roll the BOINC server container's bridge image to a build from this change, as for #2148. Or install a reviewed build as `/project/ops/qwen-feed/collect-<id>/usnm-boinc`, which the gate's `EXE` type accepts, and name it in `--qwen-stage-binary`. The collector that writes `usnm.crop_res` needs the same build, as `/project/ops/quality-results/usnm-boinc` or a `collect-<id>` copy. Install the gate change and the feed scripts (`quality_feed.py`, `qwen_feed.py`, `qwen_submit.py`, `quality-ship.sh`) on the producer at an idle point. `qwen_submit.py` also runs inside the BOINC server container (`/project/ops/qwen-feed/`): the inventory's `full_documents` comes from there.
3. **English held campaign (`x08-eng-held-worst-first-v1`).**
   - **New root:** `x08-eng-held-worst-first-v1-full`. The existing root holds the half-resolution canary (WU 87729), stays as the baseline, and a root never mixes resolutions.
   - **Env:** a copy of the existing env with that root name. `QWEN_FEED_ARGS` gets `--full-res --reread-half`, so the canary's 25 pages can be read again, and `--pages` at the full English list. `QWEN_SHIP_ARGS` gets `--qwen-crop-res full --qwen-reread-half`.
   - **Collector:** register the root with the x08 collector (`X08_QWEN_ARGS`) before its first ship.
4. **French held campaign (`x08-fra-held-worst-first-v1`).**
   - **New root:** `x08-fra-held-worst-first-v1-full`, so `crop-rule` and `crop-res` are claimed fresh. The existing root holds no units, since its canary produced only `no_crops` markers.
   - **Env:** `QWEN_FEED_ARGS` gets `--full-res`. `QWEN_SHIP_ARGS` gets `--qwen-crop-res full --qwen-crop-rule block-share-60`. Add `--reread-half` to both, as in step 3, only if the half-resolution feed has already read some of the list's pages.
   - **Canary first:** register the root with the collector, run one 25-page canary tick by hand, and check that its pages give crops before enabling the timers.
5. **Re-reading what was read at half resolution.** Write the list with `--write-half-res-pages` and run it as a listed `--reread-half` campaign with its own root, for example `x08-fra-reread-full`. Use the language's crop rule and small limits, as above, after the held campaigns.

### Request versions on the feed

The outbox, `done.txt` and source requests stay under `CAMPAIGN`. The shipper routes each chunk from `QWEN_SHIP_ARGS` in `/etc/usnm/qwen-feed.env`:

```
QWEN_SHIP_ARGS="--prompt-version 3 --qwen-root NAME --qwen-yiddish-root NAME --yiddish-prompt-version 4"
QWEN_FEED_ARGS="--yiddish-budget 40"
```

- Chunks with no Yiddish go to `--qwen-root` at `--prompt-version`.
- Only-Yiddish chunks go to `--qwen-yiddish-root` at version 4.
- At version 3 or 4, a chunk mixing Yiddish with another language stays READY, as does Yiddish with no root; `qwen_submit.py` also refuses both.

`--yiddish-budget N` caps the Yiddish pages the feed will ever prepare (`yiddish-budget.json` in its state directory) and removes Yiddish from the normal order, so the budget can't become a reread: pages read at version 1 stay excluded, and raising the budget is an env-file decision. Without it Yiddish keeps its place in the order. `--german-budget N` does the same for German (`deu`) during calibration (`german-budget.json`): German comes as its own chunk after any Yiddish budget and goes to `--qwen-root` at `--prompt-version`. `--german-pages FILE` (doc_ids, one per line) limits it to a frozen sample, worst damage first; the November calibration used 50 of Study 1's pilot pages from #1428, which already have `frak2021` and `deu_latf` readings. `quality_feed.py select` filters with `--language` and `--exclude-language` (repeatable). `--serbian-budget N` and `--serbian-pages FILE` do the same for Serbian (`srp`), whose BOINC OCR is held for the comparison with LoC's text ([note](../../notes/2026-11-07-serbian-trust-hold.md)): Serbian chunks come after any Yiddish and German budgets, are recorded in `serbian-budget.json` and go to `--qwen-root` at `--prompt-version`; the refill already admits Serbian. The live feed has `--serbian-budget 500 --serbian-pages /etc/usnm/serbian-compare-pages.txt` (500 of the first Tesseract batch's pages, 71 or 72 per decade).

A new root must be added to `CAMPAIGN_ARGS` in the refill's env and to `NATIVE_QWEN_ARGS` once its quality root exists. The version 1 root stays out of the refill, so its backlog goes only to the classes open to it.

### Bundled native units (#1435)

`--qwen-bundle-size N` (2 to 32) in `QWEN_SHIP_ARGS` makes `qwen_submit.py --bundle-size N` stage up to N pages a native unit in `--qwen-root`, so `llama-server` loads the model once per bundle. The `qwen stage` limits close a bundle before 32 pages: the longest possible `readings.json` must stay within its 4 MiB upload limit (about 250 crops), so `--qwen-bundle-size 32` lets that decide, at about 25 pages of the feed's mean 9.8 crops. An under-filled last bundle waits up to six hours for the next chunk. The scheduler gives a host at most 6 GPU tasks in progress per GPU (`max_wus_in_progress_gpu` in `boinc/project/config.xml.template`; the per-app `max_jobs_in_progress` can't be used, as `bin/start`'s Python config reader fails on it), so a pair isn't held for hours behind one host's queue. `diag.txt` stays at 64 KiB (the app's own limit), which a bundle passes from about 75 crops: its later per-crop sections are cut, which no verdict reads. Without the flag units stay one page; `--transaction` refuses any size but 1. Gains (#1435): about a third of task time on an RX 9070 XT, a fifth on NVIDIA, little on Apple and Intel. The loop guard saves more: repeated loop text is 57% of generated tokens on every vendor.

**Xiaomi-OCR-0 campaigns (#1776, #1867).** A feed at `--prompt-version 5` reads with Xiaomi-OCR-0. Its stage binary must have a `weights.lock` that lists the Xiaomi files (`xiaomi-ocr-0-q8_0.gguf`, `mmproj-xiaomi-ocr-0-f16.gguf`), or `qwen submit --models-only` stops with `missing xiaomi-ocr-0-q8_0.gguf in weights.lock`: the server image's `usnm-boinc` from #1776 on. Set it for those campaigns only, with `--qwen-stage-binary /usr/local/bin/usnm-boinc` in their `QWEN_SHIP_ARGS`; the shared `usnm-boinc-stage` stays as the other feeds use it. `qwen_submit.py` pins every job to `xiaomi-ocr-0-q8` (`qwen stage --model`) and submits with `--target native-xiaomi`. The units go to the `_x08` classes as batch 108, and capacity, audit and reconciliation count batch 108, not 8. Versions 1 to 4 are unchanged: no pin, `native-8b`, batch 8. Like the guarded versions, version 5 submits with the stage binary unless `--qwen-submit-binary` is given, and it needs app versions from 1.20 (`REQUEST_MIN_APP`). Such a campaign is usually listed: `qwen_feed.py --pages FILE --language LANG --prompt-version 5` prepares only the doc_ids in `FILE`, worst damage first. English is allowed only there, with `--qwen-allow-english` in `QWEN_SHIP_ARGS`, for the English pilot. Every other feed and root still refuses English. Use `--qwen-bundle-size 32` for the 256-crop units. As always, a page already in another root is skipped, so a page another campaign holds is never read twice.

**Xiaomi-OCR-0 priority and collection (#1867).** `qwen submit --target native-xiaomi` creates its units at `workunit.priority` -1, and every other Qwen unit stays at 0. The feeder serves `priority desc, workunitid`, so when it fills free shared-memory slots, waiting production Qwen units go in before any `_x08` unit. This orders how slots are filled. It doesn't preempt anything: a Xiaomi unit already in the cache, or already sent, stays there when production work arrives, so a host can still be sent one while production work waits outside the cache ([app releases](app-release.md)). The bound on that is the x08 feeds' own `--max-unresolved`, which caps their batch-108 work in flight. Strict production-first dispatch would need an admission or dispatch policy on top of this. A Xiaomi root never goes in `NATIVE_QWEN_ARGS`, because that collector loads results. `usnm-qwen-results-x08.{service,timer}` collects the roots named in `X08_QWEN_ARGS` (`/etc/usnm/quality-results-x08.env`) with `quality_results.py --hold`: batch-108 canonical readings from `results/108`, joined and pulled like any root, then kept as `/var/lib/usnm-quality-feed/results/<root>/held/latest/out/pages.parquet` on the preparation host and never loaded. That stays true until the root's gain is scored. It uses its own host lock, so the two services never block each other on the preparation host. Both still take the server's bridge step lock to collect: while this one holds it, for at most its 20-minute collection, the main collector defers to its next tick, as it does for any other step. Its collector must be a build from #1849 on, and the deployed `quality_results.py` and `quality_results_partial.py` must be main's (both have read `results/108` since #1849), not patched copies. Install the two units by hand, as for `usnm-qwen-results`. `quality_results.py` passes `--qwen-xiaomi-spool` only with `--hold`, so the loaded roots keep running on collectors that predate it.

To turn it on:

1. **A new root.** `qwen_submit.py` won't bundle a root holding single-page units, and a bundled root refuses `--bundle-size 1`. Only-Yiddish chunks stay single-page in `--qwen-yiddish-root`.
2. **The collector first.** An inconclusive bundle's agreed pages reach the rows only through `quality collect --qwen-pages` (`QWEN_PAGES_ARGS`, #1572); without it they are lost. Before the first bundle ships, deploy #1572, give every native-root collector a build from it on, set `QWEN_PAGES_ARGS` in `usnm-qwen-results.service`'s env, and add the root to `NATIVE_QWEN_ARGS`.
3. **The refill.** Add the root to `CAMPAIGN_ARGS` once `qwen-auto-cohort.py` binds bundles (#1561); before that it stops at a bundled root's first unit.
4. **The apps.** `usnm-qwen-app` reads bundles since #887, so no new app version or signing is expected; check one bundle completes on each plan class first.

5. **Page-level verdicts.** Install a build from #1435's page-verdict change with its wrapper (an image from it on, or between rolls as [Turning the crop rule on and off](#the-crop-consensus-rule) describes), use the same build as the bundled root's collector (`NATIVE_QWEN_ARGS` `NAME=COLLECTOR`) and stage binary, add `--qwen-page-records /project/usnmocr/qwen/pages` to `QWEN_SHIP_ARGS`, then write `page-v1` to `<project>/qwen/bundle-verdict`. Every collector of a bundled root must run with `--qwen-pages` before the file is written: one without it joins a settled bundle's canonical reading of every page.

The watermarks still reserve one pair per page while a bundle is one pair for up to 32 pages, and `--qwen-max-ready` counts replicas, so the same 1,000 holds more pages. A disagreed page waits for the next shipped chunk's staging to be packed again.

### One submit binary and one collector (#1449)

The version 3 and 4 roots use the static build `/project/ops/qwen-feed/request-guard-44465088/usnm-boinc` (#1437) to submit (as `usnm-boinc-stage`, since a pre-#1437 image refuses them) and to collect (the collector at `/project/ops/quality-results/usnm-boinc` can't read them; `qwen-nonenglish-v1` keeps it). Both are settings, undone by removing what was set.

**Submission**, once the server image is built from #1437 or later: add `--qwen-submit-binary usnm-boinc` to `QWEN_SHIP_ARGS` in `/etc/usnm/qwen-feed.env` (needs `quality-ship.sh` and `qwen_submit.py` from #1449). If the image still refuses a version, the tick fails and the chunk stays READY; remove the flag to revert.

```
QWEN_SHIP_ARGS="--prompt-version 3 --qwen-root NAME --qwen-yiddish-root NAME --yiddish-prompt-version 4 --qwen-submit-binary usnm-boinc"
```

**The collector.** The row-cache key (`Cache::new` in `crates/usnm-boinc/src/quality/collect_cache.rs`) includes the collector's path and bytes, the `--qwen-crop-states` directory and, for bundles, `--qwen-pages`. Changing a root's collector makes every unit dirty, so `qwen-nonenglish-v1` (about 90 units at 8 per pass) would fail about 12 ticks with no new rows. Old parts stay, so switching back is free while they exist. No single collector keeps every key, since the older one can't read versions 3 and 4, so move it once, warmed first:

1. Never name the image's `usnm-boinc` as a collector, or every rebuild rewarms every root.
2. Use the static build versions 3 and 4 already use, so only `qwen-nonenglish-v1`'s keys change, independent of the image rebuild. Keep `request-guard-44465088/` while it is named.
3. Warm it as root on the BOINC host into a scratch output (the real cache; the published snapshot isn't touched); repeat until it exits 0 instead of `collection cache warmed 8 dirty units; at least N deferred`:

   ```sh
   pct exec <onprem-ct> -- flock -w 60 /run/usnm-boinc-step.lock podman exec usnm-boinc-server \
     timeout --signal=TERM --kill-after=30s 20m /project/ops/qwen-feed/request-guard-44465088/usnm-boinc \
     quality collect --campaign qwen-nonenglish-v1 --root /project/quality/qwen-nonenglish-v1 \
     --spool /project/usnmocr/results/0 --qwen-root /project/qwen/qwen-nonenglish-v1 \
     --qwen-spool /project/usnmocr/results/8 --out-dir /project/ops/quality-results/prewarm/qwen-nonenglish-v1 \
     --cache /project/quality/qwen-nonenglish-v1/collected-parts --max-dirty-units 8
   ```

4. In `/etc/usnm/quality-results-qwen.env` only (`usnm-quality-results` reads `quality-results.env` and the `/project/ops/quality-results/usnm-boinc` link, and keeps its collector), name the build once and drop per-root `=COLLECTOR`. The next tick should print `loaded_at` for all three roots and exit 0; then delete `/project/ops/quality-results/prewarm/`.

   ```
   QUALITY_COLLECTOR=/project/ops/qwen-feed/request-guard-44465088/usnm-boinc
   NATIVE_QWEN_ARGS="--native-campaign qwen-nonenglish-v1 --native-campaign qwen-guard-v3-20261102 --native-campaign qwen-guard-v4-20261102"
   ```

The crop rule changes every root's key anyway (`CROP_STATES_ARGS`) and needs a collector from #1434 (#1490) on, which `request-guard-44465088` predates. If it is close, make one move: install such a build at a new path, warm all three roots with it and `--qwen-crop-states /project/usnmocr/qwen/crop-states`, then set `QUALITY_COLLECTOR` and `CROP_STATES_ARGS` together.

### Changing the llama.cpp release

A unit names its runtime in `engine.llama`: the digest of the `ubuntu-vulkan-x64` archive in `boinc/apps/qwen/llama.lock`. The app refuses a unit whose digest isn't in its own lock, so a new release is a new engine, and the two never meet in one quorum. With `app.min_version` at 0 the feeder loads only the newest version of each class, so once the new version is published every unsent replica of an old-engine unit would go to an app that refuses it. The cut-over drains first:

1. Stop the Qwen feed's submissions and let the unsent old-engine replicas run out (`server_state=2` for `appid=6`). Keep the refill window renewing so Intel keeps reading.
2. Publish the new version for every class that is open, on every platform, through the [release path](app-release.md). A class left on the old version can't read new units.
3. Point the feed at a new engine plan (the old one with `engine.llama` replaced, and `engine.weights` too when `weights.lock` changed) and at new roots; a root keeps one engine. In the refill's `/etc/usnm-boinc/qwen-cohort-auto.env`, add `--app-version-num 120 --nvidia-app-version ID --intel-app-version ID` (the new versions' `app_version` ids) to `CAMPAIGN_ARGS`: `usnm-qwen-cohort-auto.service` forwards only `CAMPAIGN_ARGS`, and without them `qwen-auto-cohort.py` keeps its defaults (`--app-version-num 114`, so b8799) and admits nothing against the new versions. It admits the engine of the llama.lock and weights.lock its `--app-version-num` ships (`engine_for`).
4. Submit a small batch first and check each class's first results (exit status, `USNM_QWEN_FAILURE`, empty readings) before the feed resumes at its normal rate.

A replica of an old-engine unit that is resent after step 2 (a timeout or an error) fails on the new app with `unit is for llama ...`, so publish only once almost nothing old is in flight.

`weights.lock` works the same way: a unit names it in `engine.weights`, the sha256 of the lock's lines that are not comments, and the native app refuses a unit whose digest isn't its own lock's (`unit is for weights ...`). Adding a model's lines changes that digest even though no existing file changes, so it rides the same cut-over. 1.20 adds Xiaomi-OCR-0's two lines (#1776): `engine.weights` moves from `sha256:969266d1c24656977e06a6efacae04deac6d5093c77227fe55ac28975035cddd` to `sha256:f614f48b7a5154307ae5c34164a93e720b57bae02d16cc12ccd4d8aa60c242db` in the same step as `engine.llama`. The four Qwen files keep their digests, so hosts download nothing new for Qwen work. Container images bake their own digest (`USNM_QWEN_WEIGHTS`): a published image keeps reading units that name its digest, and a rebuilt one carries the new digest.

1.20 moves from b8799 to b12084 (1.18 and 1.19 shipped on b8799) (#1428, Study 9). On the RTX 2060 SUPER, reading with the Xiaomi OCR model, b8799's Vulkan `llama-server` returned no text for 72 of 612 Study 3 crops (mostly single lines) and 10.5% CER; b12084's Vulkan build read every crop at 4.6% CER with the same model, requests and flags. From b12084, `llama-server` is a small launcher for `libllama-server-impl` and `libllama-common` (`.so`, `.dylib` or `.dll`), and the Windows OpenMP runtime is `libomp.dll`; `boinc/scripts/install.py` refuses a bundle without them. `MTMD_BACKEND_DEVICE` is now read by the common argument parser as `--mmproj-device`, with the same effect. Windows drivers without `VK_EXT_pci_bus_info` still get no device identity upstream, so the [AMD identity patch](amd-gpu.md#windows-drivers-without-vulkan-pci-bus-information) is still applied, to the same unchanged block.

Linux bundles also carry `libgomp.so.1`. llama.cpp's `libggml-cpu-*.so` link GNU OpenMP, which isn't part of a base system: on 11 November 2026 host 13 (Ubuntu 26.04 without `libgomp1`) loaded the Vulkan backend but no CPU backend, and every `nvidia_vulkan_6gb_8b` task, whose CPU layers need one, failed with `make_cpu_buft_list: no CPU backend found`. `boinc/apps/qwen/libgomp.lock` pins the Ubuntu 22.04 `libgomp1` package (the toolchain llama.cpp's Linux release is built with) and the library inside it, and `qwen_vulkan_bundle.py build --libgomp-deb` adds the library and `libgomp.LICENSE`: GCC's copyright notice, the source package, and the full GPLv3 and GCC Runtime Library Exception 3.1 texts from GCC 12.3.0 (`boinc/apps/qwen/licenses/gcc-12.3.0/`, pinned in the lock, since the package's own doc directory only links to `gcc-12-base`). From b12084, `libllama-server-impl` and `libllama-common` also link OpenSSL 3 (`libssl.so.3`, `libcrypto.so.3`). That isn't bundled, so security fixes come from the host's own updates: a Linux host needs OpenSSL 3 (Ubuntu 22.04 or Debian 12 and later).

### OCR's prefetch manifests (#1055)

The scan fetcher serves OCR's manifests before the quality pass's. `boinc/scripts/onprem/ocr-feed/ocr_manifest.py` builds OCR's hourly (`usnm-ocr-manifest.timer`): pages queued in curated `ocr-local/queued/` (read live with the container's Arc identity) with no outcome in `ocr-local/outcomes/` and no scan on the scan server, users' requests first, at most 1,000 per manifest, PUT through the scan server as `/manifests/queue-ocr-<stamp>/manifest.parquet`. The next one waits until the last is 90% fetched or a day old.

LoC budgets (code: `crates/usnm-ocr-worker/src/loc/global.rs`, `crates/usnm-boinc/src/scans.rs`, `crates/usnm-ocr-worker/src/loc/bucket.rs`):

| Component                                                                        | Rate                                                                                                                                                |
| -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Host-wide LoC pacer (all LoC requests on the host, via the fetcher's state file) | 20 a minute (3 s gap); 12 a minute (5 s) for 24 hours after a 429, 403 or challenge page; reset with `usnm-ocr-worker loc-pacer --file <f> --reset` |
| `quality stage` / other staging (`--gap-secs`)                                   | default 5 s (12 a minute), minimum 3 s; also inside the host pacer when `USNM_LOC_GLOBAL_PACER` is set                                              |
| LoC's `ndnp-batches` bucket (`--loc-bucket-gap-ms`)                              | default 2 s, minimum 500 ms; separate from the host pacer                                                                                           |

### The full image pass and the piggyback (#962)

`ocr_manifest.py build-quality` (`usnm-quality-build.timer`, every 2 hours) takes the next issues from `usnm_quality`'s stored summary: pages with no image features yet, not staged, grouped by issue, issues ranked round-robin over (title, decade), worst first by their worst page (mean of the damage score and LoC's doubt, `1 - wc_mean`), the first `--strata` issues of each, every page of an issue. Whole issues let the fetcher request an issue's METS and batch manifest once for all its pages, about one request a page (the first stratum-1 manifest on 25 October, one page per (title, decade), cost about three bucket requests a page). `--batches` (`--pass-batches` to the installer) limits the pass to the batches a file names, such as LoC's bucket's public ones. Pages are queued through the scan server as `queue-quality-<stamp>`, run behind OCR's manifests in one-hour slices inside the global LoC budget. Rows are marked `eng`, so scans go to the fetcher's buffer set.

#### Worst-first re-OCR lists (#1415)

`quality_campaign.py` ([#1415](https://github.com/tgoodyear/usnewsmap.com/issues/1415)) builds a worst-first re-OCR list from the stored summary: every page the [damage ranking report](https://github.com/tgoodyear/usnewsmap.com/pull/1401) calls worth re-OCRing, plus an OCR-then-compare sample of the moderate band as `<campaign>-moderate`. It reads the database read-only and writes only to `--out-dir` (it stages and ships nothing): `plan.jsonl` (every page in order), `pages.jsonl` (pages `--index` has a scan for, for `quality_feed.py run`), `manifests/m00001.parquet` for the rest (marked `eng`), and `summary.json` (filters and counts by band, language and decade). The file header has the ordering and sampling rules.

Bands default to the report's: `--worst-above 0.25`, `--moderate-above 0.1`, `--min-occurrences 50` (`head + near`). Rates are rounded to `real` before the cut, matching the report. `--dsn-file` keeps the export as `input.csv` (cut in `input.json`); `--input` replays it and can only narrow the cut. `--cell-pages` (400) caps each language and decade cell of the sample, enough to detect a 0.02 drop in damage rate at 80% power ([#1416](https://github.com/tgoodyear/usnewsmap.com/pull/1416)).

Build in the batch container, keeping copies of OCR state and the scan index for a rebuild:

```sh
set -a; . /etc/usnm/quality-feed.env; set +a
out=/var/tmp/usnm-worst-first-$(date -u +%Y%m%d)
mkdir -p "$out.in"
cp -a /var/lib/usnm-ocr-manifest "$out.in/ocr-state"
curl -fsS "$SCAN_SERVER/index/full.jsonl" -o "$out.in/index.jsonl"
/opt/usnm-quality-feed/venv/bin/python /opt/usnm-quality-feed/quality_campaign.py \
  --campaign worst-first-1415 --seed worst-first-1415 --out-dir "$out" \
  --dsn-file /etc/usnm/quality-db/dsn --ocr-state "$out.in/ocr-state" --index "$out.in/index.jsonl"
```

A rebuild takes `--input "$out/input.csv"` instead of `--dsn-file`, and a new `--out-dir`.

Excluded: pages in `quality.ocr_outputs` or outstanding/imported in `--ocr-state`. Pages already in a quality campaign stay in, because a `usnm_quality` unit compares existing texts and doesn't read the page, unless `--campaign-exclusions` (off by default; enables `--exclude-list`). **The moderate sample shows nothing until its pages are OCRed**: a gain needs a `quality.ocr_outputs` row to compare with LoC's damage score.

`follow` takes every fetched page under its own campaign, so pages from these manifests land there unless `follow`'s `--staged` names them. With the fetcher's `--no-loc-prefixes queue-quality-` (`USNM_PREFETCH_NO_LOC_PREFIXES`), `queue-quality-*` manifests take JP2s only from LoC's bucket or a mirror, so pages of batches the bucket doesn't serve wait; without it they are fetched from LoC within the global budget.

Per language and stopped cells: `--languages eng` (or `pol,srp,...`) keeps only those page languages in both lists, so each language is its own campaign, worst first, and English's 1.67M pages don't hold up the rest. `--stop-cells <stop.json>` leaves out the band, language and decade cells `quality_gain.py` stopped. A rebuild per language replays the first build's export with `--input`.

#### Measuring the gain (#1415)

`quality_gain.py` measures what re-reading gained in each cell of reader, band, language and decade: LoC's damage rate minus the re-read text's (the newest `quality.ocr_outputs` row of the reader), page by page, the measure the 0.02 threshold was set on. Where a `usnm_quality` unit gave both texts an estimated CER, the cell also reports the mean CER drop. Where the same unit measured both texts with qe-v1, it also reports the mean `lm_oov` drop (`qe_pairs`, `mean_lm_oov_drop`), which tracked real CER drops better than damage on the #968 truth sets ([report](../../reports/2026-11-gain-measures/report.md)). Neither decides anything. A cell is `stop` when its gain is below `--min-gain` (0.02): the 95% interval's upper end is under it from 30 pages on, or the cell has `--cell-pages` (374) pages and its mean is under it. It is `go` the other way round, and `measuring` until either. It reads the replica, through the `quality_reader` DSN:

```sh
/opt/usnm-quality-feed/venv/bin/python /opt/usnm-quality-feed/quality_gain.py \
  --out-dir /var/tmp/usnm-gain-$(date -u +%Y%m%d) --dsn-file /etc/usnm/quality-reader/dsn \
  [--readers ours-tesseract] [--plan <campaign>/plan.jsonl]
```

It writes `pages.csv` (the export), `cells.csv`, `stop.json` (the stopped cells, for `quality_campaign.py --stop-cells`) and `summary.json`. A new reader is measured by name once it has a `quality.readers` row and outputs in `quality.ocr_outputs`, for example Xiaomi-OCR-0 when `usnm_qwen` 1.20 ships it. An unknown name stops the run. The stop applies to re-reading only. Whether a re-read page's text replaces LoC's in search is still rule v1's decision, page by page, at the release.

#### The follower

`quality_feed.py follow` (`usnm-quality-follow.service`) gives a unit to every fetched page no campaign has staged, in fetch order, in full chunks of `--chunk-pages`. A part chunk waits until no chunk has been written for `--max-wait-secs` (6 hours), so bundles aren't tiny (median 16 pages before 5 November 2026). Pages with no curated LoC text yet wait; unpreparable pages are replaced from a reserve of a tenth of `--chunk-pages`, and a short chunk ("chunk came up short") is written only once overdue. Pages never worth retrying go to `skipped.txt`.

**No scan is deleted.** Since 8 November 2026 the follower deletes nothing: its only requests of the scan server are GETs (`quality_feed.py` has no DELETE code), so the pass's buffer scans stay where the fetcher put them (and `scan-cold-mover` moves them to `<second-scan-store>`). Until then it deleted each shipped buffer scan bar the most damaged, up to `--keep-bytes`, listed in `<state>/kept.tsv`. `--keep-bytes`, `--keep-verify`, `--ocr-docs`, `--ocr-active` and `--quality-docs` are still accepted and ignored, so an older unit file starts; `kept.tsv`, `deleted.txt`, `retired.txt` and `followed.txt` are left in the state directory, unread. `ocr_manifest.py` still writes `ocr-docs.txt` and `ocr-active.txt`; the follower no longer reads them, but `ocr_manifest.py` itself still reads `ocr-docs.txt` to leave OCR's queued pages out of new quality manifests, so that file stays live state. `quality-feed-install.sh --follow` enables the follower with the shipper.

**What bounds the supply.** Each round `follow` takes every indexed full-resolution scan with no unit, not in `--staged` and not done, up to the outbox's room, so while the shipper keeps up the feed rate equals the fetch rate: the pass's manifests (`--pass-pages` a run, 2 hours apart) plus OCR's and others. Raising it needs more bucket or LoC requests or refeeding staged pages, each a maintainer choice ([5 November 2026 measurements](../../notes/2026-11-05-quality-supply.md)).

### Xiaomi-OCR-0 page mode: held assembly, judging and cost (#1998)

The server side of the English pilot. The client (`page_mode` jobs) and the stager (`qwen stage --page-mode`) are described in [Why page mode, and how the pilot was chosen](#why-page-mode-and-how-the-pilot-was-chosen) below (#1922, #1867); this is what happens to the results. Nothing here publishes a page: every page is held, and the collector refuses a held root under a path named `ocr-local`, `ocr-out`, `ocr-sync` or `search`.

**Judging.** `qwen compare --page-rule page-blocks-v1` judges a page-mode unit (a `qwen.json` with `page_mode`) region by region with the crop-consensus v2 states (`agree`, `disagree`, `looped`, `no_text`), and a disagreeing region is not fatal. The empty-return guard comes first (over 10% of a result's regions empty fails the pair), then the pair passes when over half of the regions with text agree, by the same similarity floor and with at least 100 agreed characters. Every other unit keeps `--rule`. The flag needs `--crop-states` and takes the unit from `--job` or `--project`; the bridge's `usnm_qwen_compare` applies it when the project has a `qwen/page-mode-rule` file (empty is enough), so the rule is switched on at the server and never by a flag a unit could carry. The pair's states are written as for v2 (`rule` stays `crop-consensus-v2`, with `validator: page-blocks-v1`), so existing readers of those records are unchanged.

**Assembly.** `usnm-boinc qwen page-collect` starts from LoC's own ALTO for each judged page. A region whose pair agreed takes the canonical result's text (the page is judged from the one agreeing pair with the most agreeing regions, never mixed across pairs, and the provenance names that pair's results) (its lines when the region fits LoC's, else reflowed); any other region keeps LoC's text, with the reason (`empty`, `looped`, `disagree`, `small` or `failed`). The page is written to the held root as `<doc_id>/ours.xml` (ALTO v4 with a `Processing` step for the engine and `PROCESSINGREFS` on each block that carries Xiaomi text) and `<doc_id>/blocks.json` (each region's source, state and reason). The model gives no positions, so in the ALTO each of its words has its line's box and the page declares `granularity=line`. Where LoC's ALTO has a box for each word, `blocks.json` also gives, for each region with Xiaomi text, LoC's boxes for the words that can be matched to LoC's (`word_boxes`, by `usnm_alto::align`). They are marked `aligned`, `box_reader` names the software that made them, and a word with no match has no box. They must not be used to judge how well the model places words. A page is marked accepted when its agreeing share by characters reaches `--acceptance`; unset, none is. The three rows' files, `ocr_outputs.jsonl` (reader `ours-xiaomi`, engine tag `xiaomi-ocr-0/<llama> profile=... image=... models=... route=boinc-page@r1 contract=0`), `vlm_page_cost.jsonl` and `summary.json`, are rewritten identically for the same inputs. `qwen-coverage.json`, written last, says which spool files they account for ([The Qwen coverage record](#the-qwen-coverage-record-2407)).

**Cost.** `quality.vlm_page_cost` (`scripts/onprem/quality/vlm_page_cost.sql`, append-only) has a row for each checked result that read a page (`--seen`, whose directory names are BOINC's result names), a second replica or an invalid one too. Rows are made only once the unit is settled, with a canonical result or given up by BOINC (`_error`, `_no_output_files`: invalid, and settled for the pilot), so `validated` and `canonical` are final when the append-only table first sees them; without `--seen` there is no result identity and no cost row. Each row has its plan class, GPU, `load_ms`, `engine_ms`, the page's share of the unit's completion tokens, and `gpu_seconds = (load_ms + engine_ms) * share / 1000`. A reading discarded as over its region's budget still cost GPU time: the worker counts that generation's tokens in its own split (`gpu_ms_by_page` in the result's diagnostics), and for a result that lists a refused region the share is taken from that split, so the discarded generation's time stays on its own page. `tokens` counts the page's kept readings only. `load.py xiaomi --dir HELD` loads both files (`ours-xiaomi` is a `quality.readers` row of kind `ours`).

**Release lock.** `ocr/engines/engines.toml` lists `usnm-xiaomi` with `production = false`, and `ocr/engines/xiaomi-languages.toml` lists the languages it may publish, which is none. `ocr-sync` rejects a part from `usnm-xiaomi` for any language with `engine_language` until that list is edited by a reviewed change. The pilot never reaches it, since nothing here writes `ocr-local`.

**The pilot step.** `xiaomi_pilot.py` (`usnm-xiaomi-pilot.{service,timer}`, hourly) draws the 10,000 pages once (`pilot_select.py`), collects, checks the stop conditions and, when fewer than `--max-in-flight` staged pages wait, stages and submits the next chunk of `--chunk-pages` (`qwen submit --target native-xiaomi-page`: batch 109, the `_x08p` classes, two results a unit). Each run writes one JSON line. It stops, writing the reason to its state file's `stopped` key, when every page is settled (`all-settled`), when over 20% of the units returned are invalid once 200 have returned (`invalid-share`; a unit is invalid when its result is unfinished or unjudged, BOINC gave it up, or a page of it was refused), or when none has returned for 48 hours while some are out (`no-return`). A stopped step only collects; remove `stopped` from the state to resume.

#### Why page mode, and how the pilot was chosen

Issues: #1922 (full-page VLM path) and #1867 (10,000-page English pilot). This records the evidence and the reasoning behind the pilot; the mechanics are above.

**Evidence.** Scored on the x08 benchmark:

| Measure                                | Value                                     |
| -------------------------------------- | ----------------------------------------- |
| English OverProof CER, Xiaomi-OCR-0 q8 | 2.11%                                     |
| English OverProof CER, Tesseract PSM 6 | 4.06%                                     |
| English OverProof CER, LoC             | 9.54%                                     |
| q8 against the full model              | within 0.02 percentage points             |
| Throughput, one request at a time      | about 22 characters per second per GPU    |
| Cost of a page at that rate            | about 30 GPU-minutes (about 40,000 chars) |

The throughput was measured with one request in flight (`--parallel 1`, one crop at a time), so a full page is far too slow to read that way. Page mode answers with regions and parallel slots. The cost of a page is a measurement to make, not an assumption: `quality.vlm_page_cost` records it for every result.

**Regions.** A region is one LoC `TextBlock`, so the page keeps LoC's geometry and reading order and the model never has to find lines itself. A block over 1,500 LoC characters (about half of Xiaomi's 2,048 output tokens) is split at line boundaries, as is one whose box passes the pixel cap, and a block under 3 characters keeps LoC's text. The CPU class is not used for page mode: at about 20 seconds a crop on three threads, a page of a few hundred regions would take hours. Intel GPUs stay excluded.

**Reading budget (#2004).** A region's reading may be at most twice the UTF-8 bytes of LoC's text for it, 64 bytes at least and 8 KiB at most (`Job::reading_budget` in `crates/usnm-ocr-contract/src/qwen.rs`). The stager sizes a unit's `readings.json` with that budget, which is how 1,024 regions stay under the 4 MiB limit. The client holds each region to it: a reading over its budget is not cut to fit. The server's size limit cuts a reading over 8 KiB before page mode sees its length, so the generation record of such a reading has the flag `reading_cut_at_size_limit`, and page mode treats that flag as over budget whatever length is left. The region fails alone, as a crop the server refuses does (#2168): it has no reading, its id is in the readings' `refused` list and the diagnostics say how long the reading was, and the rest of the unit is read and returned as `ok`. A region with no reading keeps LoC's text. App versions built before this change don't apply the budget; they fail the whole unit only when `readings.json` as a whole would not fit.

**Parallel slots.** A task holds one GPU and runs one llama-server on it with several slots, so the server batches the decoding of up to 8 regions at once. BOINC's several-tasks-per-GPU setting is not used, since each task would load its own copy of the weights. The client picks the slot count when the server starts from the GPU's free memory:

```
kv_per_slot = 2 x n_layer x n_ctx_slot x n_head_kv x head_dim x 2 bytes   (f16 cache)
slots       = clamp(floor((free_vram x 0.85 - fixed) / kv_per_slot), 1, 8)
```

`fixed` is the model, the projector and the compute reserve. If the server fails to start or runs out of memory, the client halves the slot count down to 1 and records the step. The default per class is meant to be the smallest count that reaches 90% of the best characters per second on a calibration set of 50 pilot pages read at 1, 2, 4 and 8 slots, so memory is not spent for a few percent. Batched decoding can change the arithmetic order, so two hosts at different slot counts may not produce identical readings; the floor of 0.7 similarity is far above that noise, and the pilot reports agreement by slot count to check it.

**Two thresholds.** BOINC and search need different things from a pair, so the design separates them:

- Validity (credit and a canonical result): the empty-return guard passes, both results finished, and agreeing regions are over half of the regions with text and hold at least 100 characters. This is crop-consensus v2 without "any disagreeing crop fails the pair"; a page of 300 regions would almost never pass v2 as it stands.
- Acceptance (the page may be loaded as a held `ours-xiaomi` reading): the share of the page's text, by characters, that agrees is at least `--acceptance`. The value is not fixed. The pilot measures the distribution and the Science Coordinator sets it; until then nothing is accepted.

A disagreeing region keeps LoC's text and is counted, not re-issued. A held page is published only if the Coordinator decides from two measurements pre-registered for the pilot: `quality_gain.py` (the drop in damage rate against LoC by cell of band, language and decade, at `--min-gain 0.02`, with the drop in qe-v1 `lm_oov` and the completeness gate's pass rate as further measures) and blind picks (`en_pick.py`, Xiaomi's win rate with a page-clustered bootstrap interval, and how often settled picks match truth on calibration items). Cells where the two disagree, or either is still measuring, stay on LoC.

**Pilot selection.** The 10,000 pages come from the worst tenth of English pages by qe-v1 (`qe_lm_oov`, the study's decision measure; higher is worse), leaving out pages Tesseract's worst-first wave has already fixed, stratified by decade and damage band in proportion to the pool.

- English: `qe_loc_scores.language = 'eng'` with `language_source = 'page'`, a valid qe-v1 row of at least 50 words.
- Damage bands, from `quality.page_summary.damage_rate` with #1401's cuts: `worst` over 0.25, `moderate` over 0.10, `low` otherwise. A low-damage page in the worst qe tenth stays, since where the two measures disagree is worth seeing.
- Fixed by Tesseract: the newest `ours-tesseract` output has a damage rate at least 0.02 below LoC's (`quality_gain.py`'s measure and `--min-gain`). Pages it read without that gain stay in and are flagged, as are pages it has not read.
- Each stratum takes its share, with a floor of 30 pages (`quality_gain.py`'s smallest interval) or the whole stratum if smaller. The order inside a stratum is a seeded hash, so the draw repeats; `pilot_select.py` trims the largest strata when the floors pass 10,000 and records the trim.

The query is `scripts/onprem/quality/pilot_selection.sql`. This replaces #1867's first draw from `wf1415-eng`; `pilot_select.py --wf1415-plan` records which pages both draws share so the two can be compared. Pages on disk come from earlier campaigns and are not representative, so each stratum is filled from disk where it can be and the rest is fetched through the paced LoC path.

**Still open.** Decided since the design: the validity rule, the qe-v1 pool, the 0.02 test for Tesseract, batch 109 with the `_x08p` classes in the same `usnm_qwen` app, and LoC text for disagreeing regions. Not yet decided:

1. The acceptance share, by characters or by regions and per band or one value. Proposed: set it from the pilot's agreeing-share distribution and the CER of agreeing against disagreeing regions on the calibration pages that have human truth.
2. Whether disagreeing regions should later join pooled re-issue, if [per-crop settlement](qwen-per-crop-settlement.md) is adopted. A re-read region would change a page already assembled.
3. How blind picks and `quality_gain.py` must agree (pooled and per band, or per decade too), and the calibration match rate the pickers must reach. The dry run had Xiaomi right on 96.2% of certain words with truth.
4. GPU memory reservation with more than one slot: the plan classes reserve 2,000 MB, and a task with several slots may use more. Either raise `gpu_ram_used_mb` per class or cap the slots at the reservation.
5. Credit for page units, which run 30 GPU-minutes or more at one slot.
6. Whether line boxes without `WC` are enough for the page API (#1907), or it should use the aligned word boxes in `blocks.json`, which not every word has.

## Calibration

`usnm-boinc quality calibrate` runs the three-cornered hat per gold crop over `--crops <crops.jsonl>` (gold crops with human transcriptions), two or more `--hyp ENGINE=FILE.jsonl` hypothesis files and optional `--readings <readings.jsonl>`, writing `calibration.csv`, `calibration.md` and `by-crop.csv` to `--out`: per reader, true CER, estimated CER, bias, MAE, Pearson and Spearman, without (`three-ocr`) and with (`three-ocr+vlm`) the vision-language reader. UNVERIFIED on the full multi-engine gold crop campaign.

## Measured

### Split-image disposable Docker acceptance

[Run 38787485639](https://github.com/tgoodyear/usnewsmap.com/actions/runs/38787485639) ([evidence](../../../boinc/apps/qwen/measurements/ci-38787485639.json); Linux/amd64, Docker 28.0.4, overlay2) measured both payloads; the jobs later failed at a default-network probe because the second daemon removed the host bridge, and the harness now uses a separate network namespace and an offline probe.

| Observed bytes                   | 2B CPU         | 8B GPU payload |
| -------------------------------- | -------------- | -------------- |
| Local gzip save/load stream      | 4,861,064,470  | 8,286,566,549  |
| Logical unpacked image           | 6,670,088,145  | 10,170,682,321 |
| Cold filesystem increase         | 6,725,922,816  | 10,226,704,384 |
| Sampled peak filesystem increase | 20,098,748,416 | 30,602,686,464 |

Sampled peaks plus 2 GiB workspace and 2 GiB reserve fit the 32 and 48 GiB bounds. Peaks are sampled at 100 ms and include other runner activity, so they are not exact upper bounds, and retained image size is not the cold extraction requirement. Limits of 6 GiB memory, no swap and 1024 PIDs (CPU quotas 4 and 2) passed for both; the synthetic 2B CPU reading peaked at 2,948,436 KiB child RSS. No NVIDIA inference ran. Pulls of published images, Podman extraction, native staging and live scheduler rejection still need the [authorized acceptance](#activation-and-acceptance-operator-authorization-required).

## Unconfirmed

- How far the hat's estimates are biased low on real pages, where readers fail on the same smudges (the calibration's question).
- How far the version 2 hat's `local_cer_sym` underestimates a badly garbled reader whose worst chunks don't place (they show as low `matched`, not error). No page-level transcription of a three-reader page exists yet.
- The crop-level estimate's agreement with the page-level one.
- Time and memory per unit on volunteers' hosts, and so the `create_work` bounds and the Qwen containers' limits.
- The Dice threshold for `usnm_qwen`, to be measured from the logged pairs.
