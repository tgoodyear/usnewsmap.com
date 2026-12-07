//! The scan fetch (#368), from the files the fetcher writes into
//! `tank/ocr/scans` (read-only here): `status-full.json`, `index-full.jsonl`
//! and `failures-full.jsonl`; the plan it was given; and the fetch queue's
//! manifests (`manifests/queue-ocr-*` and `queue-quality-*`, #1082), which
//! `usnm-loc-fetch-queue.sh` runs one at a time.
//!
//! The status file describes the fetcher's current run only, and the queue
//! rewrites it for every manifest. Progress that outlasts a run comes from
//! the index (every page ever fetched) and from each queued manifest.

use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use anyhow::Context;
use bytes::Bytes;
use chrono::{DateTime, Duration, NaiveDate, Utc};
use serde::{Deserialize, Serialize};
use usnm_ocr_contract::prefetch::decode_where;
use usnm_ocr_worker::prefetch::{self, priority, set_of, Order, Set, Sets};

use crate::tail::{Got, Tail};

/// The fetch groups, by [`prefetch::priority`]'s number. An issue goes in
/// its best page's group, as the fetcher orders it.
pub const GROUPS: [&str; 6] = [
    "German before the 1920s",
    "Worst English batches",
    "Czech",
    "Serbian",
    "Russian",
    "The rest of the keep set",
];

/// The fetcher's `status-<tag>.json`, read leniently, so a fetcher a
/// version apart still shows. `loc_holds` is a counter a later fetcher may
/// add; without it, holds are counted from the status as it is seen.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct FetchStatus {
    pub state: String,
    pub version: String,
    pub started_at: String,
    pub updated_at: String,
    pub manifest: String,
    pub manifest_sha256: String,
    pub resolution: String,
    pub pages: u64,
    pub finished: u64,
    pub already_there: u64,
    pub fetched: u64,
    pub failed_permanent: u64,
    pub failed_transient: u64,
    /// Pages skipped while their issue's item cools off (#414).
    pub failed_item_error: u64,
    pub issues_cooling: u64,
    pub issues_item_permanent: u64,
    pub bytes_fetched: u64,
    pub bytes_on_disk: u64,
    pub max_total_bytes: Option<u64>,
    pub buffer_bytes: u64,
    pub buffer_cap: u64,
    pub keep_pages: u64,
    pub buffer_pages: u64,
    pub elapsed_secs: u64,
    pub fetched_per_hour: f64,
    pub eta_secs: Option<u64>,
    pub loc_hold_secs: Option<u64>,
    pub loc_holds: Option<u64>,
    pub last_doc_id: String,
    pub error: Option<String>,
    pub pid: u64,
    pub out: String,
    pub buffer_resolution: String,
    /// Of `fetched`: JP2s, and pages through the item API and IIIF JPEG.
    pub fetched_jp2: u64,
    pub fetched_item_api: u64,
    /// Of `fetched_jp2`: those whose bytes came from a mirror (#1087), and
    /// from LoC's bucket (#1114).
    pub fetched_mirror: u64,
    pub fetched_bucket: u64,
    /// Pages left for a run that may ask LoC: neither LoC's bucket nor a
    /// mirror had them, and the manifest takes JP2s from nowhere else.
    pub deferred_needs_loc: u64,
    /// Pages left for a later run because their JP2 was asked of the fetch
    /// queue (#1413). Absent from a status written with the hand-off off.
    pub queued_for_fetch: u64,
    /// Of `fetched_mirror`: scans taken from a file the fetch queue staged.
    pub fetched_queue: u64,
    pub no_loc: bool,
    pub mirrors: BTreeMap<String, RouteCounts>,
    pub bucket: Option<RouteCounts>,
}

/// One fetch route's counts (a mirror's, or LoC's bucket's), read
/// leniently: each has a few fields the other lacks.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RouteCounts {
    pub requests: u64,
    /// A mirror's JP2s that matched the bag's md5.
    pub hits: u64,
    /// The bucket's JP2s.
    pub jp2s: u64,
    pub misses: u64,
    pub md5_mismatches: u64,
    pub skipped_held: u64,
    pub holds: u64,
    /// A mirror's timeouts and connection errors that didn't hold it.
    pub errors: u64,
    pub held_secs: Option<u64>,
}

impl RouteCounts {
    /// JP2s taken from this route.
    pub fn taken(&self) -> u64 {
        self.hits.max(self.jp2s)
    }
}

/// The bulk OCR archive download's `bulk-status.json` (usnm-loc-bulk,
/// #1075), read leniently.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct BulkStatus {
    pub state: String,
    pub archives: u64,
    pub done: u64,
    pub fetched_this_run: u64,
    pub bytes_done: u64,
    pub bytes_total: u64,
    pub bytes_this_run: u64,
    pub elapsed_secs: f64,
    pub bytes_per_sec: f64,
    pub failed: Vec<serde_json::Value>,
    pub updated_at: String,
}

/// The host's global LoC pacer (`pacer.json`, #1075), which every LoC
/// request from prefetch and the bulk download goes through.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct PacerState {
    pub sent: u64,
    /// Set while LoC has pushed back and the budget is lowered.
    pub slowed: Option<serde_json::Value>,
    pub hold_until_ms: u64,
    pub next_ms: u64,
    pub generation: u64,
}

/// Read-only systemd completion metadata, never inferred from fetched markers.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PublishStatus {
    pub schema: u32,
    pub active_state: Option<String>,
    pub finished_at: Option<DateTime<Utc>>,
    pub result: Option<String>,
    pub exit_status: Option<u32>,
    pub error: Option<String>,
}

impl PublishStatus {
    pub fn state(&self, now: DateTime<Utc>) -> &'static str {
        if self.schema != 1 || self.error.is_some() {
            return "unknown";
        }
        if self
            .active_state
            .as_deref()
            .is_some_and(|s| matches!(s, "active" | "activating" | "deactivating"))
        {
            return "running";
        }
        if !self
            .active_state
            .as_deref()
            .is_some_and(|s| matches!(s, "inactive" | "failed"))
            || self.finished_at.is_none_or(|t| t > now)
            || self.result.is_none()
            || self.exit_status.is_none()
        {
            return "unknown";
        }
        if self.active_state.as_deref() == Some("inactive")
            && self.result.as_deref() == Some("success")
            && self.exit_status == Some(0)
        {
            "succeeded"
        } else {
            "failed"
        }
    }
}

/// A small JSON file read at each poll, if one is configured.
#[derive(Debug, Default)]
pub struct Watched<T> {
    pub path: Option<PathBuf>,
    pub value: Option<T>,
    pub error: Option<String>,
    /// The file's modification time.
    pub modified: Option<DateTime<Utc>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StatusMirror<T> {
    mirror_schema: String,
    observed_at: DateTime<Utc>,
    source_modified_at: DateTime<Utc>,
    value: T,
}

fn decode_status<T: serde::de::DeserializeOwned>(
    bytes: &[u8],
    modified: DateTime<Utc>,
    now: DateTime<Utc>,
) -> anyhow::Result<(DateTime<Utc>, T)> {
    anyhow::ensure!(bytes.len() <= 1 << 20, "over 1 MB");
    let value: serde_json::Value = serde_json::from_slice(bytes)?;
    if value.get("mirror_schema").is_some() {
        let mirror: StatusMirror<T> = serde_json::from_value(value)?;
        anyhow::ensure!(
            mirror.mirror_schema == "usnm-ocrdash-status-v1",
            "unsupported status mirror schema"
        );
        anyhow::ensure!(
            mirror.observed_at <= now && now - mirror.observed_at <= Duration::minutes(5),
            "status mirror is stale or future-dated"
        );
        anyhow::ensure!(
            mirror.source_modified_at <= mirror.observed_at,
            "status mirror source modification is future-dated"
        );
        Ok((mirror.source_modified_at, mirror.value))
    } else {
        Ok((modified, serde_json::from_value(value)?))
    }
}

impl<T: serde::de::DeserializeOwned> Watched<T> {
    fn poll(&mut self) {
        let Some(path) = &self.path else {
            return;
        };
        let read = std::fs::metadata(path)
            .and_then(|m| Ok((m.modified()?, std::fs::read(path)?)))
            .map_err(anyhow::Error::from)
            .and_then(|(m, b)| decode_status(&b, m.into(), Utc::now()));
        match read {
            Ok((m, v)) => {
                self.value = Some(v);
                self.modified = Some(m);
                self.error = None;
            }
            Err(e) => {
                self.value = None;
                self.error = Some(format!("{}: {e:#}", path.display()));
            }
        }
    }
}

/// A queued manifest's kind, from its directory's name.
pub fn queue_kind(name: &str) -> Option<&'static str> {
    if name.starts_with("queue-ocr-") {
        Some("ocr")
    } else if name.starts_with("queue-quality-") {
        Some("quality")
    } else {
        None
    }
}

/// Whether a manifest path is one of the queue's (`.../queue-*/manifest.parquet`).
pub fn is_queue_manifest(path: &Path) -> bool {
    path.parent()
        .and_then(|d| d.file_name())
        .and_then(|n| n.to_str())
        .is_some_and(|n| queue_kind(n).is_some())
}

/// A manifest in the fetch queue, and how far the fetcher has got with it.
#[derive(Debug, Clone, Serialize)]
pub struct QueuedManifest {
    pub name: String,
    /// `ocr` or `quality`.
    pub kind: &'static str,
    pub path: String,
    pub pages: u64,
    /// Its pages in the index, by any run.
    pub fetched: u64,
    /// `queued`, `fetching`, `cooling` (skipped for a day after its pages'
    /// issues cooled off) or `fetched` (its run ended done with no
    /// transient failure).
    pub state: &'static str,
    /// When the `fetched` or `cooling` file was written.
    pub marked_at: Option<DateTime<Utc>>,
    pub error: Option<String>,
}

/// A queued manifest as read: its pages as hashes, and, while it is
/// unfinished, its first pages in file order for the "to fetch" list.
#[derive(Debug)]
struct QueueEntry {
    info: QueuedManifest,
    stamp: Option<(SystemTime, u64)>,
    hashes: Vec<u64>,
    rows: Vec<(Box<str>, Box<str>)>,
}

/// Rows kept per unfinished manifest for the "to fetch" list.
const QUEUE_ROWS: usize = 2000;
/// How long a `cooling` file holds a manifest back, as the queue script does.
const COOLING: Duration = Duration::hours(24);

/// The fields of an index line used here.
#[derive(Debug, Deserialize)]
struct IndexLine {
    doc_id: String,
    fetched_at: DateTime<Utc>,
    bytes: u64,
    /// Absent on lines from before downloads were timed.
    #[serde(default)]
    download_ms: Option<u64>,
}

/// A failure line.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FailureLine {
    pub doc_id: String,
    pub kind: String,
    pub error: String,
    pub at: DateTime<Utc>,
    /// When the index says the page was fetched after it failed: filled in
    /// for the page from [`Fetch::fetched_after`], never in the log.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recovered_at: Option<DateTime<Utc>>,
}

/// A keep-set page, in fetch order.
#[derive(Debug, Clone)]
pub struct PlanRow {
    pub doc_id: Box<str>,
    /// ISO 639-3, or `und`.
    pub lang: Box<str>,
    pub group: u8,
}

/// The manifest's keep set in the fetcher's order, and the size of its
/// buffer set.
#[derive(Debug, Default)]
pub struct Plan {
    pub path: PathBuf,
    pub sha256: String,
    pub keep: Vec<PlanRow>,
    pub pos: HashMap<Box<str>, u32>,
    pub buffer_pages: u64,
    /// The buffer set's pages, as hashes of their doc_ids (a buffer set
    /// can run to millions of pages).
    pub buffer: HashSet<u64>,
    pub group_pages: [u64; 6],
}

/// A doc_id's hash, for [`Plan::buffer`].
pub fn doc_hash(doc_id: &str) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut h = std::hash::DefaultHasher::new();
    doc_id.hash(&mut h);
    h.finish()
}

fn iso(lang: &str) -> &str {
    usnm_core::lang::marc_to_iso3(lang).unwrap_or(lang)
}

impl Plan {
    /// Read a manifest and order its keep set as `prefetch --sets keep
    /// --order priority` does.
    pub fn load(path: &Path) -> anyhow::Result<Plan> {
        let bytes = std::fs::read(path).with_context(|| format!("reading {}", path.display()))?;
        let sha256 = prefetch::sha256(&bytes);
        let mut buffer = HashSet::new();
        let rows = decode_where(Bytes::from(bytes), |r| {
            let keep = set_of(r) == Set::Keep;
            if !keep {
                buffer.insert(doc_hash(&r.doc_id));
            }
            keep
        })?;
        let buffer_pages = buffer.len() as u64;
        let rows = prefetch::select(
            rows,
            &prefetch::Options {
                sets: Sets::Keep,
                order: Order::Priority,
                ..prefetch::Options::default()
            },
        );
        let mut best: HashMap<(&str, NaiveDate, u16), u8> = HashMap::new();
        for r in &rows {
            let e = best.entry((&r.lccn, r.date, r.edition)).or_insert(u8::MAX);
            *e = (*e).min(priority(r));
        }
        let mut plan = Plan {
            path: path.to_owned(),
            sha256,
            buffer_pages,
            buffer,
            ..Plan::default()
        };
        for r in &rows {
            let group = best[&(r.lccn.as_str(), r.date, r.edition)].min(5);
            plan.group_pages[usize::from(group)] += 1;
            plan.pos
                .insert(r.doc_id.clone().into(), plan.keep.len() as u32);
            plan.keep.push(PlanRow {
                doc_id: r.doc_id.clone().into(),
                lang: iso(r.lang_or_und()).into(),
                group,
            });
        }
        Ok(plan)
    }
}

/// Pages and bytes.
#[derive(Debug, Clone, Copy, Default, Serialize)]
pub struct Tally {
    pub pages: u64,
    pub bytes: u64,
}

/// What the fetcher has done, built up from its files.
#[derive(Debug)]
pub struct Fetch {
    pub scans: PathBuf,
    /// The plan shown by set and group. Given, it is pinned: the fetcher's
    /// status naming another manifest (each queued one does) doesn't
    /// replace it.
    pub manifest: Option<PathBuf>,
    /// Where the queue's manifests are (`queue-ocr-*/`, `queue-quality-*/`).
    pub manifests: Option<PathBuf>,
    queue: BTreeMap<String, QueueEntry>,
    pub queue_error: Option<String>,
    /// Every page in the index, by any run (hashes), when each was last
    /// fetched; and their pages and bytes (each page's first fetch).
    all: HashMap<u64, DateTime<Utc>>,
    pub total: Tally,
    pub index_error: Option<String>,
    pub bulk: Watched<BulkStatus>,
    pub pacer: Watched<PacerState>,
    pub publish: Watched<PublishStatus>,
    pub plan: Option<Plan>,
    pub plan_error: Option<String>,
    pub status: Option<FetchStatus>,
    pub status_error: Option<String>,
    index: Tail,
    failures_tail: Tail,
    /// The pages fetched, and when each was last.
    pub fetched: HashMap<Box<str>, DateTime<Utc>>,
    pub groups: [Tally; 6],
    pub buffer: Tally,
    /// Fetches (time, bytes) over the last day.
    events: VecDeque<(DateTime<Utc>, u64)>,
    /// Lines of the index and their download milliseconds, by the hour.
    pub hourly: BTreeMap<i64, (u64, u64)>,
    /// Download times by the hour, for the last day or so: a count in each
    /// of [`TIME_BUCKETS`] buckets.
    hourly_times: BTreeMap<i64, Box<[u32; TIME_BUCKETS]>>,
    /// When the index was last read to its end, and the hour of its oldest
    /// line, which outlives that hour's count in `hourly`.
    pub index_read_at: Option<DateTime<Utc>>,
    index_first_hour: Option<i64>,
    /// The latest failures, newest last.
    pub failures: VecDeque<FailureLine>,
    /// When the failure log was last read to its end; `None` if it's missing
    /// or unreadable, so its count isn't known.
    pub failures_read_at: Option<DateTime<Utc>>,
    pub dead: HashSet<String>,
    /// Pages skipped because loc.gov couldn't serve their issue's item
    /// (`loc_item_error`), and when they last were; until permanent.
    pub cooling: HashMap<String, DateTime<Utc>>,
    failure_times: VecDeque<DateTime<Utc>>,
    /// LoC holds seen over the last day.
    holds: VecDeque<DateTime<Utc>>,
    last_hold_until: Option<DateTime<Utc>>,
    last_hold_count: Option<u64>,
    /// The manifest last read, or tried: (path, sha256), when.
    attempt: Option<((PathBuf, String), DateTime<Utc>)>,
    /// While a poll reads the files from the start, how far it has got.
    pub warming: Option<Warming>,
}

/// How far a poll that reads the fetcher's files from the start has got:
/// the first after the dashboard starts, which reads the whole index and
/// decodes every queued manifest, minutes with a queue of about 2,000
/// (#1436), or one after a new plan or index. Until it is over the counts
/// are partial.
#[derive(Debug, Clone, Serialize)]
pub struct Warming {
    /// When the dashboard started, or the plan or index changed.
    pub since: DateTime<Utc>,
    /// The queue's manifests to decode, once its directory is listed.
    pub manifests: Option<usize>,
    pub manifests_read: usize,
}

impl Warming {
    fn now() -> Self {
        Warming {
            since: Utc::now(),
            manifests: None,
            manifests_read: 0,
        }
    }
}

/// How a poll gets at the [`Fetch`]: as it is, or through the dashboard's
/// lock, taken for each step and let go while files are read and decoded,
/// so a view never waits on a decode.
trait Hold {
    fn hold<R>(&mut self, step: impl FnOnce(&mut Fetch) -> R) -> R;
}

impl Hold for &mut Fetch {
    fn hold<R>(&mut self, step: impl FnOnce(&mut Fetch) -> R) -> R {
        step(self)
    }
}

impl Hold for &std::sync::Mutex<Fetch> {
    fn hold<R>(&mut self, step: impl FnOnce(&mut Fetch) -> R) -> R {
        step(&mut self.lock().expect("fetch lock"))
    }
}

/// A queue directory as listed, before its manifest is read.
struct Listed {
    name: String,
    path: PathBuf,
    stamp: Option<(SystemTime, u64)>,
    state: &'static str,
    marked_at: Option<DateTime<Utc>>,
}

impl Listed {
    fn entry(&self) -> QueueEntry {
        QueueEntry {
            info: QueuedManifest {
                kind: queue_kind(&self.name).unwrap_or("ocr"),
                name: self.name.clone(),
                path: self.path.display().to_string(),
                pages: 0,
                fetched: 0,
                state: self.state,
                marked_at: self.marked_at,
                error: None,
            },
            stamp: None,
            hashes: Vec::new(),
            rows: Vec::new(),
        }
    }
}

/// A queued manifest's pages as hashes, and its first pages not yet fetched.
type Decoded = anyhow::Result<(Vec<u64>, Vec<(Box<str>, Box<str>)>)>;

/// List the queue's directories, with each manifest's size and time and its
/// markers. Reads no manifest.
fn list_queue(dir: &Path, now: DateTime<Utc>) -> Result<Vec<Listed>, String> {
    let names = std::fs::read_dir(dir)
        .map_err(|e| format!("{}: {e}", dir.display()))?
        .filter_map(|e| e.ok())
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| queue_kind(n).is_some());
    Ok(names
        .map(|name| {
            let d = dir.join(&name);
            let path = d.join("manifest.parquet");
            let stamp = std::fs::metadata(&path)
                .ok()
                .and_then(|m| Some((m.modified().ok()?, m.len())));
            let marker = |f: &str| {
                std::fs::metadata(d.join(f))
                    .ok()
                    .and_then(|m| m.modified().ok())
                    .map(DateTime::<Utc>::from)
            };
            let fetched_at = marker("fetched");
            let cooling_at = marker("cooling").filter(|t| now - *t < COOLING);
            let (state, marked_at) = match (fetched_at, cooling_at) {
                (Some(t), _) => ("fetched", Some(t)),
                (None, Some(t)) => ("cooling", Some(t)),
                (None, None) => ("queued", None),
            };
            Listed {
                name,
                path,
                stamp,
                state,
                marked_at,
            }
        })
        .collect())
}

/// Decode a queued manifest: every page's hash, and while it is unfinished,
/// its first [`QUEUE_ROWS`] pages not in `fetched`.
fn decode_queued(l: &Listed, fetched: &HashSet<u64>) -> Decoded {
    let keep_rows = l.state != "fetched";
    let mut hashes = Vec::new();
    let mut rows = Vec::new();
    let bytes = std::fs::read(&l.path)?;
    decode_where(Bytes::from(bytes), |r| {
        let h = doc_hash(&r.doc_id);
        hashes.push(h);
        if keep_rows && rows.len() < QUEUE_ROWS && !fetched.contains(&h) {
            rows.push((
                Box::<str>::from(r.doc_id.as_str()),
                Box::<str>::from(iso(r.lang_or_und())),
            ));
        }
        false
    })?;
    Ok((hashes, rows))
}

/// Read a plan, checking it is the one the fetcher read.
fn load_checked(want: &Path, sha: &str) -> anyhow::Result<Plan> {
    let p = Plan::load(want)?;
    // One swapped in under the same path would mix two plans.
    anyhow::ensure!(
        sha.is_empty() || p.sha256 == sha,
        "{}'s sha256 is {}, not the {} the fetcher's status names",
        want.display(),
        p.sha256,
        sha
    );
    Ok(p)
}

/// Index lines taken in at a time: a view waits for at most one batch.
const INDEX_BATCH: usize = 50_000;

/// Read what the index added, a chunk at a time, read and parsed with the
/// lock let go; the whole index, some 260 MB, after a start.
fn poll_index(h: &mut impl Hold, now: DateTime<Utc>) {
    let read = loop {
        let mut tail = h.hold(|f| Tail::new(f.index.path.clone()).at(f.index.offset));
        let lines = match tail.read() {
            Ok(Got::Reset) => {
                h.hold(|f| f.reset_index());
                continue;
            }
            Ok(Got::Lines(l)) => l,
            Err(e) => break Err(e),
        };
        if lines.is_empty() {
            break Ok(tail.path.is_file());
        }
        let mut parsed = lines
            .iter()
            .filter_map(|l| serde_json::from_str::<IndexLine>(l).ok());
        loop {
            // Parsed before the lock is taken: the iterator is lazy.
            let batch: Vec<IndexLine> = parsed.by_ref().take(INDEX_BATCH).collect();
            if batch.is_empty() {
                break;
            }
            h.hold(|f| batch.into_iter().for_each(|l| f.add_fetch(l)));
        }
        h.hold(|f| f.index.offset = tail.offset);
    };
    h.hold(|f| {
        f.index_error = match read {
            Ok(there) => {
                // A missing file reads as empty: that says nothing about the hour.
                if there {
                    f.index_read_at = Some(now);
                }
                None
            }
            Err(e) => {
                tracing::warn!(error = %e, "can't read the fetch index");
                Some(format!("{e:#}"))
            }
        };
    });
}

/// The steps of a poll. Reading the plan, the index and the queue's
/// manifests, minutes after a start (#1436), happens between them, so with
/// a lock views go on being answered, from what was read so far.
fn poll_steps(h: &mut impl Hold, now: DateTime<Utc>) {
    let plan = h.hold(|f| {
        f.read_status(now);
        f.plan_wanted(now)
    });
    if let Some((want, sha)) = plan {
        let loaded = load_checked(&want, &sha);
        h.hold(|f| f.apply_plan(&want, loaded));
    }
    poll_index(h, now);
    if let Some(dir) = h.hold(|f| f.manifests.clone()) {
        let listed = list_queue(&dir, now);
        if let Some((jobs, fetched)) = h.hold(|f| f.queue_jobs(listed)) {
            let mut read = Vec::with_capacity(jobs.len());
            for l in jobs {
                let decoded = decode_queued(&l, &fetched);
                h.hold(|f| {
                    if let Some(w) = &mut f.warming {
                        w.manifests_read += 1;
                    }
                });
                read.push((l, decoded));
            }
            h.hold(|f| f.apply_queue(read));
        }
    }
    h.hold(|f| f.poll_rest(now));
}

const KEEP_FAILURES: usize = 50;
/// Four buckets to a doubling, so a percentile is good to about 19%, from a
/// millisecond to weeks.
const TIME_BUCKETS: usize = 128;
/// Hours of download times kept: the 24 the page shows and the two around them.
const TIME_HOURS: i64 = 26;

fn time_bucket(ms: u64) -> usize {
    ((ms.max(1) as f64).log2() * 4.0)
        .ceil()
        .clamp(0.0, (TIME_BUCKETS - 1) as f64) as usize
}

/// The top of a bucket.
fn bucket_seconds(bucket: usize) -> f64 {
    2f64.powf(bucket as f64 / 4.0) / 1000.0
}

/// What went wrong, without what it went wrong with: no URLs or page ids, no
/// detail in brackets, and only the first clause, so failures group.
fn failure_reason(f: &FailureLine) -> String {
    let words: Vec<&str> = f
        .error
        .split_whitespace()
        .filter(|w| !w.contains('/'))
        .collect();
    let text = words.join(" ");
    let head = text.split([';', '(']).next().unwrap_or_default().trim();
    let head = head.trim_end_matches([':', ',']);
    let short: String = head.chars().take(80).collect();
    format!("{}: {short}", f.kind)
}

impl Fetch {
    pub fn new(scans: PathBuf, manifest: Option<PathBuf>) -> Self {
        Fetch {
            index: Tail::new(scans.join("index-full.jsonl")),
            failures_tail: Tail::new(scans.join("failures-full.jsonl")),
            scans,
            manifest,
            manifests: None,
            queue: BTreeMap::new(),
            queue_error: None,
            all: HashMap::new(),
            total: Tally::default(),
            index_error: None,
            bulk: Watched::default(),
            pacer: Watched::default(),
            publish: Watched::default(),
            plan: None,
            plan_error: None,
            status: None,
            status_error: None,
            fetched: HashMap::new(),
            groups: [Tally::default(); 6],
            buffer: Tally::default(),
            events: VecDeque::new(),
            hourly: BTreeMap::new(),
            hourly_times: BTreeMap::new(),
            index_read_at: None,
            index_first_hour: None,
            failures: VecDeque::new(),
            failures_read_at: None,
            dead: HashSet::new(),
            cooling: HashMap::new(),
            failure_times: VecDeque::new(),
            holds: VecDeque::new(),
            last_hold_until: None,
            last_hold_count: None,
            attempt: None,
            warming: Some(Warming::now()),
        }
    }

    /// Read the fetch queue's manifests from `dir`.
    pub fn with_manifests(mut self, dir: Option<PathBuf>) -> Self {
        self.manifests = dir;
        self
    }

    /// Read the bulk download's status and the LoC pacer's state too.
    pub fn with_files(mut self, bulk: Option<PathBuf>, pacer: Option<PathBuf>) -> Self {
        self.bulk.path = bulk;
        self.pacer.path = pacer;
        self
    }

    pub fn with_publish(mut self, path: Option<PathBuf>) -> Self {
        self.publish.path = path;
        self
    }

    /// Forget what the index said, to read it again from the start. The
    /// counts are partial until the poll is over.
    fn reset_index(&mut self) {
        self.warming.get_or_insert_with(Warming::now);
        self.index.offset = 0;
        self.all.clear();
        self.total = Tally::default();
        self.fetched.clear();
        self.groups = [Tally::default(); 6];
        self.buffer = Tally::default();
        self.events.clear();
        self.hourly.clear();
        self.hourly_times.clear();
        self.index_first_hour = None;
    }

    /// Read what changed. Blocking (file reads); run it off the async
    /// threads.
    pub fn poll(&mut self, now: DateTime<Utc>) {
        poll_steps(&mut &mut *self, now);
    }

    /// [`Fetch::poll`] through the dashboard's lock, let go while the plan
    /// and the queue's manifests are read and decoded. One poll at a time:
    /// the steps of two would mix.
    pub fn poll_locked(fetch: &std::sync::Mutex<Fetch>, now: DateTime<Utc>) {
        poll_steps(&mut &*fetch, now);
    }

    /// The small files, the failures, and what has aged out.
    fn poll_rest(&mut self, now: DateTime<Utc>) {
        self.bulk.poll();
        self.pacer.poll();
        self.publish.poll();
        self.failures_read_at = match self.read_failures() {
            Ok(()) => self
                .scans
                .join("failures-full.jsonl")
                .is_file()
                .then_some(now),
            Err(e) => {
                tracing::warn!(error = %e, "can't read the fetch failures");
                None
            }
        };
        let kept = now.timestamp() - crate::throughput::KEEP_HOURS * crate::throughput::HOUR;
        self.hourly = self.hourly.split_off(&kept);
        let kept = now.timestamp() - TIME_HOURS * crate::throughput::HOUR;
        self.hourly_times = self.hourly_times.split_off(&kept);
        let day = now - Duration::days(1);
        while self.events.front().is_some_and(|(t, _)| *t < day) {
            self.events.pop_front();
        }
        // The last 24 full hours began up to 25 hours ago.
        let oldest = now - Duration::hours(TIME_HOURS);
        while self.failure_times.front().is_some_and(|t| *t < oldest) {
            self.failure_times.pop_front();
        }
        while self.holds.front().is_some_and(|t| *t < day) {
            self.holds.pop_front();
        }
        if let Some(w) = self.warming.take() {
            tracing::info!(
                secs = (Utc::now() - w.since).num_seconds(),
                manifests = w.manifests_read,
                "read of the fetcher's files done"
            );
        }
    }

    fn read_status(&mut self, now: DateTime<Utc>) {
        let path = self.scans.join("status-full.json");
        match std::fs::read(&path)
            .map_err(anyhow::Error::from)
            .and_then(|b| Ok(serde_json::from_slice::<FetchStatus>(&b)?))
        {
            Ok(s) => {
                self.count_holds(&s, now);
                self.status = Some(s);
                self.status_error = None;
            }
            Err(e) => self.status_error = Some(format!("{}: {e:#}", path.display())),
        }
    }

    /// A hold is counted from the fetcher's counter when it has one, else
    /// each time the status shows a new end to a hold.
    fn count_holds(&mut self, s: &FetchStatus, now: DateTime<Utc>) {
        if let Some(n) = s.loc_holds {
            if let Some(prev) = self.last_hold_count {
                for _ in 0..n.saturating_sub(prev).min(1000) {
                    self.holds.push_back(now);
                }
            }
            self.last_hold_count = Some(n);
            return;
        }
        let Some(secs) = s.loc_hold_secs else {
            return;
        };
        let Ok(at) = DateTime::parse_from_rfc3339(&s.updated_at) else {
            return;
        };
        let until = at.with_timezone(&Utc) + Duration::seconds(secs as i64);
        let new = self
            .last_hold_until
            .is_none_or(|prev| until > prev + Duration::seconds(5));
        if new {
            self.holds.push_back(at.with_timezone(&Utc));
            self.last_hold_until = Some(until);
        }
    }

    /// The plan to read, if it isn't the one held: (path, the sha256 the
    /// status names for it, or empty).
    fn plan_wanted(&mut self, now: DateTime<Utc>) -> Option<(PathBuf, String)> {
        let named = self
            .status
            .as_ref()
            .map(|s| s.manifest.as_str())
            .filter(|m| !m.is_empty())
            .map(PathBuf::from);
        // A pinned plan stays whatever the fetcher runs. Without one, the
        // status's manifest is followed, but never a queued one: each is a
        // small batch, and following it would swap the plan every run.
        let want = match &self.manifest {
            Some(m) => Some(m.clone()),
            None => named.clone().filter(|m| !is_queue_manifest(m)),
        };
        let want = want?;
        // The status's sha256 checks the file only when it names this one.
        let sha = match (&named, &self.status) {
            (Some(n), Some(s)) if *n == want => s.manifest_sha256.clone(),
            _ => String::new(),
        };
        if self
            .plan
            .as_ref()
            .is_some_and(|p| p.path == want && (sha.is_empty() || sha == p.sha256))
        {
            return None;
        }
        // A manifest that can't be read is tried again when the status
        // names another, or after ten minutes.
        let key = (want.clone(), sha);
        if self
            .attempt
            .as_ref()
            .is_some_and(|(k, t)| *k == key && now - *t < Duration::minutes(10))
        {
            return None;
        }
        self.attempt = Some((key.clone(), now));
        // Views go on with the plan held while this one is read.
        self.warming.get_or_insert_with(Warming::now);
        Some(key)
    }

    fn apply_plan(&mut self, want: &Path, loaded: anyhow::Result<Plan>) {
        match loaded {
            Ok(p) => {
                tracing::info!(manifest = %want.display(), keep = p.keep.len(), buffer = p.buffer_pages, "manifest read");
                self.plan = Some(p);
                self.plan_error = None;
                self.reset_index();
            }
            Err(e) => {
                tracing::warn!(error = format!("{e:#}"), "can't read the manifest");
                self.plan_error = Some(format!("{e:#}"));
                // The plan held is no longer the fetcher's: drop it rather
                // than mix it with the new status and index.
                if self.plan.take().is_some() {
                    self.reset_index();
                }
            }
        }
    }

    fn add_fetch(&mut self, line: IndexLine) {
        self.events.push_back((line.fetched_at, line.bytes));
        let hour = line.fetched_at.timestamp().div_euclid(3600) * 3600;
        self.index_first_hour = Some(self.index_first_hour.map_or(hour, |h| h.min(hour)));
        let tally = self.hourly.entry(hour).or_default();
        tally.0 += 1;
        tally.1 += line.download_ms.unwrap_or(0);
        if let Some(ms) = line.download_ms {
            self.hourly_times
                .entry(hour)
                .or_insert_with(|| Box::new([0; TIME_BUCKETS]))[time_bucket(ms)] += 1;
        }
        match self.all.entry(doc_hash(&line.doc_id)) {
            std::collections::hash_map::Entry::Occupied(mut e) => {
                let t = e.get_mut();
                *t = (*t).max(line.fetched_at);
            }
            std::collections::hash_map::Entry::Vacant(e) => {
                e.insert(line.fetched_at);
                self.total.pages += 1;
                self.total.bytes += line.bytes;
            }
        }
        // A page of neither set (an older manifest's, or before the
        // manifest is read) counts in the rates only.
        let set = self
            .plan
            .as_ref()
            .and_then(|p| match p.pos.get(line.doc_id.as_str()) {
                Some(i) => Some(Some(p.keep[*i as usize].group)),
                None => p.buffer.contains(&doc_hash(&line.doc_id)).then_some(None),
            });
        let Some(group) = set else {
            return;
        };
        if let Some(old) = self.fetched.get_mut(line.doc_id.as_str()) {
            *old = (*old).max(line.fetched_at);
            return;
        }
        self.fetched.insert(line.doc_id.into(), line.fetched_at);
        let t = match group {
            Some(g) => &mut self.groups[usize::from(g)],
            None => &mut self.buffer,
        };
        t.pages += 1;
        t.bytes += line.bytes;
    }

    fn read_failures(&mut self) -> anyhow::Result<()> {
        loop {
            let lines = match self.failures_tail.read()? {
                Got::Reset => {
                    self.failures.clear();
                    self.dead.clear();
                    self.cooling.clear();
                    self.failure_times.clear();
                    continue;
                }
                Got::Lines(l) => l,
            };
            if lines.is_empty() {
                return Ok(());
            }
            for l in lines {
                let Ok(f) = serde_json::from_str::<FailureLine>(&l) else {
                    continue;
                };
                match f.kind.as_str() {
                    // LoC's JP2 is cut short (#1457): never fetched again.
                    "permanent" | "source_truncated" => {
                        self.cooling.remove(&f.doc_id);
                        self.dead.insert(f.doc_id.clone());
                    }
                    "loc_item_error" => {
                        let t = self.cooling.entry(f.doc_id.clone()).or_insert(f.at);
                        *t = (*t).max(f.at);
                    }
                    _ => {}
                }
                self.failure_times.push_back(f.at);
                self.failures.push_back(f);
                if self.failures.len() > KEEP_FAILURES {
                    self.failures.pop_front();
                }
            }
        }
    }

    /// The whole hours the index says something about: from its oldest line
    /// to the last one over before the last read. Inside them, an hour with
    /// no lines is a real zero.
    pub fn hours_covered(&self) -> Option<(i64, i64)> {
        let first = self.index_first_hour?;
        let last = self.index_read_at?.timestamp().div_euclid(3600) * 3600 - 3600;
        (first <= last).then_some((first, last))
    }

    /// Fetches and bytes since `since`.
    pub fn since(&self, since: DateTime<Utc>) -> Tally {
        self.events
            .iter()
            .rev()
            .take_while(|(t, _)| *t >= since)
            .fold(Tally::default(), |a, (_, b)| Tally {
                pages: a.pages + 1,
                bytes: a.bytes + b,
            })
    }

    pub fn holds_since(&self, since: DateTime<Utc>) -> usize {
        self.holds.iter().rev().take_while(|t| **t >= since).count()
    }

    /// Pages skipped for an item error and not fetched since: those in a
    /// manifest the queue will run again (queued or cooling), and the rest,
    /// which are asked for again only if they are queued again.
    pub fn cooling_pages(&self) -> (usize, usize) {
        let pending: HashSet<u64> = self
            .queue
            .values()
            .filter(|e| e.info.state != "fetched")
            .flat_map(|e| e.hashes.iter().copied())
            .collect();
        let mut queued = 0;
        let mut other = 0;
        for (d, at) in &self.cooling {
            let h = doc_hash(d);
            if self.all.get(&h).is_some_and(|f| f >= at) {
                continue;
            }
            if pending.contains(&h) {
                queued += 1;
            } else {
                other += 1;
            }
        }
        (queued, other)
    }

    /// Take in the queue's listing, and say which manifests to decode, with
    /// the pages fetched so far, which the decode leaves out of the rows it
    /// keeps. `None` if the directory couldn't be listed. A manifest is
    /// decoded again only when its file changes, or for its next rows.
    fn queue_jobs(
        &mut self,
        listed: Result<Vec<Listed>, String>,
    ) -> Option<(Vec<Listed>, HashSet<u64>)> {
        let listed = match listed {
            Ok(l) => l,
            Err(e) => {
                self.queue_error = Some(e);
                return None;
            }
        };
        let names: HashSet<&str> = listed.iter().map(|l| l.name.as_str()).collect();
        self.queue.retain(|n, _| names.contains(n.as_str()));
        let mut jobs = Vec::new();
        for l in listed {
            if l.stamp.is_none() {
                // Not there yet (a PUT in progress), or gone.
                let entry = self
                    .queue
                    .entry(l.name.clone())
                    .or_insert_with(|| l.entry());
                entry.info.state = l.state;
                entry.info.marked_at = l.marked_at;
                entry.stamp = None;
                entry.hashes.clear();
                entry.rows.clear();
                entry.info.pages = 0;
                entry.info.error = Some("no manifest.parquet".into());
                continue;
            }
            // New ones go in once decoded.
            let Some(entry) = self.queue.get_mut(&l.name) else {
                jobs.push(l);
                continue;
            };
            entry.info.state = l.state;
            entry.info.marked_at = l.marked_at;
            // Rows are cached a window at a time; once every cached row is
            // fetched and the manifest has more, it is read again for the next.
            // Refilled when fewer than half a window of cached rows are
            // still pending and pending pages remain outside the window (a
            // page that keeps failing doesn't pin it, and a manifest whose
            // pending pages are all cached isn't read again).
            let window_done = l.state != "fetched" && {
                let cached = entry
                    .rows
                    .iter()
                    .filter(|(d, _)| !self.all.contains_key(&doc_hash(d)))
                    .count();
                let pending = entry
                    .hashes
                    .iter()
                    .filter(|h| !self.all.contains_key(h))
                    .count();
                cached < QUEUE_ROWS / 2 && pending > cached
            };
            if entry.stamp == l.stamp && entry.info.error.is_none() && !window_done {
                if l.state == "fetched" {
                    entry.rows = Vec::new();
                }
                continue;
            }
            jobs.push(l);
        }
        let fetched = if jobs.iter().any(|l| l.state != "fetched") {
            self.all.keys().copied().collect()
        } else {
            HashSet::new()
        };
        if let Some(w) = &mut self.warming {
            w.manifests = Some(jobs.len());
            w.manifests_read = 0;
        }
        Some((jobs, fetched))
    }

    /// Put the decoded manifests in.
    fn apply_queue(&mut self, read: Vec<(Listed, Decoded)>) {
        for (l, decoded) in read {
            let entry = self
                .queue
                .entry(l.name.clone())
                .or_insert_with(|| l.entry());
            entry.stamp = l.stamp;
            match decoded {
                Ok((hashes, rows)) => {
                    entry.info.pages = hashes.len() as u64;
                    entry.hashes = hashes;
                    entry.rows = rows;
                    entry.info.error = None;
                }
                Err(e) => {
                    tracing::warn!(manifest = %l.path.display(), error = format!("{e:#}"), "can't read a queued manifest");
                    entry.hashes.clear();
                    entry.rows.clear();
                    entry.info.pages = 0;
                    entry.info.error = Some(format!("{e:#}"));
                }
            }
        }
        // The totals leave out a manifest that can't be read: say so.
        let unread: Vec<&str> = self
            .queue
            .values()
            .filter(|e| e.info.error.is_some())
            .map(|e| e.info.name.as_str())
            .collect();
        self.queue_error = (!unread.is_empty()).then(|| {
            format!(
                "{} queued manifests can't be read, so the queue totals leave them out: {}",
                unread.len(),
                unread.join(", ")
            )
        });
    }

    /// While a poll reads the files from the start, why the queue totals
    /// are short.
    pub fn warming_note(&self) -> Option<String> {
        let w = self.warming.as_ref().filter(|_| self.manifests.is_some())?;
        Some(match w.manifests {
            None => "Reading the fetcher's files: the index and queue totals are partial until \
                     it is done"
                .to_owned(),
            Some(n) => format!(
                "Reading the queue's manifests, {} of {n} so far: the queue totals leave the \
                 rest out until all are read",
                w.manifests_read
            ),
        })
    }

    /// The queue's manifests in the order the queue takes them (OCR's
    /// before quality's, each by name), with their progress. The one the
    /// fetcher's status names is `fetching` while its run is.
    pub fn queue(&self, now: DateTime<Utc>) -> Vec<QueuedManifest> {
        // Only a current status says which manifest is being fetched.
        let running = self
            .status
            .as_ref()
            .filter(|s| self.status_error.is_none() && s.state == "running")
            .filter(|s| {
                DateTime::parse_from_rfc3339(&s.updated_at)
                    .is_ok_and(|at| (now - at.with_timezone(&Utc)) <= Duration::minutes(15))
            })
            .map(|s| s.manifest.as_str());
        let mut v: Vec<QueuedManifest> = self
            .queue
            .values()
            .map(|e| {
                let mut m = e.info.clone();
                m.fetched = e.hashes.iter().filter(|h| self.all.contains_key(h)).count() as u64;
                if m.state == "queued" && running == Some(m.path.as_str()) {
                    m.state = "fetching";
                }
                m
            })
            .collect();
        v.sort_by(|a, b| (a.kind != "ocr", &a.name).cmp(&(b.kind != "ocr", &b.name)));
        v
    }

    /// The next `n` queued pages not yet fetched, in the queue's order:
    /// (manifest, doc_id, language).
    pub fn next_queued(&self, n: usize) -> Vec<(String, String, String)> {
        let mut entries: Vec<&QueueEntry> = self
            .queue
            .values()
            .filter(|e| e.info.state == "queued")
            .collect();
        entries.sort_by(|a, b| {
            (a.info.kind != "ocr", &a.info.name).cmp(&(b.info.kind != "ocr", &b.info.name))
        });
        entries
            .into_iter()
            .flat_map(|e| {
                e.rows
                    .iter()
                    .filter(|(d, _)| !self.all.contains_key(&doc_hash(d)))
                    .map(move |(d, l)| (e.info.name.clone(), d.to_string(), l.to_string()))
            })
            .take(n)
            .collect()
    }

    /// Download seconds per page at the median and the 95th percentile, over
    /// the `hours` hours from `first`, to within a bucket.
    pub fn download_seconds(&self, first: i64, hours: i64) -> Option<(f64, f64)> {
        let mut all = [0u64; TIME_BUCKETS];
        let last = first + (hours - 1) * crate::throughput::HOUR;
        for counts in self.hourly_times.range(first..=last).map(|(_, c)| c) {
            for (a, c) in all.iter_mut().zip(counts.iter()) {
                *a += u64::from(*c);
            }
        }
        let pages: u64 = all.iter().sum();
        let at = |share: u64| {
            let rank = (pages * share).div_ceil(100);
            let mut seen = 0;
            let bucket = all.iter().position(|c| {
                seen += c;
                seen >= rank
            });
            bucket_seconds(bucket.unwrap_or(TIME_BUCKETS - 1))
        };
        (pages > 0).then(|| (at(50), at(95)))
    }

    /// When the index last has `doc_id` fetched, if that is after `at`: a
    /// failure the queue's later run got past.
    pub fn fetched_after(&self, doc_id: &str, at: DateTime<Utc>) -> Option<DateTime<Utc>> {
        self.all.get(&doc_hash(doc_id)).copied().filter(|t| *t > at)
    }

    /// The latest failures' reasons, most common first, and how many failures
    /// that covers.
    pub fn failure_reasons(&self, n: usize) -> (Vec<(String, usize)>, usize) {
        let mut counts: BTreeMap<String, usize> = BTreeMap::new();
        for f in &self.failures {
            *counts.entry(failure_reason(f)).or_default() += 1;
        }
        let mut reasons: Vec<_> = counts.into_iter().collect();
        reasons.sort_by_key(|r| std::cmp::Reverse(r.1));
        reasons.truncate(n);
        (reasons, self.failures.len())
    }

    /// Failures from the hour starting at `first` up to the one at `end`.
    pub fn failures_in_hours(&self, first: i64, end: i64) -> usize {
        self.failure_times
            .iter()
            .filter(|t| (first..end).contains(&t.timestamp()))
            .count()
    }

    /// Failures in the hours from `first` that the index covers: the hours
    /// their rate is taken over. Unknown if the failure log wasn't read, or the
    /// index reaches none of those hours.
    pub fn failures_in_covered_hours(&self, first: i64) -> Option<usize> {
        self.failures_read_at?;
        let (from, to) = self.hours_covered().filter(|(_, to)| *to >= first)?;
        Some(self.failures_in_hours(from.max(first), to + crate::throughput::HOUR))
    }

    pub fn failures_since(&self, since: DateTime<Utc>) -> usize {
        self.failure_times.iter().filter(|t| **t >= since).count()
    }

    /// The group the fetcher is in: its last page's.
    pub fn current_group(&self) -> Option<u8> {
        let s = self.status.as_ref()?;
        let p = self.plan.as_ref()?;
        p.pos
            .get(s.last_doc_id.as_str())
            .map(|i| p.keep[*i as usize].group)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_core::ids::PageKey;
    use usnm_ocr_contract::prefetch::{encode, ManifestRow};

    fn row(doc: &str, batch: &str, lang: &str) -> ManifestRow {
        let key = PageKey::from_doc_id(doc).unwrap();
        ManifestRow::new(&key, batch, 1, Some(lang.into()), "detected", 0.5)
    }

    fn status_mirror(now: DateTime<Utc>) -> serde_json::Value {
        serde_json::json!({
            "mirror_schema": "usnm-ocrdash-status-v1",
            "observed_at": now.to_rfc3339(),
            "source_modified_at": (now - Duration::days(1)).to_rfc3339(),
            "value": {"sent": 42, "hold_until_ms": 1234}
        })
    }

    #[test]
    fn native_and_mirrored_status_preserve_the_source_modification_time() {
        let now = Utc::now();
        let modified = now - Duration::days(1);
        let (at, native): (_, PacerState) =
            decode_status(br#"{"sent":42}"#, modified, now).unwrap();
        assert_eq!(native.sent, 42);
        assert_eq!(at, modified);
        let (at, mirror): (_, PacerState) =
            decode_status(&serde_json::to_vec(&status_mirror(now)).unwrap(), now, now).unwrap();
        assert_eq!(mirror.sent, native.sent);
        assert_eq!(mirror.hold_until_ms, 1234);
        assert_eq!(at, modified);
    }

    #[test]
    fn status_mirrors_reject_expired_future_and_unknown_observations() {
        let now = Utc::now();
        for (field, invalid) in [
            ("observed_at", (now - Duration::minutes(6)).to_rfc3339()),
            ("observed_at", (now + Duration::seconds(1)).to_rfc3339()),
            (
                "source_modified_at",
                (now + Duration::seconds(1)).to_rfc3339(),
            ),
            ("mirror_schema", "unknown".to_owned()),
        ] {
            let mut mirror = status_mirror(now);
            mirror[field] = invalid.into();
            assert!(
                decode_status::<PacerState>(&serde_json::to_vec(&mirror).unwrap(), now, now)
                    .is_err(),
                "{field}"
            );
        }
    }

    #[test]
    fn an_expired_mirror_removes_previously_observed_values() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("pacer.json");
        let now = Utc::now();
        std::fs::write(&path, serde_json::to_vec(&status_mirror(now)).unwrap()).unwrap();
        let mut watched = Watched::<PacerState> {
            path: Some(path.clone()),
            ..Default::default()
        };
        watched.poll();
        assert_eq!(watched.value.as_ref().unwrap().sent, 42);
        std::fs::write(
            path,
            serde_json::to_vec(&status_mirror(now - Duration::minutes(6))).unwrap(),
        )
        .unwrap();
        watched.poll();
        assert!(watched.value.is_none());
        assert!(watched.error.as_ref().unwrap().contains("stale"));
    }

    #[test]
    fn the_status_the_fetcher_writes_reads_here() {
        let s = prefetch::Status {
            state: "running".into(),
            pages: 10,
            loc_hold_secs: Some(30),
            ..prefetch::Status::default()
        };
        let back: FetchStatus = serde_json::from_slice(&serde_json::to_vec(&s).unwrap()).unwrap();
        assert_eq!(back.state, "running");
        assert_eq!(back.pages, 10);
        assert_eq!(back.loc_hold_secs, Some(30));
        assert_eq!(back.loc_holds, None);
    }

    #[test]
    fn follows_the_fetcher_through_its_files() {
        let dir = tempfile::tempdir().unwrap();
        let manifest = dir.path().join("manifest.parquet");
        let rows = vec![
            row("sn1_1890-01-01_ed-1_seq-1", "az_a", "eng"),
            row("sn2_1925-01-01_ed-1_seq-1", "az_a", "ger"),
            row("sn3_1890-01-01_ed-1_seq-1", "az_a", "cze"),
            row("sn4_1890-01-01_ed-1_seq-1", "az_a", "ger"),
            row("sn4_1890-01-01_ed-1_seq-2", "az_a", "ger"),
        ];
        std::fs::write(&manifest, encode(&rows).unwrap()).unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), Some(manifest));
        let now = Utc::now();
        f.poll(now);
        let plan = f.plan.as_ref().unwrap();
        assert_eq!(plan.buffer_pages, 1);
        let order: Vec<&str> = plan.keep.iter().map(|r| &*r.doc_id).collect();
        assert_eq!(
            order,
            [
                "sn4_1890-01-01_ed-1_seq-1",
                "sn4_1890-01-01_ed-1_seq-2",
                "sn3_1890-01-01_ed-1_seq-1",
                "sn2_1925-01-01_ed-1_seq-1"
            ]
        );
        assert_eq!(plan.group_pages, [2, 0, 1, 0, 0, 1]);
        assert_eq!(&*plan.keep[0].lang, "deu");

        let at = (now - Duration::minutes(5)).to_rfc3339();
        let old = (now - Duration::hours(3)).to_rfc3339();
        let later = (now - Duration::minutes(1)).to_rfc3339();
        std::fs::write(
            dir.path().join("index-full.jsonl"),
            format!(
                "{{\"doc_id\":\"sn4_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{old}\",\"bytes\":100}}\n\
                 {{\"doc_id\":\"sn1_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":7}}\n\
                 {{\"doc_id\":\"sn4_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":100}}\n\
                 {{\"doc_id\":\"sn9_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":5}}\n"
            ),
        )
        .unwrap();
        std::fs::write(
            dir.path().join("failures-full.jsonl"),
            format!("{{\"doc_id\":\"sn3_1890-01-01_ed-1_seq-1\",\"kind\":\"permanent\",\"error\":\"HTTP 404\",\"at\":\"{at}\"}}\n\
                     {{\"doc_id\":\"sn4_1890-01-01_ed-1_seq-1\",\"kind\":\"loc_item_error\",\"error\":\"HTTP 503\",\"at\":\"{old}\"}}\n\
                     {{\"doc_id\":\"sn1_1890-01-01_ed-1_seq-1\",\"kind\":\"loc_item_error\",\"error\":\"HTTP 503\",\"at\":\"{later}\"}}\n\
                     {{\"doc_id\":\"sn5_1890-01-01_ed-1_seq-1\",\"kind\":\"loc_item_error\",\"error\":\"HTTP 503\",\"at\":\"{at}\"}}\n\
                     {{\"doc_id\":\"sn6_1890-01-01_ed-1_seq-1\",\"kind\":\"source_truncated\",\"error\":\"cut short\",\"at\":\"{at}\"}}\n"),
        )
        .unwrap();
        std::fs::write(
            dir.path().join("status-full.json"),
            format!("{{\"state\":\"running\",\"updated_at\":\"{at}\",\"loc_hold_secs\":60,\"last_doc_id\":\"sn4_1890-01-01_ed-1_seq-1\"}}"),
        )
        .unwrap();
        f.poll(now);
        assert_eq!(f.groups[0].pages, 1);
        assert_eq!(f.groups[0].bytes, 100);
        assert_eq!(f.buffer.pages, 1);
        // An older manifest's page is in the rates, not in either set.
        assert_eq!(f.buffer.bytes, 7);
        assert_eq!(f.since(now - Duration::hours(1)).pages, 3);
        assert_eq!(f.since(now - Duration::days(1)).bytes, 212);
        assert_eq!(f.current_group(), Some(0));
        assert!(f.dead.contains("sn3_1890-01-01_ed-1_seq-1"));
        assert!(f.dead.contains("sn6_1890-01-01_ed-1_seq-1"));
        // sn4's page was skipped for an item error and fetched since; sn1's
        // was fetched before its item error, so it counts, as does sn5's.
        // No queue: neither is in a manifest that will run again.
        assert_eq!(f.cooling_pages(), (0, 2));
        // Every page fetched, by any run: sn4, sn1 and sn9 once each.
        assert_eq!(f.total.pages, 3);
        assert_eq!(f.total.bytes, 112);
        assert_eq!(f.holds_since(now - Duration::hours(1)), 1);
        // The same hold seen again isn't counted twice.
        f.poll(now);
        assert_eq!(f.holds_since(now - Duration::hours(1)), 1);
    }

    #[cfg(unix)]
    #[test]
    fn a_poll_lets_go_of_the_lock_while_it_reads_the_fetchers_files() {
        let dir = tempfile::tempdir().unwrap();
        let scans = dir.path().join("scans");
        let manifests = dir.path().join("manifests");
        std::fs::create_dir_all(&scans).unwrap();
        let now = Utc::now();
        let at = (now - Duration::minutes(5)).to_rfc3339();
        std::fs::write(
            scans.join("index-full.jsonl"),
            format!("{{\"doc_id\":\"sn1_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":10}}\n"),
        )
        .unwrap();
        // A queued manifest read only once the test writes it: the poll
        // waits on it as on a long decode.
        let slow = |name: &str| {
            let q = manifests.join(name);
            std::fs::create_dir_all(&q).unwrap();
            let path = q.join("manifest.parquet");
            let made = std::process::Command::new("mkfifo").arg(&path).status();
            assert!(made.unwrap().success());
            (q, path)
        };
        let (q, fifo) = slow("queue-ocr-20261101t000000");
        let fetch = std::sync::Arc::new(std::sync::Mutex::new(
            Fetch::new(scans.clone(), None).with_manifests(Some(manifests.clone())),
        ));
        assert!(fetch.lock().unwrap().warming.is_some());
        let poll = || {
            let fetch = fetch.clone();
            std::thread::spawn(move || Fetch::poll_locked(&fetch, now))
        };
        // Views get the lock while the poll waits on a file, and see how
        // far it has got.
        let when_locked = |there: &dyn Fn(&Fetch) -> bool, check: &dyn Fn(&Fetch)| {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
            loop {
                if let Ok(f) = fetch.try_lock() {
                    if there(&f) {
                        check(&f);
                        return;
                    }
                }
                assert!(
                    std::time::Instant::now() < deadline,
                    "the poll kept the lock, or never got there"
                );
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
        };
        let while_reading = |check: &dyn Fn(&Fetch)| {
            when_locked(
                &|f| f.warming.as_ref().is_some_and(|w| w.manifests == Some(1)),
                &|f| {
                    assert_eq!(f.warming.as_ref().unwrap().manifests_read, 0);
                    let note = f.warming_note().unwrap();
                    assert!(note.contains("0 of 1 so far"), "{note}");
                    check(f);
                },
            )
        };
        let rows = [
            row("sn1_1890-01-01_ed-1_seq-1", "az_a", "eng"),
            row("sn2_1890-01-01_ed-1_seq-1", "az_a", "eng"),
        ];
        let poller = poll();
        while_reading(&|f| {
            // The index is in; the manifest isn't.
            assert_eq!(f.total.pages, 1);
            assert!(f.queue(now).is_empty());
        });
        std::fs::write(&fifo, encode(&rows).unwrap()).unwrap();
        poller.join().unwrap();
        {
            let f = fetch.lock().unwrap();
            assert!(f.warming.is_none());
            assert!(f.warming_note().is_none());
            assert!(f.queue_error.is_none(), "{:?}", f.queue_error);
            let q = f.queue(now);
            assert_eq!((q[0].pages, q[0].fetched), (2, 1));
            let next = f.next_queued(5);
            let docs: Vec<&str> = next.iter().map(|(_, d, _)| d.as_str()).collect();
            assert_eq!(docs, ["sn2_1890-01-01_ed-1_seq-1"]);
        }

        // An index read again from the start (the fetcher's was replaced)
        // leaves the counts partial too until the poll is over.
        std::fs::remove_dir_all(&q).unwrap();
        let (q, fifo) = slow("queue-ocr-20261102t000000");
        std::fs::write(scans.join("index-full.jsonl"), "").unwrap();
        let poller = poll();
        while_reading(&|f| assert_eq!(f.total.pages, 0));
        std::fs::write(&fifo, encode(&rows).unwrap()).unwrap();
        poller.join().unwrap();
        {
            let f = fetch.lock().unwrap();
            assert!(f.warming.is_none());
            assert_eq!(f.queue(now)[0].fetched, 0);
        }

        // So does a new plan the status names, from when its read starts.
        std::fs::remove_dir_all(&q).unwrap();
        let (_, plan) = slow("pages-v2");
        std::fs::write(
            scans.join("status-full.json"),
            format!(
                "{{\"state\":\"running\",\"manifest\":\"{}\",\"manifest_sha256\":\"\"}}",
                plan.display()
            ),
        )
        .unwrap();
        let poller = poll();
        when_locked(&|f| f.warming.is_some(), &|f| assert!(f.plan.is_none()));
        std::fs::write(&plan, encode(&rows).unwrap()).unwrap();
        poller.join().unwrap();
        let f = fetch.lock().unwrap();
        assert!(f.warming.is_none());
        assert!(f.plan.is_some(), "{:?}", f.plan_error);
    }

    #[test]
    fn a_pinned_plan_stays_while_the_queue_runs_and_each_manifest_shows_its_progress() {
        let dir = tempfile::tempdir().unwrap();
        let scans = dir.path().join("scans");
        let manifests = dir.path().join("manifests");
        let plan_dir = manifests.join("pages-v1");
        std::fs::create_dir_all(&scans).unwrap();
        std::fs::create_dir_all(&plan_dir).unwrap();
        let plan = plan_dir.join("manifest.parquet");
        std::fs::write(
            &plan,
            encode(&[
                row("sn4_1890-01-01_ed-1_seq-1", "az_a", "ger"),
                row("sn4_1890-01-01_ed-1_seq-2", "az_a", "ger"),
            ])
            .unwrap(),
        )
        .unwrap();
        let queue = |name: &str, docs: &[&str]| {
            let d = manifests.join(name);
            std::fs::create_dir_all(&d).unwrap();
            let rows: Vec<ManifestRow> = docs.iter().map(|x| row(x, "az_a", "ger")).collect();
            std::fs::write(d.join("manifest.parquet"), encode(&rows).unwrap()).unwrap();
            d
        };
        let q1 = queue(
            "queue-ocr-20261024t181421",
            &["sn4_1890-01-01_ed-1_seq-1", "sn7_1890-01-01_ed-1_seq-1"],
        );
        std::fs::write(q1.join("fetched"), "2026-10-24T23:19:00Z\n").unwrap();
        let q2 = queue(
            "queue-ocr-20261025t015125",
            &["sn8_1890-01-01_ed-1_seq-1", "sn8_1890-01-01_ed-1_seq-2"],
        );
        queue(
            "queue-quality-20261025t000000",
            &["sn9_1890-01-01_ed-1_seq-1"],
        );
        std::fs::create_dir_all(manifests.join("batches")).unwrap();
        let now = Utc::now();
        let at = (now - Duration::minutes(5)).to_rfc3339();
        std::fs::write(
            scans.join("index-full.jsonl"),
            format!(
                "{{\"doc_id\":\"sn4_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":10}}\n\
                 {{\"doc_id\":\"sn7_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":10}}\n\
                 {{\"doc_id\":\"sn8_1890-01-01_ed-1_seq-1\",\"fetched_at\":\"{at}\",\"bytes\":10}}\n"
            ),
        )
        .unwrap();
        std::fs::write(
            scans.join("failures-full.jsonl"),
            format!("{{\"doc_id\":\"sn8_1890-01-01_ed-1_seq-2\",\"kind\":\"loc_item_error\",\"error\":\"HTTP 503\",\"at\":\"{at}\"}}\n"),
        )
        .unwrap();
        std::fs::write(
            scans.join("status-full.json"),
            format!(
                "{{\"state\":\"running\",\"updated_at\":\"{at}\",\"manifest\":\"{}\",\"manifest_sha256\":\"{}\",\
                 \"fetched_jp2\":2,\"fetched_mirror\":1,\"mirrors\":{{\"wayback\":{{\"requests\":2,\"hits\":1,\"holds\":1,\"held_secs\":59}}}}}}",
                q2.join("manifest.parquet").display(),
                "0".repeat(64)
            ),
        )
        .unwrap();
        let mut f = Fetch::new(scans.clone(), Some(plan.clone())).with_manifests(Some(manifests));
        f.poll(now);
        // The pinned plan, not the queued manifest the status names.
        assert!(f.plan_error.is_none(), "{:?}", f.plan_error);
        assert_eq!(f.plan.as_ref().unwrap().path, plan);
        assert_eq!(f.groups[0].pages, 1);
        assert_eq!(f.total.pages, 3);
        let s = f.status.as_ref().unwrap();
        assert_eq!(s.mirrors["wayback"].taken(), 1);
        assert_eq!(s.fetched_mirror, 1);
        // A status from a run with the hand-off off has neither queue count.
        assert_eq!((s.queued_for_fetch, s.fetched_queue), (0, 0));
        let q = f.queue(now);
        let names: Vec<(&str, &str, u64, u64)> = q
            .iter()
            .map(|m| (m.name.as_str(), m.state, m.pages, m.fetched))
            .collect();
        assert_eq!(
            names,
            [
                ("queue-ocr-20261024t181421", "fetched", 2, 2),
                ("queue-ocr-20261025t015125", "fetching", 2, 1),
                ("queue-quality-20261025t000000", "queued", 1, 0),
            ]
        );
        // sn8's second page cools off in a manifest the queue runs again.
        assert_eq!(f.cooling_pages(), (1, 0));
        let next = f.next_queued(5);
        let docs: Vec<&str> = next.iter().map(|(_, d, _)| d.as_str()).collect();
        // The one being fetched first, then the quality one.
        assert_eq!(
            docs,
            ["sn8_1890-01-01_ed-1_seq-2", "sn9_1890-01-01_ed-1_seq-1"]
        );
        // A cooling file holds a manifest back for a day.
        std::fs::write(q2.join("cooling"), "x").unwrap();
        f.poll(now);
        assert_eq!(f.queue(now)[1].state, "cooling");

        // Unpinned, a queued manifest named by the status is not followed.
        let mut f = Fetch::new(scans, None);
        f.poll(now);
        assert!(f.plan.is_none());
        assert!(f.plan_error.is_none());
        assert_eq!(f.total.pages, 3);
    }

    #[test]
    fn hours_are_covered_up_to_the_last_whole_one_read_and_no_further() {
        let dir = tempfile::tempdir().unwrap();
        let index = dir.path().join("index-full.jsonl");
        let now = Utc::now();
        let hour = now.timestamp().div_euclid(3600) * 3600;
        let mut f = Fetch::new(dir.path().to_owned(), None);
        f.poll(now);
        assert_eq!(f.hours_covered(), None, "no index, no hours");
        let at = now - Duration::hours(3);
        std::fs::write(
            &index,
            format!(
                "{{\"doc_id\":\"a\",\"fetched_at\":\"{}\",\"bytes\":5,\"download_ms\":1500}}\n",
                at.to_rfc3339()
            ),
        )
        .unwrap();
        f.poll(now);
        let first = hour - 3 * 3600;
        assert_eq!(f.hours_covered(), Some((first, hour - 3600)));
        assert_eq!(f.hourly[&first], (1, 1500));
        // A quiet fortnight empties the counts, not the coverage.
        let later = now + Duration::days(20);
        f.poll(later);
        assert!(f.hourly.is_empty());
        assert_eq!(f.hours_covered().unwrap().0, first);
        f.index_read_at = Some(now);
        // The index goes away: later hours aren't counted zeros.
        std::fs::remove_file(&index).unwrap();
        f.poll(now + Duration::hours(2));
        assert_eq!(f.hours_covered(), Some((first, hour - 3600)));
    }

    #[test]
    fn publisher_completion_is_not_inferred_from_empty_or_failed_metadata() {
        let now = Utc::now();
        let mut status = PublishStatus {
            schema: 1,
            active_state: Some("inactive".into()),
            finished_at: Some(now - Duration::minutes(1)),
            result: Some("success".into()),
            exit_status: Some(0),
            error: None,
        };
        assert_eq!(status.state(now), "succeeded");
        status.result = Some("exit-code".into());
        status.exit_status = Some(1);
        assert_eq!(status.state(now), "failed");
        status.active_state = Some("activating".into());
        assert_eq!(status.state(now), "running");
        status.error = Some("metadata unavailable".into());
        assert_eq!(status.state(now), "unknown");
        status.error = None;
        status.active_state = Some("inactive".into());
        status.finished_at = None;
        assert_eq!(status.state(now), "unknown");
        status.finished_at = Some(now + Duration::seconds(1));
        assert_eq!(status.state(now), "unknown");
        status.schema = 2;
        assert_eq!(status.state(now), "unknown");
    }

    #[test]
    fn publisher_mirror_expiry_clears_previous_completion() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("publish-fetched.json");
        let now = Utc::now();
        let mut envelope = serde_json::json!({
            "mirror_schema": "usnm-ocrdash-status-v1",
            "observed_at": now,
            "source_modified_at": now,
            "value": {
                "schema": 1, "active_state": "inactive", "finished_at": now,
                "result": "success", "exit_status": 0, "error": null
            }
        });
        std::fs::write(&path, serde_json::to_vec(&envelope).unwrap()).unwrap();
        let mut fetch = Fetch::new(dir.path().to_owned(), None).with_publish(Some(path.clone()));
        fetch.poll(now);
        assert_eq!(
            fetch.publish.value.as_ref().unwrap().state(now),
            "succeeded"
        );
        envelope["observed_at"] = serde_json::json!(now - Duration::minutes(6));
        std::fs::write(path, serde_json::to_vec(&envelope).unwrap()).unwrap();
        fetch.poll(now);
        assert!(fetch.publish.value.is_none());
        assert!(fetch.publish.error.as_deref().unwrap().contains("stale"));
    }

    #[test]
    fn refuses_a_manifest_that_isnt_the_one_the_fetcher_read() {
        let dir = tempfile::tempdir().unwrap();
        let manifest = dir.path().join("manifest.parquet");
        let rows = vec![row("sn4_1890-01-01_ed-1_seq-1", "az_a", "ger")];
        std::fs::write(&manifest, encode(&rows).unwrap()).unwrap();
        std::fs::write(
            dir.path().join("status-full.json"),
            format!(
                "{{\"state\":\"running\",\"manifest\":\"{}\",\"manifest_sha256\":\"{}\"}}",
                manifest.display(),
                "0".repeat(64)
            ),
        )
        .unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), None);
        f.poll(Utc::now());
        assert!(f.plan.is_none());
        assert!(f.plan_error.as_deref().unwrap().contains("sha256"));
    }

    #[test]
    fn download_times_give_percentiles_to_within_a_bucket() {
        let dir = tempfile::tempdir().unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), None);
        let hour = 3_600_000;
        for ms in (1..=100).map(|n| n * 100) {
            f.hourly_times
                .entry(hour)
                .or_insert_with(|| Box::new([0; TIME_BUCKETS]))[time_bucket(ms)] += 1;
        }
        let (p50, p95) = f.download_seconds(hour, 24).unwrap();
        assert!((5.0..=5.0 * 1.2).contains(&p50), "{p50}");
        assert!((9.5..=9.5 * 1.2).contains(&p95), "{p95}");
        assert_eq!(f.download_seconds(hour + 3600, 24), None);
        assert_eq!(f.download_seconds(hour - 7200, 1), None);
        assert!(time_bucket(0) == 0 && time_bucket(u64::MAX) == TIME_BUCKETS - 1);
    }

    #[test]
    fn a_failure_reason_has_no_urls_or_page_ids_and_groups() {
        let line = |kind: &str, error: &str| FailureLine {
            doc_id: "sn1_1900-01-01_ed-1_seq-1".into(),
            kind: kind.into(),
            error: error.into(),
            at: Utc::now(),
            recovered_at: None,
        };
        assert_eq!(
            failure_reason(&line(
                "transient",
                "https://tile.loc.gov/x/1.jp2: the answer's body could not be read (error decoding)"
            )),
            "transient: the answer's body could not be read"
        );
        assert_eq!(
            failure_reason(&line(
                "loc_item_error",
                "https://www.loc.gov/item/x/ returned HTTP 503 at once; asked again"
            )),
            "loc_item_error: returned HTTP 503 at once"
        );
        assert_eq!(
            failure_reason(&line(
                "permanent",
                "loc.gov lists no image for sn1/1900-01-01/ed-1/seq-2"
            )),
            "permanent: loc.gov lists no image for"
        );
        let dir = tempfile::tempdir().unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), None);
        f.failures
            .push_back(line("transient", "giving up on https://a/b HTTP 520"));
        f.failures
            .push_back(line("transient", "giving up on https://c/d HTTP 520"));
        f.failures.push_back(line("permanent", "gone"));
        let (reasons, from) = f.failure_reasons(1);
        assert_eq!(
            reasons,
            [("transient: giving up on HTTP 520".to_owned(), 2)]
        );
        assert_eq!(from, 3);
    }

    #[test]
    fn failures_are_known_only_once_their_log_is_read_and_count_by_the_hour() {
        let dir = tempfile::tempdir().unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), None);
        let now = Utc::now();
        f.poll(now);
        assert_eq!(f.failures_read_at, None);
        let hour = now.timestamp().div_euclid(3600) * 3600;
        let at = |t: i64| {
            DateTime::from_timestamp(t, 0)
                .unwrap()
                .format("%Y-%m-%dT%H:%M:%SZ")
                .to_string()
        };
        let lines: String = [hour - 90_000, hour - 86_400, hour - 1, hour + 1]
            .iter()
            .map(|t| {
                format!(
                    "{{\"doc_id\":\"d\",\"kind\":\"transient\",\"error\":\"e\",\"at\":\"{}\"}}\n",
                    at(*t)
                )
            })
            .collect();
        std::fs::write(dir.path().join("failures-full.jsonl"), lines).unwrap();
        f.poll(now);
        assert_eq!(f.failures_read_at, Some(now));
        // The current hour isn't in the full hours; the hour 25 ago is kept
        // only as far as they reach.
        assert_eq!(f.failures_in_hours(hour - 86_400, hour), 2);
        // An index last read two days ago covers none of those hours.
        assert_eq!(f.failures_in_covered_hours(hour - 86_400), None);
        // This line has no download time: it's a page, not a sample of 0 ms.
        std::fs::write(
            dir.path().join("index-full.jsonl"),
            format!(
                "{{\"doc_id\":\"d\",\"fetched_at\":\"{}\",\"bytes\":1}}\n",
                at(hour - 172_800)
            ),
        )
        .unwrap();
        f.poll(now);
        assert_eq!(f.hourly.values().map(|t| t.0).sum::<u64>(), 1);
        assert_eq!(f.download_seconds(hour - 172_800, 48), None);
        assert_eq!(f.failures_in_covered_hours(hour - 86_400), Some(2));
        f.index_read_at = Some(now - Duration::days(2));
        assert_eq!(f.failures_in_covered_hours(hour - 86_400), None);
    }
}
