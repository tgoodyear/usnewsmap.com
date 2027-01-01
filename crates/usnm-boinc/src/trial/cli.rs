//! The `usnm-boinc trial` command line: its clap definitions and the dispatch to this module's
//! stages. `main.rs` only names the group.
use super::limits::{FreeBytes, Limits, GB, MAX_TRIAL_BYTES, MAX_UNFINISHED, MIN_FREE_BYTES};
use clap::Subcommand;
use std::path::PathBuf;

#[derive(Subcommand)]
pub enum TrialCommands {
    /// Write a campaign's jobs and manifest from a list of pages with their scans and models.
    Stage {
        /// The campaign's own directory, which must not hold a campaign yet.
        #[arg(long)]
        root: PathBuf,
        /// The directories the scans' paths in --pages start from, separated by colons. The
        /// first that holds a scan is used. Only read.
        #[arg(long, required = true, value_delimiter = ':')]
        scans: Vec<PathBuf>,
        /// JSON lines: doc_id, scan (a path under a directory of --scans) and, when known,
        /// production_text_sha256.
        #[arg(long)]
        pages: PathBuf,
        /// A model to send, as name=path of its .traineddata file. Give it once for each model.
        #[arg(long = "model", required = true, value_parser = model)]
        models: Vec<(String, PathBuf)>,
        /// 1 to 41 of [a-z0-9-], not first a dash.
        #[arg(long)]
        campaign: String,
        /// The worker image's full digest (sha256:...), the pinned engine build.
        #[arg(long)]
        engine_image: String,
        /// The file /opt/tessdata/models.lock out of that image. The control's checksum is read
        /// from it.
        #[arg(long)]
        engine_models_lock: PathBuf,
        /// The Tesseract image the worker image was built on (its TESSERACT_IMAGE). Give it once
        /// for each processor kind the worker image has.
        #[arg(long = "engine-base", required = true)]
        engine_bases: Vec<String>,
        #[arg(long, default_value = "5.5.0")]
        engine_version: String,
        /// The deadline of one reading.
        #[arg(long, default_value_t = 1200)]
        timeout_secs: u32,
        #[arg(long, default_value_t = 100)]
        max_pages: usize,
    },
    /// Submit staged units with stock create_work, one result each, in the trials' own batch.
    Submit {
        #[arg(long)]
        root: PathBuf,
        /// The directories the scans were staged from, separated by colons.
        #[arg(long, required = true, value_delimiter = ':')]
        scans: Vec<PathBuf>,
        #[arg(long)]
        project: PathBuf,
        /// The usnm_ocr version every unit is pinned to. It must be one that reads trials.
        #[arg(long)]
        app_version_num: u32,
        #[arg(long)]
        max_units: usize,
        /// Send this run's units to one computer only.
        #[arg(long)]
        target_host: Option<u64>,
        /// The workunits' priority, at most the bulk's 0.
        #[arg(long, default_value_t = 0, allow_negative_numbers = true)]
        priority: i32,
        /// The most that all trial files in the download tree may take, in GB. At most 20.
        #[arg(long, default_value_t = MAX_TRIAL_BYTES / GB)]
        max_trial_gb: u64,
        /// What the download filesystem keeps free after the copy, in GB. At least 150.
        #[arg(long, default_value_t = MIN_FREE_BYTES / GB)]
        min_free_gb: u64,
        /// The most trial units without a result, those of every campaign. At most 1200.
        #[arg(long, default_value_t = MAX_UNFINISHED)]
        max_unfinished: usize,
    },
    /// Copy a campaign's results out of the assimilator's spool, for study only.
    Collect {
        #[arg(long)]
        root: PathBuf,
        /// The BOINC project. Its results/7301, the trials' own batch, is the spool.
        #[arg(long)]
        project: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
}

fn model(s: &str) -> Result<(String, PathBuf), String> {
    let (name, path) = s.split_once('=').ok_or("expected name=path")?;
    usnm_ocr_contract::trial::check_model_name(name).map_err(|e| e.to_string())?;
    Ok((name.to_owned(), path.into()))
}

pub async fn run(command: TrialCommands) -> anyhow::Result<()> {
    run_with(command, &usnm_ocr_worker::disk::free_bytes).await
}

/// [`run`], with the free space a submit sees from `free`.
pub(super) async fn run_with(command: TrialCommands, free: FreeBytes<'_>) -> anyhow::Result<()> {
    use crate::trial as x;
    match command {
        TrialCommands::Stage {
            root,
            scans,
            pages,
            models,
            campaign,
            engine_image,
            engine_models_lock,
            engine_bases,
            engine_version,
            timeout_secs,
            max_pages,
        } => {
            let s = x::stage::run(&x::stage::Options {
                root,
                scans,
                pages,
                models,
                campaign,
                engine_image,
                engine_models_lock,
                engine_bases,
                engine_version,
                timeout_secs,
                max_pages,
            })?;
            eprintln!("{s:?}");
        }
        TrialCommands::Submit {
            root,
            scans,
            project,
            app_version_num,
            max_units,
            target_host,
            priority,
            max_trial_gb,
            min_free_gb,
            max_unfinished,
        } => {
            let opts = x::submit::Options {
                root,
                scans,
                project,
                app_version_num,
                max_units,
                target_host,
                priority,
                limits: Limits::new(max_trial_gb, min_free_gb, max_unfinished)?,
            };
            let mut s = x::submit::Summary::default();
            let run = x::submit::run(&opts, free, &mut s).await;
            // Before the error: the pages it skipped are named nowhere else.
            eprintln!("{s:?}");
            run?;
            anyhow::ensure!(
                s.skipped.is_empty(),
                "{} page(s) not sent, for the reasons above",
                s.skipped.len()
            );
        }
        TrialCommands::Collect { root, project, out } => {
            let s = x::collect::run(&x::collect::Options { root, project, out })?;
            eprintln!("{s:?}");
        }
    }
    Ok(())
}
