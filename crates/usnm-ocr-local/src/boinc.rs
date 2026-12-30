//! Reserve BOINC pages using the same lock and native requested-work ledger
//! as enqueue/seed. [`reserve`] writes the ledger rows of an explicitly
//! allocated cohort and sends no Azure queue message. [`adopt`] is for pages
//! that came off the work queues (`usnm-boinc claim`): their ledger rows
//! exist already, so it only checks them and writes nothing.
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use super::{ledger, sync::Lease, LOCK};
use usnm_state::state::{LockHeld, RunBatch, State};
use usnm_store::ObjectStore;

/// How long export and the other holders here wait for another holder of
/// `ocr-sync` before failing ([`Held::take_within`] has its own limit). The hourly `ocr-sync` pass held it for under a minute when the
/// wait was set at two minutes (#1133); on 7 December 2026 most passes held
/// it for one to six minutes, and an export that gave up fell back to one
/// run per batch, which took longer than the pass did (#2387).
const HELD_WAIT_MAX: Duration = Duration::from_secs(900);
/// How often they try again while they wait.
const HELD_WAIT_POLL: Duration = Duration::from_secs(10);

/// Take the `ocr-sync` lease, waiting up to [`HELD_WAIT_MAX`] while another
/// owner holds it. Other errors fail at once.
async fn take_waiting(state: &State, owner: &str) -> anyhow::Result<Lease> {
    take_waiting_for(state, owner, HELD_WAIT_MAX, HELD_WAIT_POLL).await
}

async fn take_waiting_for(
    state: &State,
    owner: &str,
    max: Duration,
    poll: Duration,
) -> anyhow::Result<Lease> {
    let start = tokio::time::Instant::now();
    loop {
        let err = match Lease::take(state, owner).await {
            Ok(lease) => {
                let waited = start.elapsed();
                if !waited.is_zero() {
                    tracing::info!(
                        waited_s = waited.as_secs(),
                        "took the ocr-sync lock after waiting"
                    );
                }
                return Ok(lease);
            }
            Err(e) => e,
        };
        let Some(held) = err.downcast_ref::<LockHeld>() else {
            return Err(err);
        };
        let waited = start.elapsed();
        if waited >= max {
            tracing::warn!(
                holder = %held.holder,
                until = %held.until,
                waited_s = waited.as_secs(),
                "gave up waiting for the ocr-sync lock"
            );
            let waited_s = waited.as_secs();
            return Err(err.context(format!("waited {waited_s} s for the ocr-sync lock")));
        }
        // The holder's lease ends at `until` unless it renews; it usually
        // releases well before. Try again at the poll interval, at `until`
        // if that is sooner, and never past the cap.
        let to_end = (held.until - chrono::Utc::now())
            .to_std()
            .unwrap_or(Duration::ZERO);
        let nap = poll
            .min(to_end)
            .min(max - waited)
            .max(Duration::from_millis(50));
        tracing::info!(
            holder = %held.holder,
            until = %held.until,
            waited_s = waited.as_secs(),
            retry_in_ms = nap.as_millis() as u64,
            "the ocr-sync lock is held; waiting"
        );
        tokio::time::sleep(nap).await;
    }
}

/// Immutable published metadata shared by language routing and reservation.
/// Read before staging scans, then check its version again under the lease.
pub struct Snapshot {
    version: String,
    batches: Vec<RunBatch>,
    pub titles: HashMap<String, Vec<String>>,
}
impl Snapshot {
    /// The curation version of `batch` in the published index, if it is there.
    pub fn batch_version(&self, batch: &str) -> Option<u16> {
        self.batches
            .iter()
            .find(|b| b.batch == batch)
            .map(|b| b.curated.version)
    }

    /// Fails if another index version was published since this one was read.
    pub async fn ensure_current(&self, state: &State) -> anyhow::Result<()> {
        anyhow::ensure!(
            state.current_version().await?.as_deref() == Some(&self.version),
            "published snapshot changed during export; repeat export"
        );
        Ok(())
    }

    /// Which of `pages` (doc ids by batch) are published in the batch named.
    pub(crate) async fn pages_in_batches(
        &self,
        curated: &dyn ObjectStore,
        pages: &HashMap<String, HashSet<String>>,
    ) -> anyhow::Result<HashSet<String>> {
        super::sync::pages_in_batches(curated, &self.version, &self.batches, &self.titles, pages)
            .await
    }

    /// Whether the title lists Japanese, which has its own OCR pipeline.
    pub fn is_japanese(&self, lccn: &str) -> bool {
        self.titles
            .get(lccn)
            .is_some_and(|l| l.iter().any(|l| l == "jpn"))
    }

    pub async fn load(state: &State, reference: &dyn ObjectStore) -> anyhow::Result<Self> {
        let version = state
            .current_version()
            .await?
            .ok_or_else(|| anyhow::anyhow!("no published index version"))?;
        anyhow::ensure!(
            usnm_store::is_safe_segment(&version),
            "invalid published version id"
        );
        let bytes = reference
            .get(&format!("{version}/batches.json"))
            .await?
            .ok_or_else(|| anyhow::anyhow!("published batch list missing"))?;
        let batches = serde_json::from_slice(&bytes)?;
        #[derive(serde::Deserialize)]
        struct Title {
            lccn: String,
            #[serde(default)]
            languages: Vec<String>,
        }
        let bytes = reference
            .get(&format!("{version}/titles.json"))
            .await?
            .ok_or_else(|| anyhow::anyhow!("published title list missing"))?;
        let published: Vec<Title> = serde_json::from_slice(&bytes)?;
        let mut titles = HashMap::new();
        for title in published {
            anyhow::ensure!(
                titles.insert(title.lccn, title.languages).is_none(),
                "duplicate published title"
            );
        }
        Ok(Self {
            version,
            batches,
            titles,
        })
    }
}

/// The most pages one export's cohort may reserve or adopt: one export step's pages of a base
/// batch (usnm-boinc's export selection, 29 Nov 2026).
pub const MAX_COHORT_PAGES: usize = 500;

/// Validate every row before writing a single create-only cohort part. Exact
/// prior reservations are replays, including when publication of that part
/// succeeded but its response (or the local journal update) was lost.
pub async fn reserve(
    state: &State,
    curated: &dyn ObjectStore,
    snapshot: &Snapshot,
    rows: &[ledger::Queued],
    run: &str,
) -> anyhow::Result<()> {
    anyhow::ensure!(
        !rows.is_empty() && rows.len() <= MAX_COHORT_PAGES,
        "reserve 1 to {MAX_COHORT_PAGES} pages"
    );
    let owner = usnm_state::owner_id();
    let lease = take_waiting(state, &owner).await?;
    let result = async {
        snapshot.ensure_current(state).await?;
        let ledger = ledger::load(curated).await?;
        reserve_under(&lease, curated, snapshot, &ledger, rows, run).await
    }
    .await;
    drop(lease);
    let unlock = state.unlock(LOCK, &owner).await;
    result?;
    unlock
}

/// [`reserve`]'s checks and write, under a lease already held and against a
/// ledger read under it.
async fn reserve_under(
    lease: &Lease,
    curated: &dyn ObjectStore,
    snapshot: &Snapshot,
    ledger: &ledger::Ledger,
    rows: &[ledger::Queued],
    run: &str,
) -> anyhow::Result<()> {
    let mut seen = HashSet::new();
    for row in rows {
        anyhow::ensure!(seen.insert(&row.doc_id), "duplicate cohort page");
        anyhow::ensure!(
            snapshot.batch_version(&row.batch) == Some(row.batch_version),
            "selected batch version is not published"
        );
        let key = usnm_core::ids::PageKey::from_doc_id(&row.doc_id)?;
        let langs = snapshot
            .titles
            .get(&key.lccn)
            .ok_or_else(|| anyhow::anyhow!("selected title is not published"))?;
        anyhow::ensure!(
            !langs.iter().any(|l| l == "jpn"),
            "Japanese titles use the existing Japanese OCR pipeline"
        );
    }
    let mut fresh = Vec::new();
    for row in rows {
        if let Some(old) = ledger.queued.get(&row.doc_id) {
            anyhow::ensure!(
                old == row,
                "page has prior OCR work; allocate a fresh pilot cohort"
            );
        } else {
            fresh.push(row.clone());
        }
    }
    if let Some(first) = fresh.first() {
        lease.check()?;
        ledger::write_queued(curated, &fresh, first.queued_at, run).await?;
    }
    Ok(())
}

pub fn next_attempt(
    previous: &ledger::Queued,
    at: chrono::DateTime<chrono::Utc>,
    node: &str,
) -> anyhow::Result<ledger::Queued> {
    anyhow::ensure!(
        previous.attempt > 0
            && node
                .strip_prefix("boinc-")
                .is_some_and(|id| id.len() == 12 && id.bytes().all(|b| b.is_ascii_hexdigit())),
        "invalid previous attempt or retry node"
    );
    let at = chrono::DateTime::from_timestamp_micros(at.timestamp_micros())
        .ok_or_else(|| anyhow::anyhow!("retry time is not representable in the native ledger"))?;
    let mut next = previous.clone();
    next.attempt = previous
        .attempt
        .checked_add(1)
        .filter(|n| *n <= i32::MAX as u32)
        .ok_or_else(|| anyhow::anyhow!("native attempt overflow"))?;
    anyhow::ensure!(
        at > previous.queued_at,
        "retry must follow previous queued row"
    );
    next.queued_at = at;
    next.retry_message_at = Some(at);
    next.retry_run = Some(format!("{node}.{}", at.format("%Y%m%dT%H%M%S%6fZ")));
    if next.plan == "hit-results" && next.request_day.is_none() {
        next.request_day = Some(previous.queued_at.date_naive());
    }
    Ok(next)
}

/// Reserve exactly the next attempt after a permanent terminal outcome.
pub async fn retry<F>(
    state: &State,
    curated: &dyn ObjectStore,
    snapshot: &Snapshot,
    previous: &ledger::Queued,
    next: &ledger::Queued,
    parent_message: &usnm_ocr_contract::message::OcrMessage,
    prepare: F,
) -> anyhow::Result<ledger::Queued>
where
    F: FnOnce(&ledger::Queued) -> anyhow::Result<()>,
{
    let mut tracked = ledger::Tracked::default();
    retry_tracked(
        state,
        curated,
        snapshot,
        previous,
        next,
        parent_message,
        &mut tracked,
        prepare,
    )
    .await
}

/// [`retry`] with a ledger the caller keeps between pages. It is refreshed here, under the lease,
/// so the reservation is checked against every row [`retry`] would see, and only the files
/// written since the caller's last refresh are read.
#[allow(clippy::too_many_arguments)]
pub async fn retry_tracked<F>(
    state: &State,
    curated: &dyn ObjectStore,
    snapshot: &Snapshot,
    previous: &ledger::Queued,
    next: &ledger::Queued,
    parent_message: &usnm_ocr_contract::message::OcrMessage,
    tracked: &mut ledger::Tracked,
    prepare: F,
) -> anyhow::Result<ledger::Queued>
where
    F: FnOnce(&ledger::Queued) -> anyhow::Result<()>,
{
    let node = next
        .retry_run
        .as_deref()
        .and_then(|run| run.split_once('.'))
        .map(|(node, _)| node)
        .ok_or_else(|| anyhow::anyhow!("missing retry output identity"))?;
    anyhow::ensure!(
        next_attempt(previous, next.queued_at, node)? == *next,
        "retry changes more than attempt, time and original request-day attribution"
    );
    let owner = usnm_state::owner_id();
    let lease = take_waiting(state, &owner).await?;
    let result = async {
        anyhow::ensure!(
            state.current_version().await?.as_deref() == Some(&snapshot.version),
            "published snapshot changed during retry"
        );
        anyhow::ensure!(
            snapshot.batch_version(&next.batch) == Some(next.batch_version),
            "retry batch version is not published"
        );
        let key = usnm_core::ids::PageKey::from_doc_id(&next.doc_id)?;
        anyhow::ensure!(
            snapshot.titles.contains_key(&key.lccn) && !snapshot.is_japanese(&key.lccn),
            "retry title is unavailable or uses the Japanese OCR pipeline"
        );
        tracked.refresh(curated).await?;
        let ledger = &tracked.ledger;
        // A marked re-read's older reading is not its settlement (#2122).
        anyhow::ensure!(!ledger.imported_for(previous), "page was already imported");
        if ledger.queued.get(&next.doc_id) == Some(next) {
            anyhow::ensure!(
                ledger.outstanding(&next.doc_id) == Some(next),
                "retry reservation already settled; reconcile"
            );
            lease.check()?;
            return Ok(next.clone());
        }
        anyhow::ensure!(
            ledger.queued.get(&next.doc_id) == Some(previous),
            "previous attempt is no longer the latest ledger row"
        );
        let outcome = ledger
            .outcomes
            .get(&next.doc_id)
            .ok_or_else(|| anyhow::anyhow!("previous attempt has no settled outcome"))?;
        anyhow::ensure!(
            outcome.outcome == ledger::DEAD_LETTERED
                && outcome.cause.as_deref() == Some("permanent")
                && outcome.at >= previous.queued_at
                && outcome.message_sha256.as_deref()
                    == Some(
                        usnm_ocr_contract::boinc::sha256(&serde_json::to_vec(parent_message)?)
                            .as_str()
                    ),
            "only a message-bound settled permanent failure may be retried"
        );
        let next = if next.queued_at <= outcome.at {
            next_attempt(
                previous,
                chrono::Utc::now().max(outcome.at + chrono::Duration::microseconds(1)),
                node,
            )?
        } else {
            next.clone()
        };
        lease.check()?;
        prepare(&next)?;
        lease.check()?;
        let run = format!(
            "boinc-retry-{}",
            usnm_ocr_contract::boinc::sha256(
                next.retry_run.as_deref().unwrap_or_default().as_bytes()
            )
        );
        ledger::write_queued(curated, std::slice::from_ref(&next), next.queued_at, &run).await?;
        Ok(next)
    }
    .await;
    drop(lease);
    let unlock = state.unlock(LOCK, &owner).await;
    let next = result?;
    unlock?;
    Ok(next)
}

#[derive(Clone)]
pub struct SubmissionLease(Arc<Lease>);

impl SubmissionLease {
    pub fn check(&self) -> anyhow::Result<()> {
        self.0.check()
    }
}

/// The native lease and the ledger as it was read under it, for submitting several deliberate
/// retries in a row. Queued rows and imports are written only under this lease, so the ledger
/// stays true for as long as [`SubmissionLease::check`] passes. [`with_held_retries`] only lends
/// it, so it can't be used after the lease is given back.
pub struct HeldRetries {
    lease: SubmissionLease,
    ledger: ledger::Ledger,
}

impl HeldRetries {
    /// Runs `operation`, one retry's external submission, if `expected` is still the exact
    /// outstanding reservation. The lease is checked before and after it.
    pub async fn submit<T, F: std::future::Future<Output = anyhow::Result<T>>>(
        &self,
        expected: &ledger::Queued,
        operation: impl FnOnce(SubmissionLease) -> F,
    ) -> anyhow::Result<T> {
        anyhow::ensure!(
            expected.retry_run.is_some(),
            "not a deliberate retry reservation"
        );
        anyhow::ensure!(
            !self.ledger.imported_for(expected)
                && self.ledger.outstanding(&expected.doc_id) == Some(expected),
            "retry submission no longer owns the exact outstanding reservation"
        );
        self.lease.check()?;
        let output = operation(self.lease.clone()).await?;
        self.lease.check()?;
        Ok(output)
    }
}

/// Take the native lease and read the ledger once, for `operation` to submit any number of
/// deliberate retries with [`HeldRetries::submit`].
pub async fn with_held_retries<T>(
    state: &State,
    curated: &dyn ObjectStore,
    operation: impl AsyncFnOnce(&HeldRetries) -> anyhow::Result<T>,
) -> anyhow::Result<T> {
    let owner = usnm_state::owner_id();
    let lease = SubmissionLease(Arc::new(take_waiting(state, &owner).await?));
    let result = async {
        let ledger = ledger::load(curated).await?;
        operation(&HeldRetries {
            lease: lease.clone(),
            ledger,
        })
        .await
    }
    .await;
    drop(lease);
    let unlocked = state.unlock(LOCK, &owner).await;
    let output = result?;
    unlocked?;
    Ok(output)
}

/// Hold the native lease across a deliberate retry's external submission.
pub async fn with_retry_reservation<T, F: std::future::Future<Output = anyhow::Result<T>>>(
    state: &State,
    curated: &dyn ObjectStore,
    expected: &ledger::Queued,
    operation: impl FnOnce(SubmissionLease) -> F,
) -> anyhow::Result<T> {
    anyhow::ensure!(
        expected.retry_run.is_some(),
        "not a deliberate retry reservation"
    );
    with_held_retries(state, curated, async |held| {
        held.submit(expected, operation).await
    })
    .await
}

/// Check that every page's ledger row is still the outstanding one a queue
/// message carried, and write nothing: the row was written when the message was
/// queued (`ocr-enqueue`, the seeder or the requests step), and the page's
/// result will be imported against it. Returns the doc ids of the pages whose
/// row has since been answered or replaced, or never existed, for the caller to
/// skip or refuse. Every other problem is an error for the whole call.
///
/// It takes no lock. The ledger's files are create-only, so a load during an
/// `ocr-sync` pass reads whole files, and a pass could always answer a row
/// right after this returned. Collecting a job checks for this exact row again,
/// also without the lock, and the import checks under the lock that the page is
/// still outstanding with the same batch and reason.
/// Waiting here for a pass (up to 19 minutes) held the host's hand-off lock,
/// and collection and archiving with it.
///
/// `tracked` is refreshed here. A caller that checks again later passes the same one, and only the
/// files written since are read.
pub async fn adopt(
    state: &State,
    curated: &dyn ObjectStore,
    snapshot: &Snapshot,
    tracked: &mut ledger::Tracked,
    rows: &[ledger::Queued],
) -> anyhow::Result<Vec<String>> {
    anyhow::ensure!(
        !rows.is_empty() && rows.len() <= MAX_COHORT_PAGES,
        "adopt 1 to {MAX_COHORT_PAGES} pages"
    );
    snapshot.ensure_current(state).await?;
    tracked.refresh(curated).await?;
    let mut seen = HashSet::new();
    let mut answered = Vec::new();
    for row in rows {
        anyhow::ensure!(seen.insert(&row.doc_id), "duplicate cohort page");
        anyhow::ensure!(
            snapshot.batch_version(&row.batch) == Some(row.batch_version),
            "selected batch version is not published"
        );
        let key = usnm_core::ids::PageKey::from_doc_id(&row.doc_id)?;
        anyhow::ensure!(
            snapshot.titles.contains_key(&key.lccn),
            "selected title is not published"
        );
        anyhow::ensure!(
            !snapshot.is_japanese(&key.lccn),
            "Japanese titles use the existing Japanese OCR pipeline"
        );
        if tracked.ledger.outstanding(&row.doc_id) != Some(row) {
            answered.push(row.doc_id.clone());
        }
    }
    Ok(answered)
}

/// The `ocr-sync` lock held across a pass. Every producer writes a
/// page's ledger row before it sends the page's message and holds this lock
/// while it does, so a ledger read under it has the row of every message
/// that is already on a queue, and no row changes until it is released.
pub struct Held {
    lease: Lease,
    owner: String,
}

impl Held {
    /// Waits up to [`HELD_WAIT_MAX`] while another owner holds the lock.
    pub async fn take(state: &State) -> anyhow::Result<Self> {
        let owner = usnm_state::owner_id();
        let lease = take_waiting(state, &owner).await?;
        Ok(Self { lease, owner })
    }

    /// Waits up to `max` while another owner holds the lock, and gives `None`
    /// if it is still held then. Any other error fails.
    pub async fn take_within(state: &State, max: Duration) -> anyhow::Result<Option<Self>> {
        let owner = usnm_state::owner_id();
        match take_waiting_for(state, &owner, max, HELD_WAIT_POLL).await {
            Ok(lease) => Ok(Some(Self { lease, owner })),
            Err(e) if e.downcast_ref::<LockHeld>().is_some() => Ok(None),
            Err(e) => Err(e),
        }
    }

    /// Fails if the lock could not be renewed.
    pub fn check(&self) -> anyhow::Result<()> {
        self.lease.check()
    }

    /// [`reserve`] under this lock. `ledger` was read since the lock was taken.
    pub(crate) async fn reserve(
        &self,
        curated: &dyn ObjectStore,
        snapshot: &Snapshot,
        ledger: &ledger::Ledger,
        rows: &[ledger::Queued],
        run: &str,
    ) -> anyhow::Result<()> {
        reserve_under(&self.lease, curated, snapshot, ledger, rows, run).await
    }

    pub async fn release(self, state: &State) -> anyhow::Result<()> {
        let Self { lease, owner } = self;
        drop(lease);
        state.unlock(LOCK, &owner).await
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use usnm_state::docs::MemoryDocs;

    fn state() -> State {
        State::new(Arc::new(MemoryDocs::default()))
    }

    fn rows(n: usize) -> Vec<ledger::Queued> {
        (1..=n)
            .map(|seq| ledger::Queued {
                doc_id: format!("sn00000001_1900-01-01_ed-1_seq-{seq}"),
                batch: "test_batch".into(),
                batch_version: 1,
                reason: "bulk".into(),
                language: "eng".into(),
                plan: "test".into(),
                attempt: 1,
                request_day: None,
                queued_at: chrono::Utc::now(),
                retry_message_at: None,
                retry_run: None,
                column_cut_reread: None,
                message_score: None,
            })
            .collect()
    }

    #[tokio::test]
    async fn a_cohort_of_500_pages_passes_the_cap_and_501_does_not() {
        // 29 Nov: an export step takes up to 500 pages of one base batch, on the manifest
        // path (reserve) and the queue-fed one (adopt) alike. Past the cap, the next check
        // (the published version, which this state lacks) is what refuses.
        let s = state();
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let snapshot = Snapshot {
            version: "v1".into(),
            batches: Vec::new(),
            titles: HashMap::new(),
        };
        for (n, cap) in [(500, false), (501, true), (0, true)] {
            let rows = rows(n);
            let reserved = reserve(&s, curated.as_ref(), &snapshot, &rows, "run")
                .await
                .unwrap_err()
                .to_string();
            let adopted = adopt(
                &s,
                curated.as_ref(),
                &snapshot,
                &mut Default::default(),
                &rows,
            )
            .await
            .unwrap_err()
            .to_string();
            assert_eq!(reserved == "reserve 1 to 500 pages", cap, "{n}: {reserved}");
            assert_eq!(adopted == "adopt 1 to 500 pages", cap, "{n}: {adopted}");
        }
    }

    #[tokio::test]
    async fn adopt_does_not_wait_for_a_pass_and_names_an_answered_page() {
        let s = state();
        s.set_current_version("v1").await.unwrap();
        // The hourly pass has the lock for longer than any test waits.
        s.lock(LOCK, "ocr-sync-run", chrono::Duration::minutes(15))
            .await
            .unwrap();
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let snapshot = Snapshot {
            version: "v1".into(),
            batches: vec![RunBatch {
                batch: "test_batch".into(),
                curated: usnm_state::state::Curated {
                    version: 1,
                    parts: Vec::new(),
                    counts: String::new(),
                    pages: 2,
                    ok_pages: 2,
                    lccns: vec!["sn00000001".into()],
                    source_sha256: String::new(),
                    first: String::new(),
                    last: String::new(),
                },
            }],
            titles: HashMap::from([("sn00000001".into(), vec!["eng".into()])]),
        };
        let at = chrono::DateTime::from_timestamp(1_800_000_000, 0).unwrap();
        let mut rows = rows(2);
        for row in &mut rows {
            row.queued_at = at;
        }
        ledger::write_queued(curated.as_ref(), &rows, at, "seed")
            .await
            .unwrap();
        let adopt = |rows: Vec<ledger::Queued>| {
            let (s, curated, snapshot) = (&s, curated.as_ref(), &snapshot);
            async move {
                let mut tracked = ledger::Tracked::default();
                tokio::time::timeout(
                    Duration::from_secs(5),
                    adopt(s, curated, snapshot, &mut tracked, &rows),
                )
                .await
                .expect("adopt waited for the ocr-sync lock")
            }
        };
        assert!(adopt(rows.clone()).await.unwrap().is_empty());

        // The pass answers page 1 meanwhile: page 2 is still adopted, page 1 is named.
        let later = at + chrono::Duration::minutes(1);
        let imported = ledger::Outcome {
            doc_id: rows[0].doc_id.clone(),
            outcome: ledger::IMPORTED.into(),
            cause: None,
            kind: None,
            source: "part".into(),
            at: later,
            run: "pass".into(),
            message_sha256: None,
        };
        ledger::write_outcomes(curated.as_ref(), &[imported], later, "pass")
            .await
            .unwrap();
        assert!(adopt(rows[1..].to_vec()).await.unwrap().is_empty());
        let answered = rows[0].doc_id.clone();
        assert_eq!(adopt(rows.clone()).await.unwrap(), [answered]);
        // Any other problem still refuses the whole call, an answered page in it or not.
        rows[1].batch_version += 1;
        let refused = adopt(rows).await.unwrap_err().to_string();
        assert!(refused.contains("not published"), "{refused}");

        // The pass still has its lock.
        assert!(Held::take_within(&s, Duration::ZERO)
            .await
            .unwrap()
            .is_none());
    }

    #[tokio::test]
    async fn waits_for_the_holder_to_release() {
        let s = state();
        s.lock(LOCK, "ocr-sync-run", chrono::Duration::minutes(15))
            .await
            .unwrap();
        let releaser = {
            let s = s.clone();
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_millis(300)).await;
                s.unlock(LOCK, "ocr-sync-run").await.unwrap();
            })
        };
        let started = std::time::Instant::now();
        let lease = take_waiting_for(
            &s,
            "export",
            Duration::from_secs(5),
            Duration::from_millis(50),
        )
        .await
        .expect("taken once the holder releases");
        assert!(started.elapsed() >= Duration::from_millis(300));
        lease.check().unwrap();
        releaser.await.unwrap();
        drop(lease);
        s.unlock(LOCK, "export").await.unwrap();
    }

    #[tokio::test]
    async fn gives_up_at_the_cap_with_the_holder_named() {
        let s = state();
        s.lock(LOCK, "ocr-sync-run", chrono::Duration::minutes(15))
            .await
            .unwrap();
        let started = std::time::Instant::now();
        let err = take_waiting_for(
            &s,
            "claim",
            Duration::from_millis(200),
            Duration::from_millis(50),
        )
        .await
        .err()
        .expect("still held at the cap");
        let elapsed = started.elapsed();
        assert!(elapsed >= Duration::from_millis(200), "{elapsed:?}");
        assert!(elapsed < Duration::from_secs(2), "{elapsed:?}");
        let held = err.downcast_ref::<LockHeld>().expect("the held error");
        assert_eq!(held.holder, "ocr-sync-run");
        assert!(format!("{err:#}").contains("is held by `ocr-sync-run`"));
        assert!(err.to_string().starts_with("waited "));
    }

    #[tokio::test]
    async fn take_within_gives_none_while_held_and_the_lock_once_free() {
        let s = state();
        s.lock(LOCK, "ocr-sync-run", chrono::Duration::minutes(15))
            .await
            .unwrap();
        let max = Duration::from_millis(100);
        assert!(Held::take_within(&s, max).await.unwrap().is_none());
        // The holder still has it.
        s.unlock(LOCK, "ocr-sync-run").await.unwrap();
        let held = Held::take_within(&s, max).await.unwrap().expect("free");
        held.check().unwrap();
        assert!(Held::take_within(&s, max).await.unwrap().is_none());
        held.release(&s).await.unwrap();
        assert!(Held::take_within(&s, max).await.unwrap().is_some());
    }

    #[tokio::test]
    async fn an_expired_lease_is_taken_at_once() {
        let s = state();
        s.lock(LOCK, "gone", chrono::Duration::seconds(-1))
            .await
            .unwrap();
        let started = std::time::Instant::now();
        let lease = take_waiting(&s, "export").await.unwrap();
        assert!(started.elapsed() < Duration::from_secs(1));
        drop(lease);
    }

    #[tokio::test]
    async fn its_own_owner_takes_it_at_once() {
        let s = state();
        s.lock(LOCK, "export", chrono::Duration::minutes(15))
            .await
            .unwrap();
        let started = std::time::Instant::now();
        drop(take_waiting(&s, "export").await.unwrap());
        assert!(started.elapsed() < Duration::from_secs(1));
    }
}
