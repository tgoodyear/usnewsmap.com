//! The scan gate: no page goes on `ocr-priority` or `ocr-bulk` unless its
//! scan is held. A page is held when it is on the newest fetched list in
//! `ocr-out/fetched/<manifest version>/` ([`usnm_ocr_contract::fetched`]),
//! the list the scan publisher writes from the scans it has.
//!
//! [`enqueue::send_all`](super::enqueue) is the one place pages are put on
//! those queues, and it asks the gate about each page. A held page is sent
//! as before. A page that isn't held still gets its ledger row, so it counts
//! as outstanding (the window, the daily user cap and the seeder's timeout
//! see it), but no message: it is written to
//! `ocr-local/awaiting/<day>/<run>.jsonl` instead and counted as
//! `skipped.awaiting_scan`. Each `ocr-sync` run then [`release`]s awaiting
//! pages whose scans are now held and whose ledger row is still the one the
//! record was written with. A page that was imported, timed out, or queued
//! again since is dropped, since its row has changed. So is a page the BOINC
//! controller has settled since (its held-pages lists, #1754): a new message
//! for it would be claimed as new work and stop the controller. While those
//! lists can't be read, nothing is released. A seeded page whose row timed
//! out while it waited is left to the seeder (it no longer holds a slot in
//! the bulk window), and a page is sent under its batch's published version,
//! or not at all once the batch is unpublished. A seeded page on the pinned
//! frozen page list ([`crate::frozen`]) is never released, even one parked
//! before the list was pinned: it waits until its row times out, and the
//! seeder never queues it again. While the pinned list can't be verified, no
//! seeded page is released. Pages queued by hand or asked for by readers
//! aren't seeded and aren't bound by the list, as when they are queued. A
//! page a release run writes a new row for but can't send (the deadline, a lost lock, a failed put after
//! it) keeps that row and gets a new awaiting record; the one whose put
//! failed or timed out may have gone out, so it is never sent again here.
//!
//! When the list can't be read the gate fails closed: nothing is sent and
//! every page waits, with an error in the log.

use std::collections::HashSet;
use std::sync::Arc;

use anyhow::Context;
use chrono::{DateTime, NaiveDate, Utc};
use serde::{Deserialize, Serialize};
use tokio::time::Instant;
use usnm_ocr_contract::fetched;
use usnm_ocr_contract::message::{OcrMessage, Reason};
use usnm_state::state::State;
use usnm_store::queue::Queue;
use usnm_store::{ObjectInfo, ObjectStore};

use super::enqueue::{self, QueueReport, SendContext};
use super::frozen::Frozen;
use super::ledger::{self, Ledger, Queued};
use super::seed::Settled;
use super::sync::Lease;
use super::{run_id, ROOT};

/// `QueueReport.skipped`'s key for pages that wait for their scan.
pub const AWAITING_SCAN: &str = "awaiting_scan";
/// The most awaiting pages one `ocr-sync` run releases.
pub const MAX_RELEASE: usize = enqueue::MAX_PAGES;

/// Which pages have their scans held.
#[derive(Debug, Clone)]
pub enum ScanGate {
    /// The newest fetched list, and its path in `ocr-out`.
    Known {
        list: Arc<fetched::List>,
        path: String,
    },
    /// No list could be read (why): nothing is held.
    Unavailable(String),
}

impl ScanGate {
    /// The newest fetched list for `manifest`, or for the published
    /// version when `manifest` is empty. Never fails: a list that can't be
    /// read is logged as an error and makes the gate [`ScanGate::Unavailable`].
    pub async fn load(state: &State, out: Option<&dyn ObjectStore>, manifest: &str) -> Self {
        let gate = async {
            let out = out.context("no ocr-out store given (--out-url, USNM_OCR_OUT_URL)")?;
            let mv = if manifest.is_empty() {
                state
                    .current_version()
                    .await?
                    .context("no published version to read the fetched list for")?
            } else {
                manifest.to_owned()
            };
            let (path, list) = super::seed::newest_fetched(out, &mv).await?;
            Ok::<_, anyhow::Error>(Self::Known {
                list: Arc::new(list),
                path,
            })
        };
        match gate.await {
            Ok(gate) => gate,
            Err(e) => Self::unavailable(format!("{e:#}")),
        }
    }

    /// A gate that holds nothing, logged as an error.
    pub fn unavailable(why: String) -> Self {
        tracing::error!(
            error = %why,
            "scan gate: no fetched list could be read; no page is sent to the OCR queues, \
             all wait under ocr-local/awaiting/ until a list can be read"
        );
        Self::Unavailable(why)
    }

    /// Whether the page's scan is held.
    pub fn held(&self, batch: &str, doc_id: &str) -> bool {
        match self {
            Self::Known { list, .. } => list.contains(batch, doc_id),
            Self::Unavailable(_) => false,
        }
    }

    pub fn is_known(&self) -> bool {
        matches!(self, Self::Known { .. })
    }
}

/// A page whose ledger row was written but whose message waits for its
/// scan: the row's fields and the message it would have had.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Awaiting {
    pub doc_id: String,
    pub batch: String,
    pub batch_version: u16,
    pub reason: String,
    pub language: String,
    pub plan: String,
    pub attempt: u32,
    pub request_day: Option<NaiveDate>,
    /// The ledger row's `queued_at`: the record holds while the page's
    /// outstanding row still has it.
    pub queued_at: DateTime<Utc>,
    pub message: OcrMessage,
    /// Written by the seeder: the page holds a slot in its bulk window only
    /// while its row is in flight, so one that timed out waiting is left to
    /// the seeder's retries. Other pages (`ocr-enqueue`, `ocr-requeue`, hit
    /// requests) aren't bound by the window.
    #[serde(default)]
    pub seeded: bool,
    /// The row's re-read list sha256 (#2122). `ocr-enqueue` never parks a
    /// re-read (it refuses a page whose scan isn't held), so this is kept
    /// only so that no release could send one as an ordinary read.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub column_cut_reread: Option<String>,
}

impl Awaiting {
    pub fn new(q: &Queued, message: &OcrMessage, seeded: bool) -> Self {
        Self {
            doc_id: q.doc_id.clone(),
            batch: q.batch.clone(),
            batch_version: q.batch_version,
            reason: q.reason.clone(),
            language: q.language.clone(),
            plan: q.plan.clone(),
            attempt: q.attempt,
            request_day: q.request_day,
            queued_at: q.queued_at,
            message: message.clone(),
            seeded,
            column_cut_reread: q.column_cut_reread.clone(),
        }
    }

    /// Whether the page still waits: its outstanding row is the one this
    /// record was written with.
    pub fn current(&self, ledger: &Ledger) -> bool {
        ledger
            .outstanding(&self.doc_id)
            .is_some_and(|q| q.queued_at == self.queued_at && q.plan == self.plan)
    }
}

pub fn awaiting_path(at: DateTime<Utc>, run: &str) -> String {
    format!("{ROOT}/awaiting/{}/{run}.jsonl", super::day(at))
}

/// Write awaiting records as one create-only file; `None` for none.
pub async fn write_awaiting(
    curated: &dyn ObjectStore,
    rows: &[Awaiting],
    at: DateTime<Utc>,
    run: &str,
) -> anyhow::Result<Option<String>> {
    if rows.is_empty() {
        return Ok(None);
    }
    let mut body = Vec::new();
    for r in rows {
        serde_json::to_writer(&mut body, r)?;
        body.push(b'\n');
    }
    let path = awaiting_path(at, run);
    if !curated.put_new(&path, body, "application/x-ndjson").await? {
        anyhow::bail!("{path} already exists");
    }
    Ok(Some(path))
}

/// Every awaiting record, by file (path and ETag).
async fn read_awaiting(
    curated: &dyn ObjectStore,
) -> anyhow::Result<Vec<(ObjectInfo, Vec<Awaiting>)>> {
    let mut out = Vec::new();
    for info in curated.list_info(&format!("{ROOT}/awaiting")).await? {
        let Some(body) = curated.get(&info.path).await? else {
            continue;
        };
        let mut rows = Vec::new();
        for line in body.split(|b| *b == b'\n').filter(|l| !l.is_empty()) {
            let row: Awaiting =
                serde_json::from_slice(line).with_context(|| format!("reading {}", info.path))?;
            rows.push(row);
        }
        out.push((info, rows));
    }
    Ok(out)
}

/// What [`release`] did.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReleaseReport {
    /// Pages still waiting for their scans after the run.
    pub awaiting: u64,
    /// Pages sent now that their scans are held.
    pub released: u64,
    /// Records dropped: the page was imported, timed out or queued again.
    pub dropped: u64,
    /// Held pages left for the next run (over [`MAX_RELEASE`] or the deadline).
    pub deferred: u64,
    /// Records dropped because the controller has settled the page: their
    /// rows are recorded `not_sent`.
    #[serde(default)]
    pub settled: u64,
    /// Records kept waiting because the controller's held-pages lists
    /// couldn't be read.
    #[serde(default)]
    pub settled_unknown: u64,
    /// Seeded records whose rows timed out while they waited: they no
    /// longer hold a slot in the bulk window, and the seeder queues them
    /// again (through the gate) if they have retries left.
    #[serde(default)]
    pub expired: u64,
    /// Records whose batch is no longer published: their rows are recorded
    /// `not_sent`.
    #[serde(default)]
    pub unpublished: u64,
    /// Seeded records kept waiting because the page is on the pinned frozen
    /// page list: held-out study pages are never sent.
    #[serde(default)]
    pub frozen: u64,
    /// Seeded records kept waiting because the pinned frozen page list
    /// couldn't be verified.
    #[serde(default)]
    pub frozen_unknown: u64,
}

/// The pinned frozen page list, as this run could read it.
enum FrozenPolicy {
    /// No list is pinned.
    Off,
    Known(Frozen),
    /// The pinned list is missing, doesn't hash to the pin or is malformed.
    Unverified,
}

impl FrozenPolicy {
    async fn load(curated: &dyn ObjectStore, pin: Option<&str>) -> Self {
        let Some(sha) = pin else {
            return Self::Off;
        };
        match Frozen::load(curated, sha).await {
            Ok(f) => Self::Known(f),
            Err(e) => {
                tracing::error!(
                    error = %format!("{e:#}"),
                    "scan gate: the pinned frozen page list can't be verified; seeded pages waiting for their scans stay waiting"
                );
                Self::Unverified
            }
        }
    }
}

/// Send the awaiting pages whose scans are now held, user requests first
/// and then the oldest, at most `max`. Each gets a new ledger row and
/// message time, so the old record no longer matches and is never sent
/// twice; a page confirmed unsent gets a new record for its new row. Pages
/// the controller has settled (read from `handoff`, as the seeder does) are
/// never sent, nor a seeded page whose row timed out while it waited (the
/// seeder's window no longer counts it). Each page is sent under its
/// batch's published version (`published`: batch -> version), as the
/// seeder queues it; a page whose batch is no longer published isn't sent.
/// A seeded page on the pinned frozen list (`frozen`: its SHA-256) stays
/// waiting, and every seeded page does while that list can't be verified.
/// Files whose records are all spent are deleted where the store allows
/// it. `report` holds what was done even when this fails partway.
pub(crate) async fn release(
    curated: &dyn ObjectStore,
    queue: &Arc<dyn Queue>,
    gate: &ScanGate,
    opts: ReleaseOptions<'_>,
    lease: Option<&Lease>,
    deadline: Option<Instant>,
    report: &mut ReleaseReport,
) -> anyhow::Result<()> {
    let ReleaseOptions {
        handoff,
        published,
        frozen,
        max,
    } = opts;
    let files = read_awaiting(curated).await?;
    if files.is_empty() {
        return Ok(());
    }
    let ledger = ledger::load(curated).await?;
    let settled = Settled::load(handoff).await;
    let frozen = FrozenPolicy::load(curated, frozen).await;
    let mut live: Vec<&Awaiting> = Vec::new();
    let mut seen = HashSet::new();
    // Records that still wait after this run: their files are kept.
    let mut remaining: HashSet<(&str, DateTime<Utc>)> = HashSet::new();
    // Rows of pages that won't be sent (settled, unpublished), recorded
    // `not_sent` below.
    let mut not_sent_rows: Vec<(Queued, OcrMessage)> = Vec::new();
    let now = Utc::now();
    for (_, rows) in &files {
        for r in rows {
            let user_imported = r.reason == Reason::User.as_str() && ledger.imported(&r.doc_id);
            if !r.current(&ledger) || user_imported {
                report.dropped += 1;
                continue;
            }
            // The same row can't be in two files (each send writes a new
            // row), but be sure.
            if !seen.insert((r.doc_id.as_str(), r.queued_at)) {
                continue;
            }
            // The controller's work on a settled page is done: a new
            // message would be claimed as new work and stop it (#1754). A
            // column-cut re-read (#2122) is settled only by its own message,
            // not by an older whole-page read of the page.
            let settled_here = if r.column_cut_reread.is_some() {
                let sha = usnm_ocr_contract::boinc::sha256(r.message.encode().as_bytes());
                settled.holds_message(&r.doc_id, &sha)
            } else {
                settled.has(&r.doc_id)
            };
            if settled_here {
                report.settled += 1;
                if let Some(q) = ledger.outstanding(&r.doc_id) {
                    not_sent_rows.push((q.clone(), r.message.clone()));
                }
                continue;
            }
            // A seeded page that timed out waiting left the seeder's
            // window, which may have given its slot to another page: sending
            // it now would overfill the window. The seeder queues it again
            // if it has retries left.
            if r.seeded
                && ledger
                    .outstanding(&r.doc_id)
                    .is_some_and(|q| !super::seed::in_flight(q, &ledger, now))
            {
                report.expired += 1;
                continue;
            }
            // A batch published again since: BOINC takes only the
            // published version's pages, so a stale one isn't sent.
            if !published.contains_key(&r.batch) {
                report.unpublished += 1;
                if let Some(q) = ledger.outstanding(&r.doc_id) {
                    not_sent_rows.push((q.clone(), r.message.clone()));
                }
                continue;
            }
            // Unreadable lists: any page might be settled, so none goes.
            if matches!(settled, Settled::Unreadable) {
                report.settled_unknown += 1;
                remaining.insert((r.doc_id.as_str(), r.queued_at));
                continue;
            }
            // Held-out study pages: the seeder never queues one, and a
            // seeded page parked before the list was pinned isn't sent
            // either. An unverified list might hold any seeded page.
            if r.seeded {
                match &frozen {
                    FrozenPolicy::Off => {}
                    FrozenPolicy::Known(f) if !f.has_doc_id(&r.doc_id) => {}
                    FrozenPolicy::Known(_) => {
                        report.frozen += 1;
                        remaining.insert((r.doc_id.as_str(), r.queued_at));
                        continue;
                    }
                    FrozenPolicy::Unverified => {
                        report.frozen_unknown += 1;
                        remaining.insert((r.doc_id.as_str(), r.queued_at));
                        continue;
                    }
                }
            }
            live.push(r);
        }
    }
    let run = run_id(now);
    if !not_sent_rows.is_empty() {
        if let Some(l) = lease {
            l.check()?;
        }
        // Until these outcomes are stored the pages stay outstanding, and
        // their awaiting records are the only way a later run settles them:
        // a failed write stops here, before any file is deleted.
        enqueue::try_record_not_sent(curated, &format!("{run}-dropped"), &not_sent_rows)
            .await
            .context("recording the awaiting pages that won't be sent")?;
    }
    let user = Reason::User.as_str();
    live.sort_by(|a, b| {
        (a.reason != user, a.queued_at, &a.doc_id).cmp(&(b.reason != user, b.queued_at, &b.doc_id))
    });
    let (held, waiting): (Vec<&Awaiting>, Vec<&Awaiting>) = live
        .into_iter()
        .partition(|r| gate.held(&r.batch, &r.doc_id));
    report.awaiting =
        waiting.len() as u64 + report.settled_unknown + report.frozen + report.frozen_unknown;
    remaining.extend(waiting.iter().map(|r| (r.doc_id.as_str(), r.queued_at)));
    let mut batch = Vec::new();
    let mut from: Vec<&Awaiting> = Vec::new();
    for r in held {
        if batch.len() >= max {
            report.deferred += 1;
            remaining.insert((r.doc_id.as_str(), r.queued_at));
            continue;
        }
        let old_at = DateTime::parse_from_rfc3339(&r.message.queued_at)
            .map(|t| t.with_timezone(&Utc))
            .unwrap_or(now);
        // Keep the message's UTC day (a hit request's day); a day with no
        // time left waits for the seeder's timeout.
        let Ok(at) = ledger.next_message_time(&r.doc_id, old_at) else {
            report.deferred += 1;
            remaining.insert((r.doc_id.as_str(), r.queued_at));
            continue;
        };
        let msg = OcrMessage {
            queued_at: at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
            ..r.message.clone()
        };
        if msg.validate().is_err() {
            report.dropped += 1;
            continue;
        }
        batch.push((
            Queued {
                doc_id: r.doc_id.clone(),
                batch: r.batch.clone(),
                // Checked above: the batch is published.
                batch_version: published[&r.batch],
                reason: r.reason.clone(),
                language: r.language.clone(),
                plan: r.plan.clone(),
                attempt: r.attempt,
                request_day: r.request_day,
                queued_at: ledger.next_event_time(&r.doc_id, now)?,
                retry_message_at: Some(at),
                retry_run: None,
                column_cut_reread: r.column_cut_reread.clone(),
                message_score: msg.score,
            },
            msg,
        ));
        from.push(r);
    }
    let mut result = Ok(());
    if !batch.is_empty() {
        let n = batch.len() as u64;
        // A seeded page's new record, if it can't be sent, stays seeded.
        let seeded: HashSet<&str> = from
            .iter()
            .filter(|r| r.seeded)
            .map(|r| r.doc_id.as_str())
            .collect();
        let seeded = |doc_id: &str| seeded.contains(doc_id);
        let mut sent = QueueReport::default();
        result = enqueue::send_all(
            curated,
            queue,
            SendContext {
                lease,
                run: &run,
                now,
                private_pages: true,
                deadline,
                gate,
                unsent_wait: true,
                seeded: &seeded,
            },
            batch,
            &mut sent,
        )
        .await;
        report.released = sent.queued as u64;
        report.deferred += n - report.released;
        // Messages go out in order: the ones after the last sent weren't.
        // Where send_all wrote their new rows, it gave the confirmed-unsent
        // ones new records and these old ones no longer match; where it
        // stopped before writing, these still match and must be kept.
        for r in &from[sent.queued..] {
            remaining.insert((r.doc_id.as_str(), r.queued_at));
        }
    }
    result.context("releasing pages whose scans are now held")?;
    // A file is spent when none of its records still wait.
    let spent = files.iter().filter(|(_, rows)| {
        !rows
            .iter()
            .any(|r| remaining.contains(&(r.doc_id.as_str(), r.queued_at)))
    });
    for (info, _) in spent {
        if let Some(l) = lease {
            l.check()?;
        }
        // A store that can't delete keeps the file; the next run drops its
        // records again.
        if let Err(e) = curated.delete_if_match(&info.path, &info.etag).await {
            tracing::debug!(path = info.path, error = %e, "scan gate: spent awaiting file kept");
        }
    }
    tracing::info!(
        released = report.released,
        awaiting = report.awaiting,
        expired = report.expired,
        unpublished = report.unpublished,
        frozen = report.frozen,
        frozen_unknown = report.frozen_unknown,
        dropped = report.dropped,
        deferred = report.deferred,
        "scan gate: awaiting pages checked"
    );
    Ok(())
}

/// What [`release`] reads besides the awaiting records and the ledger, and
/// how many pages it may send.
#[derive(Clone, Copy)]
pub(crate) struct ReleaseOptions<'a> {
    /// The controller's held-pages lists (`boinc-handoff`), if given.
    pub handoff: Option<&'a dyn ObjectStore>,
    /// The published version's batches: batch -> version.
    pub published: &'a std::collections::HashMap<String, u16>,
    /// The SHA-256 of the pinned frozen page list ([`crate::frozen`]), if
    /// one is pinned: seeded pages on it are never sent.
    pub frozen: Option<&'a str>,
    /// The most pages to send ([`MAX_RELEASE`]).
    pub max: usize,
}

#[cfg(test)]
impl ScanGate {
    /// A gate holding these (batch, doc_id) pages, as a published list would.
    pub(crate) fn for_pages<'a>(pages: impl IntoIterator<Item = (&'a str, &'a str)>) -> Self {
        let set = pages
            .into_iter()
            .map(|(batch, doc_id)| fetched::Fetched {
                batch: batch.into(),
                doc_id: doc_id.into(),
            })
            .collect();
        let bytes = fetched::encode("v1", &set).expect("encode a test list");
        let list = fetched::decode(bytes::Bytes::from(bytes)).expect("decode a test list");
        Self::Known {
            list: Arc::new(list),
            path: "fetched/v1/test.parquet".into(),
        }
    }
}
