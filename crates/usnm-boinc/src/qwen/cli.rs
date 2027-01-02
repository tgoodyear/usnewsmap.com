//! The `usnm-boinc qwen` command line (#522): its clap definitions and the dispatch to
//! this module's stages. `main.rs` only names the group.
use anyhow::Context;
use clap::Subcommand;
use std::path::PathBuf;

#[derive(Subcommand)]
pub enum QwenCommands {
    /// Audit explicitly selected retained readings, never selecting a canonical result.
    Candidates {
        #[arg(long)]
        job: PathBuf,
        #[arg(long)]
        page: PathBuf,
        /// Directories written by `qwen check --keep`, at most 16.
        #[arg(long, required = true, num_args = 1..)]
        candidate: Vec<PathBuf>,
        #[arg(long)]
        out: PathBuf,
    },
    /// Stage public gold crops without sending reference text to volunteers.
    BenchmarkStage {
        #[arg(long)]
        crops: PathBuf,
        #[arg(long)]
        root: PathBuf,
        /// JSON Engine with immutable image/llama/weights digests and exactly one model.
        #[arg(long)]
        engine: PathBuf,
        #[arg(long, default_value_t = 20)]
        max_crops: usize,
        #[arg(long, default_value_t = 1800)]
        timeout_secs: u32,
        /// How each crop's doc id is spelled. Without it a new campaign gets `sample`, the
        /// dataset sample id of ADR-0026, and an existing root keeps the spelling it was
        /// staged with.
        #[arg(long, value_enum)]
        doc_ids: Option<crate::qwen::benchmark::DocIds>,
        /// The request version every job carries: 1 as before, 3 for Study 5's loop guard,
        /// 5 for Xiaomi-OCR-0. A campaign keeps the one it was staged with.
        #[arg(long, default_value_t = 1)]
        prompt_version: u32,
        /// Pin every job to the engine's one model, by name; without it the host's plan class
        /// chooses, as before.
        #[arg(long)]
        model: Option<String>,
        /// Crops a unit carries: 1, one unit per crop, as before; up to 32 packs consecutive
        /// crops into bundle units, each crop a page whose JPEG bytes are unchanged.
        #[arg(long, default_value_t = 1)]
        bundle_size: usize,
        /// Crops a bundle page carries: 1, as before; up to 64 puts consecutive crops of one
        /// language, group and dataset on a page, so a unit can hold up to 2,048 crops. Needs
        /// `--bundle-size` over 1 and a worker that reads job version 2 (pre-cut units); above
        /// 256 crops, 512 KiB of job or 4 MiB of readings, one after version 1.23.
        #[arg(long, default_value_t = 1)]
        crops_per_page: usize,
        /// Crops carry no reference text: collect writes readings and coverage, no CER/WER.
        #[arg(long)]
        unscored: bool,
    },
    /// Score canonical benchmark outputs; missing hypotheses count as deletions.
    BenchmarkCollect {
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        spool: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Cut each staged quality page's crops (the same seed) and write its unit.
    Stage {
        /// The usnm_quality staging root whose units to cut crops from.
        #[arg(long)]
        quality_root: PathBuf,
        /// Ordered JSON array of source doc_ids; never scan unrelated quality pages.
        /// --max-pages still bounds the new ones, so a longer list takes several runs.
        /// With --page-mode a list longer than --max-pages is refused.
        #[arg(long)]
        members: Option<PathBuf>,
        /// Needed with --members and --bundle-size above 1: packing takes every staged page of the
        /// root in no bundle yet, so a bundle can mix pages in and out of the list. `qwen submit
        /// --members` refuses such a bundle: submit the whole root.
        #[arg(long, requires = "members")]
        pack_whole_root: bool,
        #[arg(long)]
        root: PathBuf,
        /// The worker image's registry digest (sha256:...).
        #[arg(long)]
        engine_image: String,
        /// The llama.cpp server image it is built on (its USNM_QWEN_LLAMA_IMAGE).
        #[arg(long)]
        engine_llama: String,
        /// Its USNM_QWEN_WEIGHTS.
        #[arg(long)]
        engine_weights: String,
        /// GPU runtime per page, including all crops; allow slower volunteer GPUs.
        #[arg(long, default_value_t = 14_400)]
        gpu_timeout_secs: u32,
        #[arg(long, default_value_t = 7200)]
        cpu_timeout_secs: u32,
        /// Output tokens allowed per 1,000 square pixels of crop.
        #[arg(long, default_value_t = 4)]
        max_tokens_per_1000px2: u32,
        /// The request version to stage. Every dispatchable app version must read it.
        /// Defaults to 5 with a Xiaomi-OCR-0 `--model`, else 1.
        #[arg(long)]
        prompt_version: Option<u32>,
        /// Pin every staged job to this model, by name (`xiaomi-ocr-0-q8`,
        /// `qwen3-vl-8b-q4km`, `qwen3-vl-2b-q8`); hosts refuse to read it with
        /// any other. Without it the host's plan class chooses, as before.
        #[arg(long)]
        model: Option<String>,
        #[arg(long, default_value_t = 20)]
        max_pages: usize,
        /// Pack staged pages into multi-page bundle workunits of up to this many pages (1 to 32),
        /// each bundle's qwen.json within the 512 KiB the workers read.
        #[arg(long, default_value_t = 1)]
        bundle_size: usize,
        /// With bundles, `qwen compare --pages`'s directory: pack again each page a
        /// `page-v1` verdict settled as disagreed, once (#1435).
        #[arg(long)]
        page_records: Option<PathBuf>,
        /// With bundles, hold a run's under-filled last bundle (under half the
        /// pages and crops) for the next run's pages, up to this many seconds;
        /// 0 publishes it at once (#1435).
        #[arg(long, default_value_t = 21_600)]
        max_hold_secs: u64,
        /// Which lines are wide enough to crop: `fixed-600` (the gold set's recipe, the
        /// default) or `block-share-60` (at least 60% of the line's text block, Science's rule
        /// for 7 to 8 column papers). A root holds one rule; it records any but the default.
        #[arg(long, default_value = "fixed-600")]
        crop_rule: usnm_ocr_quality::crops::WidthRule,
        /// The resolution the feed staged the root's page images at: `half` (the default, a JP2
        /// over 4,000 px decoded at half size) or `full` (the feed's `--full-res`). A root holds
        /// one; collectors tag every reading `crop_res` from it.
        #[arg(long, value_enum, default_value_t = super::stage::CropRes::Half)]
        crop_res: super::stage::CropRes,
        /// With `--bundle-size` over 1, cut each bundle's crops now and ship those images
        /// instead of the pages (#2089). `png` is the supported format: lossless, so the model
        /// reads the same pixels. `jpeg` is experimental and not for production units: the
        /// model reads a re-encoded image, and it stays experimental until the equivalence
        /// test recorded on #2089 passes. A bundle that would not be smaller ships its pages.
        /// Hosts on an app version from before pre-cut units fail them, so use it only once
        /// every dispatchable app version reads them. Not for `--page-mode`, and refused on a
        /// root the refill controller admits from (one with an `audit.json`).
        #[arg(long, value_enum)]
        precut: Option<super::stage::SnippetFormat>,
        /// Xiaomi-OCR-0 page mode (#1998): one region per LoC text block (long blocks split at
        /// line boundaries), every region of the page read, small pages packed into bundles.
        /// Reads the page and ALTO from `--quality-root` and fetches nothing. Pins the model to
        /// `xiaomi-ocr-0-q8`; `--bundle-size`, `--page-records`, `--max-hold-secs` and the
        /// timeouts do not apply (a page's deadline comes from its LoC characters).
        #[arg(long, requires = "campaign")]
        page_mode: bool,
        /// With `--page-mode`, the campaign id (`x08-eng-pilot`): the units' group and in each
        /// page's `page-mode.json`. A root holds one campaign.
        #[arg(long, requires = "page_mode")]
        campaign: Option<String>,
        /// With `--page-mode`, the pilot selection's strata (`pilot_select.py`'s `strata.json`),
        /// recorded in each page's `page-mode.json`.
        #[arg(long, requires = "page_mode")]
        strata: Option<PathBuf>,
        /// With `--page-mode`, the most LoC characters in a region.
        #[arg(long, default_value_t = 1500, requires = "page_mode")]
        region_chars: usize,
        /// With `--page-mode`, blocks with fewer LoC characters are not read.
        #[arg(long, default_value_t = 3, requires = "page_mode")]
        min_chars: usize,
        /// With `--page-mode`, the longest side of a region's box in page pixels. Not measured
        /// yet: set it from the first units' `gpu_mem_peak_mib`.
        #[arg(long, default_value_t = 2048, requires = "page_mode")]
        max_side_px: u32,
        /// With `--page-mode`, characters a second of the fastest admitted class; a page that
        /// it would read in under `--min-unit-secs` is packed with others.
        #[arg(long, default_value_t = 22.0, requires = "page_mode")]
        fastest_cps: f64,
        /// With `--page-mode`, characters a second of the slowest admitted class, for the
        /// deadline. A page whose deadline would pass four hours is not staged.
        #[arg(long, default_value_t = 10.0, requires = "page_mode")]
        slowest_cps: f64,
        /// With `--page-mode`, the shortest a unit should take on the fastest class.
        #[arg(long, default_value_t = 300, requires = "page_mode")]
        min_unit_secs: u32,
        /// With `--page-mode`, the most pages in a bundle (1 to 4).
        #[arg(long, default_value_t = 4, requires = "page_mode")]
        pack_pages: usize,
        /// With `--page-mode`, publish a last bundle that cannot fill a unit instead of holding
        /// its pages for the next run.
        #[arg(long, requires = "page_mode")]
        flush_short: bool,
    },
    /// Hand staged units to create_work, two results each.
    Submit {
        /// Ordered JSON array of source doc_ids; never publish unrelated pending jobs.
        #[arg(long)]
        members: Option<PathBuf>,
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        project: PathBuf,
        #[arg(long, default_value_t = 20)]
        max_units: usize,
        #[arg(long, value_enum, default_value_t = crate::qwen::submit::Target::Container)]
        target: crate::qwen::submit::Target,
        #[arg(long)]
        model_dir: Option<PathBuf>,
        /// Stage and verify the shared model files against weights.lock, record the check in the
        /// root, submit nothing, and exit. It takes no step lock; run it before the submission
        /// that does.
        #[arg(long, conflicts_with = "models_prechecked")]
        models_only: bool,
        /// The model files were verified by an earlier `--models-only` run on this root: accept a
        /// staged file that has not changed since instead of hashing several GiB again, hash one
        /// that has, and fail on one that is missing or wrong.
        #[arg(long)]
        models_prechecked: bool,
        /// Submit although every plan class that could take these units is closed. Only for a set
        /// whose range is opened straight after: until then nobody is given its work.
        #[arg(long)]
        before_opening: bool,
        /// Submit units that app versions up to 1.23 refuse: a sample bundle over 256 crops,
        /// or any unit over 512 KiB of qwen.json or 14,400 s. Without it such a unit stops the submission. Pass it once
        /// every version that takes the target's batch is newer. The container targets refuse such
        /// a unit either way.
        #[arg(long)]
        large_units: bool,
    },
    /// Write a unit from a local page and ALTO, to check a host or the image without LoC or BOINC.
    /// Inside the worker image the engine values default to the image's own.
    LocalUnit {
        #[arg(
            long,
            required_unless_present = "synthetic",
            conflicts_with = "synthetic"
        )]
        image: Option<PathBuf>,
        #[arg(
            long,
            required_unless_present = "synthetic",
            conflicts_with = "synthetic"
        )]
        alto: Option<PathBuf>,
        /// Use the built-in synthetic page (two lines of block capitals) instead of --image and --alto.
        #[arg(long)]
        synthetic: bool,
        #[arg(long)]
        dir: PathBuf,
        #[arg(
            long,
            default_value = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
        )]
        engine_image: String,
        #[arg(long, env = "USNM_QWEN_LLAMA_IMAGE")]
        engine_llama: String,
        #[arg(long, env = "USNM_QWEN_WEIGHTS")]
        engine_weights: String,
        #[arg(long, default_value_t = 522)]
        crop_seed: u64,
        #[arg(long, default_value_t = 12)]
        k_crops: u32,
        #[arg(long, default_value_t = 1800)]
        timeout_secs: u32,
        #[arg(long, default_value_t = 4)]
        max_tokens_per_1000px2: u32,
    },
    /// Print llama-server's version and the model files in the image, without loading a model.
    Probe,
    /// script_validator's init script: check one result (three files); --keep copies it there.
    Check {
        #[arg(long, num_args = 3, required = true)]
        files: Vec<PathBuf>,
        #[arg(long)]
        keep: Option<PathBuf>,
        /// The BOINC project whose download tree holds the unit's `qwen.json`
        /// (`bin/dir_hier_path`), for the empty-return guard to tell which
        /// crops LoC's text also has blank.
        #[arg(long)]
        project: Option<PathBuf>,
        /// The unit's `qwen.json` itself, in place of `--project`.
        #[arg(long)]
        job: Option<PathBuf>,
    },
    /// Collect a page-mode root (#1998): assemble each judged page from LoC's ALTO and the
    /// canonical result into a HELD directory with `blocks.json`, and write the
    /// `ours-xiaomi` `ocr_outputs.jsonl` and `vlm_page_cost.jsonl` rows. Writes nothing to
    /// ocr-local, ocr-out or search.
    PageCollect {
        /// The page-mode staging root (`stage --page-mode --root`).
        #[arg(long)]
        root: PathBuf,
        /// The `usnm_quality` staging root the pages were cut from (for LoC's ALTO).
        #[arg(long)]
        quality_root: PathBuf,
        /// Where batch-109 canonical results land.
        #[arg(long)]
        spool: PathBuf,
        /// The directory `compare --crop-states` writes.
        #[arg(long)]
        crop_states: PathBuf,
        /// `check --keep`'s directory of every checked result, for cost rows.
        #[arg(long)]
        seen: Option<PathBuf>,
        /// The held root. Never under ocr-local, ocr-out, ocr-sync or search.
        #[arg(long)]
        held: PathBuf,
        /// The share of a page's text regions that agree, by characters, a page needs to be
        /// marked accepted (0 to 1). Unset until the Science Coordinator sets it: then no page
        /// is accepted.
        #[arg(long)]
        acceptance: Option<f64>,
    },
    /// Every bundle page under --root with its own pair verdict (JSON Lines).
    PageLedger {
        #[arg(long)]
        root: PathBuf,
        /// The directory `compare --pages` writes to.
        #[arg(long)]
        pages: PathBuf,
    },
    /// script_validator's compare script: two results of one unit; --log appends the pair.
    Compare {
        #[arg(long, num_args = 3, required = true)]
        files: Vec<PathBuf>,
        #[arg(long, num_args = 3, required = true)]
        files2: Vec<PathBuf>,
        #[arg(long, default_value_t = usnm_ocr_contract::qwen::PROBE_MIN_DICE)]
        min_dice: f64,
        #[arg(long)]
        log: Option<PathBuf>,
        /// Keep each bundle page's verdict and both readings of it here.
        #[arg(long)]
        pages: Option<PathBuf>,
        /// The rule that decides the pair. `strict-v1` is the rule in force.
        #[arg(long, value_enum, default_value_t = super::validate::Rule::StrictV1)]
        rule: super::validate::Rule,
        /// What settles a bundle unit: `unit` (every page) or `page-v1`
        /// (each page on its own; needs `--pages`).
        #[arg(long, value_enum, default_value_t = super::validate::BundleVerdict::Unit)]
        bundle_verdict: super::validate::BundleVerdict,
        /// Under `crop-consensus-v2`, keep each pair's crop states here.
        #[arg(long)]
        crop_states: Option<PathBuf>,
        /// Judge a page-mode unit (its `qwen.json`, found by `--job` or `--project`, has
        /// `page_mode`) by this rule instead of `--rule`: `page-blocks-v1` (#1998). Any other
        /// unit keeps `--rule`. Needs `--crop-states` when it applies.
        #[arg(long, value_enum)]
        page_rule: Option<PageRule>,
        /// The unit's `qwen.json`, for the page rule's empty-return guard and to tell a
        /// page-mode unit.
        #[arg(long)]
        job: Option<PathBuf>,
        /// The BOINC project whose download tree holds the unit's `qwen.json`.
        #[arg(long)]
        project: Option<PathBuf>,
    },
    /// Measure the crop-consensus-v2 floor on crops with human transcriptions, offline.
    Grounded {
        /// JSON Lines of `{id, source, lang, ref}`.
        #[arg(long)]
        refs: PathBuf,
        /// `NAME=PATH`, JSON Lines of `{id, text}`; repeatable.
        #[arg(long = "reader", required = true, value_parser = named_path)]
        readers: Vec<(String, PathBuf)>,
        /// `A:B`, two reader names; repeatable.
        #[arg(long = "pair", required = true, value_parser = reader_pair)]
        pairs: Vec<(String, String)>,
        /// A reader whose error on each crop bands it `clean`, `fair` or `poor`.
        #[arg(long)]
        legibility: Option<PathBuf>,
        #[arg(long, default_value_t = 0.10)]
        good_cer: f64,
        #[arg(long, default_value_t = 0.50)]
        bad_cer: f64,
        /// Another floor for the rule (and the Dice it is compared with).
        #[arg(long, default_value_t = super::consensus::Params::IN_RULE.floor)]
        floor: f64,
        #[arg(long, default_value_t = 1434)]
        seed: u64,
        #[arg(long)]
        out: PathBuf,
        /// Also write one JSON line per crop and pair here.
        #[arg(long)]
        crops: Option<PathBuf>,
    },
    /// Measure validator rules against retained results, offline, with negative controls.
    Replay {
        /// The directory `check --keep` writes to.
        #[arg(long)]
        seen: PathBuf,
        #[arg(long, default_value = "qwen3-vl-8b-q4km")]
        model: String,
        #[arg(long, default_value_t = 1420)]
        seed: u64,
        /// Random cross-page pairs and random crop pairs per control.
        #[arg(long, default_value_t = 2000)]
        controls: usize,
        #[arg(long)]
        out: PathBuf,
    },
    /// Print a Markdown table of the kept results and the logged pairs.
    Summary {
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        seen: PathBuf,
        #[arg(long)]
        pairs: PathBuf,
    },
}

/// `qwen compare --page-rule`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum)]
pub enum PageRule {
    PageBlocksV1,
}

pub async fn run(command: QwenCommands) -> anyhow::Result<()> {
    use crate::qwen as x;
    match command {
        QwenCommands::Candidates {
            job,
            page,
            candidate,
            out,
        } => {
            x::candidates::run(&job, &page, &candidate, &out)?;
        }
        QwenCommands::BenchmarkStage {
            crops,
            root,
            engine,
            max_crops,
            timeout_secs,
            doc_ids,
            prompt_version,
            model,
            bundle_size,
            crops_per_page,
            unscored,
        } => {
            let engine = serde_json::from_slice(&std::fs::read(engine)?)?;
            let staged = x::benchmark::stage(&x::benchmark::Options {
                crops,
                root,
                engine,
                max_crops,
                timeout_secs,
                doc_ids,
                prompt_version,
                model,
                bundle_size,
                crops_per_page,
                unscored,
            })?;
            eprintln!("{staged} benchmark units staged");
        }
        QwenCommands::BenchmarkCollect { root, spool, out } => {
            let summary = x::benchmark::collect(&root, &spool, &out)?;
            eprintln!("{}", serde_json::to_string(&summary)?);
        }
        QwenCommands::Stage {
            quality_root,
            members,
            pack_whole_root,
            root,
            engine_image,
            engine_llama,
            engine_weights,
            gpu_timeout_secs,
            cpu_timeout_secs,
            max_tokens_per_1000px2,
            prompt_version,
            model,
            max_pages,
            bundle_size,
            page_records,
            max_hold_secs,
            crop_rule,
            crop_res,
            precut,
            page_mode,
            campaign,
            strata,
            region_chars,
            min_chars,
            max_side_px,
            fastest_cps,
            slowest_cps,
            min_unit_secs,
            pack_pages,
            flush_short,
        } => {
            if page_mode {
                // Page mode reads whole text blocks, not crops, and claims no root markers:
                // refuse the crop options rather than drop them silently.
                anyhow::ensure!(
                    crop_rule == usnm_ocr_quality::crops::WidthRule::default()
                        && crop_res == super::stage::CropRes::Half
                        && precut.is_none(),
                    "--crop-rule, --crop-res and --precut are for crop staging, not --page-mode"
                );
                let model = model.unwrap_or_else(|| x::XIAOMI_MODEL.to_owned());
                let (models, _) = x::stage_reader(Some(&model), prompt_version)?;
                let s = x::page_mode::run(
                    &x::page_mode::Options {
                        quality_root,
                        root,
                        engine: usnm_ocr_contract::qwen::Engine {
                            image: engine_image,
                            llama: engine_llama,
                            models,
                            weights: engine_weights,
                        },
                        campaign: campaign.context("--page-mode needs --campaign")?,
                        params: x::page_mode::Params {
                            region_chars,
                            min_chars,
                            max_side_px,
                            fastest_cps,
                            slowest_cps,
                            min_unit_secs,
                            pack_pages,
                        },
                        max_tokens_per_1000px2,
                        max_pages,
                        strata,
                        flush_short,
                    },
                    members.as_deref(),
                )?;
                eprintln!("{s:?}");
                return Ok(());
            }
            let (models, prompt_version) = x::stage_reader(model.as_deref(), prompt_version)?;
            let s = x::stage::run_selected(
                &x::stage::Options {
                    quality_root,
                    root,
                    engine: usnm_ocr_contract::qwen::Engine {
                        image: engine_image,
                        llama: engine_llama,
                        models,
                        weights: engine_weights,
                    },
                    gpu_timeout_secs,
                    cpu_timeout_secs,
                    max_tokens_per_1000px2,
                    prompt_version,
                    model,
                    max_pages,
                    bundle_size,
                    page_records,
                    max_hold_secs,
                    crop_rule,
                    crop_res,
                    precut,
                },
                members.as_deref(),
                pack_whole_root,
            )
            .await?;
            eprintln!("{s:?}");
        }
        QwenCommands::Submit {
            members,
            root,
            project,
            max_units,
            target,
            model_dir,
            models_only,
            models_prechecked,
            before_opening,
            large_units,
        } => {
            let opts = x::submit::Options {
                root,
                project,
                max_units,
                target,
                model_dir,
                models: if models_prechecked {
                    x::submit::Models::Prechecked
                } else {
                    x::submit::Models::Verify
                },
                before_opening,
                large_units,
            };
            if models_only {
                x::submit::stage_shared_models(&opts).await?;
                eprintln!("models staged");
                return Ok(());
            }
            let s = x::submit::run_selected(&opts, members.as_deref()).await?;
            eprintln!("{s:?}");
            // For a step that must know whether every unit has its receipt.
            println!("{}", serde_json::to_string(&s)?);
        }
        QwenCommands::LocalUnit {
            image,
            alto,
            synthetic,
            dir,
            engine_image,
            engine_llama,
            engine_weights,
            crop_seed,
            k_crops,
            timeout_secs,
            max_tokens_per_1000px2,
        } => {
            let engine = usnm_ocr_contract::qwen::Engine {
                image: engine_image,
                llama: engine_llama,
                models: x::default_models(),
                weights: engine_weights,
            };
            let j = if synthetic {
                x::stage::synthetic_unit(
                    &dir,
                    engine,
                    k_crops,
                    timeout_secs,
                    max_tokens_per_1000px2,
                )?
            } else {
                x::stage::local_unit(
                    &image.context("--image")?,
                    &alto.context("--alto")?,
                    &dir,
                    engine,
                    crop_seed,
                    k_crops,
                    timeout_secs,
                    max_tokens_per_1000px2,
                )?
            };
            println!("{}", j.id);
        }
        QwenCommands::Probe => print!("{}", x::work::probe()),
        QwenCommands::Check {
            files,
            keep,
            project,
            job,
        } => x::validate::check_with(
            &files,
            keep.as_deref(),
            x::validate::Guard {
                job: job.as_deref(),
                project: project.as_deref(),
            },
        )?,
        QwenCommands::Compare {
            files,
            files2,
            min_dice,
            log,
            pages,
            rule,
            bundle_verdict,
            crop_states,
            page_rule,
            job,
            project,
        } => {
            let (rule, guard_job) = x::validate::resolve_page_rule(
                &files,
                rule,
                page_rule.is_some(),
                job.as_deref(),
                project.as_deref(),
            )?;
            x::validate::compare_with(
                &files,
                &files2,
                x::validate::Compare {
                    min_dice,
                    rule,
                    bundle_verdict,
                    log: log.as_deref(),
                    pages: pages.as_deref(),
                    crop_states: crop_states.as_deref(),
                    guard_job: guard_job.as_deref(),
                },
            )?
        }
        QwenCommands::Grounded {
            refs,
            readers,
            pairs,
            legibility,
            good_cer,
            bad_cer,
            floor,
            seed,
            out,
            crops,
        } => {
            let got = x::grounded::run(&x::grounded::Options {
                refs: &refs,
                readers: &readers,
                pairs: &pairs,
                legibility: legibility.as_deref(),
                good_cer,
                bad_cer,
                floor,
                seed,
                out: &out,
                crops: crops.as_deref(),
            })?;
            print!("{}", x::grounded::table(&got));
        }
        QwenCommands::Replay {
            seen,
            model,
            seed,
            controls,
            out,
        } => x::replay::run(&seen, &model, seed, controls, &out)?,
        QwenCommands::PageCollect {
            root,
            quality_root,
            spool,
            crop_states,
            seen,
            held,
            acceptance,
        } => {
            let s = x::page_collect::run(&x::page_collect::Options {
                root,
                quality_root,
                spool,
                crop_states,
                seen,
                held,
                acceptance,
                weights_lock: x::page_collect::WEIGHTS_LOCK.to_owned(),
            })?;
            println!("{}", serde_json::to_string(&s)?);
        }
        QwenCommands::PageLedger { root, pages } => {
            for p in x::ledger::run(&root, &pages)? {
                println!("{}", serde_json::to_string(&p)?);
            }
        }
        QwenCommands::Summary { root, seen, pairs } => {
            print!("{}", x::summary::run(&root, &seen, &pairs)?)
        }
    }
    Ok(())
}

fn named_path(s: &str) -> Result<(String, PathBuf), String> {
    let (name, path) = s.split_once('=').ok_or("expected NAME=PATH")?;
    if name.is_empty() || path.is_empty() {
        return Err("expected NAME=PATH".into());
    }
    Ok((name.to_owned(), PathBuf::from(path)))
}

fn reader_pair(s: &str) -> Result<(String, String), String> {
    let (a, b) = s.split_once(':').ok_or("expected A:B")?;
    if a.is_empty() || b.is_empty() {
        return Err("expected A:B".into());
    }
    Ok((a.to_owned(), b.to_owned()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;

    #[derive(Parser)]
    struct Cli {
        #[command(subcommand)]
        command: QwenCommands,
    }

    fn stage(extra: &[&str]) -> QwenCommands {
        let tmp = std::env::temp_dir();
        let root = tmp.join("usnm-qwen-cli-test-root");
        let quality = tmp.join("usnm-qwen-cli-test-quality");
        let mut args = vec![
            "t".to_owned(),
            "stage".into(),
            "--quality-root".into(),
            quality.display().to_string(),
            "--root".into(),
            root.display().to_string(),
            "--engine-image".into(),
            format!("sha256:{}", "a".repeat(64)),
            "--engine-llama".into(),
            format!("sha256:{}", "b".repeat(64)),
            "--engine-weights".into(),
            format!("sha256:{}", "c".repeat(64)),
            "--page-mode".into(),
            "--campaign".into(),
            "x08-test".into(),
        ];
        args.extend(extra.iter().map(|s| (*s).to_owned()));
        Cli::try_parse_from(args).unwrap().command
    }

    #[test]
    fn benchmark_stage_leaves_the_doc_id_spelling_open_unless_given() {
        use crate::qwen::benchmark::DocIds;
        for (extra, want) in [
            (&[][..], None),
            (&["--doc-ids", "legacy"][..], Some(DocIds::Legacy)),
            (&["--doc-ids", "sample"][..], Some(DocIds::Sample)),
        ] {
            let args = ["t", "benchmark-stage", "--crops", "c", "--root", "r"];
            let args = args.iter().chain(&["--engine", "e"]).chain(extra);
            let QwenCommands::BenchmarkStage { doc_ids, .. } =
                Cli::try_parse_from(args).unwrap().command
            else {
                panic!("not benchmark-stage");
            };
            assert_eq!(doc_ids, want, "{extra:?}");
        }
    }

    #[tokio::test]
    async fn page_mode_refuses_the_crop_options() {
        // Page mode reads whole text blocks and claims no root marker, so it refuses the crop
        // options instead of dropping them.
        for extra in [
            &["--crop-res", "full"][..],
            &["--crop-rule", "block-share-60"][..],
        ] {
            let err = run(stage(extra)).await.unwrap_err();
            assert!(
                err.to_string().contains("not --page-mode"),
                "{extra:?}: {err}"
            );
        }
    }
}
