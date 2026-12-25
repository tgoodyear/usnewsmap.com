//! `usnm-ocr-worker prefetch` (#368): fetch the scans a manifest lists
//! (`usnm_ocr_contract::prefetch`) onto a node's disk ahead of the workers,
//! so every engine reads the same local scan and LoC serves each image
//! once.
//!
//! **Fetching** goes through [`LocClient`], the worker's own client, batch
//! route first: the page's JP2 from its batch directory on LoC's storage
//! service, found through the batch's bag manifest and the issue's METS
//! (both kept on disk), and only for a page that route can't place, the
//! item API and the IIIF JPEG. The same User-Agent, 1 s between storage
//! requests (sharing the image server's budget unless told otherwise), 1 s
//! between image requests and 5 s between loc.gov API requests (shared by
//! every page in flight in this process),
//! `Retry-After` honoured on 429 and 503 and a 403 held the same way, at
//! most an hour. Nothing works around a block: after
//! [`Options::max_failures_in_a_row`] pages from at least
//! [`Options::stop_min_titles`] titles fail in a row the run stops.
//! A lock file in the output directory keeps it to one fetching process.
//!
//! **Mirrors** ([`Options::mirrors`], off unless named): a full-size JP2
//! the batch route has placed (LoC's METS gave its frame and the bag its
//! md5) is asked of a copy of LoC's files first: the state partner that
//! serves its awardee's batches, then the Wayback Machine
//! ([`crate::loc::mirror`]). Bytes that match the bag's md5 are taken with
//! LoC's URL and IIIF base, as LoC's own would be; anything else (a miss,
//! another file, a hold) goes on to LoC. Each mirror is paced and held on
//! its own, never in LoC's budget. A page a mirror served says nothing
//! about LoC, so it neither ends a run of failures nor clears a cool-off.
//! Where each mirrored page's bytes came from is in
//! `<out>/sources-<tag>.jsonl` ([`SourceLine`]); the sidecar is the same as
//! for LoC's.
//!
//! **The fetch queue** ([`Options::queue`], off by default; #1413): a
//! full-size JP2 the batch places, which neither LoC's bucket nor a mirror
//! has, is not asked of LoC's storage service. A job for it
//! ([`QueueJob`]) is appended to a file for `usnm-ocr-worker fetch add`,
//! and the page is counted in the status's `queued_for_fetch` and left for
//! a later run. That run reads the file the queue's fetcher staged before
//! it asks anyone else, checks it against the bag's md5, records it as a
//! mirror's with source `queue` (`fetched_queue`), and removes the staged
//! file once the scan and its sidecar are written.
//!
//! **The scan inventory** ([`Options::inventory`], off by default; #2351): a
//! page with no scan on disk is asked for only after the inventory says so
//! (`begin_request`), whichever source would serve it. One it holds in another
//! store, knows as fetched or lost, or has a live request for is left alone and
//! counted in the status's `inventory_refused`. Each scan written is recorded
//! and its request settled; a scan found on disk that the inventory doesn't
//! hold is recorded from its sidecar (`inventory_recorded`). A database that
//! can't be reached stops the run, so nothing is fetched unrecorded.
//!
//! **LoC's bucket** ([`crate::loc::bucket`], off unless the client is given
//! it): LoC's own S3 copy of the batches it holds, asked before
//! `tile.loc.gov` for the bag manifest and the METS (inside the client) and
//! for a full-size JP2, before the mirrors. It is checked, recorded and
//! counted as a mirror is (`sources-<tag>.jsonl` with source
//! `ndnp-batches`, `fetched_bucket` and the status's `bucket`), and like a
//! mirror's, a page it served neither ends a run of failures nor clears a
//! cool-off: it says nothing about `tile.loc.gov`. Its sidecar has the
//! URL and IIIF base the client placed the page under: for a batch whose
//! manifest came from the bucket, the guess its name gives until LoC
//! confirms or moves it ([`crate::loc::Bag::guessed`]).
//!
//! **Item errors** (#414): when loc.gov answers 503 for one issue's item
//! while serving others ([`FetchError::Item`], the client's notes say when;
//! on the storage service, the issue's METS or a JP2), the issue's pages
//! are skipped on that route for [`Options::item_cooloff`] and asked
//! again after it, in the same run (it waits for them at the end) or the
//! next. After [`Options::item_max_cooloffs`] cool-offs the issue is
//! permanent. Each skipped page is a `loc_item_error` failure line; the
//! issues are kept in `<out>/item-errors.json` ([`ItemError`]) so a restart
//! keeps their cool-offs.
//!
//! **Two sets** (the maintainer's split, #368): the *keep* set, every
//! non-English page and the worst English batches' pages, is kept for good;
//! the *buffer* set, the rest of English, is a rolling buffer that the
//! workers empty as they read it (ADR-0015 decision 9). Keep pages are
//! fetched first, in [`priority`] order, then buffer pages in issue order,
//! and the fetcher waits whenever the buffer's scans on disk reach
//! [`Options::buffer_cap`], looking again every minute.
//!
//! **Layout**: `<out>/<set>/<batch>/<lccn>/<date>/<edition>/<seq>.<ext>`
//! (`<set>` is `keep` or `buffer`, so nothing that empties the buffer can
//! reach a keep scan), where
//! `<ext>` is `jp2` for a full scan fetched through its batch (the original
//! JP2, checked against the bag's md5), `jpg` for a full scan fetched as
//! the IIIF JPEG (before #368's batch route, or through the item API when
//! the batch route can't place the page) and `pct<n>.jpg` for one scaled
//! to n%, with a sidecar `<file>.json` ([`Sidecar`]) holding the LoC URL,
//! the IIIF base, the fetch time, the size, the sha256 and, for a JP2, the
//! bag's md5. The scan is written to a `.part`
//! file, synced and renamed, then the sidecar the same way, so a scan
//! counts only once its sidecar is there. Each fetch is also appended to
//! `<out>/index-<tag>.jsonl`, and each failure to `<out>/failures-<tag>.jsonl`
//! (`<tag>` is `full` or `pct<n>`).
//!
//! **Cut short at LoC** (#1457): a JP2 whose box, marker and tile-part
//! headers say its codestream stops before its end
//! ([`usnm_ocr_contract::jp2::truncation`]) is LoC's file as it is (it
//! matched the bag's md5), so no fetch repairs it, and OCR would fail on it
//! or read part of the page. It isn't written or indexed, so no worker or
//! BOINC export gets it: it is a `source_truncated` failure line, counted in
//! the status's `source_truncated`, and a line of
//! `<out>/source-truncated.jsonl` ([`SourceTruncatedLine`]), the list to
//! report to LoC. The page keeps LoC's text.
//!
//! **Resuming**: a page whose scan and sidecar are there, in either format,
//! with the size, sha256 and (if recorded) md5 the sidecar records, is
//! skipped; anything else is fetched again, except a page
//! `source-truncated.jsonl` lists for the same batch version, which is
//! counted as `source_truncated` again without asking LoC. The JPEGs
//! fetched before the batch route stay valid and aren't fetched again as
//! JP2s.
//!
//! **Status**: `<out>/status-<tag>.json` ([`Status`]), rewritten every
//! [`Options::progress_every`] pages and every 30 s, with a log line
//! (JSON on stdout, so journald under systemd) at each one. Logs name
//! pages by doc_id.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{bail, Context};
use bytes::Bytes;
use chrono::{DateTime, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use tokio::sync::{watch, Semaphore};
use tokio::time::Instant;
use usnm_core::ids::PageKey;
use usnm_ocr_contract::jp2;
use usnm_ocr_contract::prefetch::{self, ManifestRow};
// The sets and the fetch order are the contract's, so the seeder (12 Step
// 11) can queue pages in the order they are fetched.
pub use usnm_ocr_contract::prefetch::{priority, set_of, Set, WORST_ENGLISH};

use crate::loc::bucket::{self, BucketStatus};
use crate::loc::mirror::{self, Mirrors};
use crate::loc::{issue_id, FetchError, ImageSize, LocClient, Scan, ScanFormat, USER_AGENT};

mod cooling;
mod estimate;
mod inventory;
mod layout;
mod select;

use cooling::{Check, Cooling};
use inventory::Asked;
use layout::{last_fetched, lock, there, write_atomic, Elsewhere, Lines};

pub use cooling::ItemError;
pub use estimate::{estimate, Estimate};
pub use inventory::Inventory;
pub use layout::{
    consumed_path, dir_scan_bytes, formats, matches_sidecar, page_path, read_index, scan_path,
    sidecar_path, tag, Sidecar,
};
pub use select::{sample, select};

/// How often a fetcher waiting at the buffer cap counts the buffer again.
pub const BUFFER_RECHECK: Duration = Duration::from_secs(60);

/// Characters of an error a failure line keeps: room for a tile.loc.gov
/// address and the whole error chain after it, the cause last.
const MAX_FAILURE_CHARS: usize = 1000;

/// What to fetch.
#[derive(Debug, Clone)]
pub struct Options {
    /// The manifest (`manifest.parquet`).
    pub manifest: PathBuf,
    /// The root the scans go under.
    pub out: PathBuf,
    /// The keep set's resolution.
    pub size: ImageSize,
    /// The buffer set's resolution.
    pub buffer_size: ImageSize,
    /// Which sets to fetch.
    pub sets: Sets,
    /// Wait while the buffer set's scans on disk reach this many bytes.
    pub buffer_cap: u64,
    /// Only the first this many pages (after `sample`).
    pub limit: Option<usize>,
    /// A sample of about this many pages, stratified by language and decade.
    pub sample: Option<usize>,
    /// Pages in flight at once (they share the pacers).
    pub concurrency: usize,
    /// A status write and log line every this many pages.
    pub progress_every: u64,
    /// Stop after this many pages fail in a row...
    pub max_failures_in_a_row: u32,
    /// ...from at least this many titles, so one title's broken items
    /// can't stop the run (1: any pages).
    pub stop_min_titles: usize,
    /// How long an issue whose item was an item error is skipped.
    pub item_cooloff: Duration,
    /// Cool-offs before such an issue is taken as permanent.
    pub item_max_cooloffs: u32,
    /// The order pages are fetched in.
    pub order: Order,
    /// Stop starting pages once the scans of this run's pages that are
    /// on disk (already there or fetched) add up to this many bytes.
    pub max_total_bytes: Option<u64>,
    /// The lock that keeps it to one fetching process; default
    /// `<out>/.prefetch.lock`. Runs into different directories that must
    /// not overlap (a sample beside the bulk fetch) share one.
    pub lock_file: Option<PathBuf>,
    /// Copies of LoC's JP2s to ask before LoC (the module notes); none by
    /// default.
    pub mirrors: Option<Arc<Mirrors>>,
    /// Only pages of these awardees' batches (the batch name's first part,
    /// e.g. `nbu`), such as those a mirror serves; all when empty.
    pub awardees: Vec<String>,
    /// Manifest directory-name prefixes (e.g. `queue-quality-`) whose
    /// manifests take pages' JP2s only from LoC's bucket or a mirror: a page
    /// neither has is deferred (`deferred_needs_loc`), never asked of LoC's
    /// storage service, item API or IIIF, and left for a later run. Batch
    /// manifests and METS still come from LoC when the bucket can't serve
    /// them. None by default.
    pub no_loc_prefixes: Vec<String>,
    /// Hand full-size JP2s that only LoC has to the fetch queue (#1413)
    /// instead of asking LoC's storage service for them; none by default.
    pub queue: Option<QueueHandoff>,
    /// Ask the scan inventory (#2351) before asking anyone for a page, and
    /// record each scan in it; none by default. Full-size scans only.
    pub inventory: Option<Arc<Inventory>>,
}

/// Handing JP2s to the fetch queue (#1413). A page the batch places, whose
/// JP2 neither LoC's bucket nor a mirror has, is not asked of LoC's storage
/// service by this run: a job for it is appended to `jobs`, for
/// `usnm-ocr-worker fetch add --urls-file`, and the page is left for a later
/// run. That run takes the JP2 the queue's fetcher put under `stage`, when
/// its bytes match the bag's md5, as it takes a mirror's, and removes the
/// staged file once the scan is written.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QueueHandoff {
    /// Where the queue's fetcher puts the JP2s: an absolute directory both
    /// it and this run can reach.
    pub stage: PathBuf,
    /// The file the job lines are appended to.
    pub jobs: PathBuf,
}

/// The source name of a JP2 the fetch queue staged, in `sources-<tag>.jsonl`.
pub const QUEUE: &str = "queue";

/// The most a queued JP2 may be: the limit a JP2 from LoC has here.
const QUEUE_MAX_BYTES: u64 = crate::loc::MAX_IMAGE_BYTES as u64;

/// A job for the fetch queue: one line of a `fetch add --urls-file` file.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QueueJob {
    pub sources: Vec<String>,
    pub name: String,
    /// A ceiling: the bag lists an md5, not a size or a SHA-256.
    pub size: u64,
    pub dest: PathBuf,
}

/// The path of the JP2 at `url`, without its host: its parts, when each is
/// a plain name.
fn url_parts(url: &str) -> Option<Vec<&str>> {
    let path = url.split_once("://")?.1.split_once('/')?.1;
    let parts: Vec<&str> = path.split('/').collect();
    let plain = |p: &&str| {
        !p.is_empty() && *p != "." && *p != ".." && !p.contains(['\\', '?', '#', ':', '%'])
    };
    (parts.iter().all(plain)).then_some(parts)
}

/// Where the queue's fetcher is asked to put the JP2 at `url`: the URL's
/// path under `stage`. `None` for a URL whose path isn't plain names.
pub fn staged_path(stage: &Path, url: &str) -> Option<PathBuf> {
    Some(
        url_parts(url)?
            .iter()
            .fold(stage.to_owned(), |p, part| p.join(part)),
    )
}

/// The queue job for the JP2 at `url`. Its name is the URL's path with `:`
/// for `/`, so one file is one job however often it is asked for.
pub fn queue_job(stage: &Path, url: &str) -> Option<QueueJob> {
    let parts = url_parts(url)?;
    let name = parts.join(":");
    (!name.starts_with('.')).then(|| QueueJob {
        sources: vec![url.to_owned()],
        name,
        size: QUEUE_MAX_BYTES,
        dest: staged_path(stage, url).expect("the parts are plain"),
    })
}

/// Whether `fetch add --urls-file` takes `job`'s line: its own parser and
/// checks, so nothing is counted as queued that the queue would refuse.
fn importable(job: &QueueJob) -> anyhow::Result<()> {
    crate::fetcher::command::parse_jobs(&serde_json::to_string(job)?, &queue_defaults()).map(|_| ())
}

/// What `fetch add` fills in for a line that leaves it out; a job line
/// here leaves out nothing these decide.
fn queue_defaults() -> crate::fetcher::command::Defaults {
    crate::fetcher::command::Defaults {
        dest_dir: None,
        max_bytes: None,
        priority: 0,
        requested_by: "prefetch".into(),
        batch: None,
        max_attempts: 1,
    }
}

/// The jobs file, and the names of the jobs in it: `fetch add` refuses a
/// file that lists a name twice, so a page asked for again before the file
/// is rotated gets no second line.
struct QueueJobs {
    lines: Lines,
    names: Mutex<std::collections::HashSet<String>>,
}

impl QueueJobs {
    fn open(q: &QueueHandoff) -> anyhow::Result<Self> {
        let probe = queue_job(&q.stage, "https://loc.gov/a/b.jp2").expect("a plain URL");
        importable(&probe).with_context(|| {
            format!(
                "the fetch queue would refuse a destination under the staging directory {}",
                q.stage.display()
            )
        })?;
        // A line `fetch add` would refuse (one cut short by a crash, say) makes
        // it refuse the whole file, so nothing more is added to such a file.
        let text = match std::fs::read_to_string(&q.jobs) {
            Ok(t) => t,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
            Err(e) => return Err(e).with_context(|| format!("reading {}", q.jobs.display())),
        };
        let names = crate::fetcher::command::parse_jobs(&text, &queue_defaults())
            .with_context(|| {
                format!(
                    "the fetch queue would refuse the jobs file {}; repair or rotate it",
                    q.jobs.display()
                )
            })?
            .into_iter()
            .map(|j| j.job.name)
            .collect();
        let lines = Lines::open(&q.jobs)?;
        Ok(Self {
            lines,
            names: Mutex::new(names),
        })
    }

    /// Append `job`'s line unless the file has one for it.
    fn ask(&self, job: &QueueJob) -> anyhow::Result<()> {
        importable(job)?;
        let mut names = self.names.lock().expect("no holder panics");
        if !names.contains(&job.name) {
            self.lines.push(job)?;
            names.insert(job.name.clone());
        }
        Ok(())
    }
}

/// Whether `manifest` lives in a directory whose name starts with one of
/// `prefixes` (empty ones ignored).
pub fn no_loc_for(manifest: &Path, prefixes: &[String]) -> bool {
    // A relative path (`manifest.parquet`) is taken from where it is run.
    let manifest = std::path::absolute(manifest).unwrap_or_else(|_| manifest.to_path_buf());
    let Some(dir) = manifest
        .parent()
        .and_then(Path::file_name)
        .and_then(|d| d.to_str())
    else {
        return false;
    };
    prefixes
        .iter()
        .map(|p| p.trim())
        .any(|p| !p.is_empty() && dir.starts_with(p))
}

/// Which sets a run fetches.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Sets {
    Keep,
    Buffer,
    Both,
}

impl Sets {
    fn has(self, s: Set) -> bool {
        matches!(
            (self, s),
            (Self::Both, _) | (Self::Keep, Set::Keep) | (Self::Buffer, Set::Buffer)
        )
    }
}

/// The order pages are fetched in.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Order {
    /// The manifest's (issue) order.
    Issue,
    /// By [`priority`] group, then issue order within each.
    Priority,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            manifest: PathBuf::new(),
            out: PathBuf::new(),
            size: ImageSize::Full,
            buffer_size: ImageSize::Full,
            sets: Sets::Both,
            buffer_cap: 1_000_000_000_000,
            limit: None,
            sample: None,
            concurrency: 4,
            progress_every: 100,
            max_failures_in_a_row: 20,
            stop_min_titles: 3,
            item_cooloff: Duration::from_secs(24 * 3600),
            item_max_cooloffs: 3,
            order: Order::Priority,
            max_total_bytes: None,
            lock_file: None,
            mirrors: None,
            awardees: Vec::new(),
            no_loc_prefixes: Vec::new(),
            queue: None,
            inventory: None,
        }
    }
}

/// `status-<tag>.json`.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Status {
    /// `running`, `waiting` (the buffer is at its cap), `cooling` (every
    /// page left is in an issue cooling off after an item error), `done`,
    /// `budget` (`--max-total-bytes` reached), `stopped` (asked to) or
    /// `failed`.
    pub state: String,
    pub version: String,
    pub pid: u32,
    pub started_at: String,
    pub updated_at: String,
    pub manifest: String,
    pub manifest_sha256: String,
    pub resolution: String,
    pub out: String,
    /// Pages this run works through (after `--sample` and `--limit`).
    pub pages: u64,
    /// Pages finished: already there, fetched or failed.
    pub finished: u64,
    pub already_there: u64,
    pub fetched: u64,
    pub failed_permanent: u64,
    pub failed_transient: u64,
    /// Pages skipped because their issue's item was an item error (#414),
    /// each time one is skipped.
    #[serde(default)]
    pub failed_item_error: u64,
    /// Issues cooling off after an item error, and issues taken as
    /// permanent after the last cool-off.
    #[serde(default)]
    pub issues_cooling: u64,
    #[serde(default)]
    pub issues_item_permanent: u64,
    /// Of `fetched`: JP2s through the batch route, and pages that route
    /// couldn't place, fetched through the item API.
    #[serde(default)]
    pub fetched_jp2: u64,
    #[serde(default)]
    pub fetched_item_api: u64,
    /// Of `fetched_jp2`: JP2s whose bytes came from a mirror of LoC's
    /// files, matching the bag's md5.
    #[serde(default)]
    pub fetched_mirror: u64,
    /// Each mirror's counts and hold, by name.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub mirrors: BTreeMap<String, mirror::MirrorStatus>,
    /// Of `fetched_jp2`: JP2s whose bytes came from LoC's bucket, matching
    /// the bag's md5.
    #[serde(default)]
    pub fetched_bucket: u64,
    /// LoC's bucket's counts and hold, when it is used.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bucket: Option<BucketStatus>,
    /// Whether this run's manifest takes JP2s only from LoC's bucket and
    /// the mirrors ([`Options::no_loc_prefixes`]).
    #[serde(default)]
    pub no_loc: bool,
    /// Pages neither LoC's bucket nor a mirror had, left for a run that
    /// may ask LoC. Counted in `finished`, not as failures.
    #[serde(default)]
    pub deferred_needs_loc: u64,
    /// Pages whose JP2 this run asked the fetch queue for
    /// ([`Options::queue`]) and left for a later run. Counted in `finished`,
    /// not as failures.
    #[serde(default)]
    pub queued_for_fetch: u64,
    /// Of `fetched_mirror`: JP2s the fetch queue had staged.
    #[serde(default)]
    pub fetched_queue: u64,
    /// Pages whose JP2 is cut short at LoC (#1457): fetched in this run and
    /// not written, or listed in `source-truncated.jsonl` by an earlier one.
    /// Counted in `finished`, not as failures.
    #[serde(default)]
    pub source_truncated: u64,
    /// Pages with a scan file on disk that doesn't check out against its
    /// sidecar: kept as it is and not fetched again (2026-11-08). Counted
    /// in `finished`, not as failures.
    #[serde(default)]
    pub kept_unverified: u64,
    /// Pages the scan inventory said not to ask for ([`Options::inventory`]):
    /// held in another store, fetched before, lost, or being fetched. Counted
    /// in `finished`, not as failures.
    #[serde(default)]
    pub inventory_refused: u64,
    /// Scans found on disk that the inventory didn't hold, recorded by this run.
    #[serde(default)]
    pub inventory_recorded: u64,
    pub bytes_fetched: u64,
    /// This run's pages on disk: already there plus fetched.
    pub bytes_on_disk: u64,
    pub max_total_bytes: Option<u64>,
    /// The buffer set's scans on disk, as last counted, and its cap.
    pub buffer_bytes: u64,
    pub buffer_cap: u64,
    pub buffer_resolution: String,
    /// Pages of each set in this run.
    pub keep_pages: u64,
    pub buffer_pages: u64,
    pub elapsed_secs: u64,
    pub fetched_per_hour: f64,
    pub eta_secs: Option<u64>,
    /// Seconds loc.gov still holds our requests for, if it asked us to wait.
    pub loc_hold_secs: Option<u64>,
    pub last_doc_id: String,
    pub error: Option<String>,
}

pub use usnm_core::digest::sha256_hex as sha256;

fn now_rfc3339() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Secs, true)
}

/// A failure line.
#[derive(Debug, Serialize, Deserialize)]
pub struct Failure {
    pub doc_id: String,
    /// `permanent` (LoC said no, or lists no image, or an item error
    /// outlasted its cool-offs), `transient`, `loc_item_error` (skipped
    /// while its issue cools off after an item error, #414), or
    /// `source_truncated` (LoC's JP2 is cut short, #1457; never asked again).
    pub kind: String,
    pub error: String,
    pub at: String,
}

#[derive(Default)]
struct Counts {
    finished: AtomicU64,
    already_there: AtomicU64,
    fetched: AtomicU64,
    failed_permanent: AtomicU64,
    failed_transient: AtomicU64,
    bytes_fetched: AtomicU64,
    fetched_jp2: AtomicU64,
    fetched_item_api: AtomicU64,
    fetched_mirror: AtomicU64,
    fetched_bucket: AtomicU64,
    /// The keep set's scans of this run on disk: found there or fetched.
    keep_bytes: AtomicU64,
    /// The buffer set's scans on disk, all of them: the last count plus
    /// fetches since. Nothing deletes buffer scans since 2026-11-08; it is
    /// still counted again while waiting. It is what the cap is checked against.
    buffer_bytes: AtomicU64,
    /// This run's buffer pages found on disk or fetched (for the status and
    /// `--max-total-bytes`; consumed scans aren't taken off).
    run_buffer_bytes: AtomicU64,
    /// This run's buffer pages fetched (written), only: what a walk running
    /// alongside may have missed.
    buffer_written: AtomicU64,
    failed_item_error: AtomicU64,
    deferred_needs_loc: AtomicU64,
    queued_for_fetch: AtomicU64,
    fetched_queue: AtomicU64,
    kept_unverified: AtomicU64,
    inventory_refused: AtomicU64,
    inventory_recorded: AtomicU64,
    source_truncated: AtomicU64,
}

/// The failures since the last page that was done, and their titles.
#[derive(Default)]
struct Streak {
    pages: u32,
    titles: std::collections::BTreeSet<String>,
}

/// How a page ended.
#[derive(Debug, PartialEq)]
enum Outcome {
    /// Fetched, there already, or failed.
    Done,
    /// Left for a later run (stopped while waiting for the buffer).
    Left,
    /// Its issue is cooling off: asked again after this.
    Deferred(DateTime<Utc>),
}

struct Run {
    opts: Options,
    loc: Arc<LocClient>,
    counts: Counts,
    status: Mutex<Status>,
    status_path: PathBuf,
    status_write: Mutex<()>,
    /// The current state (`running` or `waiting`), which every status write
    /// reports until the run ends.
    state: Mutex<String>,
    /// Index and failure lines by resolution tag, so each file holds one
    /// resolution.
    index: BTreeMap<String, Lines>,
    failures: BTreeMap<String, Lines>,
    /// Where mirrored pages' bytes came from, by resolution tag (only
    /// with mirrors or LoC's bucket).
    sources: BTreeMap<String, Lines>,
    stop_rx: watch::Receiver<bool>,
    started: Instant,
    /// Set when the run must stop taking pages: (state, error).
    stop: Mutex<Option<(String, Option<String>)>>,
    streak: Mutex<Streak>,
    cooling: Cooling,
    /// Pages whose issue is cooling off, and when it can be asked again.
    deferred: Mutex<Vec<(DateTime<Utc>, ManifestRow)>>,
    /// JP2s only from LoC's bucket or a mirror ([`Options::no_loc_prefixes`]).
    no_loc: bool,
    /// The fetch queue's jobs file ([`Options::queue`]).
    queue_jobs: Option<QueueJobs>,
    /// `source-truncated.jsonl`, and the pages it lists.
    truncated_lines: Lines,
    truncated: Mutex<std::collections::HashSet<TruncatedKey>>,
}

/// A page in `source-truncated.jsonl`: its doc_id, batch and batch version.
type TruncatedKey = (String, String, u16);

impl Run {
    fn snapshot(&self, state: &str) -> Status {
        let c = &self.counts;
        let mut s = self.status.lock().expect("status lock").clone();
        s.state = state.to_owned();
        s.updated_at = now_rfc3339();
        s.finished = c.finished.load(Ordering::SeqCst);
        s.already_there = c.already_there.load(Ordering::SeqCst);
        s.fetched = c.fetched.load(Ordering::SeqCst);
        s.failed_permanent = c.failed_permanent.load(Ordering::SeqCst);
        s.failed_transient = c.failed_transient.load(Ordering::SeqCst);
        s.failed_item_error = c.failed_item_error.load(Ordering::SeqCst);
        s.deferred_needs_loc = c.deferred_needs_loc.load(Ordering::SeqCst);
        s.queued_for_fetch = c.queued_for_fetch.load(Ordering::SeqCst);
        s.fetched_queue = c.fetched_queue.load(Ordering::SeqCst);
        s.source_truncated = c.source_truncated.load(Ordering::SeqCst);
        s.kept_unverified = c.kept_unverified.load(Ordering::SeqCst);
        s.inventory_refused = c.inventory_refused.load(Ordering::SeqCst);
        s.inventory_recorded = c.inventory_recorded.load(Ordering::SeqCst);
        (s.issues_cooling, s.issues_item_permanent) = self.cooling.counts();
        s.bytes_fetched = c.bytes_fetched.load(Ordering::SeqCst);
        s.fetched_jp2 = c.fetched_jp2.load(Ordering::SeqCst);
        s.fetched_item_api = c.fetched_item_api.load(Ordering::SeqCst);
        s.fetched_mirror = c.fetched_mirror.load(Ordering::SeqCst);
        if let Some(m) = &self.opts.mirrors {
            s.mirrors = m.status();
        }
        s.fetched_bucket = c.fetched_bucket.load(Ordering::SeqCst);
        s.bucket = self.loc.bucket_status();
        s.buffer_bytes = c.buffer_bytes.load(Ordering::SeqCst);
        s.bytes_on_disk = self.on_disk();
        let secs = self.started.elapsed().as_secs_f64();
        s.elapsed_secs = secs as u64;
        let worked = s.finished.saturating_sub(s.already_there);
        s.fetched_per_hour = if secs >= 1.0 {
            (s.fetched as f64 * 3600.0 / secs * 10.0).round() / 10.0
        } else {
            0.0
        };
        s.eta_secs = (worked > 0 && secs >= 1.0)
            .then(|| (s.pages.saturating_sub(s.finished) as f64 * secs / worked as f64) as u64);
        s.loc_hold_secs = self
            .loc
            .held_until()
            .map(|t| t.saturating_duration_since(Instant::now()).as_secs());
        s
    }

    /// This run's scans: its keep and buffer pages found on disk or fetched.
    fn on_disk(&self) -> u64 {
        let c = &self.counts;
        c.keep_bytes.load(Ordering::SeqCst) + c.run_buffer_bytes.load(Ordering::SeqCst)
    }

    fn set_state(&self, state: &str) {
        *self.state.lock().expect("state lock") = state.to_owned();
    }

    /// Write the status in the current state.
    fn write_status(&self) {
        let state = self.state.lock().expect("state lock").clone();
        self.write_status_as(&state);
    }

    fn write_status_as(&self, state: &str) {
        // One write at a time: the ticker and the page tasks share the
        // `.tmp` file.
        let _one = self.status_write.lock().expect("status write lock");
        let s = self.snapshot(state);
        let write = || -> anyhow::Result<()> {
            let mut tmp = self.status_path.as_os_str().to_owned();
            tmp.push(".tmp");
            let tmp = PathBuf::from(tmp);
            std::fs::write(&tmp, serde_json::to_vec_pretty(&s)?)?;
            std::fs::rename(&tmp, &self.status_path)?;
            Ok(())
        };
        if let Err(e) = write() {
            tracing::warn!(error = %e, "can't write the status file");
        }
        tracing::info!(
            state,
            finished = s.finished,
            pages = s.pages,
            already_there = s.already_there,
            fetched = s.fetched,
            fetched_jp2 = s.fetched_jp2,
            fetched_item_api = s.fetched_item_api,
            failed_permanent = s.failed_permanent,
            failed_transient = s.failed_transient,
            failed_item_error = s.failed_item_error,
            deferred_needs_loc = s.deferred_needs_loc,
            queued_for_fetch = s.queued_for_fetch,
            source_truncated = s.source_truncated,
            kept_unverified = s.kept_unverified,
            inventory_refused = s.inventory_refused,
            inventory_recorded = s.inventory_recorded,
            issues_cooling = s.issues_cooling,
            bytes_fetched = s.bytes_fetched,
            bytes_on_disk = s.bytes_on_disk,
            buffer_bytes = s.buffer_bytes,
            fetched_per_hour = s.fetched_per_hour,
            eta_secs = s.eta_secs,
            loc_hold_secs = s.loc_hold_secs,
            "prefetch progress"
        );
    }

    fn stop_with(&self, state: &str, error: Option<String>) {
        let mut stop = self.stop.lock().expect("stop lock");
        if stop.is_none() {
            *stop = Some((state.to_owned(), error));
        }
    }

    fn stopping(&self) -> bool {
        self.stop.lock().expect("stop lock").is_some()
    }

    /// A page is done: the run of failures is over.
    fn streak_ok(&self) {
        *self.streak.lock().expect("streak lock") = Streak::default();
    }

    /// A page failed: stop once the run of failures is long enough and
    /// spans enough titles.
    fn streak_fail(&self, lccn: &str, msg: &str) {
        let mut s = self.streak.lock().expect("streak lock");
        s.pages += 1;
        s.titles.insert(lccn.to_owned());
        if s.pages >= self.opts.max_failures_in_a_row
            && s.titles.len() >= self.opts.stop_min_titles.max(1)
        {
            self.stop_with(
                "failed",
                Some(format!(
                    "{} pages from {} titles failed in a row (the last: {msg}); stopping rather than pressing on",
                    s.pages,
                    s.titles.len()
                )),
            );
        }
    }

    /// A page skipped for its issue's item error: a `loc_item_error` line
    /// and a later try, or a `permanent` line after the last cool-off.
    fn skip(&self, row: ManifestRow, t: &str, check: Check, why: &str) -> anyhow::Result<Outcome> {
        let c = &self.counts;
        let (kind, error, outcome) = match check {
            Check::Cooling(until) => {
                c.failed_item_error.fetch_add(1, Ordering::SeqCst);
                (
                    "loc_item_error",
                    format!(
                        "{why}; asked again after {}",
                        until.to_rfc3339_opts(SecondsFormat::Secs, true)
                    ),
                    Outcome::Deferred(until),
                )
            }
            Check::Permanent | Check::Go => {
                c.failed_permanent.fetch_add(1, Ordering::SeqCst);
                (
                    "permanent",
                    format!(
                        "{why}; loc.gov still answered 503 for the issue's item after {} cool-offs",
                        self.opts.item_max_cooloffs
                    ),
                    Outcome::Done,
                )
            }
        };
        self.failures[t].push(&Failure {
            doc_id: row.doc_id.clone(),
            kind: kind.into(),
            error: error.chars().take(MAX_FAILURE_CHARS).collect(),
            at: now_rfc3339(),
        })?;
        if let Outcome::Deferred(until) = outcome {
            self.deferred
                .lock()
                .expect("deferred lock")
                .push((until, row));
        }
        Ok(outcome)
    }

    /// A JP2 cut short at LoC: listed and counted, not written (#1457).
    fn source_truncated(
        &self,
        row: ManifestRow,
        t: &str,
        scan: &Scan,
        reason: &str,
    ) -> anyhow::Result<()> {
        tracing::warn!(
            doc_id = row.doc_id,
            reason,
            "JP2 cut short at LoC; not written, not asked again"
        );
        let at = now_rfc3339();
        self.truncated_lines.push(&SourceTruncatedLine {
            doc_id: row.doc_id.clone(),
            batch: row.batch.clone(),
            batch_version: row.batch_version,
            loc_url: scan.url.clone(),
            md5: scan.md5.clone(),
            sha256: sha256(&scan.bytes),
            bytes: scan.bytes.len() as u64,
            reason: reason.to_owned(),
            at: at.clone(),
        })?;
        self.failures[t].push(&Failure {
            doc_id: row.doc_id.clone(),
            kind: "source_truncated".into(),
            error: reason.chars().take(MAX_FAILURE_CHARS).collect(),
            at,
        })?;
        self.counts.source_truncated.fetch_add(1, Ordering::SeqCst);
        self.truncated.lock().expect("truncated lock").insert((
            row.doc_id,
            row.batch,
            row.batch_version,
        ));
        Ok(())
    }

    /// A deferred page whose issue can be asked again, if any.
    fn take_due(&self) -> Option<ManifestRow> {
        let now = Utc::now();
        let mut d = self.deferred.lock().expect("deferred lock");
        let i = d.iter().position(|(due, _)| *due <= now)?;
        Some(d.remove(i).1)
    }

    /// When the first deferred page can be asked again.
    fn next_due(&self) -> Option<DateTime<Utc>> {
        let d = self.deferred.lock().expect("deferred lock");
        d.iter().map(|(due, _)| *due).min()
    }

    /// Count the buffer again. If it can't be counted, it is taken as full,
    /// so the fetcher waits rather than overfill the pool.
    async fn count_buffer(&self) {
        let dir = self.opts.out.join(Set::Buffer.dir());
        // Pages this run writes while the walk runs may or may not be in it:
        // they're added on top, so the count can be high but never low.
        let before = self.counts.buffer_written.load(Ordering::SeqCst);
        let n = match tokio::task::spawn_blocking(move || dir_scan_bytes(&dir)).await {
            Ok(Ok(n)) => n,
            Ok(Err(e)) => {
                tracing::warn!(error = %e, "can't count the buffer; treating it as full");
                u64::MAX
            }
            Err(e) => {
                tracing::warn!(error = %e, "can't count the buffer; treating it as full");
                u64::MAX
            }
        };
        // A page is counted in `buffer_written` before `buffer_bytes`. Read
        // inside the compare-and-swap, a page written meanwhile is either in
        // `during` (and its later add only counts it twice, high) or makes the
        // swap fail and be tried again: never lost.
        let c = &self.counts;
        let _ = c
            .buffer_bytes
            .try_update(Ordering::SeqCst, Ordering::SeqCst, |_| {
                let during = c
                    .buffer_written
                    .load(Ordering::SeqCst)
                    .saturating_sub(before);
                Some(n.saturating_add(during))
            });
    }

    /// Wait while the buffer is at its cap, counting it again every
    /// minute. False if the run was stopped meanwhile.
    async fn wait_for_buffer(&self) -> bool {
        let mut stop = self.stop_rx.clone();
        while self.counts.buffer_bytes.load(Ordering::SeqCst) >= self.opts.buffer_cap {
            self.set_state("waiting");
            self.write_status();
            tokio::select! {
                _ = tokio::time::sleep(BUFFER_RECHECK) => {}
                _ = stop.wait_for(|s| *s) => {
                    self.stop_with("stopped", None);
                }
            }
            if self.stopping() {
                return false;
            }
            self.count_buffer().await;
        }
        self.set_state("running");
        true
    }

    /// The page's scan: through its batch, or through the item API when
    /// the batch route can't place it. An issue cooling off on the route
    /// the page would take is skipped without asking LoC.
    async fn fetch(&self, row: &ManifestRow, key: &PageKey, size: ImageSize) -> Fetched {
        let issue = issue_id(key);
        let storage_issue = format!("storage:{issue}");
        if let c @ (Check::Cooling(_) | Check::Permanent) = self.cooling.check(&storage_issue) {
            return Fetched::Skip(
                c,
                "its issue answered 503 on LoC's storage service while it served others",
            );
        }
        let resolved = match self.loc.resolve(key, &row.batch, row.batch_version).await {
            Ok(Some(p)) => {
                // LoC's bag and METS placed the page; a copy of the JP2 that
                // is the bag's, from LoC's bucket and then a mirror, saves
                // tile.loc.gov the image.
                if size == ImageSize::Full {
                    if let Some(q) = &self.opts.queue {
                        match staged(&q.stage, &p).await {
                            Staged::Hit(scan, hit) => {
                                return Fetched::Scan(scan, storage_issue, Via::Mirror(hit));
                            }
                            // Asking the queue again would change nothing: its job is done.
                            Staged::NotTheBags => {
                                return Fetched::NeedsLoc(
                                    "the JP2 the fetch queue staged isn't the bag's",
                                );
                            }
                            Staged::None => {}
                        }
                    }
                    if let Some((scan, hit)) = self.loc.bucket_jp2(&p).await {
                        return Fetched::Scan(scan, storage_issue, Via::Mirror(hit));
                    }
                    if let Some(m) = &self.opts.mirrors {
                        if let Some((scan, hit)) = m.jp2(&row.batch, key, &p).await {
                            return Fetched::Scan(scan, storage_issue, Via::Mirror(hit));
                        }
                    }
                }
                if size == ImageSize::Full {
                    // A batch placed by its name's guess may be elsewhere, and a job
                    // can't follow it there: LoC is asked as before, which settles it.
                    let queue = match (&self.opts.queue, &self.queue_jobs) {
                        (Some(q), Some(jobs))
                            if !self
                                .loc
                                .placed_by_guess(&row.batch, row.batch_version)
                                .await =>
                        {
                            Some((q, jobs))
                        }
                        _ => None,
                    };
                    if let Some((q, jobs)) = queue {
                        // Another page may have had LoC move the batch since this
                        // one was placed: the job gets the URL the batch gives now.
                        let Ok(Some(now)) =
                            self.loc.resolve(key, &row.batch, row.batch_version).await
                        else {
                            return Fetched::NeedsLoc(
                                "its batch stopped placing it before its job was written",
                            );
                        };
                        return match queue_job(&q.stage, &now.url).map(|job| jobs.ask(&job)) {
                            Some(Ok(())) => Fetched::Queued,
                            Some(Err(e)) => {
                                tracing::error!(doc_id = row.doc_id, error = %e, "couldn't write the fetch queue's job");
                                Fetched::NeedsLoc("its job for the fetch queue couldn't be written")
                            }
                            None => Fetched::NeedsLoc(
                                "its JP2's URL has no plain path for the fetch queue",
                            ),
                        };
                    }
                }
                if self.no_loc {
                    // With the hand-off on, a full-size page gets here only when its
                    // batch's URL is still the guess, which this rule keeps LoC
                    // from settling: deferred on every run until that changes (#2336).
                    let guessed = size == ImageSize::Full && self.queue_jobs.is_some();
                    return Fetched::NeedsLoc(if guessed {
                        "its batch's URL is a guess the no-LoC rule keeps LoC from checking, so it can't go to the fetch queue"
                    } else {
                        "neither LoC's bucket nor a mirror has its JP2"
                    });
                }
                self.loc.scan_resolved(key, &p, size).await
            }
            Ok(None) if self.no_loc => {
                return Fetched::NeedsLoc("its batch can't place it, and the item API is LoC's");
            }
            Ok(None) => Ok(None),
            Err(e) => Err(e),
        };
        match resolved {
            Ok(Some(scan)) => return Fetched::Scan(scan, storage_issue, Via::Storage),
            Ok(None) => {}
            Err(e) => return Fetched::Failed(e, storage_issue),
        }
        if let c @ (Check::Cooling(_) | Check::Permanent) = self.cooling.check(&issue) {
            return Fetched::Skip(
                c,
                "its issue's item answered 503 while loc.gov served others",
            );
        }
        match self.loc.scan_at(key, size).await {
            Ok(scan) => Fetched::Scan(scan, issue, Via::ItemApi),
            Err(e) => Fetched::Failed(e, issue),
        }
    }

    /// One page.
    async fn page(&self, row: ManifestRow) -> anyhow::Result<Outcome> {
        let set = set_of(&row);
        let size = match set {
            Set::Keep => self.opts.size,
            Set::Buffer => self.opts.buffer_size,
        };
        let c = &self.counts;
        if let Some((n, scan)) = there(&self.opts.out, &row, size).await {
            self.record_found(&row, scan).await?;
            c.already_there.fetch_add(1, Ordering::SeqCst);
            match set {
                Set::Keep => c.keep_bytes.fetch_add(n, Ordering::SeqCst),
                Set::Buffer => c.run_buffer_bytes.fetch_add(n, Ordering::SeqCst),
            };
            // A page that is done breaks a run of failures too.
            self.streak_ok();
            return Ok(Outcome::Done);
        }
        // Any other local copy: never fetched from LoC again (2026-11-08).
        match layout::elsewhere(&self.opts.out, &row, size).await {
            Elsewhere::Nothing => {}
            Elsewhere::OtherSet(n, from) => {
                self.record_found(&row, from.clone()).await?;
                // A buffer page the manifest now keeps: its keep copy, from
                // the bytes on disk, so the keep set (and its archive) has it.
                if set == Set::Keep {
                    let ext = from.extension().and_then(|e| e.to_str());
                    let format = if ext == Some("jp2") {
                        ScanFormat::Jp2
                    } else {
                        ScanFormat::Jpeg
                    };
                    let to = scan_path(&self.opts.out, &row, size, format);
                    if !layout::link_into(&from, &to).await? {
                        c.kept_unverified.fetch_add(1, Ordering::SeqCst);
                        tracing::warn!(
                            doc_id = row.doc_id,
                            path = %to.display(),
                            "a promoted page's keep path is taken; both kept, not fetched again"
                        );
                        return Ok(Outcome::Done);
                    }
                    self.record_found(&row, to).await?;
                }
                c.already_there.fetch_add(1, Ordering::SeqCst);
                match set {
                    Set::Keep => c.keep_bytes.fetch_add(n, Ordering::SeqCst),
                    Set::Buffer => c.run_buffer_bytes.fetch_add(n, Ordering::SeqCst),
                };
                self.streak_ok();
                return Ok(Outcome::Done);
            }
            Elsewhere::Consumed => {
                c.already_there.fetch_add(1, Ordering::SeqCst);
                self.streak_ok();
                return Ok(Outcome::Done);
            }
            Elsewhere::Unverified(path) => {
                c.kept_unverified.fetch_add(1, Ordering::SeqCst);
                tracing::warn!(
                    doc_id = row.doc_id,
                    path = %path.display(),
                    "a scan on disk doesn't check out; kept, not fetched again"
                );
                return Ok(Outcome::Done);
            }
        }
        // LoC's JP2 is cut short, as an earlier run found: the same bytes
        // again, so LoC isn't asked.
        let listed = (row.doc_id.clone(), row.batch.clone(), row.batch_version);
        if self
            .truncated
            .lock()
            .expect("truncated lock")
            .contains(&listed)
        {
            c.source_truncated.fetch_add(1, Ordering::SeqCst);
            return Ok(Outcome::Done);
        }
        let key = row.key()?;
        // A scaled page under no-LoC is deferred before it waits for room
        // in the buffer: nothing but LoC serves it.
        if self.no_loc && size != ImageSize::Full {
            c.deferred_needs_loc.fetch_add(1, Ordering::SeqCst);
            tracing::info!(
                doc_id = row.doc_id,
                why = "only a full-size JP2 comes from LoC's bucket or a mirror",
                "deferred: needs LoC"
            );
            return Ok(Outcome::Done);
        }
        // Nor does a page the inventory has or is waiting for need any room.
        // Its request is taken only after the wait.
        if let (Set::Buffer, Some(i)) = (set, &self.opts.inventory) {
            if i.taken(&row.doc_id).await? {
                return Ok(self.refused(&row.doc_id, "held or in_flight"));
            }
        }
        // Only a page that needs fetching waits for room in the buffer.
        if set == Set::Buffer && !self.wait_for_buffer().await {
            return Ok(Outcome::Left);
        }
        let Some(inventory) = self.opts.inventory.clone() else {
            return Ok(self.take(row, &key, size).await?.0);
        };
        let attempt = match inventory.begin(&row.doc_id, &row.batch).await? {
            Asked::Go(attempt) => attempt,
            Asked::No(why) => return Ok(self.refused(&row.doc_id, &why)),
        };
        let doc_id = row.doc_id.clone();
        let (outcome, taken) = match self.take(row.clone(), &key, size).await {
            Ok(t) => t,
            Err(e) => {
                // The run stops on this error. The scan may be written already
                // (a full disk can fail the lines after it): then it is recorded.
                let settled = async {
                    if let Some((_, scan)) = there(&self.opts.out, &row, size).await {
                        self.record_found(&row, scan).await?;
                        return inventory.finish(&doc_id, &attempt, None).await;
                    }
                    let why = short(&format!("{e:#}"));
                    inventory.finish(&doc_id, &attempt, Some(&why)).await
                };
                if let Err(e) = settled.await {
                    tracing::warn!(doc_id, error = format!("{e:#}"), "request not settled");
                }
                return Err(e);
            }
        };
        match taken {
            Taken::Scan(path, side, source) => {
                inventory
                    .record(&self.opts.out, &path, &side, &source)
                    .await?;
                inventory.finish(&doc_id, &attempt, None).await?;
            }
            Taken::Nothing(why) => {
                inventory
                    .finish(&doc_id, &attempt, Some(&short(&why)))
                    .await?;
            }
        }
        Ok(outcome)
    }

    /// A page left alone because the inventory said so.
    fn refused(&self, doc_id: &str, why: &str) -> Outcome {
        self.counts.inventory_refused.fetch_add(1, Ordering::SeqCst);
        tracing::info!(doc_id, why, "not asked for: the scan inventory");
        Outcome::Done
    }

    /// Have the inventory hold a scan found on disk, when there is one.
    async fn record_found(&self, row: &ManifestRow, scan: PathBuf) -> anyhow::Result<()> {
        if let Some(i) = &self.opts.inventory {
            if i.record_found(&self.opts.out, scan, &row.doc_id).await? {
                self.counts
                    .inventory_recorded
                    .fetch_add(1, Ordering::SeqCst);
            }
        }
        Ok(())
    }

    /// Fetch one page with no scan on disk and write what comes: how the page
    /// ended, and its scan or why there is none.
    async fn take(
        &self,
        row: ManifestRow,
        key: &PageKey,
        size: ImageSize,
    ) -> anyhow::Result<(Outcome, Taken)> {
        let set = set_of(&row);
        let c = &self.counts;
        let t = tag(size);
        let nothing = |why: &str| Taken::Nothing(why.to_owned());
        match self.fetch(&row, key, size).await {
            // An issue cooling off says nothing new about loc.gov, so the
            // run of failures is left as is.
            Fetched::Skip(check, why) => Ok((self.skip(row, &t, check, why)?, nothing(why))),
            // Not a failure and nothing about LoC: no failure line, no
            // cool-off, and the run of failures is left as is. With no scan
            // on disk, a later run takes it again.
            Fetched::NeedsLoc(why) => {
                c.deferred_needs_loc.fetch_add(1, Ordering::SeqCst);
                tracing::info!(doc_id = row.doc_id, why, "deferred: needs LoC");
                Ok((Outcome::Done, nothing(why)))
            }
            // The same: the fetch queue asks LoC, inside its own budget.
            Fetched::Queued => {
                c.queued_for_fetch.fetch_add(1, Ordering::SeqCst);
                tracing::info!(
                    doc_id = row.doc_id,
                    "left for a later run: its JP2 was asked of the fetch queue"
                );
                Ok((Outcome::Done, nothing("asked of the fetch queue")))
            }
            Fetched::Scan(scan, route, via) => {
                if scan.format == ScanFormat::Jp2 {
                    if let Some(reason) = jp2::truncation(&scan.bytes) {
                        self.source_truncated(row, &t, &scan, &reason)?;
                        // LoC (or a copy matching its bag) served the page.
                        if !matches!(via, Via::Mirror(_)) {
                            self.streak_ok();
                            self.cooling.clear(&route)?;
                        }
                        return Ok((Outcome::Done, Taken::Nothing(reason)));
                    }
                }
                let path = scan_path(&self.opts.out, &row, size, scan.format);
                let side = Sidecar {
                    doc_id: row.doc_id.clone(),
                    batch: row.batch.clone(),
                    batch_version: row.batch_version,
                    loc_url: scan.url.clone(),
                    iiif_base: scan.iiif_base.clone(),
                    resolution: size.to_string(),
                    fetched_at: Utc::now(),
                    bytes: scan.bytes.len() as u64,
                    sha256: sha256(&scan.bytes),
                    download_ms: u64::try_from(scan.download.as_millis()).unwrap_or(u64::MAX),
                    user_agent: USER_AGENT.to_owned(),
                    format: scan.format.name().into(),
                    md5: scan.md5.clone(),
                };
                write_atomic(&path, scan.bytes.to_vec()).await?;
                write_atomic(&sidecar_path(&path), serde_json::to_vec_pretty(&side)?).await?;
                self.index[&t].push(&side)?;
                c.fetched.fetch_add(1, Ordering::SeqCst);
                c.bytes_fetched.fetch_add(side.bytes, Ordering::SeqCst);
                if scan.format == ScanFormat::Jp2 {
                    c.fetched_jp2.fetch_add(1, Ordering::SeqCst);
                }
                match &via {
                    Via::Storage => {}
                    Via::ItemApi => {
                        c.fetched_item_api.fetch_add(1, Ordering::SeqCst);
                    }
                    Via::Mirror(hit) => {
                        if hit.source == bucket::NAME {
                            &c.fetched_bucket
                        } else {
                            &c.fetched_mirror
                        }
                        .fetch_add(1, Ordering::SeqCst);
                        if hit.source == QUEUE {
                            c.fetched_queue.fetch_add(1, Ordering::SeqCst);
                            // The scan and its sidecar are written: the staged copy has
                            // served. One left behind is taken again only if the scan goes.
                            if let Err(e) = tokio::fs::remove_file(&hit.url).await {
                                tracing::warn!(path = hit.url, error = %e, "couldn't remove a staged JP2");
                            }
                        }
                        if let Some(lines) = self.sources.get(&t) {
                            lines.push(&SourceLine {
                                doc_id: side.doc_id.clone(),
                                source: hit.source.into(),
                                url: hit.url.clone(),
                                md5: side.md5.clone().unwrap_or_default(),
                                bytes: side.bytes,
                                download_ms: side.download_ms,
                                at: now_rfc3339(),
                            })?;
                        }
                    }
                }
                match set {
                    Set::Keep => c.keep_bytes.fetch_add(side.bytes, Ordering::SeqCst),
                    Set::Buffer => {
                        c.run_buffer_bytes.fetch_add(side.bytes, Ordering::SeqCst);
                        c.buffer_written.fetch_add(side.bytes, Ordering::SeqCst);
                        // Saturating: a failed count (`u64::MAX`, full) stays full.
                        c.buffer_bytes
                            .try_update(Ordering::SeqCst, Ordering::SeqCst, |b| {
                                Some(b.saturating_add(side.bytes))
                            })
                            .unwrap_or_default()
                    }
                };
                // A page from LoC's bucket or a mirror says nothing about
                // tile.loc.gov: the run of failures and the route's cool-off
                // are tile.loc.gov's to end.
                if !matches!(via, Via::Mirror(_)) {
                    self.streak_ok();
                    self.cooling.clear(&route)?;
                }
                let source = match via {
                    Via::Mirror(hit) => hit.url,
                    Via::Storage | Via::ItemApi => side.loc_url.clone(),
                };
                Ok((Outcome::Done, Taken::Scan(path, Box::new(side), source)))
            }
            // A no-LoC run asks LoC for nothing while the budget is slowed:
            // the page is left for a later run, as one only LoC has.
            Fetched::Failed(FetchError::Slowed(msg), _) => {
                c.deferred_needs_loc.fetch_add(1, Ordering::SeqCst);
                tracing::info!(doc_id = row.doc_id, why = msg, "deferred: needs LoC");
                Ok((Outcome::Done, Taken::Nothing(msg)))
            }
            Fetched::Failed(FetchError::Item(msg), route) => {
                tracing::warn!(
                    doc_id = row.doc_id,
                    error = msg,
                    route,
                    "loc.gov item error"
                );
                let check = self.cooling.mark(&route, &msg)?;
                let lccn = row.lccn.clone();
                let outcome = self.skip(row, &t, check, &msg)?;
                self.streak_fail(&lccn, &msg);
                Ok((outcome, Taken::Nothing(msg)))
            }
            Fetched::Failed(e, _) => {
                let (kind, msg) = match &e {
                    FetchError::Permanent(m) => ("permanent", m.clone()),
                    FetchError::Transient(m) => ("transient", m.clone()),
                    FetchError::Item(_) | FetchError::Slowed(_) => unreachable!("handled above"),
                };
                tracing::warn!(doc_id = row.doc_id, kind, error = msg, "prefetch failed");
                self.failures[&t].push(&Failure {
                    doc_id: row.doc_id.clone(),
                    kind: kind.into(),
                    error: short(&msg),
                    at: now_rfc3339(),
                })?;
                if kind == "permanent" {
                    c.failed_permanent.fetch_add(1, Ordering::SeqCst);
                } else {
                    c.failed_transient.fetch_add(1, Ordering::SeqCst);
                }
                self.streak_fail(&row.lccn, &msg);
                Ok((Outcome::Done, Taken::Nothing(msg)))
            }
        }
    }
}

/// What [`Run::take`] left on disk for a page.
enum Taken {
    /// Its scan and sidecar, and the URL its bytes came from.
    Scan(PathBuf, Box<Sidecar>, String),
    /// Nothing, and why.
    Nothing(String),
}

/// An error at the length a failure line keeps.
fn short(error: &str) -> String {
    error.chars().take(MAX_FAILURE_CHARS).collect()
}

/// What [`Run::fetch`] got for a page.
enum Fetched {
    /// The scan, the cooling key of the route it came by, and how it came.
    Scan(Scan, String, Via),
    /// Failed on the route with this cooling key.
    Failed(FetchError, String),
    /// Its issue is cooling off on the route the page would take.
    Skip(Check, &'static str),
    /// Only LoC has it, and this run doesn't ask LoC for JP2s.
    NeedsLoc(&'static str),
    /// Only LoC has it, and this run asked the fetch queue for it.
    Queued,
}

/// What the fetch queue's staging directory has for a page.
enum Staged {
    /// The JP2, matching the bag's md5, and the file it was read from.
    Hit(Scan, mirror::Hit),
    /// A file is there and its bytes aren't the bag's. It is left as it is.
    NotTheBags,
    None,
}

/// The JP2 the fetch queue staged for `page`, checked against the bag's md5
/// as a mirror's is.
async fn staged(stage: &Path, page: &crate::loc::BatchPage) -> Staged {
    let Some(path) = staged_path(stage, &page.url) else {
        return Staged::None;
    };
    let started = Instant::now();
    let body = match tokio::fs::read(&path).await {
        Ok(body) => Bytes::from(body),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Staged::None,
        Err(e) => {
            tracing::warn!(path = %path.display(), error = %e, "couldn't read a staged JP2");
            return Staged::None;
        }
    };
    let md5 = crate::batch::md5(&body);
    if md5 != page.md5 {
        tracing::error!(
            path = %path.display(),
            bytes = body.len(),
            md5 = crate::batch::hex(&md5),
            bag = crate::batch::hex(&page.md5),
            "a staged JP2 isn't the bag's; left as it is"
        );
        return Staged::NotTheBags;
    }
    Staged::Hit(
        Scan {
            iiif_base: page.iiif_base.clone(),
            url: page.url.clone(),
            format: ScanFormat::Jp2,
            bytes: body,
            md5: Some(crate::batch::hex(&md5)),
            download: started.elapsed(),
            from_cache: false,
        },
        mirror::Hit {
            source: QUEUE,
            url: path.display().to_string(),
        },
    )
}

/// How a scan was fetched.
enum Via {
    /// The JP2 from its batch on LoC's storage service.
    Storage,
    /// The IIIF JPEG, through the item API.
    ItemApi,
    /// The JP2 from LoC's bucket or a mirror, matching the bag's md5.
    Mirror(mirror::Hit),
}

/// A line of `sources-<tag>.jsonl`: where the bytes of a page from LoC's
/// bucket or a mirror came from.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SourceLine {
    pub doc_id: String,
    /// [`bucket::NAME`], or the mirror's name ([`mirror::Partner::name`] or
    /// [`mirror::WAYBACK`]).
    pub source: String,
    /// The URL the bytes were read from.
    pub url: String,
    /// The bag's md5, which they matched.
    pub md5: String,
    pub bytes: u64,
    pub download_ms: u64,
    pub at: String,
}

/// A line of `source-truncated.jsonl` (#1457): a page whose JP2 is cut
/// short at LoC, with where and why, for a list to send LoC.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SourceTruncatedLine {
    pub doc_id: String,
    pub batch: String,
    pub batch_version: u16,
    pub loc_url: String,
    /// The bag's md5, which the bytes matched.
    pub md5: Option<String>,
    pub sha256: String,
    pub bytes: u64,
    /// Where the codestream stops ([`jp2::truncation`]).
    pub reason: String,
    pub at: String,
}

/// The pages `source-truncated.jsonl` lists, and the numbers of its lines that
/// can't be read, such as one cut off by a crash mid-write. Such a line's page
/// is fetched, judged and listed again. The file only grows, so it is read a
/// line at a time, as bytes: a line cut off mid-character is one unreadable
/// line, not an unreadable file.
fn read_truncated(
    path: &Path,
) -> anyhow::Result<(std::collections::HashSet<TruncatedKey>, Vec<usize>)> {
    use std::io::BufRead;
    let mut file = match std::fs::File::open(path) {
        Ok(f) => std::io::BufReader::new(f),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Default::default()),
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    };
    let mut keys = std::collections::HashSet::new();
    let mut unreadable = Vec::new();
    let mut line = Vec::new();
    for n in 1.. {
        line.clear();
        let read = file
            .read_until(b'\n', &mut line)
            .with_context(|| format!("reading {}", path.display()))?;
        if read == 0 {
            break;
        }
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        match serde_json::from_slice::<SourceTruncatedLine>(&line) {
            Ok(l) => {
                keys.insert((l.doc_id, l.batch, l.batch_version));
            }
            Err(_) => unreadable.push(n),
        }
    }
    Ok((keys, unreadable))
}

/// Fetch the manifest's scans until done, stopped by `stop`, or too many
/// pages fail in a row. Returns the final status.
pub async fn run(
    opts: Options,
    loc: Arc<LocClient>,
    stop: watch::Receiver<bool>,
) -> anyhow::Result<Status> {
    // While a push-back has the host's budget slowed, the run doesn't start: it asks LoC
    // nothing and leaves the status and the manifest as they are, and a start after the
    // slow-down lifts runs as usual. A no-LoC manifest ([`Options::no_loc_prefixes`]) still
    // runs: its JP2s come only from the bucket or a mirror, and it sends LoC nothing while
    // the budget is slowed ([`LocClient::refuse_while_slowed`]). A page that needs LoC then
    // (a batch's manifest or METS the bucket doesn't serve) is deferred to a later run.
    if let Some(s) = loc.slowed().context("reading the global LoC pacer")? {
        if !no_loc_for(&opts.manifest, &opts.no_loc_prefixes) {
            return Err(crate::loc::global::NotStarted(s).into());
        }
        tracing::info!(
            manifest = %opts.manifest.display(),
            pacer = %s,
            "a no-LoC manifest runs while the LoC pacer is slowed; any LoC request it makes waits"
        );
    }
    let mut stop_main = stop.clone();
    std::fs::create_dir_all(&opts.out)
        .with_context(|| format!("creating {}", opts.out.display()))?;
    let lock_path = opts
        .lock_file
        .clone()
        .unwrap_or_else(|| opts.out.join(".prefetch.lock"));
    let _lock = lock(&lock_path)?;
    if let Some(i) = &opts.inventory {
        // The inventory has one scan a page, and a scaled one would stand in
        // for the full scan for good.
        anyhow::ensure!(
            opts.size == ImageSize::Full && opts.buffer_size == ImageSize::Full,
            "the scan inventory takes full-size scans only"
        );
        // A page handed to the fetch queue is still being fetched when the run
        // is done with it, and nothing keeps its request until it lands.
        anyhow::ensure!(
            opts.queue.is_none(),
            "the scan inventory can't be used with the fetch queue yet"
        );
        i.check().await?;
    }
    let bytes = tokio::fs::read(&opts.manifest)
        .await
        .with_context(|| format!("reading {}", opts.manifest.display()))?;
    let manifest_sha256 = sha256(&bytes);
    // Only the rows of the sets asked for are held (about 250 bytes a row).
    let mut manifest_pages = 0usize;
    let sets = opts.sets;
    let rows = prefetch::decode_where(Bytes::from(bytes), |r| {
        manifest_pages += 1;
        sets.has(set_of(r))
    })
    .context("reading the manifest")?;
    let rows = select(rows, &opts);
    // The status is named for the resolution of the set the run starts with.
    let status_tag = tag(if opts.sets == Sets::Buffer {
        opts.buffer_size
    } else {
        opts.size
    });
    let mut index = BTreeMap::new();
    let mut failures = BTreeMap::new();
    let mut sources = BTreeMap::new();
    for size in [opts.size, opts.buffer_size] {
        let t = tag(size);
        if !index.contains_key(&t) {
            index.insert(
                t.clone(),
                Lines::open(&opts.out.join(format!("index-{t}.jsonl")))?,
            );
            failures.insert(
                t.clone(),
                Lines::open(&opts.out.join(format!("failures-{t}.jsonl")))?,
            );
            // Only full-size pages are asked of LoC's bucket or a mirror.
            if (opts.mirrors.is_some() || loc.has_bucket() || opts.queue.is_some())
                && size == ImageSize::Full
            {
                sources.insert(
                    t.clone(),
                    Lines::open(&opts.out.join(format!("sources-{t}.jsonl")))?,
                );
            }
        }
    }
    let cooling = Cooling::load(
        opts.out.join("item-errors.json"),
        opts.item_cooloff,
        opts.item_max_cooloffs,
    )?;
    // The last page fetched, in the index of any set this run fetches,
    // names an item that answered, to check an item error against before
    // any item answers in this run.
    let mut tags = Vec::new();
    if opts.sets.has(Set::Keep) {
        tags.push(tag(opts.size));
    }
    if opts.sets.has(Set::Buffer) {
        tags.push(tag(opts.buffer_size));
    }
    tags.dedup();
    let last: Vec<Sidecar> = tags
        .iter()
        .flat_map(|t| last_fetched(&opts.out.join(format!("index-{t}.jsonl"))))
        .collect();
    // Only a full-size JPEG came through the item API (or from before the
    // batch route); a JP2 or a scaled JPEG proves nothing about its item.
    if let Some(key) = last
        .iter()
        .filter(|s| s.format == ScanFormat::Jpeg.name() && s.resolution == "full")
        .max_by_key(|s| s.fetched_at)
        .and_then(|s| PageKey::from_doc_id(&s.doc_id).ok())
    {
        loc.set_known_good(loc.item_url(&key));
    }
    // On the storage service, the METS beside the last JP2 fetched.
    if let Some(jp2) = last
        .iter()
        .filter(|s| s.format == ScanFormat::Jp2.name())
        .max_by_key(|s| s.fetched_at)
    {
        loc.seed_storage_known_good(&jp2.loc_url);
    }
    let no_loc = no_loc_for(&opts.manifest, &opts.no_loc_prefixes);
    if no_loc {
        loc.refuse_while_slowed();
    }
    let truncated_path = opts.out.join("source-truncated.jsonl");
    let (truncated, unreadable) = read_truncated(&truncated_path)?;
    if let Some(first) = unreadable.first() {
        tracing::warn!(
            path = %truncated_path.display(),
            lines = unreadable.len(),
            first_line = first,
            "unreadable source-truncated lines skipped; their pages are fetched and judged again"
        );
    }
    let run = Arc::new(Run {
        loc,
        counts: Counts::default(),
        status: Mutex::new(Status {
            version: env!("CARGO_PKG_VERSION").into(),
            pid: std::process::id(),
            started_at: now_rfc3339(),
            manifest: opts.manifest.display().to_string(),
            manifest_sha256,
            resolution: opts.size.to_string(),
            out: opts.out.display().to_string(),
            pages: rows.len() as u64,
            max_total_bytes: opts.max_total_bytes,
            buffer_cap: opts.buffer_cap,
            buffer_resolution: opts.buffer_size.to_string(),
            keep_pages: rows.iter().filter(|r| set_of(r) == Set::Keep).count() as u64,
            buffer_pages: rows.iter().filter(|r| set_of(r) == Set::Buffer).count() as u64,
            no_loc,
            ..Status::default()
        }),
        status_path: opts.out.join(format!("status-{status_tag}.json")),
        status_write: Mutex::new(()),
        state: Mutex::new("running".into()),
        index,
        failures,
        sources,
        stop_rx: stop,
        started: Instant::now(),
        stop: Mutex::new(None),
        streak: Mutex::new(Streak::default()),
        cooling,
        deferred: Mutex::new(Vec::new()),
        no_loc,
        queue_jobs: match &opts.queue {
            Some(q) => {
                anyhow::ensure!(
                    q.stage.is_absolute(),
                    "the fetch queue's staging directory {} is not an absolute path",
                    q.stage.display()
                );
                Some(QueueJobs::open(q)?)
            }
            None => None,
        },
        truncated_lines: Lines::open(&truncated_path)?,
        truncated: Mutex::new(truncated),
        opts,
    });
    tracing::info!(
        manifest_pages,
        pages = rows.len(),
        resolution = %run.opts.size,
        buffer_resolution = %run.opts.buffer_size,
        buffer_cap = run.opts.buffer_cap,
        concurrency = run.opts.concurrency,
        out = %run.opts.out.display(),
        no_loc = run.no_loc,
        "prefetch starting"
    );
    // The buffer walk reads every file in it (over 300 GB on tank took about
    // ten minutes a run). The last run's count, when recent and well under
    // the cap, stands in while the walk runs alongside the fetching; scans
    // are never deleted from the buffer (2026-11-08), so it is short only by
    // what something else wrote there since.
    match previous_buffer_bytes(&run.status_path, run.opts.buffer_cap) {
        Some(n) => {
            run.counts.buffer_bytes.store(n, Ordering::SeqCst);
            tracing::info!(
                buffer_bytes = n,
                "the buffer's size from the last run; counting it again alongside"
            );
            let run = Arc::clone(&run);
            tokio::spawn(async move {
                let t = Instant::now();
                run.count_buffer().await;
                tracing::info!(
                    buffer_bytes = run.counts.buffer_bytes.load(Ordering::SeqCst),
                    secs = t.elapsed().as_secs(),
                    "buffer counted"
                );
            });
        }
        None => run.count_buffer().await,
    }
    run.write_status();
    // A status write every 30 s, so a long hold still shows.
    let ticker = {
        let run = Arc::clone(&run);
        tokio::spawn(async move {
            let mut every = tokio::time::interval(Duration::from_secs(30));
            every.tick().await;
            loop {
                every.tick().await;
                run.write_status();
            }
        })
    };
    let slots = Arc::new(Semaphore::new(run.opts.concurrency.max(1)));
    let mut tasks = tokio::task::JoinSet::new();
    let every = run.opts.progress_every.max(1);
    let mut rows = rows.into_iter();
    loop {
        if run.stopping() {
            break;
        }
        // Deferred pages whose cool-off is over go first, then the walk.
        // Once the walk is done, wait for the pages in flight, then for
        // the deferred ones' cool-offs.
        let row = match run.take_due().or_else(|| rows.next()) {
            Some(r) => r,
            None if !tasks.is_empty() => {
                if let Some(r) = tasks.join_next().await {
                    r?;
                }
                continue;
            }
            None => {
                let Some(due) = run.next_due() else { break };
                run.set_state("cooling");
                run.write_status();
                let wait = (due - Utc::now())
                    .to_std()
                    .unwrap_or_default()
                    .min(BUFFER_RECHECK);
                tokio::select! {
                    _ = tokio::time::sleep(wait) => {}
                    _ = stop_main.wait_for(|s| *s) => {
                        run.stop_with("stopped", None);
                        break;
                    }
                }
                run.set_state("running");
                continue;
            }
        };
        let permit = tokio::select! {
            p = Arc::clone(&slots).acquire_owned() => p.expect("semaphore open"),
            _ = stop_main.wait_for(|s| *s) => {
                run.stop_with("stopped", None);
                break;
            }
        };
        if run.stopping() {
            break;
        }
        if let Some(max) = run.opts.max_total_bytes {
            if run.on_disk() >= max {
                run.stop_with("budget", None);
                break;
            }
        }
        let run = Arc::clone(&run);
        tasks.spawn(async move {
            let doc_id = row.doc_id.clone();
            match run.page(row).await {
                Ok(Outcome::Done) => {}
                Ok(Outcome::Left | Outcome::Deferred(_)) => return,
                Err(e) => run.stop_with("failed", Some(format!("{doc_id}: {e:#}"))),
            }
            let n = run.counts.finished.fetch_add(1, Ordering::SeqCst) + 1;
            run.status.lock().expect("status lock").last_doc_id = doc_id;
            if n.is_multiple_of(every) {
                run.write_status();
            }
            drop(permit);
        });
        // Collect what's finished as we go, so the set stays small.
        while let Some(r) = tasks.try_join_next() {
            r?;
        }
    }
    while let Some(r) = tasks.join_next().await {
        r?;
    }
    // Stopped before the last write, so it can't put `running` back.
    ticker.abort();
    let _ = ticker.await;
    let (state, error) = run
        .stop
        .lock()
        .expect("stop lock")
        .clone()
        .unwrap_or_else(|| ("done".into(), None));
    run.status.lock().expect("status lock").error = error.clone();
    run.set_state(&state);
    run.write_status();
    let status = run.snapshot(&state);
    if state == "failed" {
        bail!(error.unwrap_or_else(|| "prefetch failed".into()));
    }
    Ok(status)
}

/// How old the last run's status may be for its buffer count to stand in
/// for a walk at the start.
const BUFFER_COUNT_MAX_AGE: Duration = Duration::from_secs(24 * 3600);

/// The buffer's size the last run wrote to `status`, if it was written in
/// the last [`BUFFER_COUNT_MAX_AGE`], leaves at least a tenth of `cap` free,
/// and no other run's status beside it (`status-<tag>.json` of another
/// resolution, which shares the buffer) was written later; otherwise the run
/// counts before it starts, as it always did.
fn previous_buffer_bytes(status: &Path, cap: u64) -> Option<u64> {
    fn read(p: &Path) -> Option<(DateTime<chrono::FixedOffset>, u64)> {
        let st: serde_json::Value = serde_json::from_slice(&std::fs::read(p).ok()?).ok()?;
        let at = DateTime::parse_from_rfc3339(st.get("updated_at")?.as_str()?).ok()?;
        Some((at, st.get("buffer_bytes")?.as_u64()?))
    }
    let (at, n) = read(status)?;
    let dir = status.parent()?;
    for e in std::fs::read_dir(dir).ok()? {
        let p = e.ok()?.path();
        let name = p.file_name()?.to_str()?;
        if p != status && name.starts_with("status-") && name.ends_with(".json") {
            match read(&p) {
                // Timestamps are whole seconds: a tie could be later.
                Some((other, _)) if other < at => {}
                _ => return None,
            }
        }
    }
    let age = Utc::now().signed_duration_since(at).to_std().ok()?;
    (age <= BUFFER_COUNT_MAX_AGE && n <= cap - cap / 10).then_some(n)
}

#[cfg(test)]
mod tests;
