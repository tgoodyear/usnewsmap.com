//! The `ocr-*` commands that exchange work with the OCR nodes (12 §12.5): `ocr-damage`,
//! `ocr-prefetch-manifest`, `ocr-sync`, `ocr-seed`, `ocr-enqueue` and `ocr-requeue`; and
//! `ocr-agreement` (#962), LoC's text against American Stories' with no OCR at all. The OCR
//! pipeline itself is `usnm_ocr_local` (the `usnm-ocr-local` crate).
use anyhow::Context;
use clap::Args;
use usnm_ingest::release::Published;
use usnm_ingest::state::State;
use usnm_state::owner_id;

use super::common::deadline;
use crate::Cli;

/// Why a page is queued for OCR.
#[derive(Clone, Copy, clap::ValueEnum)]
enum OcrReason {
    /// A page someone was shown (`ocr-priority`).
    User,
    /// The damage-ranked backlog (`ocr-bulk`).
    Bulk,
}

impl From<OcrReason> for usnm_ocr_contract::message::Reason {
    fn from(r: OcrReason) -> Self {
        match r {
            OcrReason::User => Self::User,
            OcrReason::Bulk => Self::Bulk,
        }
    }
}

/// The seeder's settings (12 §12.5 Step 10), for `ocr-sync`'s seeding
/// step and `ocr-seed`. Seeding is off while the plan is empty.
#[derive(Args, Clone, Debug)]
struct SeedArgs {
    /// The seeding plan, as the ledger records it (`pilot-deu`). Empty: off.
    #[arg(long, env = "USNM_OCR_SEED_PLAN")]
    seed_plan: Option<String>,
    /// Only these batches (base names or `name_verNN`), comma separated.
    #[arg(long, env = "USNM_OCR_SEED_BATCHES", value_delimiter = ',')]
    seed_batches: Vec<String>,
    /// ISO 639-3 languages to seed (the page's detected language, or its
    /// title's first for `und`), comma separated. Default: the Tesseract
    /// pilot's, ces, deu, eng, pol, rus and srp.
    #[arg(long, env = "USNM_OCR_SEED_LANGUAGES", value_delimiter = ',')]
    seed_languages: Vec<String>,
    /// Only issues in these years: `1890` or `1850-1919`.
    #[arg(long, env = "USNM_OCR_SEED_YEARS")]
    seed_years: Option<String>,
    /// The least damage a page needs to be queued.
    #[arg(long, env = "USNM_OCR_SEED_MIN_DAMAGE", default_value_t = usnm_ocr_local::seed::MIN_DAMAGE)]
    seed_min_damage: f64,
    /// The plan's budget: the most distinct pages it ever queues.
    #[arg(long, env = "USNM_OCR_SEED_MAX_PAGES")]
    seed_max_pages: Option<u64>,
    /// A pilot: one group (one language, or `--seed-batches`) and a budget
    /// of at most 10,000 pages.
    #[arg(long, env = "USNM_OCR_SEED_PILOT")]
    seed_pilot: bool,
    /// Also skip pages whose American Stories text scores under the
    /// minimum damage (12 §12.6 question 8; off by default).
    #[arg(long, env = "USNM_OCR_SEED_SKIP_AMERICAN_STORIES")]
    seed_skip_american_stories: bool,
    /// The most bulk pages outstanding at once. 0: about two days of pages,
    /// from the import records, at least 500.
    #[arg(long, env = "USNM_OCR_BULK_WINDOW", default_value_t = 0)]
    bulk_window: u64,
    /// Top `ocr-bulk` up only when it holds fewer messages than this.
    /// 0: half the window.
    #[arg(long, env = "USNM_OCR_BULK_REFILL_BELOW", default_value_t = 0)]
    bulk_refill_below: u64,
    /// Top `ocr-bulk` up to this many messages a claim could take now, in
    /// place of `--bulk-refill-below`; pages claimed for jobs don't count.
    /// Needs a PostgreSQL queue. 0: off.
    #[arg(long, env = "USNM_OCR_BULK_VISIBLE_TARGET", default_value_t = 0)]
    bulk_visible_target: u64,
    /// Where new pages come from: `damage` (units ranked from the damage
    /// tables) or `fetched` (the prefetch manifest's keep set in the
    /// fetcher's order, only pages whose scans are on the storage host, from the
    /// newest list a node published to `ocr-out/fetched/`; 12 Step 11).
    #[arg(long, env = "USNM_OCR_SEED_SOURCE", default_value = "damage")]
    seed_source: usnm_ocr_local::seed::Source,
    /// With `--seed-source fetched`: the prefetch manifest's index version.
    /// Default: the published version.
    #[arg(long, env = "USNM_OCR_SEED_MANIFEST")]
    seed_manifest: Option<String>,
    /// The manifest version whose fetched list the fetched source and the
    /// scan gate read, for a manifest without its own list (an unselected
    /// manifest pairs with its base version's). Default: the seed manifest.
    #[arg(long, env = "USNM_OCR_SEED_FETCHED_LIST")]
    seed_fetched_list: Option<String>,
    /// The SHA-256 of a supersession list stored by
    /// `ocr-alternate-supersession`: new bulk pages it names are left out
    /// while their selected third-party reading verifies (#811). Empty: off.
    #[arg(long, env = "USNM_OCR_SEED_SUPERSESSION")]
    seed_supersession: Option<String>,
    /// With `--seed-source fetched`: the manifest sets to seed from, `keep`
    /// or `keep,buffer` (the buffer set, ADR-0015's held English pages,
    /// after the keep set, worst damage first). Default: `keep`.
    #[arg(long, env = "USNM_OCR_SEED_FETCHED_SETS", default_value = "keep")]
    seed_fetched_sets: String,
    /// The SHA-256 of a frozen page list stored at
    /// `ocr-local/frozen-pages/<sha256>.tsv` in the curated store: pages
    /// never queued, new or again (held-out test pages). Empty: off.
    #[arg(long, env = "USNM_OCR_SEED_FROZEN")]
    seed_frozen: Option<String>,
}

impl SeedArgs {
    fn options(&self, dry_run: bool) -> anyhow::Result<usnm_ocr_local::seed::Options> {
        let opts = usnm_ocr_local::seed::Options {
            plan: self.seed_plan.clone().unwrap_or_default().trim().to_owned(),
            batches: self
                .seed_batches
                .iter()
                .map(|b| b.trim().to_owned())
                .filter(|b| !b.is_empty())
                .collect(),
            languages: self
                .seed_languages
                .iter()
                .map(|l| l.trim().to_owned())
                .filter(|l| !l.is_empty())
                .collect(),
            years: usnm_ocr_local::seed::parse_years(
                self.seed_years.as_deref().unwrap_or_default(),
            )?,
            min_damage: self.seed_min_damage,
            max_pages: self.seed_max_pages,
            window: self.bulk_window,
            refill_below: self.bulk_refill_below,
            visible_target: self.bulk_visible_target,
            pilot: self.seed_pilot,
            skip_american_stories: self.seed_skip_american_stories,
            dry_run,
            deadline: None,
            source: self.seed_source,
            manifest: self
                .seed_manifest
                .clone()
                .unwrap_or_default()
                .trim()
                .to_owned(),
            fetched_list: self
                .seed_fetched_list
                .clone()
                .unwrap_or_default()
                .trim()
                .to_owned(),
            supersession: self
                .seed_supersession
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            fetched_buffer: usnm_ocr_local::seed::parse_fetched_sets(&self.seed_fetched_sets)?,
            frozen: self
                .seed_frozen
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
        };
        if opts.on() {
            opts.check()?;
        }
        Ok(opts)
    }
}

/// Score every curated page of an index version with the OCR damage
/// metric (12 §12.5 Step 6, #296): tables under
/// `audit/damage/v<VERSION>/` in the curated store, one per batch
/// version, skipping those already scored. With `--sample-pct` and
/// `--compare-csv`, the parity gate against the Python audit instead
/// (writes no tables); with `--parity`, a parity file from
/// `jaocr.py damage-parity`. Logs counts and doc_ids, never text.
#[derive(Args)]
pub(crate) struct OcrDamageArgs {
    /// The index version whose batches to score (`{version}/batches.json`).
    #[arg(
        long = "version",
        value_name = "INDEX_VERSION",
        required_unless_present = "parity"
    )]
    index_version: Option<String>,
    /// Only these batches (`name` or `name_verNN`). The version's list
    /// of tables is written only by a run over every batch.
    #[arg(long, value_delimiter = ',')]
    batches: Vec<String>,
    /// The gate: score only the pages the audit samples at this
    /// percentage, and compare them with `--compare-csv`.
    #[arg(long, requires_all = ["index_version", "compare_csv"])]
    sample_pct: Option<f64>,
    /// The audit's per-page CSV (`.csv.gz`, a curated path) to compare the sample with.
    #[arg(long, requires = "sample_pct")]
    compare_csv: Option<String>,
    /// A parity file (`.jsonl.zst`, a curated path) to score again.
    #[arg(long)]
    parity: Option<String>,
    /// Seconds after the start to stop starting batches; the next run
    /// continues. Keep it under the job's replica timeout.
    #[arg(long)]
    max_runtime_secs: Option<u64>,
    /// Batches scored at once (default: the CPUs).
    #[arg(long)]
    parallel: Option<usize>,
}

/// LoC's text against American Stories' text for every page of an index
/// version that has both (#962): the pair the `usnm_quality` hat solves
/// on, word-bag cover, the length ratio, and each reader's damage and
/// known-word rate. Reads `--curated` and `--reference`, writes tables
/// under `text-agreement/v<VERSION>/` in `--out` (never in `curated`), one
/// per batch version, skipping those already written. No image and no LoC
/// request. Logs counts and doc_ids, never text.
#[derive(Args)]
pub(crate) struct OcrAgreementArgs {
    /// The index version whose batches to score (`{version}/batches.json`).
    #[arg(long = "version", value_name = "INDEX_VERSION")]
    index_version: String,
    /// Where the tables go: a directory or a Blob container URL.
    #[arg(long, env = "USNM_AGREEMENT_OUT")]
    out: String,
    /// Only these batches (`name` or `name_verNN`). The version's list and
    /// summary are written only by a run over every batch.
    #[arg(long, value_delimiter = ',')]
    batches: Vec<String>,
    /// Score only the pages the damage audit's sampler picks at this
    /// percentage, into a `sample-<cut>/` directory of their own.
    #[arg(long)]
    sample_pct: Option<f64>,
    /// Seconds after the start to stop starting batches; the next run
    /// continues.
    #[arg(long)]
    max_runtime_secs: Option<u64>,
    /// Batches scored at once (default: the CPUs).
    #[arg(long)]
    parallel: Option<usize>,
}

/// The scan prefetch manifest (#368): the pages of an index version
/// above `--min-damage` in the damage tables, as Parquet in issue
/// order, and a summary by language, decade and batch, under
/// `audit/damage/v2/prefetch/<version>/` in the curated store. Logs
/// counts, never text.
#[derive(Args)]
pub(crate) struct OcrPrefetchManifestArgs {
    /// The index version whose damage tables to read.
    #[arg(long = "version", value_name = "INDEX_VERSION")]
    index_version: String,
    /// Before the damage pass has listed every table: read the batches
    /// that have theirs, into `partial-<stamp>/`.
    #[arg(long)]
    partial: bool,
    /// Pages with damage above this go in (with `--unselected`: pages at
    /// or below it, and pages without a rate).
    #[arg(long, default_value_t = usnm_core::damage::BADLY_DAMAGED)]
    min_damage: f64,
    /// Build the complement of the version's full manifest instead: the
    /// pages it left out, under `--name` (default
    /// `<version>-unselected`). The version's manifest is never changed.
    #[arg(long)]
    unselected: bool,
    /// The manifest's folder name under `prefetch/` (and `manifests/` in
    /// the exchange container). Default: the version, or
    /// `<version>-unselected` with `--unselected`.
    #[arg(long)]
    name: Option<String>,
    /// The exchange account's `ocr-out` container (a Blob container URL
    /// or a directory): also copy the manifest and summary to
    /// `manifests/<version>/` there, for the nodes.
    #[arg(long)]
    exchange_url: Option<String>,
}

/// Pick up the OCR nodes' output (12 §12.5 Step 8, #296): drain the
/// dead letters, check each part in the exchange account's `ocr-out`
/// and its ALTO, import what passes into `ocr-local/` in the curated
/// store, move the rest to `ocr-quarantine`, delete the sources and
/// write `status/ocr-local.json`. Holds the `ocr-sync` lock. Logs page
/// ids and reason codes, never text.
#[derive(Args)]
pub(crate) struct OcrSyncArgs {
    /// The exchange account's queue endpoint (`OCR_QUEUE_ENDPOINT`).
    #[arg(long, env = "USNM_OCR_QUEUE_URL")]
    pub(crate) queue_url: Option<String>,
    /// The exchange account's `ocr-out` container: a Blob container URL or a directory.
    #[arg(long, env = "USNM_OCR_OUT_URL")]
    out_url: Option<String>,
    /// The exchange account's `ocr-quarantine` container: a Blob container URL or a directory.
    #[arg(long, env = "USNM_OCR_QUARANTINE_URL")]
    quarantine_url: Option<String>,
    /// The API's daily page-id-only request container.
    #[arg(long, env = "USNM_OCR_REQUESTS_URL")]
    requests_url: Option<String>,
    /// The BOINC controller's hand-off state (a directory, or a Blob container URL), read
    /// only for its held-pages lists: the seeder leaves settled pages out (#1754). Unset:
    /// it doesn't.
    #[arg(long, env = "USNM_OCR_HANDOFF_URL")]
    handoff_url: Option<String>,
    /// The most parts checked in one run; the rest wait for the next.
    #[arg(long, default_value_t = 2000)]
    max_parts: usize,
    /// Parts per import (each import writes and deletes on its own).
    #[arg(long, default_value_t = 200)]
    chunk: usize,
    /// The most dead letters drained in one run.
    #[arg(long, default_value_t = 5000)]
    max_dead_letters: usize,
    /// Maximum distinct hit-request pages queued per UTC request day.
    #[arg(long, env = "USNM_OCR_USER_DAILY_MAX", default_value_t = 1000)]
    user_daily_max: usize,
    /// Only apply rule v1 to the stored scores of all of `ocr-local`
    /// and write `ocr-local/report/<run>.json`; picks nothing up.
    #[arg(long, conflicts_with = "from_quarantine")]
    report: bool,
    /// With `--report`: apply no `quality.boinc_page_holds` rows. Without it
    /// the report reads the holds as a release does (`USNM_QUALITY_DSN_FILE`),
    /// and stops if they can't be read.
    #[arg(long, requires = "report")]
    no_db_holds: bool,
    /// First put the rejects with `--reason` back where they came
    /// from, so this run checks them again.
    #[arg(long, requires = "reason")]
    from_quarantine: bool,
    /// The reject reason code to replay (as in the quarantine records).
    #[arg(long, requires = "from_quarantine")]
    reason: Option<String>,
    /// Seconds after the start to stop starting imports. Keep it under
    /// the job's replica timeout.
    #[arg(long)]
    max_runtime_secs: Option<u64>,
    /// With a seed plan, top `ocr-bulk` up after the imports (Step 10).
    #[command(flatten)]
    seed: SeedArgs,
}

/// Fill `ocr-bulk` with the pages LoC read worst, ranked by Step 6's
/// damage tables (12 §12.5 Step 10), as `ocr-sync`'s seeding step does,
/// once. `--dry-run` prints what it would queue as JSON and writes
/// nothing; otherwise it holds the `ocr-sync` lock. Run as an execution
/// of the pickup job: only `id-usnm-ingest` can add messages.
#[derive(Args)]
pub(crate) struct OcrSeedArgs {
    #[arg(long, env = "USNM_OCR_QUEUE_URL")]
    pub(crate) queue_url: String,
    /// The exchange account's `ocr-out`, for `--seed-source fetched` and the
    /// scan gate: only pages on its newest fetched list are sent, the rest
    /// wait under `ocr-local/awaiting/`. Unset: every page waits.
    #[arg(long, env = "USNM_OCR_OUT_URL")]
    out_url: Option<String>,
    /// The BOINC controller's hand-off state (a directory, or a Blob container URL), for
    /// its held-pages lists: the seeder leaves settled pages out of its window and retries
    /// (#1754). Unset: it doesn't.
    #[arg(long, env = "USNM_OCR_HANDOFF_URL")]
    handoff_url: Option<String>,
    #[command(flatten)]
    seed: SeedArgs,
    /// Print what would be queued; write and send nothing.
    #[arg(long)]
    dry_run: bool,
    /// Seconds after the start to stop working out ranks; the next run
    /// goes on from there.
    #[arg(long)]
    max_runtime_secs: Option<u64>,
}

/// Import page readings made outside the OCR queue: checks each page of a
/// package as `ocr-sync` will and, with `--apply`, writes its ledger row and
/// puts its ALTO and part in `ocr-out` for the next `ocr-sync`. A page with
/// earlier OCR work is left out. Prints the counts.
#[derive(Args)]
pub(crate) struct OcrReadingsImportArgs {
    /// The package: JSONL, one page per line.
    #[arg(long)]
    package: std::path::PathBuf,
    /// A set of the scan archive (`<archive>/keep`), or a copy of its
    /// `.jp2.json` sidecars; repeat it for more. A page is refused unless a
    /// sidecar there names the scan the page was read from.
    #[arg(long, required = true)]
    scans: Vec<std::path::PathBuf>,
    #[arg(long, env = "USNM_OCR_OUT_URL")]
    out_url: String,
    /// The BOINC controller's hand-off state, read only for its held-pages
    /// lists: a page the controller has settled is left out.
    #[arg(long, env = "USNM_OCR_HANDOFF_URL")]
    handoff_url: String,
    /// The plan name recorded in the ledger. Repeat it to resume a run.
    #[arg(long)]
    plan: String,
    /// Write. Without it the pages are only checked and counted.
    #[arg(long)]
    apply: bool,
}

/// Queue chosen pages for OCR (12 §12.5 Step 8): finds each page in the
/// published version, writes a ledger row for it and puts its message
/// on `ocr-priority` (`--reason user`) or `ocr-bulk` (`bulk`). Run as
/// an ingest job execution: only `id-usnm-ingest` can add messages.
#[derive(Args)]
pub(crate) struct OcrEnqueueArgs {
    #[arg(long, env = "USNM_OCR_QUEUE_URL")]
    pub(crate) queue_url: String,
    /// Page doc_ids, comma separated (`sn83045462_1890-05-03_ed-1_seq-7`).
    #[arg(long, value_delimiter = ',', required = true)]
    pages: Vec<String>,
    #[arg(long, value_enum)]
    reason: OcrReason,
    /// The plan name recorded in the ledger.
    #[arg(long, default_value = "manual")]
    plan: String,
    /// Look for the pages only in this base batch.
    #[arg(long)]
    batch: Option<String>,
    /// Queue pages the ledger already has outstanding: after a run that
    /// wrote its ledger rows but failed to put some messages. Without
    /// `--column-cut-reread`, an outstanding re-read is skipped.
    #[arg(long)]
    include_outstanding: bool,
    /// Queue the pages as column-cut re-reads (#2122): the sha256 of the
    /// pinned re-read list (`HANDOFF_REREAD_LIST_SHA256`). Each ledger row
    /// carries it, and only output marked with it settles the row. A page
    /// whose scan isn't held is skipped. With `--include-outstanding` it only
    /// recovers this list's outstanding reservations under `--plan`: each
    /// one's original message is sent again, with no new ledger row.
    #[arg(long)]
    column_cut_reread: Option<String>,
    /// The BOINC controller's hand-off state, read only with
    /// `--column-cut-reread` for its held-pages lists: a page whose old
    /// whole-page attempt is still outstanding is re-read only when the
    /// lists hold that attempt's own message. Unset: such a page is skipped
    /// as `outstanding`.
    #[arg(long, env = "USNM_OCR_HANDOFF_URL")]
    handoff_url: Option<String>,
    /// The exchange account's `ocr-out`, for the scan gate: only pages on
    /// the newest fetched list there (`fetched/<manifest>/`) are sent; the
    /// rest get their ledger rows and wait under `ocr-local/awaiting/` for
    /// `ocr-sync` to send them once their scans are held. Unset: every page
    /// waits.
    #[arg(long, env = "USNM_OCR_OUT_URL")]
    out_url: Option<String>,
    /// The index version whose fetched list the scan gate reads. Default:
    /// the published version.
    #[arg(long, env = "USNM_OCR_SEED_MANIFEST")]
    manifest: Option<String>,
    /// The manifest version whose fetched list the scan gate reads, when
    /// it isn't `--manifest` (`USNM_OCR_SEED_FETCHED_LIST`, as the seeder).
    #[arg(long, env = "USNM_OCR_SEED_FETCHED_LIST")]
    fetched_list: Option<String>,
    /// Count what would be queued; write and send nothing.
    #[arg(long)]
    dry_run: bool,
}

/// Withdraw a seed plan: record its outstanding bulk pages as `withdrawn`
/// in the ledger, so they leave the seeder's window and are not sent again
/// under that plan. Queue messages are not touched: a receiver deletes each
/// one when it reads it. Run it only for a plan no receiver is claiming.
#[derive(Args)]
pub(crate) struct OcrWithdrawArgs {
    /// The plan name the pages were seeded under.
    #[arg(long)]
    seed_plan: String,
    /// The BOINC controller's hand-off state, read only for its held-pages
    /// lists: a page the controller has settled is kept. Unset: no page is
    /// treated as settled.
    #[arg(long, env = "USNM_OCR_HANDOFF_URL")]
    handoff_url: Option<String>,
    /// Count the pages and write nothing.
    #[arg(long)]
    dry_run: bool,
}

pub(crate) async fn ocr_withdraw_command(
    cli: &Cli,
    state: State,
    args: &OcrWithdrawArgs,
) -> anyhow::Result<Option<Published>> {
    let opts = usnm_ocr_local::enqueue::WithdrawOptions {
        plan: args.seed_plan.clone(),
        dry_run: args.dry_run,
    };
    let handoff = args
        .handoff_url
        .as_deref()
        .map(usnm_store::open)
        .transpose()?;
    let report = usnm_ocr_local::enqueue::withdraw(
        &state,
        usnm_store::open(&cli.stores.curated)?.as_ref(),
        handoff.as_deref(),
        &opts,
    )
    .await?;
    println!("{}", serde_json::to_string(&report)?);
    Ok(None)
}

/// Queue dead-lettered pages again by their cause and kind (12 §12.5
/// Step 8), from the dead letters `ocr-sync` drained into `ocr-local`.
#[derive(Args)]
pub(crate) struct OcrRequeueArgs {
    #[arg(long, env = "USNM_OCR_QUEUE_URL")]
    pub(crate) queue_url: String,
    /// `dequeue_count`, `invalid`, `permanent` or `unroutable`.
    #[arg(long)]
    cause: String,
    /// For `invalid`: the check that failed.
    #[arg(long)]
    kind: Option<String>,
    /// Only dead letters drained on or after this UTC day (YYYY-MM-DD).
    #[arg(long)]
    since: Option<chrono::NaiveDate>,
    /// The plan name recorded in the ledger.
    #[arg(long, default_value = "requeue")]
    plan: String,
    #[arg(long, default_value_t = 1000)]
    max_pages: usize,
    /// The exchange account's `ocr-out`, for the scan gate: only pages on
    /// the newest fetched list there (`fetched/<manifest>/`) are sent; the
    /// rest get their ledger rows and wait under `ocr-local/awaiting/` for
    /// `ocr-sync` to send them once their scans are held. Unset: every page
    /// waits.
    #[arg(long, env = "USNM_OCR_OUT_URL")]
    out_url: Option<String>,
    /// The index version whose fetched list the scan gate reads. Default:
    /// the published version.
    #[arg(long, env = "USNM_OCR_SEED_MANIFEST")]
    manifest: Option<String>,
    /// The manifest version whose fetched list the scan gate reads, when
    /// it isn't `--manifest` (`USNM_OCR_SEED_FETCHED_LIST`, as the seeder).
    #[arg(long, env = "USNM_OCR_SEED_FETCHED_LIST")]
    fetched_list: Option<String>,
    #[arg(long)]
    dry_run: bool,
}

/// Stage exactly one third-party whole-page reading, never selected or queued.
#[derive(Args)]
pub(crate) struct OcrAlternateStageArgs {
    /// Directory holding binding.json, source-image, baseline.txt,
    /// source.alto.xml, source.txt, registration and rights.
    #[arg(long)]
    input: std::path::PathBuf,
}

/// Append a reviewed alternate preview decision; never change release or queues.
#[derive(Args)]
pub(crate) struct OcrAlternateDecideArgs {
    #[arg(long)]
    decision: std::path::PathBuf,
    /// Checksummed, same-source paired human-reference review; select only.
    #[arg(long)]
    comparison: Option<std::path::PathBuf>,
}

/// Read the current alternate preview, revalidating selected artifacts/evidence.
#[derive(Args)]
pub(crate) struct OcrAlternatePreviewArgs {
    #[arg(long)]
    subject: std::path::PathBuf,
}

/// Verify a supersession list's every selection now and store it create-only
/// by SHA-256. Changes no scheduling until `USNM_OCR_SEED_SUPERSESSION` pins it.
#[derive(Args)]
pub(crate) struct OcrAlternateSupersessionArgs {
    #[arg(long)]
    list: std::path::PathBuf,
}

/// Report, read-only, which pages of a stored supersession list are avoidable
/// new work, already recognised, in flight or settled, and which don't verify.
#[derive(Args)]
pub(crate) struct OcrAlternateAccountingArgs {
    /// The list's SHA-256, as `ocr-alternate-supersession` printed it.
    #[arg(long)]
    supersession: String,
}

fn alternate_read_file(path: &std::path::Path, max: u64) -> anyhow::Result<Vec<u8>> {
    use std::io::Read;
    let file = std::fs::File::open(path)?;
    anyhow::ensure!(file.metadata()?.len() <= max, "alternate input: size bound");
    let mut bytes = Vec::new();
    file.take(max + 1).read_to_end(&mut bytes)?;
    anyhow::ensure!(bytes.len() as u64 <= max, "alternate input: size bound");
    Ok(bytes)
}

pub(crate) async fn ocr_alternate_decide_command(
    cli: &Cli,
    state: State,
    args: &OcrAlternateDecideArgs,
) -> anyhow::Result<Option<Published>> {
    let decision = serde_json::from_slice(&alternate_read_file(&args.decision, 65536)?)
        .map_err(|_| anyhow::anyhow!("alternate decision refused: invalid decision JSON"))?;
    let comparison = args
        .comparison
        .as_ref()
        .map(|p| alternate_read_file(p, 65536))
        .transpose()?;
    let curated = usnm_store::open(&cli.stores.curated)?;
    let receipt = usnm_ocr_local::alternate_decisions::decide(
        &state,
        &owner_id(),
        curated.as_ref(),
        &decision,
        comparison.as_deref(),
    )
    .await?;
    println!("{}", serde_json::to_string_pretty(&receipt)?);
    Ok(None)
}

pub(crate) async fn ocr_alternate_preview_command(
    cli: &Cli,
    args: &OcrAlternatePreviewArgs,
) -> anyhow::Result<Option<Published>> {
    let subject = serde_json::from_slice(&alternate_read_file(&args.subject, 65536)?)
        .map_err(|_| anyhow::anyhow!("alternate preview refused: invalid subject JSON"))?;
    let curated = usnm_store::open(&cli.stores.curated)?;
    let receipt = usnm_ocr_local::alternate_decisions::read(curated.as_ref(), &subject).await?;
    println!("{}", serde_json::to_string_pretty(&receipt)?);
    Ok(None)
}

pub(crate) async fn ocr_alternate_supersession_command(
    cli: &Cli,
    args: &OcrAlternateSupersessionArgs,
) -> anyhow::Result<Option<Published>> {
    let bytes = alternate_read_file(&args.list, usnm_ocr_local::supersession::MAX_BYTES as u64)?;
    let curated = usnm_store::open(&cli.stores.curated)?;
    let sha256 = usnm_ocr_local::supersession::publish(curated.as_ref(), &bytes).await?;
    println!(
        "{}",
        serde_json::to_string_pretty(&serde_json::json!({
            "sha256": sha256,
            "path": usnm_ocr_local::supersession::path(&sha256),
        }))?
    );
    Ok(None)
}

pub(crate) async fn ocr_alternate_accounting_command(
    cli: &Cli,
    args: &OcrAlternateAccountingArgs,
) -> anyhow::Result<Option<Published>> {
    let curated = usnm_store::open(&cli.stores.curated)?;
    let ledger = usnm_ocr_local::ledger::load(curated.as_ref()).await?;
    let accounting =
        usnm_ocr_local::supersession::account(curated.as_ref(), &ledger, args.supersession.trim())
            .await?;
    println!("{}", serde_json::to_string_pretty(&accounting)?);
    Ok(None)
}

fn alternate_binding(bytes: &[u8]) -> anyhow::Result<usnm_ocr_local::alternate::Binding> {
    serde_json::from_slice(bytes)
        .map_err(|_| anyhow::anyhow!("alternate binding refused: invalid binding JSON"))
}

pub(crate) async fn ocr_alternate_stage_command(
    cli: &Cli,
    state: State,
    args: &OcrAlternateStageArgs,
) -> anyhow::Result<Option<Published>> {
    let read = |name: &str, max| alternate_read_file(&args.input.join(name), max);
    let binding = alternate_binding(&read("binding.json", 65536)?)?;
    let image = read("source-image", 128 << 20)?;
    let baseline = read(
        "baseline.txt",
        usnm_ocr_local::checks::MAX_TEXT_BYTES as u64,
    )?;
    let alto = read("source.alto.xml", usnm_ocr_local::checks::MAX_ALTO_BYTES)?;
    let text = read("source.txt", usnm_ocr_local::checks::MAX_TEXT_BYTES as u64)?;
    let registration = read("registration", 1 << 20)?;
    let rights = read("rights", 1 << 20)?;
    let curated = usnm_store::open(&cli.stores.curated)?;
    let receipt = usnm_ocr_local::alternate::stage(
        &state,
        &owner_id(),
        curated.as_ref(),
        &binding,
        &usnm_ocr_local::alternate::Inputs {
            image: &image,
            baseline: &baseline,
            alto: &alto,
            text: &text,
            registration: &registration,
            rights: &rights,
        },
    )
    .await?;
    println!("{}", serde_json::to_string_pretty(&receipt)?);
    Ok(None)
}

pub(crate) async fn ocr_damage_command(
    cli: &Cli,
    start: tokio::time::Instant,
    args: &OcrDamageArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrDamageArgs {
        index_version,
        batches,
        sample_pct,
        compare_csv,
        parity,
        max_runtime_secs,
        parallel,
    } = args;
    let opts = usnm_ocr_local::ocr_damage::Options {
        index_version: index_version.clone().unwrap_or_default(),
        batches: batches.clone(),
        sample_pct: *sample_pct,
        compare_csv: compare_csv.clone(),
        parity: parity.clone(),
        deadline: deadline(start, *max_runtime_secs),
        parallel: parallel.unwrap_or_else(|| {
            std::thread::available_parallelism().map_or(1, std::num::NonZeroUsize::get)
        }),
    };
    let curated = usnm_store::open(&cli.stores.curated)?;
    let reference = usnm_store::open(&cli.stores.reference)?;
    usnm_ocr_local::ocr_damage::run(curated, reference.as_ref(), &opts)
        .await
        .map(|()| None)
}

pub(crate) async fn ocr_agreement_command(
    cli: &Cli,
    start: tokio::time::Instant,
    args: &OcrAgreementArgs,
) -> anyhow::Result<Option<Published>> {
    let sample_cut = args
        .sample_pct
        .map(usnm_ocr_local::ocr_damage::sample_cut)
        .transpose()?;
    let opts = usnm_ingest::text_agreement::Options {
        index_version: args.index_version.clone(),
        batches: args.batches.clone(),
        sample_cut,
        deadline: deadline(start, args.max_runtime_secs),
        parallel: args.parallel.unwrap_or_else(|| {
            std::thread::available_parallelism().map_or(1, std::num::NonZeroUsize::get)
        }),
    };
    let curated = usnm_store::open(&cli.stores.curated)?;
    let reference = usnm_store::open(&cli.stores.reference)?;
    let out = usnm_store::open(&args.out)?;
    usnm_ingest::text_agreement::run(curated, reference.as_ref(), out, &opts)
        .await
        .map(|_| None)
}

pub(crate) async fn ocr_prefetch_manifest_command(
    cli: &Cli,
    args: &OcrPrefetchManifestArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrPrefetchManifestArgs {
        index_version,
        partial,
        min_damage,
        unselected,
        name,
        exchange_url,
    } = args;
    let curated = usnm_store::open(&cli.stores.curated)?;
    let reference = usnm_store::open(&cli.stores.reference)?;
    let exchange = exchange_url.as_deref().map(usnm_store::open).transpose()?;
    let opts = usnm_ocr_local::ocr_prefetch::Options {
        index_version: index_version.clone(),
        partial: *partial,
        min_damage: *min_damage,
        unselected: *unselected,
        name: name.as_deref().unwrap_or_default().trim().to_owned(),
    };
    usnm_ocr_local::ocr_prefetch::run(
        curated.as_ref(),
        reference.as_ref(),
        exchange.as_deref(),
        &opts,
    )
    .await
    .map(|_| None)
}

pub(crate) async fn ocr_sync_command(
    cli: &Cli,
    state: State,
    start: tokio::time::Instant,
    args: &OcrSyncArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrSyncArgs {
        queue_url,
        out_url,
        quarantine_url,
        requests_url,
        handoff_url,
        max_parts,
        chunk,
        max_dead_letters,
        user_daily_max,
        report,
        no_db_holds,
        from_quarantine,
        reason,
        max_runtime_secs,
        seed,
    } = args;
    let seed = seed.options(false)?;
    let curated = usnm_store::open(&cli.stores.curated)?;
    if *report {
        let holds = usnm_ocr_local::quality_db::DbHolds::from_flags(*no_db_holds, None)?;
        let db = holds.open()?;
        usnm_ocr_local::report::run(
            curated.as_ref(),
            db.as_ref()
                .map(|d| d as &dyn usnm_ocr_local::quality_db::QualityHolds),
            holds,
        )
        .await?;
        return Ok(None);
    }
    let need = |v: &Option<String>, flag: &str| {
        v.clone().with_context(|| format!("ocr-sync needs {flag}"))
    };
    let stores = usnm_ocr_local::sync::Stores {
        curated,
        reference: usnm_store::open(&cli.stores.reference)?,
        out: usnm_store::open(&need(out_url, "--out-url")?)?,
        quarantine: usnm_store::open(&need(quarantine_url, "--quarantine-url")?)?,
        requests: requests_url.as_deref().map(usnm_store::open).transpose()?,
        queue: usnm_store::queue::open(&need(queue_url, "--queue-url")?)?,
        handoff: handoff_url.as_deref().map(usnm_store::open).transpose()?,
    };
    let opts = usnm_ocr_local::sync::Options {
        max_parts: *max_parts,
        chunk: *chunk,
        max_dead_letters: *max_dead_letters,
        user_daily_max: *user_daily_max,
        from_quarantine: from_quarantine.then(|| reason.clone()).flatten(),
        deadline: deadline(start, *max_runtime_secs),
        seed,
        // Read only with `--seed-skip-american-stories`, on first use.
        american_stories: Some(std::sync::Arc::new(
            usnm_ingest::american_stories::SeedTexts::default(),
        )),
    };
    usnm_ocr_local::sync::run(&state, &owner_id(), &stores, &opts)
        .await
        .map(|_| None)
}

pub(crate) async fn ocr_seed_command(
    cli: &Cli,
    state: State,
    start: tokio::time::Instant,
    args: &OcrSeedArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrSeedArgs {
        queue_url,
        out_url,
        handoff_url,
        seed,
        dry_run,
        max_runtime_secs,
    } = args;
    let opts = usnm_ocr_local::seed::Options {
        deadline: deadline(start, *max_runtime_secs),
        ..seed.options(*dry_run)?
    };
    let curated = usnm_store::open(&cli.stores.curated)?;
    let reference = usnm_store::open(&cli.stores.reference)?;
    let queue = usnm_store::queue::open(queue_url)?;
    let out = out_url.as_deref().map(usnm_store::open).transpose()?;
    let handoff = handoff_url.as_deref().map(usnm_store::open).transpose()?;
    let american_stories = usnm_ingest::american_stories::SeedTexts::default();
    let stores = usnm_ocr_local::seed::Stores {
        curated: curated.as_ref(),
        reference: reference.as_ref(),
        queue: &queue,
        out: out.as_deref(),
        american_stories: Some(&american_stories),
        handoff: handoff.as_deref(),
        gate: None,
    };
    let report = usnm_ocr_local::seed::run(&state, &owner_id(), &stores, &opts).await?;
    println!("{}", serde_json::to_string_pretty(&report)?);
    Ok(None)
}

pub(crate) async fn ocr_enqueue_command(
    cli: &Cli,
    state: State,
    args: &OcrEnqueueArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrEnqueueArgs {
        queue_url,
        pages,
        reason,
        plan,
        batch,
        include_outstanding,
        column_cut_reread,
        handoff_url,
        out_url,
        manifest,
        fetched_list,
        dry_run,
    } = args;
    let opts = usnm_ocr_local::enqueue::EnqueueOptions {
        pages: pages.clone(),
        reason: (*reason).into(),
        plan: plan.clone(),
        batch: batch.clone(),
        include_outstanding: *include_outstanding,
        column_cut_reread: column_cut_reread.clone(),
        dry_run: *dry_run,
    };
    let gate = scan_gate(&state, out_url, manifest, fetched_list).await?;
    let handoff = handoff_url.as_deref().map(usnm_store::open).transpose()?;
    usnm_ocr_local::enqueue::enqueue(
        &state,
        usnm_store::open(&cli.stores.curated)?.as_ref(),
        usnm_store::open(&cli.stores.reference)?.as_ref(),
        &usnm_store::queue::open(queue_url)?,
        &opts,
        &gate,
        handoff.as_deref(),
    )
    .await
    .map(|_| None)
}

pub(crate) async fn ocr_readings_import_command(
    cli: &Cli,
    state: State,
    args: &OcrReadingsImportArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrReadingsImportArgs {
        package,
        scans,
        out_url,
        handoff_url,
        plan,
        apply,
    } = args;
    let text = std::fs::read_to_string(package).context("read the package")?;
    let report = usnm_ocr_local::readings::import(
        &state,
        usnm_store::open(&cli.stores.curated)?.as_ref(),
        usnm_store::open(&cli.stores.reference)?.as_ref(),
        usnm_store::open(out_url)?.as_ref(),
        usnm_store::open(handoff_url)?.as_ref(),
        &usnm_ocr_local::readings::parse(&text)?,
        &usnm_ocr_local::readings::Options {
            plan: plan.clone(),
            scans: scans.clone(),
            apply: *apply,
            now: chrono::Utc::now(),
        },
    )
    .await?;
    println!("{}", serde_json::to_string_pretty(&report)?);
    Ok(None)
}

pub(crate) async fn ocr_requeue_command(
    cli: &Cli,
    state: State,
    args: &OcrRequeueArgs,
) -> anyhow::Result<Option<Published>> {
    let OcrRequeueArgs {
        queue_url,
        cause,
        kind,
        since,
        plan,
        max_pages,
        out_url,
        manifest,
        fetched_list,
        dry_run,
    } = args;
    let opts = usnm_ocr_local::enqueue::RequeueOptions {
        cause: cause.clone(),
        kind: kind.clone(),
        since: *since,
        plan: plan.clone(),
        max_pages: *max_pages,
        dry_run: *dry_run,
    };
    let gate = scan_gate(&state, out_url, manifest, fetched_list).await?;
    usnm_ocr_local::enqueue::requeue(
        &state,
        usnm_store::open(&cli.stores.curated)?.as_ref(),
        usnm_store::open(&cli.stores.reference)?.as_ref(),
        &usnm_store::queue::open(queue_url)?,
        &opts,
        &gate,
    )
    .await
    .map(|_| None)
}

/// The scan gate for `ocr-enqueue` and `ocr-requeue`: the newest fetched
/// list in `ocr-out`, or none (every page waits for its scan). The list is
/// `fetched_list`'s, or else `manifest`'s.
async fn scan_gate(
    state: &State,
    out_url: &Option<String>,
    manifest: &Option<String>,
    fetched_list: &Option<String>,
) -> anyhow::Result<usnm_ocr_local::scan_gate::ScanGate> {
    let out = out_url.as_deref().map(usnm_store::open).transpose()?;
    Ok(usnm_ocr_local::scan_gate::ScanGate::load(
        state,
        out.as_deref(),
        gate_version(manifest, fetched_list),
    )
    .await)
}

/// The version whose fetched list the scan gate reads: `fetched_list`, or
/// else `manifest`; empty: the published version.
fn gate_version<'a>(manifest: &'a Option<String>, fetched_list: &'a Option<String>) -> &'a str {
    let list = fetched_list.as_deref().unwrap_or_default().trim();
    if list.is_empty() {
        manifest.as_deref().unwrap_or_default().trim()
    } else {
        list
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn invalid_alternate_binding_errors_do_not_echo_private_values() {
        for bytes in [
            br#"{"dpi":"PRIVATE_BINDING_SENTINEL"}"#.as_slice(),
            br#"{"text_rights":"PRIVATE_BINDING_SENTINEL"}"#.as_slice(),
        ] {
            let error = super::alternate_binding(bytes).unwrap_err();
            assert!(format!("{error:#}").contains("binding refused"));
            assert!(!format!("{error:#}").contains("PRIVATE_BINDING_SENTINEL"));
        }
    }

    use super::*;
    use crate::Command;
    use clap::Parser;

    #[test]
    fn ocr_damage_arguments() {
        use clap::CommandFactory;
        Cli::command().debug_assert();
        let parse = |args: &[&str]| {
            let mut all = vec![
                "usnm-ingest",
                "--curated",
                "c",
                "--reference",
                "r",
                "ocr-damage",
            ];
            all.extend_from_slice(args);
            Cli::try_parse_from(all)
        };
        assert!(parse(&[]).is_err(), "needs --version or --parity");
        assert!(parse(&["--parity", "p.jsonl.zst"]).is_ok());
        assert!(
            parse(&["--version", "v1", "--compare-csv", "x.csv.gz"]).is_err(),
            "--compare-csv needs --sample-pct"
        );
        assert!(
            parse(&["--version", "v1", "--sample-pct", "10"]).is_err(),
            "the gate needs --compare-csv"
        );
        assert!(parse(&[
            "--version",
            "v1",
            "--sample-pct",
            "10",
            "--compare-csv",
            "x.csv.gz"
        ])
        .is_ok());
        let cli = parse(&[
            "--version",
            "v1",
            "--batches",
            "a,b_ver02",
            "--max-runtime-secs",
            "60",
        ])
        .unwrap();
        let Command::OcrDamage(OcrDamageArgs {
            index_version,
            batches,
            max_runtime_secs,
            ..
        }) = cli.command
        else {
            panic!("not ocr-damage");
        };
        assert_eq!(index_version.as_deref(), Some("v1"));
        assert_eq!(batches, ["a", "b_ver02"]);
        assert_eq!(max_runtime_secs, Some(60));
    }

    #[test]
    fn ocr_agreement_arguments() {
        let parse = |args: &[&str]| {
            let mut all = vec![
                "usnm-ingest",
                "--curated",
                "c",
                "--reference",
                "r",
                "ocr-agreement",
            ];
            all.extend_from_slice(args);
            Cli::try_parse_from(all)
        };
        assert!(parse(&["--out", "o"]).is_err(), "needs --version");
        assert!(parse(&["--version", "v1"]).is_err(), "needs --out");
        let cli = parse(&[
            "--version",
            "v1",
            "--out",
            "o",
            "--sample-pct",
            "1",
            "--parallel",
            "5",
        ])
        .unwrap();
        let Command::OcrAgreement(OcrAgreementArgs {
            index_version,
            out,
            sample_pct,
            parallel,
            ..
        }) = cli.command
        else {
            panic!("not ocr-agreement");
        };
        assert_eq!(index_version, "v1");
        assert_eq!(out, "o");
        assert_eq!(sample_pct, Some(1.0));
        assert_eq!(parallel, Some(5));
    }

    #[test]
    fn ocr_seed_arguments() {
        let parse = |args: &[&str]| {
            let mut all = vec![
                "usnm-ingest",
                "--curated",
                "c",
                "--reference",
                "r",
                "ocr-seed",
                "--queue-url",
                "q",
            ];
            all.extend_from_slice(args);
            Cli::try_parse_from(all)
        };
        let cli = parse(&[
            "--seed-plan",
            "pilot-deu",
            "--seed-languages",
            "deu",
            "--seed-years",
            "1850-1919",
            "--seed-max-pages",
            "3000",
            "--seed-pilot",
            "--bulk-window",
            "1000",
            "--handoff-url",
            "h",
            "--dry-run",
        ])
        .unwrap();
        let Command::OcrSeed(OcrSeedArgs {
            seed,
            dry_run,
            handoff_url,
            ..
        }) = cli.command
        else {
            panic!("not ocr-seed");
        };
        assert!(dry_run);
        assert_eq!(handoff_url.as_deref(), Some("h"));
        let opts = seed.options(true).unwrap();
        assert_eq!(opts.plan, "pilot-deu");
        assert_eq!(opts.languages, ["deu"]);
        assert_eq!(opts.years, Some((1850, 1919)));
        assert_eq!(opts.max_pages, Some(3000));
        assert_eq!(opts.window, 1000);
        assert_eq!(opts.refill_below, 0);
        assert_eq!(opts.visible_target, 0);
        assert!(opts.pilot && !opts.skip_american_stories);
        assert!((opts.min_damage - 0.25).abs() < 1e-12);
        assert_eq!(opts.supersession, None);
        // A supersession list is pinned by its exact lowercase SHA-256.
        for (sha, ok) in [
            ("a".repeat(64), true),
            ("A".repeat(64), false),
            ("abc".to_owned(), false),
        ] {
            let cli = parse(&["--seed-plan", "p", "--seed-supersession", &sha]).unwrap();
            let Command::OcrSeed(OcrSeedArgs { seed, .. }) = cli.command else {
                panic!("not ocr-seed");
            };
            let opts = seed.options(false);
            assert_eq!(opts.is_ok(), ok, "{sha}");
            if ok {
                assert_eq!(opts.unwrap().supersession, Some(sha));
            }
        }
        // A pilot needs a budget.
        let cli = parse(&[
            "--seed-plan",
            "p",
            "--seed-pilot",
            "--seed-languages",
            "deu",
        ])
        .unwrap();
        let Command::OcrSeed(OcrSeedArgs { seed, .. }) = cli.command else {
            panic!("not ocr-seed");
        };
        assert!(seed.options(false).is_err());
        // ocr-sync takes the same settings; no plan leaves seeding off.
        let cli = Cli::try_parse_from([
            "usnm-ingest",
            "--curated",
            "c",
            "--reference",
            "r",
            "ocr-sync",
        ])
        .unwrap();
        let Command::OcrSync(OcrSyncArgs { seed, .. }) = cli.command else {
            panic!("not ocr-sync");
        };
        assert!(!seed.options(false).unwrap().on());
    }

    #[test]
    fn an_unselected_manifest_reads_its_base_versions_fetched_list() {
        let seed = |extra: &[&str]| {
            let mut all = vec![
                "usnm-ingest",
                "--curated",
                "c",
                "--reference",
                "r",
                "ocr-seed",
                "--queue-url",
                "q",
                "--seed-plan",
                "fetched-eng-unselected-20261215",
                "--seed-source",
                "fetched",
                "--seed-manifest",
                "pages-v20261010-2-unselected",
            ];
            all.extend_from_slice(extra);
            let Command::OcrSeed(OcrSeedArgs { seed, .. }) =
                Cli::try_parse_from(all).unwrap().command
            else {
                panic!("not ocr-seed");
            };
            seed.options(false).unwrap()
        };
        // Default: the seed manifest's own list.
        let opts = seed(&[]);
        assert_eq!(opts.fetched_list, "");
        assert_eq!(opts.fetched_list_version(), "pages-v20261010-2-unselected");
        let opts = seed(&["--seed-fetched-list", "pages-v20261010-2"]);
        assert_eq!(opts.manifest, "pages-v20261010-2-unselected");
        assert_eq!(opts.fetched_list_version(), "pages-v20261010-2");
        // ocr-enqueue and ocr-requeue gate on the same list.
        let (m, l) = (Some("m-unselected".to_owned()), Some(" m ".to_owned()));
        assert_eq!(gate_version(&m, &l), "m");
        assert_eq!(gate_version(&m, &None), "m-unselected");
        assert_eq!(gate_version(&None, &None), "");
        // The manifest builder's complement mode.
        let cli = Cli::try_parse_from([
            "usnm-ingest",
            "--curated",
            "c",
            "--reference",
            "r",
            "ocr-prefetch-manifest",
            "--version",
            "pages-v20261010-2",
            "--unselected",
        ])
        .unwrap();
        let Command::OcrPrefetchManifest(OcrPrefetchManifestArgs {
            unselected, name, ..
        }) = cli.command
        else {
            panic!("not ocr-prefetch-manifest");
        };
        assert!(unselected);
        assert_eq!(name, None);
    }
}
