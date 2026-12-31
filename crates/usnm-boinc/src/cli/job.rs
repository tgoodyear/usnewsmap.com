//! The commands that carry one reserved job from export to publication: `export`,
//! `prepare-download`, `submit`, `reconcile`, `collect` and `status` (the submission and
//! publication journal), and `work`, which runs a page inside the pinned worker container. Their
//! clap definitions and the dispatch live here; `main.rs` only names them, and each variant's
//! help text is the doc comment on that variant there.
use crate::{records, ExportOptions};
use anyhow::Context;
use clap::{Args, ValueEnum};
use std::{path::PathBuf, sync::Arc};
use usnm_state::{
    docs::{DocStore, FileDocs},
    state::State,
};

#[derive(Args)]
pub struct ExportArgs {
    #[arg(long)]
    manifest: PathBuf,
    /// Text file: one canonical page key per line, at most 500 pages, from one batch unless
    /// --page-batches names each page's.
    #[arg(long)]
    pages: PathBuf,
    /// The pages' base batch.
    #[arg(long, required_unless_present = "page_batches")]
    batch: Option<String>,
    /// With --claims, in place of --batch: a text file of `<page key> <base batch>` lines, one
    /// for each page in --pages and no other (#2387). One run then takes queue-fed pages from
    /// many base batches, with one ledger read for all of them. The run doesn't take the
    /// `ocr-sync` lock. Each page's claim must name the batch given here.
    #[arg(long, requires = "claims", conflicts_with_all = ["batch", "line_read"])]
    page_batches: Option<PathBuf>,
    #[arg(long)]
    scans: PathBuf,
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    plan: String,
    #[arg(long)]
    image: String,
    /// The page deadline the volunteer's Tesseract gets (the job's `engine.timeout_secs`, at
    /// most 3600). 1800: a dense 1860s page ran past 600 s on every host (#1159).
    #[arg(long, default_value_t = 1800)]
    timeout_secs: u32,
    /// A directory of `claim pull` files (`<doc_id>.json`) for these pages: they came off
    /// the work queues, so each job keeps its queue message and ledger row.
    #[arg(long)]
    claims: Option<PathBuf>,
    /// A dead-lettered job of this plan whose page an operator retries with another deadline
    /// (`claim deadline-retry`, #1417); repeat for more. Its journal and its
    /// `deadline-retry/<message_sha256>.json` are under --root; the selected page's job takes
    /// the recorded deadline in place of the one the plan journaled for the page.
    #[arg(long = "deadline-retry", requires = "claims")]
    deadline_retries: Vec<String>,
    #[arg(long)]
    curated_url: String,
    #[arg(long)]
    reference_url: String,
    #[arg(long, required_unless_present = "cosmos", conflicts_with = "cosmos")]
    state_file: Option<PathBuf>,
    #[arg(long)]
    cosmos: Option<String>,
    /// Read only the page's lines in this language, one LoC ALTO line box at a time at PSM 13,
    /// with its line model (#1621): `chr`. A page without such lines is skipped and reported.
    #[arg(long, conflicts_with_all = ["claims", "deadline_retries"])]
    line_read: Option<String>,
    /// LoC's bulk OCR archives unpacked (`<lccn>/<yyyy>/<mm>/<dd>/ed-<n>/seq-<m>/ocr.xml`),
    /// for --line-read. With --line-boxes it is only a check: a page LoC holds is refused.
    #[arg(long, requires = "line_read")]
    loc_alto: Option<PathBuf>,
    /// With --line-read, for pages with no LoC text (#1622): the line finder's boxes, one
    /// `ghn/<local id>/boxes.jsonl` a page, from the staging step
    /// (`scripts/ocr-survey/chr_ghn_layout/ghn_boxes.py`). Every page in --pages is then a
    /// GHN page's wire key (`ghn` before its LCCN), no native ledger row is reserved, and
    /// `import` holds the assembled page under rule `line-assemble-v1`.
    #[arg(long, requires = "line_read")]
    line_boxes: Option<PathBuf>,
    /// With --line-read: read each word of a line in its script (#1666). The line model reads
    /// the line, and the English model reads the words that are Latin. The job's profile is
    /// `chr_phoenix+eng` and its pages are decided by `line-merge-v2`. A worker built before
    /// this refuses the job.
    #[arg(long, requires = "line_read")]
    line_words: bool,
    /// Every job cuts its page into column strips at the gutters and reads each strip (#2467,
    /// the job's `engine.column_cut`). Tesseract page jobs only; a worker built before this
    /// refuses the job.
    #[arg(long, conflicts_with = "line_read")]
    column_cut: bool,
    /// With --column-cut: the selected pages on the plan's pinned re-read list (#2122), one
    /// canonical page key a line like --pages, each one among them, or an empty file when none
    /// is. Each is a column-cut re-read: its record carries the list's sha256, its published
    /// ALTO the note, and the release serves it over the page's other reads. A queue-fed page's
    /// reservation must carry the mark this gives it; without this flag none may be marked.
    #[arg(long, requires_all = ["column_cut", "reread_list_sha256"])]
    reread_pages: Option<PathBuf>,
    /// The re-read list's sha256, as the plan pins it (the scheduler checks the list).
    #[arg(long, requires = "reread_pages")]
    reread_list_sha256: Option<String>,
    /// Check each scan, but leave it out of its job's directory: the jobs are submitted from the
    /// scans themselves.
    #[arg(long)]
    no_page_copy: bool,
}

pub async fn export(args: ExportArgs) -> anyhow::Result<()> {
    let ExportArgs {
        manifest,
        pages,
        batch,
        scans,
        root,
        plan,
        image,
        timeout_secs,
        claims,
        deadline_retries,
        page_batches,
        curated_url,
        reference_url,
        state_file,
        cosmos,
        line_read,
        loc_alto,
        line_boxes,
        line_words,
        column_cut,
        reread_pages,
        reread_list_sha256,
        no_page_copy,
    } = args;
    let docs: Arc<dyn DocStore> = if let Some(endpoint) = cosmos {
        usnm_state::docs::open_endpoint(&endpoint)?
    } else {
        Arc::new(FileDocs::open(
            state_file.context("--state-file required")?,
        )?)
    };
    let store = usnm_store::open(&curated_url)?;
    let reference = usnm_store::open(&reference_url)?;
    for id in crate::export(
        &ExportOptions {
            manifest,
            pages,
            batch: batch.unwrap_or_default(),
            scans,
            root,
            plan,
            image,
            timeout_secs,
            claims,
            deadline_retries,
            page_batches,
            line_read,
            loc_alto,
            line_boxes,
            line_words,
            column_cut,
            reread_pages: reread_pages.zip(reread_list_sha256),
            no_page_copy,
        },
        &State::new(docs),
        store.as_ref(),
        reference.as_ref(),
    )
    .await?
    {
        println!("{id}");
    }
    Ok(())
}

#[derive(Args)]
pub struct RetryArgs {
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    spool: PathBuf,
    #[arg(long)]
    job: String,
    /// Reviewed assimilator mask, in decimal (for example 2 for error mask 0x2).
    #[arg(
        long,
        required_unless_present = "expected_no_output_files",
        conflicts_with = "expected_no_output_files"
    )]
    expected_error_mask: Option<u32>,
    #[arg(long)]
    expected_no_output_files: bool,
    /// Already signed and installed usnm_ocr worker version supporting retry contract v2.
    #[arg(long)]
    app_version_num: u32,
    /// Full released BOINC worker image digest, not its Tesseract base digest.
    #[arg(long)]
    image: String,
    #[arg(long)]
    reviewed_reason: String,
    /// The retry's page deadline (`engine.timeout_secs`, 1 to 3600), for a page that ran out of
    /// time (#1159). Default: the failed job's. A resumed retry must give the same value.
    #[arg(long, value_parser = clap::value_parser!(u32).range(1..=i64::from(crate::claim::MAX_TIMEOUT_SECS)))]
    timeout_secs: Option<u32>,
    /// A page of the native build (`usnm_ocr_native`, #1919): the child keeps the parent's build
    /// (`--image` is its `engine.image`) and `--app-version-num` is the native version that
    /// packages it. `--timeout-secs` is longer than the parent's for a CPU-limit failure (exit
    /// status 117); any other failure is retried once at the same deadline, so none. Submit it
    /// with `submit --app usnm_ocr_native`.
    ///
    /// `--native-host` is the host the child is for (it must be trusted for the build): the
    /// spot-check draw reads it, and submission refuses another.
    #[arg(long, value_parser = clap::value_parser!(u64).range(1..))]
    native_host: Option<u64>,
    /// A native page that failed on another platform's build (for example `windows_x86_64`, its
    /// build `engine.image` of the parent), read again by the trusted build `--image` on
    /// `--native-host` at the parent's deadline. The child records `retry_of`, the original
    /// platform and build and the reason `platform-reroute`, and publishes them in its ALTO.
    #[arg(long, requires = "native_host")]
    parent_platform: Option<String>,
    #[arg(long)]
    handoff_url: String,
    #[arg(long)]
    curated_url: String,
    #[arg(long)]
    reference_url: String,
    #[arg(long, required_unless_present = "cosmos", conflicts_with = "cosmos")]
    state_file: Option<PathBuf>,
    #[arg(long)]
    cosmos: Option<String>,
}

pub async fn retry(args: RetryArgs) -> anyhow::Result<()> {
    let docs: Arc<dyn DocStore> = if let Some(endpoint) = args.cosmos {
        usnm_state::docs::open_endpoint(&endpoint)?
    } else {
        Arc::new(FileDocs::open(
            args.state_file.context("--state-file required")?,
        )?)
    };
    let expected = match (args.expected_error_mask, args.expected_no_output_files) {
        (Some(mask), false) => crate::retry::ExpectedTerminal::Mask(mask),
        (None, true) => crate::retry::ExpectedTerminal::NoOutputFiles,
        _ => anyhow::bail!("review exactly one terminal error mask or no-output disposition"),
    };
    let curated = usnm_store::open(&args.curated_url)?;
    let reference = usnm_store::open(&args.reference_url)?;
    let handoff = usnm_store::open(&args.handoff_url)?;
    let id = crate::retry::prepare(
        &crate::retry::Options {
            root: &args.root,
            spool: &args.spool,
            previous_job: &args.job,
            expected,
            app_version_num: args.app_version_num,
            image: &args.image,
            reviewed_reason: &args.reviewed_reason,
            timeout_secs: args.timeout_secs,
            note: args
                .parent_platform
                .as_ref()
                .zip(args.native_host)
                .map(|(_, host)| (crate::retry::Reason::PlatformReroute, vec![host])),
            parent_platform: args.parent_platform,
            now: None,
            native_host: args.native_host,
            handoff: handoff.as_ref(),
        },
        &State::new(docs),
        curated.as_ref(),
        reference.as_ref(),
    )
    .await?;
    println!("{id}");
    Ok(())
}

#[derive(Args)]
pub struct WorkArgs {
    #[arg(long, default_value = "/work")]
    dir: PathBuf,
}

pub async fn work(args: WorkArgs) -> anyhow::Result<()> {
    let WorkArgs { dir } = args;
    crate::worker::run(&dir).await?;
    Ok(())
}

#[derive(Args)]
pub struct PrepareDownloadArgs {
    #[arg(long)]
    page: PathBuf,
    #[arg(long)]
    download_root: PathBuf,
}

pub fn prepare_download(args: PrepareDownloadArgs) -> anyhow::Result<()> {
    let PrepareDownloadArgs {
        page,
        download_root,
    } = args;
    println!(
        "{}",
        serde_json::to_string(&crate::submit::prepare_download(&page, &download_root)?)?
    );
    Ok(())
}

#[derive(Args)]
pub struct SubmitArgs {
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    project: PathBuf,
    /// The job to submit. Repeat it to submit up to 100 retries (#1869), in that order and up to
    /// the first failure, under one lease and one reading of the ledger.
    #[arg(long, required = true)]
    job: Vec<String>,
    /// Public HTTPS prefix serving immutable content-addressed page bytes.
    #[arg(long)]
    download_base_url: Option<String>,
    /// Existing local directory mapped to download-base-url (no symlinks).
    #[arg(long, requires = "download_base_url")]
    download_root: Option<PathBuf>,
    /// Native stores are mandatory for retry jobs; ordinary submissions stay compatible.
    #[arg(long)]
    curated_url: Option<String>,
    #[arg(long, conflicts_with = "cosmos")]
    state_file: Option<PathBuf>,
    #[arg(long)]
    cosmos: Option<String>,
    /// The signed usnm_ocr version whose worker reads line jobs (#1621): a line job is pinned
    /// to it, so an older worker never gets one. Required for a line job, unused otherwise.
    #[arg(long)]
    app_version_num: Option<u32>,
    /// The usnm_ocr version for any other page: the one its plan's bundles are pinned to, so a
    /// newer released worker never gets a page that goes alone.
    #[arg(long, conflicts_with = "app_version_num")]
    page_app_version_num: Option<u32>,
    /// A line job, a controller-side retry's child (#1938, with --trust) or a `usnm_ocr_native`
    /// unit (required there): send it to this one host (`--target_host`), one calibrated on that
    /// worker. Needs `<enable_assignment>1</enable_assignment>`.
    #[arg(long)]
    target_host: Option<u64>,
    /// The BOINC app: `usnm_ocr` (the worker image) or `usnm_ocr_native` (the native build,
    /// #1780), whose unit is always for `--target-host` and needs `--trust`.
    #[arg(long, value_enum, default_value_t = SubmitApp::UsnmOcr)]
    app: SubmitApp,
    /// The host trust list (`gold/trust.json`): a native unit is created only when it admits
    /// the target host for the job's exact scope and native digest, and a targeted retry's child
    /// only when it admits the host for the child's image.
    #[arg(long)]
    trust: Option<PathBuf>,
    /// The live `usnm_ocr_native` version numbers, from the database (registered, not
    /// deprecated): a native unit is pinned to the newest of them that packages its build.
    #[arg(long, value_delimiter = ',')]
    native_versions: Vec<u32>,
    /// If the server's checks refuse the job for a reason that lasts, settle it as failed
    /// instead of keeping it reserved (docs/boinc/server/job-gate.md).
    #[arg(long, conflicts_with = "target_host")]
    give_up_refused: bool,
    /// Every `--job` is a retry, even if there is only one: a first attempt is refused. More than
    /// one `--job` needs it.
    #[arg(long)]
    retry_batch: bool,
}

#[derive(Clone, Copy, PartialEq, Eq, ValueEnum)]
#[value(rename_all = "snake_case")]
pub enum SubmitApp {
    UsnmOcr,
    UsnmOcrNative,
}

pub async fn submit(args: SubmitArgs) -> anyhow::Result<()> {
    let SubmitArgs {
        root,
        project,
        job: jobs,
        download_base_url,
        download_root,
        curated_url,
        state_file,
        cosmos,
        app_version_num,
        page_app_version_num,
        target_host,
        app,
        trust,
        native_versions,
        give_up_refused,
        retry_batch,
    } = args;
    let [job, more @ ..] = jobs.as_slice() else {
        anyhow::bail!("submit needs a --job")
    };
    anyhow::ensure!(
        retry_batch || more.is_empty(),
        "more than one --job needs --retry-batch"
    );
    if retry_batch {
        anyhow::ensure!(
            jobs.len() <= 100
                && target_host.is_none()
                && trust.is_none()
                && app == SubmitApp::UsnmOcr
                && !give_up_refused,
            "--retry-batch is for up to 100 usnm_ocr retries that go to no target host, without --give-up-refused"
        );
        anyhow::ensure!(
            jobs.iter().collect::<std::collections::BTreeSet<_>>().len() == jobs.len(),
            "a --job is given twice"
        );
    }
    if app == SubmitApp::UsnmOcrNative {
        anyhow::ensure!(
            app_version_num.is_none() && page_app_version_num.is_none(),
            "a usnm_ocr_native unit takes no --app-version-num: it is pinned to its build's version"
        );
    }
    anyhow::ensure!(
        app == SubmitApp::UsnmOcrNative || native_versions.is_empty(),
        "--native-versions is for usnm_ocr_native units"
    );
    // A usnm_ocr unit takes the list only for a controller-side retry's child (#1938) that goes
    // to one host, which is checked against it again before anything is created.
    let (trust, retry_trust) = match (app, trust) {
        (SubmitApp::UsnmOcrNative, Some(path)) => (Some(crate::trust::Trust::load(&path)?), None),
        (SubmitApp::UsnmOcrNative, None) => {
            anyhow::bail!("a usnm_ocr_native unit needs --trust, the host trust list")
        }
        (SubmitApp::UsnmOcr, Some(path)) => {
            anyhow::ensure!(
                target_host.is_some(),
                "--trust is for usnm_ocr_native units and targeted retries (--target-host)"
            );
            (None, Some(crate::trust::Trust::load(&path)?))
        }
        (SubmitApp::UsnmOcr, None) => (None, None),
    };
    let download = match (download_base_url, download_root) {
        (Some(base), Some(root)) => Some(crate::submit::Download::new(&base, &root)?),
        (Some(base), None) => Some(crate::submit::Download::remote(&base)?),
        (None, None) => None,
        (None, Some(_)) => anyhow::bail!("download-root requires download-base-url"),
    };
    let native = match (curated_url, state_file, cosmos) {
        (None, None, None) => None,
        (Some(curated), Some(file), None) => Some((
            State::new(Arc::new(FileDocs::open(file)?)),
            usnm_store::open(&curated)?,
        )),
        (Some(curated), None, Some(endpoint)) => Some((
            State::new(usnm_state::docs::open_endpoint(&endpoint)?),
            usnm_store::open(&curated)?,
        )),
        _ => anyhow::bail!("submission native stores require --curated-url and exactly one of --state-file/--cosmos"),
    };
    let sources = native
        .as_ref()
        .map(|(state, curated)| crate::submit::RetryNative::new(state, curated.as_ref()));
    if retry_batch {
        let native = sources
            .as_ref()
            .context("--retry-batch needs the retry stores")?;
        return crate::submit::submit_retries(&root, &project, &jobs, download.as_ref(), native)
            .await;
    }
    if let Some(trust) = &trust {
        // A retry's child (#1919) revalidates its reservation under the lease, so it takes the
        // native stores; a first attempt ignores them (the bridge passes both).
        let is_retry = crate::load(&root, job)?.retry.is_some();
        match (&sources, is_retry) {
            (Some(native), true) => {
                crate::submit::submit_native_retry(
                    &root,
                    &project,
                    job,
                    download.as_ref(),
                    native,
                    target_host,
                    trust,
                    crate::trust::BuildTrust::embedded()?,
                    &native_versions,
                )
                .await?
            }
            (_, false) => {
                crate::submit::submit_native(
                    &root,
                    &project,
                    job,
                    download.as_ref(),
                    target_host,
                    trust,
                    crate::trust::BuildTrust::embedded()?,
                    &native_versions,
                )
                .await?
            }
            (None, true) => anyhow::bail!(
                "a retry's child needs --curated-url and exactly one of --state-file/--cosmos"
            ),
        }
        return Ok(());
    }
    if let Some(trust) = &retry_trust {
        crate::submit::submit_retry_targeted(
            &root,
            &project,
            job,
            download.as_ref(),
            sources.as_ref(),
            target_host,
            trust,
        )
        .await?;
        return Ok(());
    }
    let pinned = crate::load(&root, job)?.job;
    let pin = if pinned.lines.is_some() || crate::is_psu(&pinned) {
        app_version_num
    } else {
        page_app_version_num
    };
    crate::submit::submit_placed(
        &root,
        &project,
        job,
        download.as_ref(),
        sources.as_ref(),
        pin,
        target_host,
    )
    .await?;
    if give_up_refused {
        crate::gate::give_up(&root, &project, job)?;
    }
    Ok(())
}

#[derive(Args)]
pub struct SubmitBundleArgs {
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    project: PathBuf,
    /// A reserved page, in bundle order; 1 to 32. Pages taken out of an earlier bundle, and
    /// a page left alone, go as single-page units.
    #[arg(
        long = "job",
        required_unless_present = "units",
        conflicts_with = "units"
    )]
    jobs: Vec<String>,
    /// One unit's reserved pages, joined by `+`, in bundle order; repeat it for every unit of
    /// a step. Each unit is submitted as `--job` submits one, and the output lists the units
    /// in the order given.
    #[arg(long = "unit")]
    units: Vec<String>,
    /// With `--unit`: how many bundles to create at once, 1 to 16. A bundle's pages are held
    /// in memory while it is created.
    #[arg(long, default_value_t = 1, requires = "units")]
    parallel: usize,
    /// With `--unit`: a bundle whose pages all read their original in the kept store gets no
    /// file of its scans in the download tree; the web server joins the originals when the file
    /// is asked for (`bundle-pages serve`). Other bundles are written as without it.
    #[arg(long, requires = "units")]
    bundle_from_originals: bool,
    /// The `usnm_ocr` app version whose worker reads bundles (`--app_version_num`); required
    /// to submit a bundle, so an older worker never gets one.
    #[arg(long)]
    app_version_num: Option<u32>,
}

pub async fn submit_bundle(args: SubmitBundleArgs) -> anyhow::Result<()> {
    let SubmitBundleArgs {
        root,
        project,
        jobs,
        units,
        parallel,
        bundle_from_originals,
        app_version_num,
    } = args;
    let print = |out: crate::bundle::submit::Submitted| {
        for bundle in out.bundles {
            println!("bundle {bundle}");
        }
        for id in out.alone {
            println!("alone {id}");
        }
    };
    if units.is_empty() {
        print(crate::bundle::submit::submit(&root, &project, &jobs, app_version_num).await?);
        return Ok(());
    }
    let units: Vec<Vec<String>> = units
        .iter()
        .map(|unit| unit.split('+').map(str::to_owned).collect())
        .collect();
    use crate::bundle::submit::{submit_units, submit_units_from_originals};
    let done = match bundle_from_originals {
        true => {
            submit_units_from_originals(&root, &project, &units, app_version_num, parallel).await?
        }
        false => submit_units(&root, &project, &units, app_version_num, parallel).await?,
    };
    // What was created is printed even when a later unit failed: the log is how an operator
    // sees which workunits exist.
    done.units.into_iter().for_each(print);
    match done.error {
        Some(error) => Err(error),
        None => Ok(()),
    }
}

#[derive(clap::Subcommand)]
pub enum BundlePagesCommands {
    /// Answer one CGI request for a bundle's scans, joined from the originals its recipe names.
    /// Reads REQUEST_METHOD, PATH_INFO and HTTP_RANGE, as the web server sets them.
    Serve {
        #[arg(long)]
        project: PathBuf,
    },
    /// Write the full download file of the bundles that have only a recipe, before going back to
    /// a server image that does not know recipes.
    Restore {
        #[arg(long)]
        project: PathBuf,
        /// The files that open jobs still need, one name (`<id>_pages`) a line. The query for it
        /// is in docs/boinc/apps/ocr-bundles.md.
        #[arg(long)]
        needed: PathBuf,
    },
}

pub fn bundle_pages(command: BundlePagesCommands) -> anyhow::Result<()> {
    use crate::bundle::original::{restore, serve, Request};
    match command {
        BundlePagesCommands::Serve { project } => {
            let var = |name: &str| std::env::var(name).ok();
            let range = var("HTTP_RANGE");
            let request = Request {
                method: &var("REQUEST_METHOD").unwrap_or_default(),
                path: &var("PATH_INFO").unwrap_or_default(),
                range: range.as_deref(),
            };
            // Stdout alone would flush at every newline byte in a scan.
            let mut out = std::io::BufWriter::with_capacity(256 << 10, std::io::stdout().lock());
            serve(&project, &request, &mut out)
        }
        BundlePagesCommands::Restore { project, needed } => {
            let needed = std::fs::read_to_string(&needed)?
                .lines()
                .map(|line| line.trim().to_owned())
                .collect();
            let (written, failed) = restore(&project, &needed)?;
            println!("{written} written, {failed} failed");
            anyhow::ensure!(failed == 0, "{failed} bundles could not be restored");
            Ok(())
        }
    }
}

#[derive(Clone, Copy, ValueEnum)]
pub enum Found {
    Present,
    Absent,
}

#[derive(Args)]
pub struct ReconcileArgs {
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    job: String,
    #[arg(long, value_enum)]
    found: Found,
}

pub fn reconcile(args: ReconcileArgs) -> anyhow::Result<()> {
    let ReconcileArgs { root, job, found } = args;
    crate::submit::reconcile(&root, &job, matches!(found, Found::Present))?;
    Ok(())
}

#[derive(Args)]
pub struct CollectArgs {
    #[arg(long, required_unless_present = "jobs")]
    root: Option<PathBuf>,
    #[arg(long, required_unless_present = "jobs")]
    spool: Option<PathBuf>,
    #[arg(long, required_unless_present = "jobs")]
    job: Option<String>,
    /// A group of jobs for one process, in place of --root, --spool, --job, --trust and the
    /// --host options: a file with one JSON object per line, each a job's `job`, `root`,
    /// `spool`, optional `trust`, `host_id`, `host_os_name` and `host_p_vendor` (as the options
    /// of those names) and `status`, a file that job's status is written to (0, 10 for a
    /// recorded terminal failure, 1 for any other error). Relative paths are taken from the
    /// file's directory. Each job has its own root and is named once. A status file left by an
    /// earlier run is removed before any job starts. The jobs share one read of the ledger; a
    /// job that fails doesn't stop the rest, and the command then ends with status 1.
    #[arg(long, conflicts_with_all = ["root", "spool", "job", "trust", "host_id", "host_os_name", "host_p_vendor"])]
    jobs: Option<PathBuf>,
    /// With --jobs: how many jobs are collected at once, 1 to 8.
    #[arg(long, requires = "jobs", default_value_t = 1, value_parser = clap::value_parser!(u8).range(1..=8))]
    parallel: u8,
    #[arg(long)]
    curated_url: String,
    #[arg(long)]
    out_url: String,
    /// trust.json from `gold trust`: publish only when --host-id passed the gold check for
    /// the job's engine image; otherwise hold the result in <root>/quarantine/<job>/. A result
    /// of a held scope is kept there too, its record marked held, and this succeeds.
    #[arg(long)]
    trust: Option<PathBuf>,
    /// The BOINC host id of the canonical result (the result table's hostid).
    /// Also published in the ALTO as `usnm_boinc_host` (#1956); without --trust it is only that.
    #[arg(long)]
    host_id: Option<u64>,
    /// The host row's `os_name` and `p_vendor`, which give the platform family published as
    /// `usnm_platform_family` (#1956). Both or neither.
    #[arg(long, requires = "host_p_vendor")]
    host_os_name: Option<String>,
    #[arg(long, requires = "host_os_name")]
    host_p_vendor: Option<String>,
}

pub async fn collect(args: CollectArgs) -> anyhow::Result<()> {
    let CollectArgs {
        root,
        spool,
        job,
        jobs,
        parallel,
        curated_url,
        out_url,
        trust,
        host_id,
        host_os_name,
        host_p_vendor,
    } = args;
    let curated = usnm_store::open(&curated_url)?;
    let out = usnm_store::open(&out_url)?;
    if let Some(jobs) = jobs {
        let jobs = crate::collect_group::read_jobs(&jobs)?;
        let statuses =
            crate::collect_group::collect_group(&jobs, usize::from(parallel), curated, out).await?;
        // A recorded terminal failure is a job handled (#2518), as it is for the hand-off job.
        let failed = statuses
            .iter()
            .filter(|s| ![0, crate::TERMINAL_RECORDED_EXIT].contains(s))
            .count();
        // Not the hand-off job's own words for its whole run ("collect failed for N of M
        // jobs"): the controller looks for exactly one such line in that job's output
        // (batch_scheduler.collect_failed_jobs), and this process is one part of it.
        anyhow::ensure!(
            failed == 0,
            "{failed} of the group's {} jobs were not collected",
            jobs.len()
        );
        return Ok(());
    }
    let (Some(root), Some(spool), Some(job)) = (root, spool, job) else {
        anyhow::bail!("give --root, --spool and --job, or --jobs");
    };
    crate::collect_group::collect_job(
        &crate::collect_group::GroupJob {
            job,
            root,
            spool,
            trust,
            host_id,
            host_os_name,
            host_p_vendor,
            status: None,
        },
        curated.as_ref(),
        out.as_ref(),
        &crate::CollectLedger::default(),
    )
    .await
}

#[derive(Args)]
pub struct RejectOutputArgs {
    #[arg(long)]
    root: PathBuf,
    #[arg(long)]
    spool: PathBuf,
    #[arg(long)]
    job: String,
    #[arg(long)]
    expect_result_sha256: String,
    #[arg(long)]
    expect_text_sha256: String,
    #[arg(long)]
    expect_alto_sha256: String,
}

pub fn reject_output(args: RejectOutputArgs) -> anyhow::Result<()> {
    crate::reject::reject(
        &args.root,
        &args.spool,
        &args.job,
        [
            &args.expect_result_sha256,
            &args.expect_text_sha256,
            &args.expect_alto_sha256,
        ],
    )
}

#[derive(Args)]
pub struct StatusArgs {
    #[arg(long)]
    root: PathBuf,
}

pub fn status(args: StatusArgs) -> anyhow::Result<()> {
    let StatusArgs { root } = args;
    for r in records(&root)? {
        println!(
            "{}",
            serde_json::json!({"job":r.job.id,"workunit":r.workunit(),"page":r.job.message.page,"stage":r.stage,"error":r.error})
        );
    }
    Ok(())
}

#[derive(Args)]
pub struct LineReportArgs {
    /// The dispatch root `export` journaled the line jobs in.
    #[arg(long)]
    root: PathBuf,
    /// The assimilator's spool, for results not yet imported.
    #[arg(long)]
    spool: Option<PathBuf>,
}

/// One JSON line per line job with a result: its merge counts and rule v1's verdict on the
/// merged page, then a summary line.
pub fn line_report(args: LineReportArgs) -> anyhow::Result<()> {
    let rows = crate::lines::report(&args.root, args.spool.as_deref())?;
    let mut verdicts = std::collections::BTreeMap::<String, usize>::new();
    let mut line_merge = std::collections::BTreeMap::<&str, usize>::new();
    let (mut lines, mut model, mut latin) = (0, 0, 0);
    for row in &rows {
        println!("{}", serde_json::to_string(row)?);
        *verdicts.entry(row.verdict.clone()).or_default() += 1;
        *line_merge.entry(row.line_merge.verdict).or_default() += 1;
        lines += row.stats.lines;
        model += row.stats.model;
        latin += row.stats.latin_words;
    }
    let mut summary = serde_json::json!({
        "pages": rows.len(),
        "lines_read": lines,
        "lines_model": model,
        "lines_fallback": lines - model,
        "line_merge_verdicts": line_merge,
        "verdicts": verdicts,
    });
    // Only a words-route job (#1666) has Latin words; a line-merge-v1 summary is unchanged.
    if latin > 0 {
        summary["latin_words"] = latin.into();
    }
    println!("{summary}");
    Ok(())
}

#[derive(Args)]
pub struct LinePagesArgs {
    /// LoC's bulk OCR for the titles, unpacked: `<lccn>/<yyyy>/<mm>/<dd>/ed-<n>/seq-<m>/ocr.xml`.
    #[arg(long)]
    loc_alto: PathBuf,
    /// `<lccn>=<versioned batch>:<reel>`, e.g. `sn83020866=dlc_misctopsn83020866_ver03:print`.
    #[arg(long = "title", required = true)]
    titles: Vec<crate::lines::stage::Title>,
    /// A directory of local scan copies named `<doc_id>.jpg` (LoC's full-size IIIF JPEGs).
    #[arg(long = "scans")]
    scans: Vec<PathBuf>,
    /// JSONL whose `page` fields are the frozen test set's pages (#1620).
    #[arg(long)]
    test_lines: Option<PathBuf>,
    /// The line route's language.
    #[arg(long, default_value = "chr")]
    language: String,
}

/// One JSON line per page, sorted by page key; a summary on stderr.
pub fn line_pages(args: LinePagesArgs) -> anyhow::Result<()> {
    let mut test = std::collections::BTreeSet::new();
    if let Some(path) = &args.test_lines {
        for line in String::from_utf8(crate::read(path, 64 << 20)?)?.lines() {
            if line.trim().is_empty() {
                continue;
            }
            let v: serde_json::Value = serde_json::from_str(line)?;
            let page = v["page"]
                .as_str()
                .context("a test-set line without a page")?;
            test.insert(page.to_owned());
        }
    }
    let pages = crate::lines::stage::inventory(
        &args.loc_alto,
        &args.titles,
        &args.scans,
        &test,
        &args.language,
    )?;
    for p in &pages {
        println!("{}", serde_json::to_string(p)?);
    }
    let with_lines = pages.iter().filter(|p| p.lines > 0).count();
    let ready = pages
        .iter()
        .filter(|p| p.lines > 0 && p.scan.is_some())
        .count();
    let test_set = pages.iter().filter(|p| p.test_set).count();
    eprintln!(
        "{} pages, {with_lines} with lines to read, {ready} of them with a local scan, {test_set} in the test set",
        pages.len()
    );
    Ok(())
}

#[derive(Args)]
pub struct LineCropsArgs {
    /// JSONL with a `crop` file name on each line (the Cherokee test set's `lines.jsonl`).
    #[arg(long)]
    lines: PathBuf,
    /// The directory the crops are in.
    #[arg(long)]
    crops: PathBuf,
    /// One JSON line per crop: `{"crop", "text"}`.
    #[arg(long)]
    out: PathBuf,
    /// Read each word in its script, as a `chr_phoenix+eng` job does (#1666).
    #[arg(long)]
    words: bool,
    /// One JSON line per word read again in English, with the verdict, with --words.
    #[arg(long, requires = "words")]
    words_log: Option<PathBuf>,
    /// The line model's language.
    #[arg(long, default_value = "chr")]
    language: String,
    /// Crops in one Tesseract run.
    #[arg(long, default_value_t = 200)]
    chunk: usize,
    /// Threads for Tesseract (`OMP_THREAD_LIMIT`).
    #[arg(long, default_value_t = 1)]
    threads: u32,
}

/// Reads the crops in `--lines` with the host's Tesseract at PSM 13.
pub async fn line_crops(args: LineCropsArgs) -> anyhow::Result<()> {
    use std::io::Write;
    use usnm_ocr_worker::engine::{Runner, Tesseract, TesseractOptions};
    let engine = Tesseract::detect(TesseractOptions {
        runner: Runner::Host("tesseract".into()),
        psm: usnm_ocr_contract::boinc::LINE_PSM,
        dpi: 300,
        threads: args.threads.max(1),
        timeout: std::time::Duration::from_secs(3600),
        wall_limit: None,
    })
    .await?;
    let (mut names, mut locs) = (Vec::new(), Vec::new());
    for line in String::from_utf8(crate::read(&args.lines, 256 << 20)?)?.lines() {
        if line.trim().is_empty() {
            continue;
        }
        let v: serde_json::Value = serde_json::from_str(line)?;
        names.push(
            v["crop"]
                .as_str()
                .context("a line without a crop")?
                .to_owned(),
        );
        locs.push(v["loc_text"].as_str().unwrap_or_default().to_owned());
    }
    let rule = if args.words {
        usnm_core::cherokee_type::MergeRule::V2
    } else {
        usnm_core::cherokee_type::MergeRule::V1
    };
    let mut out = std::io::BufWriter::new(std::fs::File::create(&args.out)?);
    let mut log = match &args.words_log {
        Some(p) => Some(std::io::BufWriter::new(std::fs::File::create(p)?)),
        None => None,
    };
    for (n, chunk) in names.chunks(args.chunk.max(1)).enumerate() {
        let scratch = tempfile::tempdir()?;
        let mut paths = Vec::new();
        for (i, name) in chunk.iter().enumerate() {
            let to = scratch.path().join(format!("line-{i:05}.png"));
            std::fs::copy(args.crops.join(name), &to).with_context(|| format!("crop {name}"))?;
            paths.push(to);
        }
        let (readings, words) = if args.words {
            crate::lines::read_words(&engine, &paths, &args.language, scratch.path()).await?
        } else {
            let r = crate::lines::LineEngine::read_lines(
                &engine,
                &paths,
                &args.language,
                scratch.path(),
            )
            .await?;
            (r, Vec::new())
        };
        for (i, (name, reading)) in chunk.iter().zip(&readings).enumerate() {
            let text = reading
                .text
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            // Whether the line would keep LoC's text, under the rule this read belongs to.
            let loc = &locs[n * args.chunk.max(1) + i];
            let fallback = usnm_core::cherokee_type::reading_fails_with(rule, loc, &text)
                .map(usnm_core::cherokee_type::Fallback::as_str);
            writeln!(
                out,
                "{}",
                serde_json::json!({"crop": name, "text": text, "conf": reading.conf,
                    "fallback": fallback})
            )?;
        }
        if let Some(log) = log.as_mut() {
            for w in words {
                writeln!(
                    log,
                    "{}",
                    serde_json::json!({"crop": chunk[w.line], "word": w.word, "box": w.rect, "syllabary": w.syllabary,
                        "syllabary_conf": w.syllabary_conf, "english": w.english,
                        "english_conf": w.english_conf, "latin": w.latin})
                )?;
            }
        }
        eprintln!(
            "{} of {} crops",
            (n * args.chunk + chunk.len()),
            names.len()
        );
    }
    out.flush()?;
    if let Some(mut log) = log {
        log.flush()?;
    }
    Ok(())
}

#[derive(Args)]
pub struct LineStageArgs {
    /// The page list `line-pages` wrote.
    #[arg(long)]
    pages: PathBuf,
    /// The page keys to stage, one per line: 1 to 100, of one batch.
    #[arg(long)]
    select: PathBuf,
    /// Directories of local scan copies, as for `line-pages`.
    #[arg(long = "scans", required = true)]
    scans: Vec<PathBuf>,
    /// LoC's bulk OCR, unpacked, as for `line-pages`.
    #[arg(long)]
    loc_alto: PathBuf,
    /// The prefetch manifest's directory name under `manifests/`.
    #[arg(long)]
    manifest_name: String,
    /// A new directory for the staging tree.
    #[arg(long)]
    out: PathBuf,
}

/// Writes the staging tree and prints the hand-off export's inputs as `NAME=value` lines.
pub fn line_stage(args: LineStageArgs) -> anyhow::Result<()> {
    let inventory = crate::lines::stage::read_inventory(&args.pages)?;
    let select = String::from_utf8(crate::read(&args.select, 64 * 1024)?)?
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    let staged = crate::lines::stage::stage(
        &inventory,
        &select,
        &args.scans,
        &args.loc_alto,
        &args.manifest_name,
        &args.out,
    )?;
    println!("HANDOFF_BATCH={}", staged.batch);
    println!("HANDOFF_MANIFEST={}", staged.manifest);
    println!("HANDOFF_PAGES={}", staged.pages.join(","));
    println!("HANDOFF_SCANS={}", staged.scans.join(","));
    Ok(())
}

#[derive(Args)]
pub struct LineStageGhnArgs {
    /// The GHN page list (`docs/reports/2026-11-cherokee/ghn-pages.jsonl`, #1622).
    #[arg(long)]
    ghn_pages: PathBuf,
    /// The pages to stage, one `ghn:` id per line: 1 to 100, of one batch.
    #[arg(long)]
    select: PathBuf,
    /// The GHN fetcher's output directory: each page's `file` is under it.
    #[arg(long)]
    images: PathBuf,
    /// The line finder's boxes, `ghn/<local id>/boxes.jsonl` a page
    /// (`scripts/ocr-survey/chr_ghn_layout/ghn_boxes.py write`).
    #[arg(long)]
    line_boxes: PathBuf,
    /// The prefetch manifest's directory name under `manifests/`.
    #[arg(long)]
    manifest_name: String,
    /// A new directory for the staging tree.
    #[arg(long)]
    out: PathBuf,
}

/// Writes a GHN line export's staging tree and prints the hand-off export's inputs as
/// `NAME=value` lines.
pub fn line_stage_ghn(args: LineStageGhnArgs) -> anyhow::Result<()> {
    let pages = crate::lines::stage::read_ghn_pages(&args.ghn_pages)?;
    let select = String::from_utf8(crate::read(&args.select, 64 * 1024)?)?
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    let staged = crate::lines::stage::stage_ghn(
        &pages,
        &select,
        &args.images,
        &args.line_boxes,
        &args.manifest_name,
        &args.out,
    )?;
    println!("HANDOFF_BATCH={}", staged.batch);
    println!("HANDOFF_MANIFEST={}", staged.manifest);
    println!("HANDOFF_PAGES={}", staged.pages.join(","));
    println!("HANDOFF_SCANS={}", staged.scans.join(","));
    Ok(())
}

#[derive(Args)]
pub struct PsuStageArgs {
    /// The scan catalog of the batch's newest version (`catalog/psu_<batch>_ver<NN>.jsonl`,
    /// #1592). There is one file per version, and the others are not looked at.
    #[arg(long)]
    catalog: PathBuf,
    /// The pages to stage, one `doc_id` per line: 1 to 100, of one batch.
    #[arg(long)]
    select: PathBuf,
    /// The scan store: each page's `image_path` is under it.
    #[arg(long)]
    scans: PathBuf,
    /// The pages' language, a MARC code.
    #[arg(long, default_value = "eng")]
    language: String,
    /// The prefetch manifest's directory name under `manifests/`.
    #[arg(long)]
    manifest_name: String,
    /// A new directory for the staging tree.
    #[arg(long)]
    out: PathBuf,
}

/// Writes a Penn State export's staging tree and prints the hand-off export's inputs as
/// `NAME=value` lines.
pub fn psu_stage(args: PsuStageArgs) -> anyhow::Result<()> {
    let pages = crate::psu::read_catalog(&args.catalog)?;
    let select = String::from_utf8(crate::read(&args.select, 64 * 1024)?)?
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    let staged = crate::psu::stage(
        &pages,
        &select,
        &args.scans,
        &args.language,
        &args.manifest_name,
        &args.out,
    )?;
    println!("HANDOFF_BATCH={}", staged.batch);
    println!("HANDOFF_MANIFEST={}", staged.manifest);
    println!("HANDOFF_PAGES={}", staged.pages.join(","));
    println!("HANDOFF_SCANS={}", staged.scans.join(","));
    Ok(())
}
