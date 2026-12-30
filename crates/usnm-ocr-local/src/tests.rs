//! `ocr-sync`, `ocr-enqueue` and `ocr-requeue` against a local exchange:
//! directories for `ocr-out`, `ocr-quarantine`, the curated and reference
//! stores, a directory queue, and in-memory pipeline state.

use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use chrono::{DateTime, NaiveDate, Utc};
use usnm_core::ids::PageKey;
use usnm_ocr_contract::message::{Cause, DeadLetter, OcrMessage, Reason};
use usnm_overlay::OverlayRow;
use usnm_state::docs::MemoryDocs;
use usnm_state::state::{Curated, RunBatch, State};
use usnm_store::queue::Received;
use usnm_store::queue::{LocalQueue, Queue, BULK, DEADLETTER, PRIORITY};
use usnm_store::ObjectStore;

use super::checks::{self, Reject};
use super::enqueue::{self, EnqueueOptions, RequeueOptions};
use super::ledger::{self, Queued};
use super::quarantine::{self, Record};
use super::sync::{self, ImportRecord, Options, Status, Stores};
use super::{pages, report, ROOT, STATUS_PATH};
use usnm_overlay::curated::{CuratedRow, PartWriter};

const LCCN: &str = "sn83045462";
const JA_LCCN: &str = "sn00000001";
const BATCH: &str = "nbu_gage";
const NODE: &str = "node1";

const GERMAN: &str = "Der Stadtrath hat am Dienstag beschlossen, dass die neue Schule auf dem Grundstück \
    gebaut werden soll, welches die Behörde im vorigen Jahre gekauft hat. Es ist noch nicht bekannt, wann \
    die Arbeiten beginnen werden, aber man hofft, dass es bald sein wird und dass die Kinder im nächsten \
    Jahre in das neue Haus ziehen können. ";

const ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#">
  <Description><MeasurementUnit>pixel</MeasurementUnit></Description>
  <Layout><Page ID="p1" WIDTH="5000" HEIGHT="7000"><PrintSpace>
    <TextBlock ID="b1"><TextLine ID="l1"><String CONTENT="Der"/></TextLine></TextBlock>
  </PrintSpace></Page></Layout>
</alto>
"#;

fn day() -> NaiveDate {
    NaiveDate::from_ymd_opt(1890, 5, 3).unwrap()
}

fn key(seq: u16) -> PageKey {
    PageKey::new(LCCN, day(), 1, seq).unwrap()
}

/// LoC's text, badly read: the German head words one letter off.
fn damaged() -> String {
    GERMAN
        .replace("die ", "dic ")
        .replace("der ", "dcr ")
        .replace("und ", "nnd ")
        .replace("das ", "bas ")
        .replace("dass ", "baß ")
        .repeat(4)
}

struct Fx {
    _dir: tempfile::TempDir,
    state: State,
    stores: Stores,
    out: Arc<dyn ObjectStore>,
    requests: Arc<dyn ObjectStore>,
    queue: Arc<dyn Queue>,
}

#[derive(Debug)]
struct FailFirstQueue {
    inner: Arc<dyn Queue>,
    failed: std::sync::atomic::AtomicBool,
}

#[derive(Debug)]
struct FailSecondQueue {
    inner: Arc<dyn Queue>,
    attempts: std::sync::atomic::AtomicUsize,
}

#[async_trait]
impl Queue for FailSecondQueue {
    async fn receive(&self, queue: &str, visibility: Duration) -> anyhow::Result<Option<Received>> {
        self.inner.receive(queue, visibility).await
    }

    async fn delete(&self, msg: &Received) -> anyhow::Result<()> {
        self.inner.delete(msg).await
    }

    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        if self
            .attempts
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
            == 1
        {
            anyhow::bail!("injected second-send failure");
        }
        self.inner.send(queue, text).await
    }

    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        self.inner.approximate_count(queue).await
    }
}

#[derive(Debug)]
struct FailWriteStore {
    inner: Arc<dyn ObjectStore>,
    path: &'static str,
    empty_only: bool,
    failed: std::sync::atomic::AtomicBool,
}

impl FailWriteStore {
    fn check(&self, path: &str, body: &[u8]) -> Result<(), usnm_store::StoreError> {
        if path == self.path
            && (!self.empty_only || body.is_empty())
            && !self.failed.swap(true, std::sync::atomic::Ordering::SeqCst)
        {
            return Err(usnm_store::StoreError::Io(
                "injected completion failure".into(),
            ));
        }
        Ok(())
    }
}

#[async_trait]
impl ObjectStore for FailWriteStore {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get(path).await
    }

    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.check(path, &body)?;
        self.inner.put_new(path, body, kind).await
    }

    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.check(path, &body)?;
        self.inner.put(path, body, kind).await
    }

    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }

    async fn list_info(
        &self,
        prefix: &str,
    ) -> Result<Vec<usnm_store::ObjectInfo>, usnm_store::StoreError> {
        self.inner.list_info(prefix).await
    }

    async fn get_if_match(
        &self,
        path: &str,
        etag: &str,
        max: u64,
    ) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get_if_match(path, etag, max).await
    }
}

#[derive(Debug)]
struct StallAfterFirstQueue {
    inner: Arc<dyn Queue>,
    sent: std::sync::atomic::AtomicBool,
}

#[async_trait]
impl Queue for StallAfterFirstQueue {
    async fn receive(&self, queue: &str, visibility: Duration) -> anyhow::Result<Option<Received>> {
        self.inner.receive(queue, visibility).await
    }

    async fn delete(&self, msg: &Received) -> anyhow::Result<()> {
        self.inner.delete(msg).await
    }

    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        if self.sent.swap(true, std::sync::atomic::Ordering::SeqCst) {
            std::future::pending::<()>().await;
        }
        self.inner.send(queue, text).await
    }

    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        self.inner.approximate_count(queue).await
    }
}

#[async_trait]
impl Queue for FailFirstQueue {
    async fn receive(&self, queue: &str, visibility: Duration) -> anyhow::Result<Option<Received>> {
        self.inner.receive(queue, visibility).await
    }

    async fn delete(&self, msg: &Received) -> anyhow::Result<()> {
        self.inner.delete(msg).await
    }

    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        if !self.failed.swap(true, std::sync::atomic::Ordering::SeqCst) {
            anyhow::bail!("injected first-send failure");
        }
        self.inner.send(queue, text).await
    }

    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        self.inner.approximate_count(queue).await
    }
}

fn open(dir: &std::path::Path, sub: &str) -> Arc<dyn ObjectStore> {
    usnm_store::open(dir.join(sub).to_str().unwrap()).unwrap()
}

/// Version `v1` with `nbu_gage` (a German title, 9 pages of damaged LoC
/// text) and `dlc_japan` (a Japanese title); `with_tables` runs the damage
/// pass so LoC's scores come from Step 6's tables.
async fn fixture(with_tables: bool) -> Fx {
    fixture_with_batch(with_tables, BATCH).await
}

async fn fixture_with_batch(with_tables: bool, batch: &str) -> Fx {
    fixture_with(with_tables, batch, &["ger"]).await
}

/// `languages`: those of the title LCCN.
async fn fixture_with(with_tables: bool, batch: &str, languages: &[&str]) -> Fx {
    let dir = tempfile::tempdir().unwrap();
    let curated = open(dir.path(), "curated");
    let reference = open(dir.path(), "reference");
    let out = open(dir.path(), "out");
    let quarantine = open(dir.path(), "quarantine");
    let requests = open(dir.path(), "requests");
    let queue: Arc<dyn Queue> = Arc::new(LocalQueue::new(dir.path().join("queue")));
    let at = DateTime::from_timestamp(1_790_000_000, 0).unwrap();
    // Every page's scan is held (the scan gate), unless a test publishes a
    // newer list.
    let held = [(batch, LCCN), ("dlc_japan", JA_LCCN)]
        .into_iter()
        .flat_map(|(batch, lccn)| {
            (1..=9).map(move |seq| usnm_ocr_contract::fetched::Fetched {
                batch: batch.into(),
                doc_id: PageKey::new(lccn, day(), 1, seq).unwrap().doc_id(),
            })
        })
        .collect();
    out.put_new(
        &usnm_ocr_contract::fetched::path("v1", "node0", "20261001T000000Z"),
        usnm_ocr_contract::fetched::encode("v1", &held).unwrap(),
        "x",
    )
    .await
    .unwrap();
    let mut batches = Vec::new();
    for (batch, lccn) in [(batch, LCCN), ("dlc_japan", JA_LCCN)] {
        let mut w = PartWriter::new();
        for seq in 1..=9 {
            let k = PageKey::new(lccn, day(), 1, seq).unwrap();
            assert!(w
                .push(CuratedRow::from_ocr(k, &damaged(), batch, 1, "loc", at))
                .unwrap()
                .is_none());
        }
        let part = if batch.len() + "_ver01".len() <= 128 {
            format!("pages/{batch}_ver01/part-0.parquet")
        } else {
            format!("pages/{batch}/ver01/part-0.parquet")
        };
        curated
            .put_new(&part, w.finish_part().unwrap().unwrap(), "x")
            .await
            .unwrap();
        batches.push(RunBatch {
            batch: batch.into(),
            curated: Curated {
                version: 1,
                parts: vec![part],
                counts: String::new(),
                pages: 9,
                ok_pages: 9,
                lccns: vec![lccn.into()],
                source_sha256: String::new(),
                first: String::new(),
                last: String::new(),
            },
        });
    }
    reference
        .put_new(
            "v1/batches.json",
            serde_json::to_vec(&batches).unwrap(),
            "x",
        )
        .await
        .unwrap();
    reference
        .put_new(
            "v1/titles.json",
            serde_json::to_vec(&serde_json::json!([
                {"lccn": LCCN, "languages": languages},
                {"lccn": JA_LCCN, "languages": ["jpn", "eng"]},
            ]))
            .unwrap(),
            "x",
        )
        .await
        .unwrap();
    if with_tables {
        crate::ocr_damage::full_pass(
            Arc::clone(&curated),
            reference.as_ref(),
            &crate::ocr_damage::Options {
                index_version: "v1".into(),
                parallel: 1,
                ..Default::default()
            },
        )
        .await
        .unwrap();
    }
    let state = State::new(Arc::new(MemoryDocs::default()));
    state.set_current_version("v1").await.unwrap();
    Fx {
        _dir: dir,
        state,
        stores: Stores {
            curated,
            reference,
            out: Arc::clone(&out),
            quarantine,
            requests: Some(Arc::clone(&requests)),
            queue: Arc::clone(&queue),
            handoff: None,
        },
        out,
        requests,
        queue,
    }
}

fn queued(doc_id: &str, batch: &str, reason: &str) -> Queued {
    Queued {
        doc_id: doc_id.into(),
        batch: batch.into(),
        batch_version: 1,
        reason: reason.into(),
        language: "deu".into(),
        plan: "test".into(),
        attempt: 1,
        request_day: None,
        retry_message_at: None,
        retry_run: None,
        column_cut_reread: None,
        message_score: None,
        queued_at: Utc::now() - chrono::Duration::hours(1),
    }
}

#[test]
fn a_ledger_for_one_page_answers_outstanding_as_the_whole_ledger_does() {
    let outcome =
        |doc_id: &str, outcome: &str, cause: Option<&str>, at: DateTime<Utc>| ledger::Outcome {
            doc_id: doc_id.into(),
            outcome: outcome.into(),
            cause: cause.map(str::to_owned),
            kind: None,
            source: "m".into(),
            at,
            run: "r".into(),
            message_sha256: None,
        };
    let mut whole = ledger::Ledger::default();
    let now = Utc::now();
    for doc_id in ["asked", "imported", "asked-again", "unroutable"] {
        whole.add_queued(queued(doc_id, BATCH, "ocr_bad"));
    }
    whole.add_outcome(outcome("imported", ledger::IMPORTED, None, now));
    // An outcome older than the page's latest row leaves the row outstanding.
    whole.add_outcome(outcome(
        "asked-again",
        ledger::IMPORTED,
        None,
        now - chrono::Duration::hours(2),
    ));
    whole.add_outcome(outcome(
        "unroutable",
        ledger::DEAD_LETTERED,
        Some(ledger::UNROUTABLE),
        now,
    ));
    whole.add_outcome(outcome("never-asked", ledger::IMPORTED, None, now));
    for doc_id in [
        "asked",
        "imported",
        "asked-again",
        "unroutable",
        "never-asked",
        "unknown",
    ] {
        let page = whole.for_page(doc_id);
        assert_eq!(
            page.outstanding(doc_id),
            whole.outstanding(doc_id),
            "{doc_id}"
        );
        assert!(
            page.queued.len() <= 1 && page.outcomes.len() <= 1,
            "{doc_id}"
        );
    }
    assert!(whole.for_page("asked").outstanding("asked").is_some());
    assert!(whole.for_page("imported").outstanding("imported").is_none());
    assert!(whole.for_page("asked").outstanding("imported").is_none());
    // Whether the page was ever imported goes with it, whatever its latest outcome is.
    for (doc_id, imported) in [("imported", true), ("asked-again", true), ("asked", false)] {
        assert_eq!(
            whole.for_page(doc_id).imported(doc_id),
            imported,
            "{doc_id}"
        );
        assert_eq!(whole.imported(doc_id), imported, "{doc_id}");
    }
}

/// A ledger kept up to date by reading only its new files answers as a fresh load does: a page
/// dead-lettered and queued again after the first read shows its new reservation, and no file
/// is read twice.
#[tokio::test]
async fn a_refreshed_ledger_reads_only_new_files_and_answers_as_a_fresh_load() {
    let dir = tempfile::tempdir().unwrap();
    let curated = Counting {
        inner: open(dir.path(), "curated"),
        gets: std::sync::Mutex::new(Vec::new()),
    };
    // The ledger keeps microseconds.
    let t0 = DateTime::from_timestamp_micros(
        (Utc::now() - chrono::Duration::hours(1)).timestamp_micros(),
    )
    .unwrap();
    let at = |minutes: i64| t0 + chrono::Duration::minutes(minutes);
    let row = |doc_id: &str, attempt: u32, queued_at: DateTime<Utc>| Queued {
        attempt,
        queued_at,
        ..queued(doc_id, BATCH, "ocr_bad")
    };
    let first = [row("requeued", 1, t0), row("untouched", 1, t0)];
    ledger::write_queued(&curated, &first, t0, "first")
        .await
        .unwrap();
    let mut tracked = ledger::Tracked::default();
    assert_eq!(tracked.refresh_cached(&curated, None).await.unwrap(), 1);
    assert_eq!(tracked.ledger.outstanding("requeued"), Some(&first[0]));
    // Nothing new: the files are listed and none is read.
    assert_eq!(tracked.refresh_cached(&curated, None).await.unwrap(), 0);
    assert_eq!(curated.gets.lock().unwrap().len(), 1);
    // The page fails and `ocr-requeue` queues it again: the same batch and reason, no retry
    // run, a later time and the next attempt.
    let dead = ledger::Outcome {
        doc_id: "requeued".into(),
        outcome: ledger::DEAD_LETTERED.into(),
        cause: Some("permanent".into()),
        kind: None,
        source: "message-1".into(),
        at: at(1),
        run: "drain".into(),
        message_sha256: None,
    };
    ledger::write_outcomes(&curated, std::slice::from_ref(&dead), at(1), "drain")
        .await
        .unwrap();
    assert_eq!(tracked.refresh_cached(&curated, None).await.unwrap(), 1);
    assert_eq!(tracked.ledger.outstanding("requeued"), None);
    let again = row("requeued", 2, at(2));
    ledger::write_queued(&curated, std::slice::from_ref(&again), at(2), "requeue")
        .await
        .unwrap();
    assert_eq!(tracked.refresh_cached(&curated, None).await.unwrap(), 1);
    assert_eq!(tracked.ledger.outstanding("requeued"), Some(&again));
    assert_ne!(tracked.ledger.outstanding("requeued"), Some(&first[0]));
    assert_eq!(tracked.ledger.outstanding("untouched"), Some(&first[1]));
    // Each of the three files was read once, and a fresh load agrees on everything.
    let gets = curated.gets.lock().unwrap().clone();
    assert_eq!(gets.len(), 3, "{gets:?}");
    assert_eq!(
        gets.iter().collect::<std::collections::HashSet<_>>().len(),
        3
    );
    let fresh = ledger::load_cached(&curated, None).await.unwrap();
    assert_eq!(fresh.queued, tracked.ledger.queued);
    assert_eq!(fresh.outcomes, tracked.ledger.outcomes);
    assert_eq!(fresh.attempts, tracked.ledger.attempts);
    assert_eq!(fresh.imported_pages, tracked.ledger.imported_pages);
}

/// Two tasks sharing one ledger list and read without holding it, so both may read a file
/// written while they ran: it is merged by the first and skipped by the second.
#[tokio::test]
async fn a_file_read_by_two_refreshes_is_merged_once() {
    let dir = tempfile::tempdir().unwrap();
    let curated = open(dir.path(), "curated");
    let curated = curated.as_ref();
    let t0 = DateTime::from_timestamp_micros(Utc::now().timestamp_micros()).unwrap();
    let first = Queued {
        queued_at: t0,
        ..queued("page", BATCH, "ocr_bad")
    };
    ledger::write_queued(curated, std::slice::from_ref(&first), t0, "first")
        .await
        .unwrap();
    let mut tracked = ledger::Tracked::default();
    // Both list before either merges: each finds the file new and reads it.
    let a = tracked.unseen(ledger::list_files(curated).await.unwrap());
    let b = tracked.unseen(ledger::list_files(curated).await.unwrap());
    assert_eq!((a.len(), b.len()), (1, 1));
    let a = ledger::read_file(curated, a[0].clone(), None)
        .await
        .unwrap();
    let b = ledger::read_file(curated, b[0].clone(), None)
        .await
        .unwrap();
    assert!(tracked.merge(a));
    assert!(!tracked.merge(b));
    assert_eq!(tracked.ledger.outstanding("page"), Some(&first));
    assert!(tracked
        .unseen(ledger::list_files(curated).await.unwrap())
        .is_empty());
    let fresh = ledger::load_cached(curated, None).await.unwrap();
    assert_eq!(fresh.queued, tracked.ledger.queued);
    assert_eq!(fresh.attempts, tracked.ledger.attempts);
}

/// A store that records what was read from it.
#[derive(Debug)]
struct Counting {
    inner: Arc<dyn ObjectStore>,
    gets: std::sync::Mutex<Vec<String>>,
}
#[async_trait]
impl ObjectStore for Counting {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.gets.lock().unwrap().push(path.to_owned());
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.inner.put_new(path, body, content_type).await
    }
    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.inner.put(path, body, content_type).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

impl Fx {
    /// The scan gate as `ocr-sync` reads it: the newest fetched list in `out`.
    async fn gate(&self) -> super::scan_gate::ScanGate {
        super::scan_gate::ScanGate::load(&self.state, Some(self.stores.out.as_ref()), "").await
    }

    async fn ask(&self, rows: &[Queued]) {
        ledger::write_queued(
            self.stores.curated.as_ref(),
            rows,
            Utc::now(),
            &super::run_id(Utc::now()),
        )
        .await
        .unwrap();
    }

    /// What a worker writes for a page: its ALTO, then its part.
    async fn node_writes(&self, row: &OverlayRow, alto: &str, stamp: &str) -> (String, String) {
        let k = &row.key;
        let alto_path = format!("alto/{}.{NODE}.{stamp}.xml", k.doc_id());
        let part_path = format!(
            "pages/{}_{}_ed-{}.{NODE}.{stamp}.parquet",
            k.lccn,
            k.date.format("%Y-%m-%d"),
            k.edition
        );
        assert!(self
            .out
            .put_new(&alto_path, alto.as_bytes().to_vec(), "x")
            .await
            .unwrap());
        assert!(self
            .out
            .put_new(
                &part_path,
                usnm_overlay::write_part(std::slice::from_ref(row)).unwrap(),
                "x"
            )
            .await
            .unwrap());
        (alto_path, part_path)
    }

    async fn sync(&self) -> Status {
        sync::run(&self.state, "test", &self.stores, &Options::default())
            .await
            .unwrap()
    }

    async fn out_paths(&self) -> Vec<String> {
        let mut v = self.out.list("pages").await.unwrap();
        v.extend(self.out.list("alto").await.unwrap());
        v
    }

    async fn records(&self) -> Vec<Record> {
        let mut out = Vec::new();
        for p in self.stores.quarantine.list(quarantine::TOP).await.unwrap() {
            if p.ends_with(".reason.json") {
                let b = self.stores.quarantine.get(&p).await.unwrap().unwrap();
                out.push(serde_json::from_slice(&b).unwrap());
            }
        }
        out
    }
}

fn row(seq: u16, text: &str) -> OverlayRow {
    OverlayRow {
        key: key(seq),
        batch: BATCH.into(),
        ocr_source: "usnm-tesseract".into(),
        ocr_engine: "tesseract-5.5.1/deu_latf+deu".into(),
        loc_text: "bulk".into(),
        text: text.into(),
        image_url: "https://tile.loc.gov/image-services/iiif/service:ndnp:nbu:batch_nbu_gage_ver01:data:sn83045462:0001".into(),
        ocred_at: Utc::now(),
    }
}

fn stamp(n: u32) -> String {
    format!("20261011T120000{n:06}Z")
}

#[tokio::test]
async fn imports_a_page_it_asked_for() {
    for with_tables in [true, false] {
        let fx = fixture(with_tables).await;
        let doc = key(3).doc_id();
        fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
        let text = GERMAN.repeat(4);
        let (alto_src, part_src) = fx.node_writes(&row(3, &text), ALTO, &stamp(1)).await;

        let status = fx.sync().await;
        assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
        assert!(status.last_run.rejected.is_empty());
        assert!(fx.out_paths().await.is_empty(), "ocr-out emptied");

        let c = &fx.stores.curated;
        let alto = c
            .get(&format!("{ROOT}/alto/{doc}.{NODE}.{}.xml", stamp(1)))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(alto, ALTO.as_bytes());
        let parts = c.list(&format!("{ROOT}/pages/{LCCN}")).await.unwrap();
        assert_eq!(parts.len(), 1);
        let bytes = bytes::Bytes::from(c.get(&parts[0]).await.unwrap().unwrap());
        let stored = pages::read_scores(bytes.clone()).unwrap();
        assert_eq!(stored.len(), 1);
        let s = &stored[0];
        assert_eq!(s.doc_id, doc);
        assert_eq!(s.ocr_reason, "bulk");
        assert_eq!(s.ours.lang.as_deref(), Some("ger"));
        assert_eq!(s.loc.lang.as_deref(), Some("ger"));
        let (ours, loc) = (s.ours.damage_rate.unwrap(), s.loc.damage_rate.unwrap());
        assert!(ours < loc, "ours {ours} < LoC's {loc}");
        // The overlay columns read back as a part; ocred_at is the server's.
        let overlay = usnm_overlay::read_part(bytes).unwrap();
        assert_eq!(overlay[0].text.as_deref(), Some(text.as_str()));
        assert_eq!(overlay[0].loc_text, "bulk");

        let records = c.list(&format!("{ROOT}/import")).await.unwrap();
        assert_eq!(records.len(), 1);
        let rec: ImportRecord =
            serde_json::from_slice(&c.get(&records[0]).await.unwrap().unwrap()).unwrap();
        let mut srcs: Vec<&str> = rec.sources.iter().map(|s| s.path.as_str()).collect();
        srcs.sort();
        assert_eq!(srcs, [alto_src.as_str(), part_src.as_str()]);
        let l = ledger::load(c.as_ref()).await.unwrap();
        assert!(l.imported(&doc) && l.outstanding(&doc).is_none());

        let st: Status =
            serde_json::from_slice(&fx.stores.reference.get(STATUS_PATH).await.unwrap().unwrap())
                .unwrap();
        assert_eq!(
            (st.totals.imported, st.parts_left, st.outstanding),
            (1, 0, 0)
        );

        // The same page again is no longer asked for.
        fx.node_writes(&row(3, &text), ALTO, &stamp(2)).await;
        let again = fx.sync().await;
        assert_eq!(again.last_run.imported, 0);
        assert_eq!(again.last_run.rejected.get("not_requested"), Some(&1));
        assert_eq!(again.totals.imported, 1);
    }
}

#[tokio::test]
async fn loc_reuse_fixture_preserves_baseline_conflicts_missing_coverage_and_rollback() {
    let fx = fixture(false).await;
    let curated = fx.stores.curated.as_ref();
    let baseline_path = format!("pages/{BATCH}_ver01/part-0.parquet");
    let baseline = curated.get(&baseline_path).await.unwrap().unwrap();
    let doc = key(3).doc_id();
    let missing = key(4).doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk"), queued(&missing, BATCH, "bulk")])
        .await;
    let text = GERMAN.repeat(4);
    let (alto_source, part_source) = fx.node_writes(&row(3, &text), ALTO, &stamp(1)).await;
    let source_alto_bytes = fx.out.get(&alto_source).await.unwrap().unwrap();
    let source_part_bytes = fx.out.get(&part_source).await.unwrap().unwrap();
    assert_eq!(fx.sync().await.last_run.imported, 1);
    let parts = curated.list(&format!("{ROOT}/pages")).await.unwrap();
    let records = curated.list(&format!("{ROOT}/import")).await.unwrap();
    let imported_bytes = curated.get(&parts[0]).await.unwrap().unwrap();
    let record_bytes = curated.get(&records[0]).await.unwrap().unwrap();
    let record: ImportRecord = serde_json::from_slice(&record_bytes).unwrap();
    let listing = super::replace::Listing::list(curated).await.unwrap();
    let loaded = listing
        .load(curated, [LCCN].into_iter(), &[])
        .await
        .unwrap();
    assert_eq!(loaded.pages[&doc].text, text.trim_end());
    assert!(!loaded.pages.contains_key(&missing));
    assert!(ledger::load(curated)
        .await
        .unwrap()
        .outstanding(&missing)
        .is_some());

    for (path, body) in [
        (&alto_source, source_alto_bytes),
        (&part_source, source_part_bytes),
    ] {
        assert!(fx.out.put_new(path, body, "x").await.unwrap());
    }
    let replay = fx.sync().await;
    assert_eq!(replay.last_run.imported, 0);
    assert_eq!(replay.last_run.rejected.get("not_requested"), Some(&1));
    assert_eq!(curated.list(&format!("{ROOT}/pages")).await.unwrap(), parts);
    assert_eq!(
        curated.get(&parts[0]).await.unwrap().unwrap(),
        imported_bytes
    );
    assert_eq!(
        curated.get(&records[0]).await.unwrap().unwrap(),
        record_bytes
    );
    let mut successful_imports = Vec::new();
    let mut quarantine_imports = 0;
    for path in curated.list(&format!("{ROOT}/import")).await.unwrap() {
        let receipt: ImportRecord =
            serde_json::from_slice(&curated.get(&path).await.unwrap().unwrap()).unwrap();
        if receipt
            .sources
            .iter()
            .any(|source| source.outcome == "imported")
        {
            successful_imports.push(path);
        } else {
            assert!(receipt.pages.is_empty());
            assert!(receipt
                .sources
                .iter()
                .all(|source| source.outcome == "quarantined"));
            quarantine_imports += 1;
        }
    }
    assert_eq!(successful_imports, records);
    assert_eq!(quarantine_imports, 1);
    let replayed = super::replace::Listing::list(curated)
        .await
        .unwrap()
        .load(curated, [LCCN].into_iter(), &[])
        .await
        .unwrap();
    assert_eq!(replayed.pages[&doc].text, text.trim_end());
    // A second reading cannot bypass the normal eligibility boundary.
    let conflict = "A conflicting synthetic reading";
    let (_, conflict_path) = fx.node_writes(&row(3, conflict), ALTO, &stamp(2)).await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 0);
    assert_eq!(status.last_run.rejected.get("not_requested"), Some(&1));
    assert!(fx
        .records()
        .await
        .iter()
        .any(|r| r.source == conflict_path && r.reason == "not_requested"));
    let unchanged = super::replace::Listing::list(curated)
        .await
        .unwrap()
        .load(curated, [LCCN].into_iter(), &[])
        .await
        .unwrap();
    assert_eq!(unchanged.pages[&doc].text, text.trim_end());

    let revoked_path = format!("{ROOT}/revoked/synthetic-loc-reuse.json");
    assert!(curated
        .put_new(
            &revoked_path,
            serde_json::to_vec(&serde_json::json!({
                "run": record.run,
                "reason": "Synthetic rollback rehearsal, not a LoC acceptance",
                "reference": "#811"
            }))
            .unwrap(),
            "application/json",
        )
        .await
        .unwrap());
    let revoked = super::replace::revocations(curated, None).await.unwrap();
    let rollback = listing
        .load(curated, [LCCN].into_iter(), &revoked)
        .await
        .unwrap();
    assert!(rollback.pages.is_empty());
    assert!(rollback.revoked.contains(&doc));
    assert_eq!(
        curated.get(&baseline_path).await.unwrap().unwrap(),
        baseline
    );
    assert_eq!(
        curated.get(&parts[0]).await.unwrap().unwrap(),
        imported_bytes
    );
    assert_eq!(
        curated.get(&records[0]).await.unwrap().unwrap(),
        record_bytes
    );
    assert!(ledger::load(curated)
        .await
        .unwrap()
        .outstanding(&missing)
        .is_some());
}

#[tokio::test]
async fn loc_reuse_fixture_rejects_unknown_provenance_and_malformed_alto() {
    for (source, alto, reason) in [
        ("loc", ALTO, "engine"),
        ("usnm-tesseract", "<html/>", "alto_not_alto"),
    ] {
        let fx = fixture(false).await;
        let curated = fx.stores.curated.as_ref();
        let baseline_path = format!("pages/{BATCH}_ver01/part-0.parquet");
        let baseline = curated.get(&baseline_path).await.unwrap().unwrap();
        let doc = key(3).doc_id();
        fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
        let mut candidate = row(3, &GERMAN.repeat(4));
        candidate.ocr_source = source.into();
        if source == "loc" {
            candidate.ocr_engine = "unknown".into();
        }
        fx.node_writes(&candidate, alto, &stamp(1)).await;
        let status = fx.sync().await;
        assert_eq!(status.last_run.imported, 0, "{reason}");
        assert_eq!(status.last_run.rejected.get(reason), Some(&1));
        assert!(curated
            .list(&format!("{ROOT}/pages"))
            .await
            .unwrap()
            .is_empty());
        assert!(ledger::load(curated)
            .await
            .unwrap()
            .outstanding(&doc)
            .is_some());
        assert_eq!(
            curated.get(&baseline_path).await.unwrap().unwrap(),
            baseline
        );
    }
}

/// One fixture per reject reason: a change to a good page's output.
#[tokio::test]
async fn each_reject_goes_to_quarantine_with_its_reason() {
    type Case = (
        &'static str,
        Box<dyn Fn(&mut OverlayRow, &mut String, &mut Queued)>,
    );
    let text = GERMAN.repeat(4);
    let cases: Vec<Case> = vec![
        (
            "not_requested",
            Box::new(|_, _, q| q.doc_id = "other".into()),
        ),
        (
            "batch_mismatch",
            Box::new(|_, _, q| q.batch = "nbu_other".into()),
        ),
        (
            "reason_mismatch",
            Box::new(|_, _, q| q.reason = "user".into()),
        ),
        ("text_control", Box::new(|r, _, _| r.text.push('\u{7}'))),
        (
            "engine",
            Box::new(|r, _, _| r.ocr_source = "usnm-other".into()),
        ),
        (
            "engine_tag",
            Box::new(|r, _, _| {
                r.ocr_engine = "tesseract/5.5.3 profile=deu image=local contract=1".into()
            }),
        ),
        (
            "engine_tag",
            Box::new(|r, _, _| {
                r.ocr_engine = "claude-haiku/5.5 profile=blocks route=readings/1".into()
            }),
        ),
        (
            "engine_tag",
            Box::new(|r, _, _| r.ocr_source = crate::readings::SOURCE.into()),
        ),
        (
            "reason",
            Box::new(|r, _, q| {
                r.loc_text = "search".into();
                q.reason = "search".into();
            }),
        ),
        (
            "batch_unpublished",
            Box::new(|r, _, q| {
                r.batch = "nbu_other".into();
                q.batch = "nbu_other".into();
            }),
        ),
        (
            "title_unknown",
            Box::new(|r, _, q| {
                r.key = PageKey::new("sn99999999", day(), 1, 3).unwrap();
                q.doc_id = r.key.doc_id();
            }),
        ),
        (
            "title_japanese",
            Box::new(|r, _, q| {
                r.key = PageKey::new(JA_LCCN, day(), 1, 3).unwrap();
                r.batch = "dlc_japan".into();
                q.doc_id = r.key.doc_id();
                q.batch = "dlc_japan".into();
            }),
        ),
        (
            "image_url",
            Box::new(|r, _, _| r.image_url = "https://evil.example/x".into()),
        ),
        (
            "alto_doctype",
            Box::new(|_, a, _| *a = a.replace("<alto ", "<!DOCTYPE alto>\n<alto ")),
        ),
        (
            "alto_no_page",
            Box::new(|_, a, _| *a = a.replace("WIDTH=\"5000\"", "")),
        ),
        ("alto_not_alto", Box::new(|_, a, _| *a = "<html/>".into())),
    ];
    for (want, change) in cases {
        let fx = fixture(false).await;
        let mut r = row(3, &text);
        let mut alto = ALTO.to_owned();
        let mut q = queued(&key(3).doc_id(), BATCH, "bulk");
        change(&mut r, &mut alto, &mut q);
        fx.ask(&[q]).await;
        let (alto_src, part_src) = fx.node_writes(&r, &alto, &stamp(1)).await;
        let status = fx.sync().await;
        assert_eq!(status.last_run.imported, 0, "{want}");
        assert_eq!(
            status.last_run.rejected.get(want),
            Some(&1),
            "{want}: {:?}",
            status.last_run.rejected
        );
        assert!(fx.out_paths().await.is_empty(), "{want}: ocr-out emptied");
        let records = fx.records().await;
        let mut sources: Vec<(&str, &str)> = records
            .iter()
            .map(|r| (r.source.as_str(), r.reason.as_str()))
            .collect();
        sources.sort();
        assert_eq!(
            sources,
            [(alto_src.as_str(), want), (part_src.as_str(), want)],
            "{want}"
        );
        // Records hold no text.
        for rec in &records {
            let json = serde_json::to_string(rec).unwrap();
            assert!(!json.contains("Stadtrath"), "{want}");
        }
        assert!(fx
            .stores
            .curated
            .list(&format!("{ROOT}/pages"))
            .await
            .unwrap()
            .is_empty());
    }
}

/// Two issues' parts can share a node and a stamp: a rejected one takes its
/// own ALTO to quarantine, not the other's.
#[tokio::test]
async fn a_reject_leaves_the_alto_of_another_issue_with_its_stamp() {
    let fx = fixture(false).await;
    let text = GERMAN.repeat(4);
    fx.ask(&[queued(&key(3).doc_id(), BATCH, "bulk")]).await;
    let (good_alto, _) = fx.node_writes(&row(3, &text), ALTO, &stamp(1)).await;
    // Nobody asked for these pages, of issues before and after the good one.
    let mut bad = Vec::new();
    for days in [-1, 1] {
        let mut r = row(3, &text);
        r.key = PageKey::new(LCCN, day() + chrono::Duration::days(days), 1, 3).unwrap();
        let (alto, part) = fx.node_writes(&r, ALTO, &stamp(1)).await;
        bad.extend([alto, part]);
    }
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1, "{:?}", fx.records().await);
    let mut sources: Vec<String> = fx.records().await.into_iter().map(|r| r.source).collect();
    sources.sort();
    bad.sort();
    assert_eq!(sources, bad);
    assert!(!sources.contains(&good_alto));
}

#[tokio::test]
async fn rejects_bad_names_sizes_and_parts() {
    let fx = fixture(false).await;
    let doc = key(3).doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    // A name outside the pattern.
    fx.out
        .put_new("pages/whatever.parquet", b"x".to_vec(), "x")
        .await
        .unwrap();
    // Too large to read.
    fx.out
        .put_new(
            &format!("pages/{LCCN}_1890-05-03_ed-1.{NODE}.{}.parquet", stamp(1)),
            vec![0; checks::MAX_PART_BYTES as usize + 1],
            "x",
        )
        .await
        .unwrap();
    // Not Parquet.
    fx.out
        .put_new(
            &format!("pages/{LCCN}_1890-05-03_ed-1.{NODE}.{}.parquet", stamp(2)),
            b"not parquet".to_vec(),
            "x",
        )
        .await
        .unwrap();
    // Two rows.
    let two = usnm_overlay::write_part(&[row(3, "a"), row(4, "b")]).unwrap();
    fx.out
        .put_new(
            &format!("pages/{LCCN}_1890-05-03_ed-1.{NODE}.{}.parquet", stamp(3)),
            two,
            "x",
        )
        .await
        .unwrap();
    // A row from another issue than its name.
    let other = OverlayRow {
        key: PageKey::new(LCCN, day(), 2, 3).unwrap(),
        ..row(3, "x")
    };
    fx.out
        .put_new(
            &format!("pages/{LCCN}_1890-05-03_ed-1.{NODE}.{}.parquet", stamp(4)),
            usnm_overlay::write_part(&[other]).unwrap(),
            "x",
        )
        .await
        .unwrap();
    // No ALTO.
    fx.out
        .put_new(
            &format!("pages/{LCCN}_1890-05-03_ed-1.{NODE}.{}.parquet", stamp(5)),
            usnm_overlay::write_part(&[row(3, &GERMAN.repeat(4))]).unwrap(),
            "x",
        )
        .await
        .unwrap();
    let status = fx.sync().await;
    let r = &status.last_run.rejected;
    for code in [
        "name",
        "part_too_large",
        "part_unreadable",
        "rows",
        "issue_mismatch",
        "alto_missing",
    ] {
        assert_eq!(r.get(code), Some(&1), "{code}: {r:?}");
    }
    assert!(fx.out_paths().await.is_empty());
    // The oversized part's record has no content.
    let big = fx
        .records()
        .await
        .into_iter()
        .find(|r| r.reason == "part_too_large")
        .unwrap();
    assert_eq!(big.content, None);
}

#[tokio::test]
async fn a_run_stopped_before_its_deletes_is_finished_without_importing_again() {
    let fx = fixture(true).await;
    let doc = key(3).doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    let (alto_src, part_src) = fx
        .node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    // A run that wrote its import record and stopped: its sources are still
    // in ocr-out.
    let listed = {
        let mut v = fx.out.list_info("pages").await.unwrap();
        v.extend(fx.out.list_info("alto").await.unwrap());
        v
    };
    let record = ImportRecord {
        run: super::run_id(Utc::now()),
        at: Utc::now(),
        index_version: "v1".into(),
        sources: listed
            .iter()
            .map(|o| sync::Consumed {
                path: o.path.clone(),
                etag: o.etag.clone(),
                outcome: "imported".into(),
                reason: None,
            })
            .collect(),
        pages: vec![],
        outcomes: None,
    };
    fx.stores
        .curated
        .put_new(
            &super::import_path(&record.run),
            serde_json::to_vec(&record).unwrap(),
            "x",
        )
        .await
        .unwrap();
    let status = fx.sync().await;
    assert_eq!((status.last_run.cleaned, status.last_run.imported), (2, 0));
    assert!(fx.out_paths().await.is_empty());
    assert!(!fx.out.exists(&alto_src).await.unwrap() && !fx.out.exists(&part_src).await.unwrap());
    // A source written again since that record is new content: checked again.
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1);
}

#[tokio::test]
async fn a_retry_with_a_kept_ledger_sees_an_attempt_written_before_its_lease() {
    let fx = fixture(false).await;
    let curated = fx.stores.curated.as_ref();
    let mut previous = queued(&key(3).doc_id(), BATCH, "user");
    previous.queued_at = DateTime::from_timestamp(Utc::now().timestamp() - 86400, 0).unwrap();
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::User,
        score: None,
        queued_at: previous.queued_at.to_rfc3339(),
    };
    fx.ask(std::slice::from_ref(&previous)).await;
    let at = previous.queued_at + chrono::Duration::minutes(1);
    let failed = ledger::Outcome {
        doc_id: previous.doc_id.clone(),
        outcome: ledger::DEAD_LETTERED.into(),
        cause: Some("permanent".into()),
        kind: None,
        source: "terminal-dead-letter".into(),
        at,
        run: "prior-failure".into(),
        message_sha256: Some(usnm_ocr_contract::boinc::sha256(
            &serde_json::to_vec(&message).unwrap(),
        )),
    };
    ledger::write_outcomes(curated, &[failed], at, "prior-failure")
        .await
        .unwrap();
    let snapshot = super::boinc::Snapshot::load(&fx.state, fx.stores.reference.as_ref())
        .await
        .unwrap();
    let attempt = |mins, node| {
        let at = at + chrono::Duration::minutes(mins);
        super::boinc::next_attempt(&previous, at, node).unwrap()
    };
    // The caller read the ledger while the failed attempt was the page's latest.
    let mut tracked = ledger::Tracked::default();
    tracked.refresh(curated).await.unwrap();
    assert_eq!(tracked.ledger.queued.get(&previous.doc_id), Some(&previous));
    // Another writer then makes the next attempt.
    let other = attempt(1, "boinc-ffffffffffff");
    ledger::write_queued(
        curated,
        std::slice::from_ref(&other),
        other.queued_at,
        "another-writer",
    )
    .await
    .unwrap();
    let error = super::boinc::retry_tracked(
        &fx.state,
        curated,
        &snapshot,
        &previous,
        &attempt(2, "boinc-0123456789ab"),
        &message,
        &mut tracked,
        |_| panic!("a page with a newer attempt must not prepare a journal"),
    )
    .await
    .unwrap_err()
    .to_string();
    assert_eq!(error, "previous attempt is no longer the latest ledger row");
}

#[tokio::test]
async fn deliberate_retry_requires_settlement_replays_and_keeps_original_request_day() {
    let fx = fixture(false).await;
    let mut previous = queued(&key(3).doc_id(), BATCH, "user");
    previous.plan = "hit-results".into();
    previous.queued_at = DateTime::from_timestamp(Utc::now().timestamp() - 86400, 0).unwrap();
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::User,
        score: None,
        queued_at: previous.queued_at.to_rfc3339(),
    };
    fx.ask(std::slice::from_ref(&previous)).await;
    let snapshot = super::boinc::Snapshot::load(&fx.state, fx.stores.reference.as_ref())
        .await
        .unwrap();
    let mut next = super::boinc::next_attempt(
        &previous,
        previous.queued_at + chrono::Duration::seconds(30),
        "boinc-0123456789ab",
    )
    .unwrap();
    assert!(super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &next,
        &message,
        |_| Ok(())
    )
    .await
    .is_err());
    let at = previous.queued_at + chrono::Duration::minutes(1);
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[ledger::Outcome {
            doc_id: previous.doc_id.clone(),
            outcome: ledger::DEAD_LETTERED.into(),
            cause: Some("permanent".into()),
            kind: None,
            source: "terminal-dead-letter".into(),
            at,
            run: "prior-failure".into(),
            message_sha256: Some(usnm_ocr_contract::boinc::sha256(
                &serde_json::to_vec(&message).unwrap(),
            )),
        }],
        at,
        "prior-failure",
    )
    .await
    .unwrap();
    let mut wrong_message = message.clone();
    wrong_message.queued_at = Utc::now().to_rfc3339();
    assert!(super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &next,
        &wrong_message,
        |_| panic!("mismatched parent must not prepare a journal")
    )
    .await
    .is_err());
    let prepared = std::cell::Cell::new(0);
    for _ in 0..2 {
        next = super::boinc::retry(
            &fx.state,
            fx.stores.curated.as_ref(),
            &snapshot,
            &previous,
            &next,
            &message,
            |reserved| {
                assert!(reserved.queued_at > at);
                assert_eq!(reserved.retry_message_at, Some(reserved.queued_at));
                prepared.set(prepared.get() + 1);
                Ok(())
            },
        )
        .await
        .unwrap();
    }
    assert_eq!(prepared.get(), 1);
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(loaded.outstanding(&previous.doc_id), Some(&next));
    assert_eq!(next.attempt, 2);
    assert_eq!(next.request_day, Some(previous.queued_at.date_naive()));
    assert_eq!(
        loaded.user_requests_for_day(previous.queued_at.date_naive()),
        1
    );
    assert_eq!(loaded.user_requests_for_day(next.queued_at.date_naive()), 0);
    let stale = super::boinc::next_attempt(
        &previous,
        Utc::now() + chrono::Duration::seconds(1),
        "boinc-0123456789ab",
    )
    .unwrap();
    assert!(super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &stale,
        &message,
        |_| Ok(())
    )
    .await
    .is_err());
    for (offset, outcome) in [(1, ledger::IMPORTED), (2, ledger::DEAD_LETTERED)] {
        let at = next.queued_at + chrono::Duration::seconds(offset);
        ledger::write_outcomes(
            fx.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: next.doc_id.clone(),
                outcome: outcome.into(),
                cause: Some("permanent".into()),
                kind: None,
                source: "later".into(),
                at,
                run: format!("later-{offset}"),
                message_sha256: None,
            }],
            at,
            &format!("later-{offset}"),
        )
        .await
        .unwrap();
    }
    assert!(super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &next,
        &message,
        |_| panic!("import history must not prepare a journal")
    )
    .await
    .is_err());
}

/// #2122: a marked re-read is queued for a page imported before. When the re-read fails,
/// the reviewed retry path takes it: the older import does not count as its result. An
/// import of the marked lineage still settles it, and the message binding still holds.
#[tokio::test]
async fn a_failed_marked_re_read_of_an_imported_page_can_be_retried() {
    let fx = fixture(false).await;
    let doc_id = key(3).doc_id();
    let mut previous = queued(&doc_id, BATCH, "bulk");
    previous.plan = "colcut-reread".into();
    previous.queued_at = DateTime::from_timestamp(Utc::now().timestamp() - 86400, 0).unwrap();
    previous.column_cut_reread = Some("c".repeat(64));
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: previous.queued_at.to_rfc3339(),
    };
    let outcome =
        |outcome: &str, at: DateTime<Utc>, run: &str, sha: Option<String>| ledger::Outcome {
            doc_id: doc_id.clone(),
            outcome: outcome.into(),
            cause: (outcome == ledger::DEAD_LETTERED).then(|| "permanent".into()),
            kind: None,
            source: run.into(),
            at,
            run: run.into(),
            message_sha256: sha,
        };
    // The whole-page reading, imported a month before the re-read was queued.
    let old = previous.queued_at - chrono::Duration::days(30);
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[outcome(ledger::IMPORTED, old, "whole-page", None)],
        old,
        "whole-page",
    )
    .await
    .unwrap();
    fx.ask(std::slice::from_ref(&previous)).await;
    let at = previous.queued_at + chrono::Duration::minutes(1);
    let sha = usnm_ocr_contract::boinc::sha256(&serde_json::to_vec(&message).unwrap());
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[outcome(
            ledger::DEAD_LETTERED,
            at,
            "re-read-failure",
            Some(sha),
        )],
        at,
        "re-read-failure",
    )
    .await
    .unwrap();
    let snapshot = super::boinc::Snapshot::load(&fx.state, fx.stores.reference.as_ref())
        .await
        .unwrap();
    let next = super::boinc::next_attempt(
        &previous,
        previous.queued_at + chrono::Duration::seconds(30),
        "boinc-0123456789ab",
    )
    .unwrap();
    let mut wrong_message = message.clone();
    wrong_message.queued_at = Utc::now().to_rfc3339();
    assert!(super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &next,
        &wrong_message,
        |_| panic!("mismatched parent must not prepare a journal")
    )
    .await
    .is_err());
    let next = super::boinc::retry(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &previous,
        &next,
        &message,
        |_| Ok(()),
    )
    .await
    .unwrap();
    assert_eq!(next.column_cut_reread, previous.column_cut_reread);
    super::boinc::with_retry_reservation(&fx.state, fx.stores.curated.as_ref(), &next, |_| async {
        Ok(())
    })
    .await
    .unwrap();
    // Several submits share one lease; one that isn't the outstanding row runs nothing, and the
    // next goes on.
    let mut stale = next.clone();
    stale.queued_at -= chrono::Duration::seconds(1);
    let state = &fx.state;
    let ran = std::cell::Cell::new(0);
    super::boinc::with_held_retries(state, fx.stores.curated.as_ref(), |held| {
        let (ran, next, stale) = (&ran, &next, &stale);
        async move {
            for (row, ok) in [(next, true), (stale, false), (next, true)] {
                let done = held
                    .submit(row, |lease| async move {
                        lease.check()?;
                        assert!(state
                            .lock("ocr-sync", "another", chrono::Duration::seconds(60))
                            .await
                            .is_err());
                        ran.set(ran.get() + 1);
                        Ok(())
                    })
                    .await;
                assert_eq!(done.is_ok(), ok);
            }
            Ok(())
        }
    })
    .await
    .unwrap();
    assert_eq!(ran.get(), 2);
    state
        .lock("ocr-sync", "another", chrono::Duration::seconds(60))
        .await
        .unwrap();
    state.unlock("ocr-sync", "another").await.unwrap();
    // The retry's own import settles it.
    let later = next.queued_at + chrono::Duration::seconds(1);
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[outcome(ledger::IMPORTED, later, "re-read", None)],
        later,
        "re-read",
    )
    .await
    .unwrap();
    assert!(super::boinc::with_retry_reservation(
        &fx.state,
        fx.stores.curated.as_ref(),
        &next,
        |_| async { Ok(()) },
    )
    .await
    .is_err());
}

#[test]
fn legacy_ledger_without_retry_timestamp_remains_readable() {
    let row = queued(&key(3).doc_id(), BATCH, "bulk");
    let encoded = ledger::encode_queued(std::slice::from_ref(&row)).unwrap();
    let batch = parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder::try_new(
        bytes::Bytes::from(encoded),
    )
    .unwrap()
    .build()
    .unwrap()
    .next()
    .unwrap()
    .unwrap();
    let columns: Vec<_> = (0..batch.num_columns())
        .filter(|&i| batch.schema().field(i).name() != "retry_message_at")
        .collect();
    let legacy = batch.project(&columns).unwrap();
    let mut writer =
        parquet::arrow::ArrowWriter::try_new(Vec::new(), legacy.schema(), None).unwrap();
    writer.write(&legacy).unwrap();
    let loaded = ledger::decode_queued(bytes::Bytes::from(writer.into_inner().unwrap())).unwrap();
    assert_eq!(loaded[0].retry_message_at, None);
    assert_eq!(loaded[0].doc_id, row.doc_id);
}

#[tokio::test]
async fn replayed_unroutable_dead_letter_does_not_reopen_a_withdrawn_page() {
    let fx = fixture(false).await;
    let mut page = queued(&key(3).doc_id(), BATCH, "bulk");
    page.queued_at = DateTime::from_timestamp(Utc::now().timestamp() - 3600, 0).unwrap();
    fx.ask(std::slice::from_ref(&page)).await;
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: page.queued_at.to_rfc3339(),
    };
    let dead = DeadLetter::new(
        BULK,
        "no-host",
        Some(&message),
        Cause::Unroutable,
        None,
        Some(vec!["tesseract-5.5".to_owned()]),
        "no host can take the page",
        1,
        NODE,
    );
    fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    let status = fx.sync().await;
    assert!(status.last_run.dead_letters_rejected.is_empty());
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(loaded.outstanding(&page.doc_id).is_some());
    assert_eq!(loaded.outcomes[&page.doc_id].outcome, ledger::DEAD_LETTERED);
    let now = Utc::now();
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[ledger::Outcome {
            doc_id: page.doc_id.clone(),
            outcome: ledger::WITHDRAWN.into(),
            cause: None,
            kind: None,
            source: page.plan.clone(),
            at: loaded.next_event_time(&page.doc_id, now).unwrap(),
            run: "withdraw-run".into(),
            message_sha256: None,
        }],
        now,
        "withdraw-run",
    )
    .await
    .unwrap();
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(loaded.outstanding(&page.doc_id).is_none());
    assert!(loaded.withdrawn_from(&page.doc_id).is_some());
    // The same dead letter arrives again: its delete had failed.
    fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    let status = fx.sync().await;
    assert_eq!(
        status.last_run.dead_letters_rejected.get("withdrawn"),
        Some(&1)
    );
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(loaded.outstanding(&page.doc_id).is_none());
    assert!(loaded.withdrawn_from(&page.doc_id).is_some());
}

#[tokio::test]
async fn stale_dead_letter_is_archived_without_settling_a_new_attempt() {
    let fx = fixture(false).await;
    let mut previous = queued(&key(3).doc_id(), BATCH, "bulk");
    previous.queued_at = DateTime::from_timestamp(Utc::now().timestamp() - 3600, 0).unwrap();
    let next = super::boinc::next_attempt(&previous, Utc::now(), "boinc-0123456789ab").unwrap();
    fx.ask(std::slice::from_ref(&next)).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    let stale_output = fx.sync().await;
    assert_eq!(
        stale_output.last_run.rejected.get("retry_attempt"),
        Some(&1)
    );
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .outstanding(&next.doc_id),
        Some(&next)
    );
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: previous.queued_at.to_rfc3339(),
    };
    let dead = DeadLetter::new(
        BULK,
        "old-attempt",
        Some(&message),
        Cause::Permanent,
        None,
        None,
        "BOINC error mask 0x2",
        1,
        NODE,
    );
    fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    let status = fx.sync().await;
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(loaded.outstanding(&next.doc_id), Some(&next));
    assert_eq!(
        status.last_run.dead_letters_rejected.get("stale_attempt"),
        Some(&1)
    );
    assert_eq!(fx.queue.approximate_count(DEADLETTER).await.unwrap(), 0);
    assert_eq!(
        fx.stores
            .curated
            .list(&format!("{ROOT}/deadletter"))
            .await
            .unwrap()
            .len(),
        1
    );
    let current = OcrMessage {
        queued_at: next.retry_message_at.unwrap().to_rfc3339(),
        ..message
    };
    let dead = DeadLetter::new(
        BULK,
        "current-attempt",
        Some(&current),
        Cause::Permanent,
        None,
        None,
        "BOINC error mask 0x4",
        1,
        NODE,
    );
    fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    let status = fx.sync().await;
    assert!(status.last_run.dead_letters_rejected.is_empty());
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(loaded.outstanding(&next.doc_id).is_none());
    let mut stale_message = current.clone();
    stale_message.language = "fra".into();
    stale_message.queued_at = previous.queued_at.to_rfc3339();
    let stale = DeadLetter::new(
        BULK,
        "late-parent",
        Some(&stale_message),
        Cause::Permanent,
        None,
        None,
        "old failure",
        1,
        NODE,
    );
    fx.queue.send(DEADLETTER, &stale.encode()).await.unwrap();
    fx.sync().await;
    let report = enqueue::requeue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &RequeueOptions {
            cause: "permanent".into(),
            kind: None,
            since: None,
            plan: "recovery".into(),
            max_pages: 1,
            dry_run: false,
        },
        &fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(report.queued, 1);
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let ordinary = loaded.queued[&next.doc_id].clone();
    assert_eq!(ordinary.language, current.language);
    assert!(ordinary.retry_message_at.is_some());
    assert!(ordinary.retry_run.is_none());
    fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    let status = fx.sync().await;
    assert_eq!(
        status.last_run.dead_letters_rejected.get("stale_attempt"),
        Some(&1)
    );
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .outstanding(&next.doc_id),
        Some(&ordinary)
    );
}

#[test]
fn ordinary_message_fences_keep_history_and_request_day_without_reusing_legacy_seconds() {
    let at = DateTime::parse_from_rfc3339("2026-10-14T00:00:00Z")
        .unwrap()
        .with_timezone(&Utc);
    let mut ledger = ledger::Ledger::default();
    let mut legacy = queued(&key(3).doc_id(), BATCH, "user");
    legacy.queued_at = at;
    ledger.add_queued(legacy.clone());
    let first = ledger.next_message_time(&legacy.doc_id, at).unwrap();
    assert_eq!(first, at + chrono::Duration::microseconds(1));
    let mut ordinary = legacy.clone();
    ordinary.retry_message_at = Some(first);
    ledger.add_queued(ordinary.clone());
    let second = ledger.next_message_time(&legacy.doc_id, at).unwrap();
    assert_eq!(second, first + chrono::Duration::microseconds(1));
    ordinary.queued_at = at - chrono::Duration::days(1);
    ordinary.plan = "another-plan".into();
    ordinary.retry_message_at = Some(second);
    ledger.add_queued(ordinary);
    let third = ledger.next_message_time(&legacy.doc_id, at).unwrap();
    assert_eq!(third, second + chrono::Duration::microseconds(1));
    assert_eq!(third.date_naive(), at.date_naive());
    let end = at + chrono::Duration::days(1) - chrono::Duration::microseconds(1);
    legacy.retry_message_at = Some(end);
    ledger.add_queued(legacy.clone());
    assert!(ledger.next_message_time(&legacy.doc_id, at).is_err());
    assert_eq!(
        ledger
            .next_message_time(&legacy.doc_id, at + chrono::Duration::days(1))
            .unwrap(),
        at + chrono::Duration::days(1) + chrono::Duration::microseconds(1)
    );
}

#[tokio::test]
async fn same_tick_ordinary_dead_letter_cannot_settle_its_replacement() {
    let fx = fixture(false).await;
    // The sync clock is behind the reservations, as after a wall-clock rollback.
    let at = DateTime::from_timestamp(Utc::now().timestamp() + 3600, 0).unwrap();
    let mut ledger = ledger::Ledger::default();
    let mut previous = queued(&key(3).doc_id(), BATCH, "bulk");
    previous.queued_at = at;
    previous.retry_message_at = Some(ledger.next_message_time(&previous.doc_id, at).unwrap());
    ledger.add_queued(previous.clone());
    let mut next = previous.clone();
    next.attempt += 1;
    next.queued_at = ledger.next_event_time(&next.doc_id, at).unwrap();
    next.retry_message_at = Some(ledger.next_message_time(&next.doc_id, at).unwrap());
    fx.ask(&[previous.clone(), next.clone()]).await;
    for (id, fence, stale) in [
        ("old-ordinary", previous.retry_message_at.unwrap(), true),
        ("new-ordinary", next.retry_message_at.unwrap(), false),
    ] {
        let message = OcrMessage {
            v: 1,
            page: key(3).to_string(),
            batch: BATCH.into(),
            language: "deu".into(),
            reason: Reason::Bulk,
            score: None,
            queued_at: fence.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
        };
        let dead = DeadLetter::new(
            BULK,
            id,
            Some(&message),
            Cause::Permanent,
            None,
            None,
            "BOINC error mask 0x2",
            1,
            NODE,
        );
        fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
        let status = fx.sync().await;
        let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
        if stale {
            assert_eq!(
                status.last_run.dead_letters_rejected.get("stale_attempt"),
                Some(&1)
            );
            assert_eq!(loaded.outstanding(&next.doc_id), Some(&next));
        } else {
            assert!(loaded.outstanding(&next.doc_id).is_none());
        }
    }
}

#[test]
fn reservation_and_settlement_order_survives_equal_ticks_and_clock_rollback() {
    let at = DateTime::parse_from_rfc3339("2026-10-14T00:00:00.123456Z")
        .unwrap()
        .with_timezone(&Utc);
    let mut ledger = ledger::Ledger::default();
    let mut previous = queued(&key(3).doc_id(), BATCH, "user");
    previous.queued_at = at;
    previous.request_day = Some(at.date_naive());
    ledger.add_queued(previous.clone());
    let mut outcome = ledger::Outcome {
        doc_id: previous.doc_id.clone(),
        outcome: ledger::DEAD_LETTERED.into(),
        cause: Some("permanent".into()),
        kind: None,
        source: "old-message".into(),
        at: at + chrono::Duration::days(1),
        run: "old".into(),
        message_sha256: None,
    };
    ledger.add_outcome(outcome.clone());
    let mut next = previous.clone();
    next.attempt += 1;
    next.queued_at = ledger.next_event_time(&next.doc_id, at).unwrap();
    next.retry_message_at = Some(ledger.next_message_time(&next.doc_id, at).unwrap());
    assert!(next.queued_at > outcome.at);
    ledger.add_queued(next.clone());
    assert_eq!(ledger.outstanding(&next.doc_id), Some(&next));
    assert_eq!(next.request_day, previous.request_day);
    outcome.at = ledger.next_event_time(&next.doc_id, at).unwrap();
    ledger.add_outcome(outcome.clone());
    assert!(ledger.outstanding(&next.doc_id).is_none());
    let future = ledger
        .next_event_time(&next.doc_id, at - chrono::Duration::days(2))
        .unwrap();
    assert!(future > outcome.at);
    next.queued_at = future;
    assert_eq!(
        ledger::decode_queued(bytes::Bytes::from(
            ledger::encode_queued(&[next.clone()]).unwrap()
        ))
        .unwrap(),
        vec![next]
    );
}

#[tokio::test]
async fn ordinary_import_settles_a_reservation_ahead_of_the_wall_clock() {
    let fx = fixture(false).await;
    let mut reservation = queued(&key(3).doc_id(), BATCH, "bulk");
    reservation.queued_at = DateTime::from_timestamp(Utc::now().timestamp() + 3600, 0).unwrap();
    reservation.retry_message_at = Some(reservation.queued_at);
    fx.ask(std::slice::from_ref(&reservation)).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(ledger.imported(&reservation.doc_id));
    assert!(ledger.outstanding(&reservation.doc_id).is_none());
    assert!(ledger.outcomes[&reservation.doc_id].at > reservation.queued_at);
}

#[tokio::test]
async fn future_reservation_settlements_advance_across_deadletter_batches_and_import_chunks() {
    let fx = fixture(false).await;
    let mut reservation = queued(&key(3).doc_id(), BATCH, "bulk");
    reservation.queued_at = DateTime::from_timestamp(Utc::now().timestamp() + 3600, 0).unwrap();
    reservation.retry_message_at = Some(reservation.queued_at);
    fx.ask(std::slice::from_ref(&reservation)).await;
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: reservation.queued_at.to_rfc3339(),
    };
    for n in 0..101 {
        let dead = DeadLetter::new(
            BULK,
            &format!("old-failure-{n}"),
            Some(&message),
            Cause::Permanent,
            None,
            None,
            "BOINC error mask 0x2",
            1,
            NODE,
        );
        fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
    }
    for n in 1..=2 {
        fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(n))
            .await;
    }
    let options = Options {
        chunk: 1,
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &options)
        .await
        .unwrap();
    assert_eq!(status.last_run.dead_letters.get("permanent"), Some(&101));
    assert_eq!(status.last_run.imported, 2, "{:?}", status.last_run);
    let loaded = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(
        loaded.outcomes[&reservation.doc_id].outcome,
        ledger::IMPORTED
    );
    assert!(loaded.outstanding(&reservation.doc_id).is_none());
    let mut times = std::collections::HashSet::new();
    for path in fx
        .stores
        .curated
        .list(&format!("{ROOT}/outcomes"))
        .await
        .unwrap()
    {
        let body = fx.stores.curated.get(&path).await.unwrap().unwrap();
        for outcome in ledger::decode_outcomes(bytes::Bytes::from(body)).unwrap() {
            assert!(outcome.at > reservation.queued_at);
            assert!(times.insert(outcome.at), "settlement ordering must not tie");
        }
    }
    assert_eq!(times.len(), 103);
    let requeued = enqueue::requeue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &RequeueOptions {
            cause: "permanent".into(),
            kind: None,
            since: None,
            plan: "requeue".into(),
            max_pages: 1,
            dry_run: false,
        },
        &fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(requeued.queued, 0);
    assert_eq!(requeued.skipped.get("imported"), Some(&1));
}

#[tokio::test]
async fn drains_dead_letters_and_quarantines_bad_ones() {
    let fx = fixture(false).await;
    let msg = OcrMessage {
        v: 1,
        page: key(5).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: Some(0.6),
        queued_at: "2026-10-10T12:00:00Z".into(),
    };
    fx.ask(&[queued(&key(5).doc_id(), BATCH, "bulk")]).await;
    // One page per cause.
    for (seq, cause) in [
        (5, Cause::Permanent),
        (6, Cause::Unroutable),
        (7, Cause::DequeueCount),
    ] {
        let engines = (cause == Cause::Unroutable).then(|| vec!["tesseract-5.5".to_owned()]);
        let msg = OcrMessage {
            page: key(seq).to_string(),
            ..msg.clone()
        };
        let d = DeadLetter::new(
            "ocr-bulk",
            "m1",
            Some(&msg),
            cause,
            None,
            engines,
            "no image",
            6,
            NODE,
        );
        fx.queue.send(DEADLETTER, &d.encode()).await.unwrap();
    }
    // A dead letter with a field the schema doesn't have.
    let bad = r#"{"v":1,"from":"ocr-bulk","message_id":"m2","message":null,"error":"x","dequeue_count":6,"node":"n","at":"2026-10-10T12:00:00Z","q":"cross of gold"}"#;
    fx.queue.send(DEADLETTER, bad).await.unwrap();
    let status = fx.sync().await;
    let d = &status.last_run.dead_letters;
    assert_eq!(
        (
            d.get("permanent"),
            d.get("unroutable"),
            d.get("dequeue_count")
        ),
        (Some(&1), Some(&1), Some(&1))
    );
    assert_eq!(
        status
            .last_run
            .dead_letters_rejected
            .get("deadletter_bad_json"),
        Some(&1)
    );
    assert_eq!(fx.queue.approximate_count(DEADLETTER).await.unwrap(), 0);
    let files = fx
        .stores
        .curated
        .list(&format!("{ROOT}/deadletter"))
        .await
        .unwrap();
    assert_eq!(files.len(), 1);
    let body = fx.stores.curated.get(&files[0]).await.unwrap().unwrap();
    let text = String::from_utf8(body).unwrap();
    assert_eq!(text.lines().count(), 3);
    assert!(
        !text.contains("cross of gold"),
        "rejects never reach the lake"
    );
    let rec = fx.records().await;
    assert_eq!(rec.len(), 1);
    assert_eq!(
        (rec[0].kind.as_str(), rec[0].reason.as_str()),
        ("deadletter", "deadletter_bad_json")
    );
    // The page's latest outcome is the last dead letter drained.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outcomes.contains_key(&key(5).doc_id()));

    // ocr-requeue: the permanent one, once.
    let opts = RequeueOptions {
        cause: "permanent".into(),
        kind: None,
        since: None,
        plan: "requeue".into(),
        max_pages: 10,
        dry_run: false,
    };
    // Make sure the outcome is newer than the queued row (same-second runs).
    let r = enqueue::requeue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(r.queued, 1, "{r:?}");
    let m = fx
        .queue
        .receive(BULK, std::time::Duration::from_secs(60))
        .await
        .unwrap()
        .unwrap();
    let (back, k) = usnm_ocr_contract::message::decode(&m.text).unwrap();
    assert_eq!((k, back.batch.as_str()), (key(5), BATCH));
    // Queued again since: not twice.
    let again = enqueue::requeue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(again.queued, 0);
    // The requeued page then dead-letters for another cause: no longer
    // `permanent`, so not queued again under that cause.
    ledger::write_outcomes(
        fx.stores.curated.as_ref(),
        &[ledger::Outcome {
            doc_id: key(5).doc_id(),
            outcome: ledger::DEAD_LETTERED.into(),
            cause: Some("dequeue_count".into()),
            kind: None,
            source: "m9".into(),
            at: Utc::now() + chrono::Duration::seconds(5),
            run: "later".into(),
            message_sha256: None,
        }],
        Utc::now(),
        "later",
    )
    .await
    .unwrap();
    let third = enqueue::requeue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(
        third.skipped.get("latest_cause_differs"),
        Some(&1),
        "{third:?}"
    );
}

#[tokio::test]
async fn replays_from_quarantine_after_a_fix() {
    let fx = fixture(false).await;
    let doc = key(3).doc_id();
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    let first = fx.sync().await;
    assert_eq!(first.last_run.rejected.get("not_requested"), Some(&1));
    // The fix: the ledger row that was missing.
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    let opts = Options {
        from_quarantine: Some("not_requested".into()),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(fx.records().await.is_empty(), "quarantine emptied");
}

#[tokio::test]
async fn real_loc_batches_seed_enqueue_and_sync_with_original_case() {
    for batch in [
        "curiv_joshuaTree",
        "lu_Cypher",
        "me_Bissonnette",
        "vi_White",
        "wvu_Quote",
        &format!("nbu_{}", "A".repeat(101)),
        &format!("nbu_{}", "A".repeat(124)),
    ] {
        let fx = fixture_with_batch(true, batch).await;
        let status = sync::run(
            &fx.state,
            "test",
            &fx.stores,
            &Options {
                seed: super::seed::Options {
                    plan: "mixed-case".into(),
                    batches: vec![format!("{batch}_ver01")],
                    window: 1,
                    ..Default::default()
                },
                ..Default::default()
            },
        )
        .await
        .unwrap();
        assert_eq!(status.seed.unwrap().queued, 1, "{batch}");
        let seeded = fx
            .queue
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let seeded = usnm_ocr_contract::message::decode(&seeded.text).unwrap().0;
        assert_eq!(seeded.batch, batch);

        let report = enqueue::enqueue(
            &fx.state,
            fx.stores.curated.as_ref(),
            fx.stores.reference.as_ref(),
            &fx.queue,
            &EnqueueOptions {
                pages: vec![key(9).doc_id()],
                reason: Reason::User,
                plan: "mixed-case".into(),
                batch: Some(batch.into()),
                include_outstanding: false,
                column_cut_reread: None,
                dry_run: false,
            },
            &fx.gate().await,
            None,
        )
        .await
        .unwrap();
        assert_eq!(report.queued, 1, "{batch}: {report:?}");
        let received = fx
            .queue
            .receive(PRIORITY, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let msg = usnm_ocr_contract::message::decode(&received.text)
            .unwrap()
            .0;
        assert_eq!(msg.batch, batch);
        let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
        assert_eq!(ledger.queued[&key(9).doc_id()].batch, batch);

        for v in [1, 2] {
            let mut dead = DeadLetter::new(
                PRIORITY,
                &format!("mixed-case-{v}"),
                Some(&msg),
                Cause::Permanent,
                None,
                None,
                "no image",
                6,
                NODE,
            );
            dead.v = v;
            dead.cause = (v == 2).then_some(Cause::Permanent);
            fx.queue.send(DEADLETTER, &dead.encode()).await.unwrap();
        }
        let status = fx.sync().await;
        assert!(status.last_run.dead_letters_rejected.is_empty(), "{batch}");
        assert_eq!(status.last_run.dead_letters.values().sum::<u64>(), 2);
        let files = fx
            .stores
            .curated
            .list(&format!("{ROOT}/deadletter"))
            .await
            .unwrap();
        let body = fx.stores.curated.get(&files[0]).await.unwrap().unwrap();
        let text = String::from_utf8(body).unwrap();
        for line in text.lines() {
            let dead: DeadLetter = serde_json::from_str(line).unwrap();
            assert_eq!(dead.message.unwrap().batch, batch);
        }
    }
}

#[tokio::test]
async fn fetched_source_preserves_mixed_case_and_full_length_batches() {
    use usnm_ocr_contract::{fetched, prefetch};

    for batch in [
        "curiv_joshuaTree",
        "lu_Cypher",
        "me_Bissonnette",
        "vi_White",
        "wvu_Quote",
        &format!("nbu_{}", "A".repeat(61)),
        &format!("nbu_{}", "A".repeat(101)),
        &format!("nbu_{}", "A".repeat(124)),
    ] {
        let fx = fixture_with_batch(true, batch).await;
        let excluded = format!("excluded_{}", "B".repeat(119));
        let rows = [
            prefetch::ManifestRow::new(&key(1), batch, 1, Some("deu".into()), "detected", 0.5),
            prefetch::ManifestRow::new(&key(2), &excluded, 1, Some("deu".into()), "detected", 0.5),
        ];
        let path = format!("{}/manifest.parquet", crate::ocr_prefetch::dir("v1", None));
        fx.stores
            .curated
            .put_new(&path, prefetch::encode(&rows).unwrap(), "x")
            .await
            .unwrap();
        let pages = [fetched::Fetched {
            batch: batch.into(),
            doc_id: key(1).doc_id(),
        }]
        .into_iter()
        .collect();
        fx.out
            .put_new(
                &fetched::path("v1", NODE, "20261012T010500Z"),
                fetched::encode("v1", &pages).unwrap(),
                "x",
            )
            .await
            .unwrap();
        let status = sync::run(
            &fx.state,
            "test",
            &fx.stores,
            &Options {
                seed: super::seed::Options {
                    plan: "mixed-case-fetched".into(),
                    batches: vec![batch.into()],
                    window: 1,
                    source: super::seed::Source::Fetched,
                    ..Default::default()
                },
                ..Default::default()
            },
        )
        .await
        .unwrap();
        assert_eq!(status.seed.unwrap().queued, 1, "{batch}");
        let received = fx
            .queue
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let msg = usnm_ocr_contract::message::decode(&received.text)
            .unwrap()
            .0;
        assert_eq!(msg.batch, batch);
        assert_eq!(msg.page, key(1).to_string());
    }
}

#[tokio::test]
async fn bulk_enqueue_leaves_a_permanent_failure_alone() {
    let fx = fixture(true).await;
    let curated = fx.stores.curated.as_ref();
    let doc = key(4).doc_id();
    let at = Utc::now() - chrono::Duration::hours(2);
    let mut previous = queued(&doc, BATCH, "bulk");
    previous.queued_at = at;
    ledger::write_queued(curated, std::slice::from_ref(&previous), at, "prior")
        .await
        .unwrap();
    let failed = at + chrono::Duration::minutes(1);
    ledger::write_outcomes(
        curated,
        &[ledger::Outcome {
            doc_id: doc.clone(),
            outcome: ledger::DEAD_LETTERED.into(),
            cause: Some("permanent".into()),
            kind: None,
            source: "prior-dead-letter".into(),
            at: failed,
            run: "prior".into(),
            message_sha256: None,
        }],
        failed,
        "prior",
    )
    .await
    .unwrap();
    let l = ledger::load(curated).await.unwrap();
    assert!(l.outstanding(&doc).is_none() && l.failed_permanently(&doc));
    let opts = EnqueueOptions {
        pages: vec![doc.clone()],
        reason: Reason::Bulk,
        plan: "other-plan".into(),
        batch: None,
        include_outstanding: false,
        column_cut_reread: None,
        dry_run: false,
    };
    let bulk = enqueue::enqueue(
        &fx.state,
        curated,
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
        None,
    )
    .await
    .unwrap();
    assert_eq!(bulk.queued, 0, "{bulk:?}");
    assert_eq!(bulk.skipped.get("permanent_failure"), Some(&1));
    let l = ledger::load(curated).await.unwrap();
    assert_eq!(l.queued.get(&doc).map(|q| q.attempt), Some(1));
    // A user request is unchanged: it queues the page again.
    let user = enqueue::enqueue(
        &fx.state,
        curated,
        fx.stores.reference.as_ref(),
        &fx.queue,
        &EnqueueOptions {
            reason: Reason::User,
            ..opts.clone()
        },
        &fx.gate().await,
        None,
    )
    .await
    .unwrap();
    assert_eq!(user.queued, 1, "{user:?}");
}

#[tokio::test]
async fn enqueue_finds_the_page_and_writes_the_ledger_first() {
    let fx = fixture(true).await;
    let doc = key(4).doc_id();
    let opts = EnqueueOptions {
        pages: vec![
            doc.clone(),
            PageKey::new(JA_LCCN, day(), 1, 1).unwrap().doc_id(),
            "junk".into(),
        ],
        reason: Reason::User,
        plan: "pilot-test".into(),
        batch: None,
        include_outstanding: false,
        column_cut_reread: None,
        dry_run: false,
    };
    let r = enqueue::enqueue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
        None,
    )
    .await
    .unwrap();
    assert_eq!(r.queued, 1, "{r:?}");
    assert_eq!(r.skipped.get("japanese_title"), Some(&1));
    assert_eq!(r.skipped.get("bad_doc_id"), Some(&1));
    let m = fx
        .queue
        .receive(PRIORITY, std::time::Duration::from_secs(60))
        .await
        .unwrap()
        .unwrap();
    let (msg, k) = usnm_ocr_contract::message::decode(&m.text).unwrap();
    assert_eq!(k, key(4));
    assert_eq!((msg.batch.as_str(), msg.language.as_str()), (BATCH, "deu"));
    assert!(msg.score.is_some_and(|s| s > 0.1));
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let q = l.outstanding(&doc).unwrap();
    assert_eq!(
        (q.plan.as_str(), q.attempt, q.reason.as_str()),
        ("pilot-test", 1, "user")
    );
    // Outstanding now: not queued twice.
    let again = enqueue::enqueue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &opts,
        &fx.gate().await,
        None,
    )
    .await
    .unwrap();
    assert_eq!(again.skipped.get("outstanding"), Some(&1));
    // A send that failed after the ledger was written: queued again on request.
    let retry = enqueue::enqueue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &EnqueueOptions {
            include_outstanding: true,
            column_cut_reread: None,
            ..opts.clone()
        },
        &fx.gate().await,
        None,
    )
    .await
    .unwrap();
    assert_eq!(retry.queued, 1);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding(&doc).unwrap().attempt, 2);
    assert!(l.outstanding(&doc).unwrap().retry_message_at.is_some());
    assert!(l.outstanding(&doc).unwrap().retry_run.is_none());
    let mut answer = row(4, &GERMAN.repeat(4));
    answer.loc_text = "user".into();
    fx.node_writes(&answer, ALTO, &stamp(2)).await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .imported(&doc));
}

#[test]
fn part_names() {
    let n = checks::parse_part_name(&format!(
        "pages/{LCCN}_1890-05-03_ed-2.nuc-1.{}.parquet",
        stamp(7)
    ))
    .unwrap();
    assert_eq!(
        (n.lccn.as_str(), n.edition, n.node.as_str()),
        (LCCN, 2, "nuc-1")
    );
    assert_eq!(n.date, day());
    for bad in [
        format!("pages/{LCCN}_1890-05-03_ed-2.nuc1.20261011.parquet"),
        format!("pages/{LCCN}_1890-5-3_ed-2.nuc1.{}.parquet", stamp(1)),
        format!("pages/{LCCN}_1890-05-03_ed-02.nuc1.{}.parquet", stamp(1)),
        format!("pages/{LCCN}_1890-05-03_ed-2.nuc_1.{}.parquet", stamp(1)),
        format!(
            "pages/{LCCN}_1890-05-03_ed-2.{}.{}.parquet",
            "n".repeat(33),
            stamp(1)
        ),
        format!("alto/{LCCN}_1890-05-03_ed-2.nuc1.{}.parquet", stamp(1)),
        format!("pages/SN1_1890-05-03_ed-2.nuc1.{}.parquet", stamp(1)),
    ] {
        assert!(checks::parse_part_name(&bad).is_none(), "{bad}");
    }
    assert_eq!(
        Reject::DeadLetter("v1 has no cause").code(),
        "deadletter_v1_has_no_cause"
    );
}

#[test]
fn rule_v1_on_stored_scores() {
    let s = |lang: &str, rate: f64, head: u32| pages::Scores {
        lang: Some(lang.into()),
        decision: Some("detected".into()),
        damage_rate: Some(rate),
        function_share: None,
        head: Some(head),
    };
    assert_eq!(
        report::verdict(&s("ger", 0.1, 50), &s("ger", 0.4, 40)),
        Ok(())
    );
    assert_eq!(
        report::verdict(&s("ger", 0.38, 50), &s("ger", 0.4, 40)),
        Err("margin")
    );
    assert_eq!(
        report::verdict(&s("ger", 0.1, 30), &s("ger", 0.4, 40)),
        Err("head")
    );
    assert_eq!(
        report::verdict(&s("eng", 0.1, 50), &s("ger", 0.4, 40)),
        Err("language_differs")
    );
    let und = pages::Scores {
        lang: Some("und".into()),
        ..Default::default()
    };
    assert_eq!(report::verdict(&s("ger", 0.1, 50), &und), Ok(()));
    assert_eq!(
        report::verdict(&und, &s("ger", 0.4, 40)),
        Err("ours_undecided")
    );
    assert_eq!(
        report::engine_key(
            "tesseract/5.5.3 profile=deu_latf+deu image=sha256:3f9a route=x@r1 contract=1"
        ),
        "tesseract/5.5.3 deu_latf+deu"
    );
    assert_eq!(
        report::engine_key("tesseract-5.5.1/deu"),
        "tesseract-5.5.1/deu"
    );
}

#[tokio::test]
async fn report_counts_the_imported_pages() {
    let fx = fixture(true).await;
    let doc = key(3).doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    fx.sync().await;
    let r = report::run(
        fx.stores.curated.as_ref(),
        None,
        super::quality_db::DbHolds::Skip,
    )
    .await
    .unwrap();
    assert_eq!((r.pages.considered, r.pages.replaced), (1, 1), "{r:?}");
    assert_eq!(
        fx.stores
            .curated
            .list(&format!("{ROOT}/report"))
            .await
            .unwrap()
            .len(),
        1
    );
}

#[tokio::test]
async fn every_import_gets_loc_scores_from_curated_text() {
    // No damage tables: LoC's scores come from the curated text, for each
    // import's own pages.
    let fx = fixture(false).await;
    fx.ask(&[
        queued(&key(3).doc_id(), BATCH, "bulk"),
        queued(&key(4).doc_id(), BATCH, "bulk"),
    ])
    .await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    fx.node_writes(&row(4, &GERMAN.repeat(4)), ALTO, &stamp(2))
        .await;
    let opts = Options {
        chunk: 1,
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 2);
    let c = &fx.stores.curated;
    let mut rows = Vec::new();
    for p in c.list(&format!("{ROOT}/pages/{LCCN}")).await.unwrap() {
        let b = bytes::Bytes::from(c.get(&p).await.unwrap().unwrap());
        rows.extend(pages::read_scores(b).unwrap());
    }
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|r| r.loc.damage_rate.is_some()), "{rows:?}");
}

/// Two producers can answer a page between two syncs. Both reads are kept, each with LoC's
/// scores, so the release's choice between them has what it needs.
#[tokio::test]
async fn two_reads_of_a_page_in_one_import_are_both_kept_and_scored() {
    let fx = fixture(true).await;
    fx.ask(&[queued(&key(3).doc_id(), BATCH, "bulk")]).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    fx.node_writes(&row(3, &damaged()), ALTO, &stamp(2)).await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 2, "{:?}", status.last_run);
    assert!(status.last_run.rejected.is_empty());
    let c = &fx.stores.curated;
    let mut rows = Vec::new();
    for p in c.list(&format!("{ROOT}/pages/{LCCN}")).await.unwrap() {
        let b = bytes::Bytes::from(c.get(&p).await.unwrap().unwrap());
        rows.extend(pages::read_scores(b).unwrap());
    }
    assert_eq!(rows.len(), 2);
    assert_ne!(rows[0].ours.damage_rate, rows[1].ours.damage_rate);
    assert!(rows[0].loc.damage_rate.is_some());
    assert_eq!(rows[0].loc, rows[1].loc);
}

#[tokio::test]
async fn an_alto_already_imported_with_other_bytes_stops_the_run() {
    let fx = fixture(false).await;
    let doc = key(3).doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    // An earlier run's copy, then the node rewrote the source.
    fx.stores
        .curated
        .put_new(
            &super::alto_path(&doc, NODE, &stamp(1)),
            b"<alto/>".to_vec(),
            "x",
        )
        .await
        .unwrap();
    let err = sync::run(&fx.state, "test", &fx.stores, &Options::default())
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("other bytes"), "{err:#}");
    // Nothing was deleted.
    assert_eq!(fx.out_paths().await.len(), 2);
}

#[tokio::test]
async fn hit_requests_queue_damaged_pages_with_a_daily_cap_and_complete_the_day() {
    let fx = fixture(true).await;
    let request_day = NaiveDate::from_ymd_opt(2026, 10, 14).unwrap();
    let mut body = Vec::new();
    for doc_id in [
        key(1).doc_id(),
        key(2).doc_id(),
        key(3).doc_id(),
        key(1).doc_id(),
        PageKey::new(JA_LCCN, day(), 1, 1).unwrap().doc_id(),
    ] {
        serde_json::to_writer(&mut body, &serde_json::json!({"v": 1, "doc_id": doc_id})).unwrap();
        body.push(b'\n');
    }
    fx.requests
        .put_new("days/2026-10-14.jsonl", body, "application/x-ndjson")
        .await
        .unwrap();

    let opts = Options {
        user_daily_max: 2,
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.user_requests_queued, 2);
    assert_eq!(status.outstanding, 2);
    assert_eq!(
        fx.requests.get("days/2026-10-14.jsonl").await.unwrap(),
        Some(Vec::new())
    );
    assert!(fx
        .requests
        .exists("completed/2026-10-14.json")
        .await
        .unwrap());
    assert_eq!(
        fx.stores
            .curated
            .get("ocr-local/requests/2026-10-14/lookup.json")
            .await
            .unwrap(),
        Some(Vec::new()),
        "normal completion clears the bounded daily ID list and resolved scores"
    );
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(ledger.user_requests_for_day(request_day), 2);
    for expected in [key(1), key(2)] {
        let message = fx
            .queue
            .receive(PRIORITY, std::time::Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let (message, page) = usnm_ocr_contract::message::decode(&message.text).unwrap();
        assert_eq!(page, expected);
        assert_eq!(message.reason, Reason::User);
        assert!(message.score.is_some_and(|score| score >= 0.1));
        assert_eq!(message.queued_at().unwrap().date_naive(), request_day);
        let queued = ledger.queued.get(&expected.doc_id()).unwrap();
        assert_eq!(queued.request_day, Some(request_day));
        assert!(queued.queued_at > request_day.and_hms_opt(0, 0, 0).unwrap().and_utc());
    }
    assert!(fx
        .queue
        .receive(PRIORITY, std::time::Duration::from_millis(1))
        .await
        .unwrap()
        .is_none());
}

#[tokio::test]
async fn request_retry_skips_charged_dead_letters_and_counts_partial_successes() {
    let fx = fixture(true).await;
    let mut body = Vec::new();
    for seq in 1..=3 {
        serde_json::to_writer(
            &mut body,
            &serde_json::json!({"v":1,"doc_id":key(seq).doc_id()}),
        )
        .unwrap();
        body.push(b'\n');
    }
    fx.requests
        .put_new("days/2026-10-14.jsonl", body, "application/x-ndjson")
        .await
        .unwrap();
    let stores = Stores {
        queue: Arc::new(FailSecondQueue {
            inner: Arc::clone(&fx.queue),
            attempts: std::sync::atomic::AtomicUsize::new(0),
        }),
        ..fx.stores.clone()
    };
    let opts = Options {
        user_daily_max: 3,
        ..Options::default()
    };
    let error = sync::run(&fx.state, "test", &stores, &opts)
        .await
        .unwrap_err();
    assert!(format!("{error:#}").contains("injected second-send failure"));
    let status: Status =
        serde_json::from_slice(&fx.stores.reference.get(STATUS_PATH).await.unwrap().unwrap())
            .unwrap();
    assert_eq!(status.last_run.user_requests_queued, 1);
    assert_eq!(status.totals.user_requests_queued, 1);
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let day = NaiveDate::from_ymd_opt(2026, 10, 14).unwrap();
    assert_eq!(ledger.user_requests_for_day(day), 2);
    let charged = ledger.charged_user_requests(day);
    assert!(charged.contains(key(1).doc_id().as_str()));
    assert!(charged.contains(key(2).doc_id().as_str()));
    assert!(!charged.contains(key(3).doc_id().as_str()));

    let sent = fx
        .queue
        .receive(PRIORITY, Duration::from_secs(60))
        .await
        .unwrap()
        .unwrap();
    let (message, page) = usnm_ocr_contract::message::decode(&sent.text).unwrap();
    assert_eq!(page, key(1));
    fx.queue.delete(&sent).await.unwrap();
    let letter = DeadLetter::new(
        PRIORITY,
        &sent.id,
        Some(&message),
        Cause::Permanent,
        None,
        None,
        "no image",
        1,
        NODE,
    );
    fx.queue.send(DEADLETTER, &letter.encode()).await.unwrap();
    let resumed = sync::run(&fx.state, "test", &stores, &opts).await.unwrap();
    assert_eq!(resumed.last_run.user_requests_queued, 1);
    assert_eq!(resumed.totals.user_requests_queued, 2);
    assert_eq!(resumed.last_run.dead_letters.get("permanent"), Some(&1));
    let next = fx
        .queue
        .receive(PRIORITY, Duration::from_secs(60))
        .await
        .unwrap()
        .unwrap();
    let (_, page) = usnm_ocr_contract::message::decode(&next.text).unwrap();
    assert_eq!(
        page,
        key(3),
        "terminal A stays charged; confirmed-unsent C gets the remaining slot"
    );
    assert_eq!(fx.queue.approximate_count(PRIORITY).await.unwrap(), 1);
    assert!(fx
        .requests
        .exists("completed/2026-10-14.json")
        .await
        .unwrap());
    let final_status = sync::run(&fx.state, "test", &stores, &opts).await.unwrap();
    assert_eq!(final_status.totals.user_requests_queued, 2);
}

#[tokio::test]
async fn request_completion_failures_preserve_success_counts_and_cleanup_on_retry() {
    for path in [
        "completed/2026-10-14.json",
        "days/2026-10-14.jsonl",
        "ocr-local/requests/2026-10-14/lookup.json",
    ] {
        let fx = fixture(true).await;
        fx.requests
            .put_new(
                "days/2026-10-14.jsonl",
                serde_json::to_vec(&serde_json::json!({"v":1,"doc_id":key(1).doc_id()})).unwrap(),
                "application/x-ndjson",
            )
            .await
            .unwrap();
        let mut stores = fx.stores.clone();
        let checkpoint = path.starts_with("ocr-local/");
        let failing: Arc<dyn ObjectStore> = Arc::new(FailWriteStore {
            inner: Arc::clone(if checkpoint {
                &fx.stores.curated
            } else {
                &fx.requests
            }),
            path,
            empty_only: checkpoint,
            failed: std::sync::atomic::AtomicBool::new(false),
        });
        if checkpoint {
            stores.curated = failing;
        } else {
            stores.requests = Some(failing);
        }
        let error = sync::run(&fx.state, "test", &stores, &Options::default())
            .await
            .unwrap_err();
        assert!(format!("{error:#}").contains("injected completion failure"));
        let published: Status =
            serde_json::from_slice(&fx.stores.reference.get(STATUS_PATH).await.unwrap().unwrap())
                .unwrap();
        assert_eq!(published.last_run.user_requests_queued, 1, "{path}");
        assert_eq!(published.totals.user_requests_queued, 1, "{path}");
        let resumed = sync::run(&fx.state, "test", &stores, &Options::default())
            .await
            .unwrap();
        assert_eq!(resumed.last_run.user_requests_queued, 0);
        assert_eq!(resumed.totals.user_requests_queued, 1);
        assert_eq!(fx.queue.approximate_count(PRIORITY).await.unwrap(), 1);
        assert_eq!(
            fx.stores
                .curated
                .get("ocr-local/requests/2026-10-14/lookup.json")
                .await
                .unwrap(),
            Some(Vec::new())
        );
        assert_eq!(
            fx.requests.get("days/2026-10-14.jsonl").await.unwrap(),
            Some(Vec::new())
        );
    }
}

#[tokio::test]
async fn failed_request_sends_keep_the_day_for_unsent_retry_and_charge_only_sent_pages() {
    let fx = fixture(true).await;
    let request_day = NaiveDate::from_ymd_opt(2026, 10, 14).unwrap();
    let mut body = Vec::new();
    for doc_id in [key(1).doc_id(), key(2).doc_id(), key(3).doc_id()] {
        serde_json::to_writer(&mut body, &serde_json::json!({"v": 1, "doc_id": doc_id})).unwrap();
        body.push(b'\n');
    }
    fx.requests
        .put_new("days/2026-10-14.jsonl", body, "application/x-ndjson")
        .await
        .unwrap();
    let flaky: Arc<dyn Queue> = Arc::new(FailFirstQueue {
        inner: Arc::clone(&fx.queue),
        failed: std::sync::atomic::AtomicBool::new(false),
    });
    let stores = Stores {
        queue: Arc::clone(&flaky),
        ..fx.stores.clone()
    };
    let opts = Options {
        user_daily_max: 3,
        ..Options::default()
    };

    let first = sync::run(&fx.state, "test", &stores, &opts).await;
    assert!(first.is_err());
    assert!(fx.requests.exists("days/2026-10-14.jsonl").await.unwrap());
    assert!(!fx
        .requests
        .exists("completed/2026-10-14.json")
        .await
        .unwrap());
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(ledger.user_requests_for_day(request_day), 1);

    let second = sync::run(&fx.state, "test", &stores, &opts).await.unwrap();
    assert_eq!(second.last_run.user_requests_queued, 2);
    assert_eq!(
        fx.requests.get("days/2026-10-14.jsonl").await.unwrap(),
        Some(Vec::new())
    );
    assert!(fx
        .requests
        .exists("completed/2026-10-14.json")
        .await
        .unwrap());
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(ledger.user_requests_for_day(request_day), 3);
    assert_eq!(
        fx.queue.approximate_count(PRIORITY).await.unwrap(),
        2,
        "the ambiguous first send remains charged but is not duplicated"
    );
}

#[tokio::test]
async fn completed_request_days_are_tombstoned_without_spending_the_next_days_slot() {
    let fx = fixture(true).await;
    let day = NaiveDate::from_ymd_opt(2026, 10, 14).unwrap();
    for completed_day in ["2026-10-13", "2026-10-14"] {
        fx.stores
            .curated
            .put(
                &format!("ocr-local/requests/{completed_day}/lookup.json"),
                b"previous daily IDs and scores".to_vec(),
                "application/json",
            )
            .await
            .unwrap();
    }
    fx.requests
        .put_new("days/2026-10-13.jsonl", Vec::new(), "application/x-ndjson")
        .await
        .unwrap();
    fx.requests
        .put_new(
            "completed/2026-10-13.json",
            br#"{"v":1}"#.to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    let body = serde_json::to_vec(&serde_json::json!({
        "v": 1,
        "doc_id": key(1).doc_id()
    }))
    .unwrap();
    fx.requests
        .put_new("days/2026-10-14.jsonl", body, "application/x-ndjson")
        .await
        .unwrap();
    fx.requests
        .put_new(
            "completed/2026-10-14.json",
            br#"{"v":1}"#.to_vec(),
            "application/json",
        )
        .await
        .unwrap();

    fx.requests
        .put_new(
            "days/2026-10-15.jsonl",
            serde_json::to_vec(&serde_json::json!({"v": 1, "doc_id":key(2).doc_id()})).unwrap(),
            "application/x-ndjson",
        )
        .await
        .unwrap();
    let status = fx.sync().await;
    assert_eq!(status.last_run.user_requests_queued, 1);
    for completed_day in ["2026-10-13", "2026-10-14"] {
        assert_eq!(
            fx.stores
                .curated
                .get(&format!("ocr-local/requests/{completed_day}/lookup.json"))
                .await
                .unwrap(),
            Some(Vec::new()),
            "cleanup clears checkpoints even when the day payload is already empty"
        );
    }
    assert_eq!(
        fx.requests.get("days/2026-10-14.jsonl").await.unwrap(),
        Some(Vec::new())
    );
    assert!(!fx
        .requests
        .put_new(
            "days/2026-10-14.jsonl",
            b"stale aggregate from a concurrent API close".to_vec(),
            "application/x-ndjson"
        )
        .await
        .unwrap());
    assert_eq!(
        fx.queue.approximate_count(PRIORITY).await.unwrap(),
        1,
        "the durable marker prevents a consumed day from replaying"
    );
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .user_requests_for_day(day),
        0
    );
}

#[tokio::test]
async fn request_deadline_marks_unattempted_pages_unsent_and_recovers_next_run() {
    let fx = fixture(true).await;
    let mut body = Vec::new();
    for seq in 1..=3 {
        serde_json::to_writer(
            &mut body,
            &serde_json::json!({"v":1,"doc_id":key(seq).doc_id()}),
        )
        .unwrap();
        body.push(b'\n');
    }
    fx.requests
        .put_new("days/2026-10-14.jsonl", body, "application/x-ndjson")
        .await
        .unwrap();
    let stores = Stores {
        queue: Arc::new(StallAfterFirstQueue {
            inner: Arc::clone(&fx.queue),
            sent: std::sync::atomic::AtomicBool::new(false),
        }),
        ..fx.stores.clone()
    };
    let options = Options {
        user_daily_max: 3,
        deadline: Some(tokio::time::Instant::now() + Duration::from_secs(1)),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &stores, &options)
        .await
        .unwrap();
    assert_eq!(status.last_run.user_requests_queued, 1);
    assert_eq!(
        status.outstanding, 2,
        "successful and ambiguous sends stay outstanding"
    );
    assert!(!fx
        .requests
        .exists("completed/2026-10-14.json")
        .await
        .unwrap());
    assert!(!fx
        .requests
        .get("days/2026-10-14.jsonl")
        .await
        .unwrap()
        .unwrap()
        .is_empty());
    let before = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(before.outcomes[&key(3).doc_id()].outcome, ledger::NOT_SENT);
    assert_eq!(
        before.user_requests_for_day(NaiveDate::from_ymd_opt(2026, 10, 14).unwrap()),
        2
    );

    let resumed = sync::run(
        &fx.state,
        "test",
        &fx.stores,
        &Options {
            user_daily_max: 3,
            ..Options::default()
        },
    )
    .await
    .unwrap();
    assert_eq!(resumed.last_run.user_requests_queued, 1);
    assert_eq!(resumed.outstanding, 3);
    assert_eq!(fx.queue.approximate_count(PRIORITY).await.unwrap(), 2);
    assert_eq!(
        fx.requests.get("days/2026-10-14.jsonl").await.unwrap(),
        Some(Vec::new())
    );
}

#[tokio::test]
async fn request_failure_publishes_completed_import_counts_before_returning_the_error() {
    let fx = fixture(true).await;
    fx.ask(&[queued(&key(3).doc_id(), BATCH, "bulk")]).await;
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    fx.requests
        .put_new(
            "days/2026-10-14.jsonl",
            serde_json::to_vec(&serde_json::json!({"v":1,"doc_id":key(1).doc_id()})).unwrap(),
            "application/x-ndjson",
        )
        .await
        .unwrap();
    let stores = Stores {
        queue: Arc::new(FailFirstQueue {
            inner: Arc::clone(&fx.queue),
            failed: std::sync::atomic::AtomicBool::new(false),
        }),
        ..fx.stores.clone()
    };
    let err = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap_err();
    assert!(
        format!("{err:#}").contains("injected first-send failure"),
        "{err:#}"
    );
    assert!(
        fx.out_paths().await.is_empty(),
        "successful import deleted its source"
    );
    let published: Status =
        serde_json::from_slice(&fx.stores.reference.get(STATUS_PATH).await.unwrap().unwrap())
            .unwrap();
    assert_eq!(published.last_run.imported, 1);
    assert_eq!(published.totals.imported, 1);
    assert_eq!(
        published.outstanding, 1,
        "ambiguous request send is reflected in status"
    );
    let resumed = fx.sync().await;
    assert_eq!(resumed.last_run.imported, 0);
    assert_eq!(
        resumed.totals.imported, 1,
        "completed import remains counted exactly once"
    );
}

/// The runs record a worker writes for `page` (13 §13.8.3).
fn runs_row(page: &OverlayRow, stamp: &str) -> usnm_ocr_contract::runs::RunRecord {
    usnm_ocr_contract::runs::RunRecord {
        run_id: format!("{NODE}.{stamp}"),
        doc_id: page.key.doc_id(),
        node: NODE.into(),
        worker_version: "0.1.0+1dcc5c3".into(),
        contract: 1,
        ocr_engine: page.ocr_engine.clone(),
        engine_id: "tesseract-5.5".into(),
        family: "tesseract".into(),
        engine_version: "5.5.3".into(),
        adapter: "usnm-ocr-adapter-tesseract 0.1.0 (rust)".into(),
        image_ref: "local".into(),
        image_digest: "sha256:3f9a".into(),
        models_digest: "sha256:8c2d".into(),
        models_json: "{}".into(),
        profile: "deu".into(),
        options_json: "{\"psm\":3}".into(),
        scale: 1.0,
        tiles: 0,
        route_id: "german-pre1920".into(),
        routing_version: 1,
        routing_digest: None,
        candidate_rank: 0,
        selection: Some("route".into()),
        selected: true,
        status: "ok".into(),
        error_kind: None,
        seconds_wall: 41.5,
        seconds_cpu: Some(40.25),
        peak_mem_mb: Some(512.0),
        instance_peak_mem_mb: None,
        oom: false,
        instance_restarts: 0,
        model_load_seconds: Some(0.5),
        models_loaded: "per_page".into(),
        cold_start: true,
        image_sha256: "02".into(),
        image_width: 5412,
        image_height: 7208,
        dpi: 300,
        dpi_source: "assumed".into(),
        granularity: "word".into(),
        reading_order: None,
        markup: "none".into(),
        blocks: Some(12),
        lines: Some(400),
        words: Some(6034),
        mean_conf: Some(0.71),
        text_chars: Some(30000),
        text_sha256: Some("ab".into()),
        engine_stats_json: "{}".into(),
        damage_before: Some(0.62),
        damage_after: None,
        language: "deu".into(),
        script: Some("Latf".into()),
        reason: "bulk".into(),
        queued_at: None,
        node_finished_at: "2026-10-20T14:04:31.123456Z".parse().unwrap(),
    }
}

impl Fx {
    /// What a worker writes for a page since #307: its ALTO, its runs
    /// record (`runs`'s bytes), then its part.
    async fn node_writes_with_runs(
        &self,
        row: &OverlayRow,
        runs: Vec<u8>,
        stamp: &str,
    ) -> (String, String, String) {
        let k = &row.key;
        let issue = format!("{}_{}_ed-{}", k.lccn, k.date.format("%Y-%m-%d"), k.edition);
        let alto_path = format!("alto/{}.{NODE}.{stamp}.xml", k.doc_id());
        let runs_path = format!("runs/{issue}.{NODE}.{stamp}.parquet");
        let part_path = format!("pages/{issue}.{NODE}.{stamp}.parquet");
        for (path, bytes) in [
            (&alto_path, ALTO.as_bytes().to_vec()),
            (&runs_path, runs),
            (
                &part_path,
                usnm_overlay::write_part(std::slice::from_ref(row)).unwrap(),
            ),
        ] {
            assert!(self.out.put_new(path, bytes, "x").await.unwrap());
        }
        (alto_path, runs_path, part_path)
    }
}

#[tokio::test]
async fn imports_a_page_with_its_runs_record() {
    let fx = fixture(false).await;
    let page = row(3, &GERMAN.repeat(4));
    let doc = page.key.doc_id();
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    let record = runs_row(&page, &stamp(1));
    let bytes = usnm_ocr_contract::runs::write(std::slice::from_ref(&record)).unwrap();
    let (alto_src, runs_src, part_src) = fx.node_writes_with_runs(&page, bytes, &stamp(1)).await;

    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(
        fx.out.list("runs").await.unwrap().is_empty(),
        "runs record consumed"
    );
    assert!(fx.out_paths().await.is_empty());

    // The curated copy: the checked rows, with the part's server time.
    let c = &fx.stores.curated;
    let dest = super::runs_path(&format!("{LCCN}_1890-05-03_ed-1"), NODE, &stamp(1));
    assert_eq!(
        c.list(&format!("{ROOT}/runs")).await.unwrap(),
        vec![dest.clone()]
    );
    let curated = c.get(&dest).await.unwrap().unwrap();
    let reader = parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder::try_new(
        bytes::Bytes::from(curated),
    )
    .unwrap();
    assert_eq!(
        reader.schema().fields(),
        usnm_ocr_contract::runs::curated_schema().fields()
    );
    let batch = reader.build().unwrap().next().unwrap().unwrap();
    assert_eq!(batch.num_rows(), 1);
    let parts = c.list(&format!("{ROOT}/pages/{LCCN}")).await.unwrap();
    let overlay =
        usnm_overlay::read_part(bytes::Bytes::from(c.get(&parts[0]).await.unwrap().unwrap()))
            .unwrap();
    let ocred_at = batch
        .column_by_name("ocred_at")
        .unwrap()
        .as_any()
        .downcast_ref::<arrow_array::TimestampMicrosecondArray>()
        .unwrap()
        .value(0);
    assert_eq!(ocred_at, overlay[0].ocred_at);

    let records = c.list(&format!("{ROOT}/import")).await.unwrap();
    let rec: ImportRecord =
        serde_json::from_slice(&c.get(&records[0]).await.unwrap().unwrap()).unwrap();
    let mut srcs: Vec<&str> = rec.sources.iter().map(|s| s.path.as_str()).collect();
    srcs.sort();
    assert_eq!(
        srcs,
        [alto_src.as_str(), part_src.as_str(), runs_src.as_str()]
    );
}

/// Check 7: each way a runs record can fail, and the record goes to
/// quarantine with its part and ALTO.
#[tokio::test]
async fn check_7_refuses_a_bad_runs_record() {
    type Case = (&'static str, Box<dyn Fn(&OverlayRow) -> Vec<u8>>);
    let write =
        |r: usnm_ocr_contract::runs::RunRecord| usnm_ocr_contract::runs::write(&[r]).unwrap();
    let cases: Vec<Case> = vec![
        ("runs_unreadable", Box::new(|_| b"not parquet".to_vec())),
        (
            "runs_too_large",
            Box::new(|_| vec![0u8; checks::MAX_PART_BYTES as usize + 1]),
        ),
        (
            "runs_mismatch",
            Box::new(move |p| {
                let mut r = runs_row(p, &stamp(1));
                r.run_id = format!("{NODE}.{}", stamp(9));
                write(r)
            }),
        ),
        (
            "runs_mismatch",
            Box::new(move |p| {
                let mut r = runs_row(p, &stamp(1));
                r.doc_id = key(4).doc_id();
                write(r)
            }),
        ),
        (
            "runs_mismatch",
            Box::new(move |p| {
                let mut r = runs_row(p, &stamp(1));
                r.node = "node2".into();
                write(r)
            }),
        ),
        (
            "runs_engine",
            Box::new(move |p| {
                let mut r = runs_row(p, &stamp(1));
                r.ocr_engine = "tesseract-5.4.0/deu".into();
                write(r)
            }),
        ),
    ];
    for (code, bad) in cases {
        let fx = fixture(false).await;
        let page = row(3, &GERMAN.repeat(4));
        fx.ask(&[queued(&page.key.doc_id(), BATCH, "bulk")]).await;
        let (alto_src, runs_src, part_src) =
            fx.node_writes_with_runs(&page, bad(&page), &stamp(1)).await;
        let status = fx.sync().await;
        assert_eq!(status.last_run.imported, 0, "{code}");
        assert_eq!(
            status.last_run.rejected.get(code),
            Some(&1),
            "{code}: {:?}",
            status.last_run
        );
        assert!(fx.out.list("runs").await.unwrap().is_empty(), "{code}");
        assert!(fx.out_paths().await.is_empty(), "{code}");
        let mut kept: Vec<(String, String, bool)> = fx
            .records()
            .await
            .into_iter()
            .map(|r| (r.kind, r.source, r.content.is_some()))
            .collect();
        kept.sort();
        let too_large = code == "runs_too_large";
        assert_eq!(
            kept,
            [
                (quarantine::ALTO.to_owned(), alto_src, true),
                (quarantine::PART.to_owned(), part_src, true),
                (quarantine::RUNS.to_owned(), runs_src, !too_large),
            ],
            "{code}"
        );
        assert!(fx
            .stores
            .curated
            .list(&format!("{ROOT}/runs"))
            .await
            .unwrap()
            .is_empty());
    }
}

/// A runs record quarantined with its part comes back with it.
#[tokio::test]
async fn a_replay_puts_the_runs_record_back_too() {
    let fx = fixture(false).await;
    let page = row(3, &GERMAN.repeat(4));
    let bytes = usnm_ocr_contract::runs::write(&[runs_row(&page, &stamp(1))]).unwrap();
    fx.node_writes_with_runs(&page, bytes, &stamp(1)).await;
    let first = fx.sync().await;
    assert_eq!(first.last_run.rejected.get("not_requested"), Some(&1));
    assert_eq!(fx.records().await.len(), 3);
    fx.ask(&[queued(&page.key.doc_id(), BATCH, "bulk")]).await;
    let opts = Options {
        from_quarantine: Some("not_requested".into()),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(fx.records().await.is_empty());
    assert_eq!(
        fx.stores
            .curated
            .list(&format!("{ROOT}/runs"))
            .await
            .unwrap()
            .len(),
        1
    );
}

impl Fx {
    /// A page with a good runs record, quarantined as `not_requested`, and
    /// its ledger row then written: ready to replay.
    async fn quarantined_with_runs(&self) -> OverlayRow {
        let page = row(3, &GERMAN.repeat(4));
        let bytes = usnm_ocr_contract::runs::write(&[runs_row(&page, &stamp(1))]).unwrap();
        self.node_writes_with_runs(&page, bytes, &stamp(1)).await;
        let first = self.sync().await;
        assert_eq!(first.last_run.rejected.get("not_requested"), Some(&1));
        self.ask(&[queued(&page.key.doc_id(), BATCH, "bulk")]).await;
        page
    }

    async fn replay(
        &self,
        out: &dyn ObjectStore,
        reason: &str,
    ) -> anyhow::Result<quarantine::Replayed> {
        quarantine::replay(self.stores.quarantine.as_ref(), out, &self.queue, reason).await
    }

    async fn all_out(&self) -> Vec<String> {
        let mut v = self.out_paths().await;
        v.extend(self.out.list("runs").await.unwrap());
        v.sort();
        v
    }

    /// The quarantine record paths, by kind.
    async fn record_paths(&self) -> Vec<(String, String)> {
        let mut out = Vec::new();
        for p in self.stores.quarantine.list(quarantine::TOP).await.unwrap() {
            if p.ends_with(".reason.json") {
                let b = self.stores.quarantine.get(&p).await.unwrap().unwrap();
                let r: Record = serde_json::from_slice(&b).unwrap();
                out.push((r.kind, p));
            }
        }
        out
    }
}

/// A part's record names its ALTO and runs record.
#[tokio::test]
async fn a_quarantined_part_names_its_companions() {
    let fx = fixture(false).await;
    let page = row(3, &GERMAN.repeat(4));
    let bytes = usnm_ocr_contract::runs::write(&[runs_row(&page, &stamp(1))]).unwrap();
    let (alto_src, runs_src, _) = fx.node_writes_with_runs(&page, bytes, &stamp(1)).await;
    fx.sync().await;
    let part = fx
        .records()
        .await
        .into_iter()
        .find(|r| r.kind == quarantine::PART)
        .unwrap();
    assert_eq!(part.companions, [alto_src, runs_src]);
}

/// A runs record over the size limit isn't kept, so its part can never be
/// replayed: it would pass as one from a worker without runs records.
#[tokio::test]
async fn a_replay_keeps_a_part_whose_runs_record_was_too_large() {
    let fx = fixture(false).await;
    let page = row(3, &GERMAN.repeat(4));
    fx.ask(&[queued(&page.key.doc_id(), BATCH, "bulk")]).await;
    let big = vec![0u8; checks::MAX_PART_BYTES as usize + 1];
    fx.node_writes_with_runs(&page, big, &stamp(1)).await;
    let first = fx.sync().await;
    assert_eq!(first.last_run.rejected.get("runs_too_large"), Some(&1));

    let r = fx.replay(fx.out.as_ref(), "runs_too_large").await.unwrap();
    assert_eq!(r.incomplete, 1, "{r:?}");
    assert_eq!((r.parts, r.alto, r.runs), (0, 0, 0), "{r:?}");
    assert!(fx.all_out().await.is_empty(), "nothing put back");
    assert_eq!(fx.records().await.len(), 3, "all kept in quarantine");

    let opts = Options {
        from_quarantine: Some("runs_too_large".into()),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 0, "{:?}", status.last_run);
    assert_eq!(fx.records().await.len(), 3);
}

/// A part whose runs record's quarantine entry is gone (a stop between the
/// part's record and the runs record's) stays in quarantine.
#[tokio::test]
async fn a_replay_keeps_a_part_whose_runs_record_is_missing() {
    let fx = fixture(false).await;
    fx.quarantined_with_runs().await;
    let q = &fx.stores.quarantine;
    let etags: std::collections::HashMap<String, String> = q
        .list_info(quarantine::TOP)
        .await
        .unwrap()
        .into_iter()
        .map(|i| (i.path, i.etag))
        .collect();
    for (kind, path) in fx.record_paths().await {
        if kind == quarantine::RUNS {
            let r: Record = serde_json::from_slice(&q.get(&path).await.unwrap().unwrap()).unwrap();
            for p in [r.content.unwrap(), path] {
                assert!(q.delete_if_match(&p, &etags[&p]).await.unwrap());
            }
        }
    }
    let r = fx.replay(fx.out.as_ref(), "not_requested").await.unwrap();
    assert_eq!(r.incomplete, 1, "{r:?}");
    assert_eq!(r.alto, 0, "the ALTO stays with its part: {r:?}");
    assert!(fx.all_out().await.is_empty());
    assert_eq!(fx.records().await.len(), 2);
}

/// `ocr-out` that refuses parts, to stop a replay midway.
#[derive(Debug)]
struct NoParts(Arc<dyn ObjectStore>);

#[async_trait::async_trait]
impl ObjectStore for NoParts {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.0.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        if path.starts_with("pages/") {
            return Err(usnm_store::StoreError::Io("stopped".into()));
        }
        self.0.put_new(path, body, content_type).await
    }
    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.0.put(path, body, content_type).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.0.list(prefix).await
    }
}

/// A replay stopped before the part leaves its ALTO and runs record in
/// `ocr-out` and every entry in quarantine; never a part without its runs
/// record. The next replay finishes it.
#[tokio::test]
async fn an_interrupted_replay_never_leaves_a_part_without_its_runs_record() {
    let fx = fixture(false).await;
    fx.quarantined_with_runs().await;
    let stopped = NoParts(Arc::clone(&fx.out));
    assert!(fx.replay(&stopped, "not_requested").await.is_err());
    let out = fx.all_out().await;
    assert!(out.iter().any(|p| p.starts_with("runs/")), "{out:?}");
    assert!(!out.iter().any(|p| p.starts_with("pages/")), "{out:?}");
    assert_eq!(fx.records().await.len(), 3);

    // A normal pass meanwhile imports nothing.
    assert_eq!(fx.sync().await.last_run.imported, 0);

    let opts = Options {
        from_quarantine: Some("not_requested".into()),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(fx.records().await.is_empty());
    assert_eq!(
        fx.stores
            .curated
            .list(&format!("{ROOT}/runs"))
            .await
            .unwrap()
            .len(),
        1
    );
}

/// A part's record from before companions were named replays as before.
#[tokio::test]
async fn a_legacy_part_record_replays_on_its_own() {
    let fx = fixture(false).await;
    let doc = key(3).doc_id();
    fx.node_writes(&row(3, &GERMAN.repeat(4)), ALTO, &stamp(1))
        .await;
    fx.sync().await;
    let q = &fx.stores.quarantine;
    for (kind, path) in fx.record_paths().await {
        if kind == quarantine::PART {
            let mut v: serde_json::Value =
                serde_json::from_slice(&q.get(&path).await.unwrap().unwrap()).unwrap();
            assert!(v.as_object_mut().unwrap().remove("companions").is_some());
            q.put(&path, serde_json::to_vec(&v).unwrap(), "application/json")
                .await
                .unwrap();
        }
    }
    fx.ask(&[queued(&doc, BATCH, "bulk")]).await;
    let opts = Options {
        from_quarantine: Some("not_requested".into()),
        ..Options::default()
    };
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    assert!(fx.records().await.is_empty());
}

/// Counts what a load fetches from the store.
#[derive(Debug)]
struct CountingStore {
    inner: Arc<dyn ObjectStore>,
    gets: std::sync::atomic::AtomicUsize,
}

#[async_trait]
impl ObjectStore for CountingStore {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.gets.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.inner.put_new(path, body, content_type).await
    }
    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.inner.put(path, body, content_type).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

#[tokio::test]
async fn a_cached_load_fetches_only_new_files_and_matches_a_full_load() {
    let dir = tempfile::tempdir().unwrap();
    let curated = CountingStore {
        inner: open(dir.path(), "curated"),
        gets: Default::default(),
    };
    let cache = dir.path().join("cache");
    std::fs::create_dir(&cache).unwrap();
    let outcome = |page: &str, run: &str, at| ledger::Outcome {
        doc_id: page.into(),
        outcome: ledger::IMPORTED.into(),
        cause: None,
        kind: None,
        source: format!("{page}.parquet"),
        at,
        run: run.into(),
        message_sha256: None,
    };
    let at = DateTime::from_timestamp(1_790_000_000, 0).unwrap();
    ledger::write_outcomes(&curated, &[outcome("a", "one", at)], at, "one")
        .await
        .unwrap();
    ledger::write_outcomes(&curated, &[outcome("b", "two", at)], at, "two")
        .await
        .unwrap();
    let gets = || curated.gets.load(std::sync::atomic::Ordering::SeqCst);

    let first = ledger::load_cached(&curated, Some(&cache)).await.unwrap();
    assert_eq!(gets(), 2);
    let second = ledger::load_cached(&curated, Some(&cache)).await.unwrap();
    assert_eq!(gets(), 2, "nothing new, so nothing is fetched");
    assert_eq!(first.outcomes, second.outcomes);

    let later = at + chrono::Duration::minutes(1);
    ledger::write_outcomes(&curated, &[outcome("c", "three", later)], later, "three")
        .await
        .unwrap();
    let third = ledger::load_cached(&curated, Some(&cache)).await.unwrap();
    assert_eq!(gets(), 3, "a new file is fetched, once");
    assert!(third.outcomes.contains_key("c"));
    let full = ledger::load_cached(&curated, None).await.unwrap();
    assert_eq!(third.outcomes, full.outcomes);
}

/// Answers `get`s in the reverse of the order they came in: each waits for the ones after it, up
/// to `n` of them. Reads made one at a time would never end.
#[derive(Debug)]
struct LastFirst {
    inner: Arc<dyn ObjectStore>,
    n: usize,
    started: std::sync::atomic::AtomicUsize,
    answered: tokio::sync::watch::Sender<usize>,
}

#[async_trait::async_trait]
impl ObjectStore for LastFirst {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        let nth = self
            .started
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let mut answered = self.answered.subscribe();
        answered
            .wait_for(|done| *done >= self.n - 1 - nth)
            .await
            .unwrap();
        let bytes = self.inner.get(path).await;
        self.answered.send_modify(|done| *done += 1);
        bytes
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.inner.put_new(path, body, content_type).await
    }
    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.inner.put(path, body, content_type).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

/// The ledger's files are read several at a time and merged in the order listed, whichever
/// answers first: of two rows of a page with the same time, the last one listed is kept.
#[tokio::test]
async fn a_load_reads_files_together_and_merges_them_in_the_order_listed() {
    let dir = tempfile::tempdir().unwrap();
    let inner = open(dir.path(), "curated");
    let at = DateTime::from_timestamp(1_790_000_000, 0).unwrap();
    for n in 1..=8 {
        let row = Queued {
            attempt: n,
            queued_at: at,
            ..queued("page", BATCH, "ocr_bad")
        };
        ledger::write_queued(inner.as_ref(), &[row], at, &format!("run-{n}"))
            .await
            .unwrap();
    }
    // Read one at a time, in the order listed.
    let mut one_by_one = ledger::Tracked::default();
    for listed in ledger::list_files(inner.as_ref()).await.unwrap() {
        let file = ledger::read_file(inner.as_ref(), listed, None).await;
        assert!(one_by_one.merge(file.unwrap()));
    }
    let curated = LastFirst {
        inner,
        n: 8,
        started: Default::default(),
        answered: tokio::sync::watch::channel(0).0,
    };
    let loaded = tokio::time::timeout(
        std::time::Duration::from_secs(30),
        ledger::load_cached(&curated, None),
    )
    .await
    .expect("the files are read together")
    .unwrap();
    assert_eq!(loaded.queued, one_by_one.ledger.queued);
    assert_eq!(loaded.attempts, one_by_one.ledger.attempts);
}

/// Holds every `get` until `n` have started, so that many tasks miss the cache together.
#[derive(Debug)]
struct GatedStore {
    inner: Arc<dyn ObjectStore>,
    gate: tokio::sync::Barrier,
}

#[async_trait]
impl ObjectStore for GatedStore {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.gate.wait().await;
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.inner.put_new(path, body, content_type).await
    }
    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.inner.put(path, body, content_type).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tasks_that_miss_the_cache_together_all_read_the_file() {
    const TASKS: usize = 16;
    let dir = tempfile::tempdir().unwrap();
    let store = open(dir.path(), "curated");
    let at = DateTime::from_timestamp(1_790_000_000, 0).unwrap();
    let outcome = ledger::Outcome {
        doc_id: "a".into(),
        outcome: ledger::IMPORTED.into(),
        cause: None,
        kind: None,
        source: "a.parquet".into(),
        at,
        run: "one".into(),
        message_sha256: None,
    };
    ledger::write_outcomes(store.as_ref(), &[outcome], at, "one")
        .await
        .unwrap();
    let curated = Arc::new(GatedStore {
        inner: store,
        gate: tokio::sync::Barrier::new(TASKS),
    });
    let cache = Arc::new(dir.path().join("cache"));
    std::fs::create_dir(cache.as_ref()).unwrap();
    let listed = ledger::list_files(curated.as_ref()).await.unwrap();
    assert_eq!(listed.len(), 1);

    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..TASKS {
        let (curated, cache, listed) = (curated.clone(), cache.clone(), listed[0].clone());
        tasks.spawn(async move {
            ledger::read_file(curated.as_ref(), listed, Some(cache.as_ref())).await
        });
    }
    while let Some(read) = tasks.join_next().await {
        read.unwrap().expect("every task reads the file");
    }
    let left: Vec<_> = std::fs::read_dir(cache.as_ref())
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    assert_eq!(
        left.len(),
        1,
        "one cached copy and no partial files: {left:?}"
    );
}

// The scan gate: nothing goes on the OCR queues unless its scan is held.

/// Publish a fetched list newer than the fixture's, holding these
/// `nbu_gage` pages.
async fn hold_scans(fx: &Fx, stamp: &str, seqs: &[u16]) {
    use usnm_ocr_contract::fetched::{encode, path, Fetched};
    let set = seqs
        .iter()
        .map(|&s| Fetched {
            batch: BATCH.into(),
            doc_id: key(s).doc_id(),
        })
        .collect();
    assert!(fx
        .out
        .put_new(
            &path("v1", "node2", stamp),
            encode("v1", &set).unwrap(),
            "x"
        )
        .await
        .unwrap());
}

/// Remove the fixture's list that holds every page: no list at all.
async fn no_fetched_list(fx: &Fx) {
    let path = usnm_ocr_contract::fetched::path("v1", "node0", "20261001T000000Z");
    let info = fx.out.list_info("fetched/v1").await.unwrap();
    let info = info.iter().find(|i| i.path == path).unwrap();
    assert!(fx.out.delete_if_match(&path, &info.etag).await.unwrap());
}

async fn ask_for(fx: &Fx, seqs: &[u16], dry_run: bool) -> enqueue::QueueReport {
    enqueue::enqueue(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        &fx.queue,
        &EnqueueOptions {
            pages: seqs.iter().map(|&s| key(s).doc_id()).collect(),
            reason: Reason::User,
            plan: "scan-gate".into(),
            batch: None,
            include_outstanding: false,
            column_cut_reread: None,
            dry_run,
        },
        &fx.gate().await,
        None,
    )
    .await
    .unwrap()
}

/// Every message on a queue, taken off it.
async fn take_all(fx: &Fx, queue: &str) -> Vec<PageKey> {
    let mut out = Vec::new();
    while let Some(m) = fx
        .queue
        .receive(queue, Duration::from_secs(1800))
        .await
        .unwrap()
    {
        out.push(usnm_ocr_contract::message::decode(&m.text).unwrap().1);
        fx.queue.delete(&m).await.unwrap();
    }
    out
}

async fn awaiting_files(fx: &Fx) -> Vec<String> {
    fx.stores
        .curated
        .list(&format!("{ROOT}/awaiting"))
        .await
        .unwrap()
}

#[tokio::test]
async fn scan_gate_sends_held_pages_and_the_rest_once_their_scans_are_held() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;

    let r = ask_for(&fx, &[4, 5], false).await;
    assert_eq!(r.queued, 1, "{r:?}");
    assert_eq!(r.skipped.get(super::scan_gate::AWAITING_SCAN), Some(&1));
    // The held page is sent; the other has its ledger row and waits.
    assert_eq!(take_all(&fx, PRIORITY).await, [key(4)]);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&key(4).doc_id()).is_some());
    let waiting = l.outstanding(&key(5).doc_id()).unwrap().clone();
    let files = awaiting_files(&fx).await;
    assert_eq!(files.len(), 1);
    let body = fx.stores.curated.get(&files[0]).await.unwrap().unwrap();
    let record: super::scan_gate::Awaiting = serde_json::from_slice(body.trim_ascii()).unwrap();
    assert_eq!(
        (record.doc_id.as_str(), record.queued_at),
        (waiting.doc_id.as_str(), waiting.queued_at)
    );

    // Still not held: the next sync sends nothing.
    let status = fx.sync().await;
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.awaiting), (0, 1), "{gate:?}");
    assert!(take_all(&fx, PRIORITY).await.is_empty());

    // Held now: the next sync sends it, once.
    hold_scans(&fx, "20261003T000000Z", &[4, 5]).await;
    let status = fx.sync().await;
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.awaiting), (1, 0), "{gate:?}");
    assert_eq!(status.last_run.awaiting_released, 1);
    assert_eq!(take_all(&fx, PRIORITY).await, [key(5)]);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let sent = l.outstanding(&key(5).doc_id()).unwrap();
    assert!(sent.queued_at > waiting.queued_at);
    assert_eq!(
        (sent.plan.as_str(), sent.reason.as_str()),
        ("scan-gate", "user")
    );

    // Its record is spent: deleted, and never sent again.
    assert!(awaiting_files(&fx).await.is_empty());
    let status = fx.sync().await;
    assert!(status.scan_gate.is_none());
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    assert!(take_all(&fx, BULK).await.is_empty());
}

#[tokio::test]
async fn scan_gate_never_sends_an_imported_page() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    let r = ask_for(&fx, &[3], false).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&1)));

    // Its text arrives another way (a result from an earlier request).
    let text = GERMAN.repeat(4);
    let result = OverlayRow {
        loc_text: "user".into(),
        ..row(3, &text)
    };
    fx.node_writes(&result, ALTO, &stamp(1)).await;
    // And its scan is held by the same run: the import comes first, so the
    // waiting page is dropped, not sent.
    hold_scans(&fx, "20261003T000000Z", &[3, 4]).await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.imported(&key(3).doc_id()));
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.dropped), (0, 1), "{gate:?}");
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    assert!(awaiting_files(&fx).await.is_empty());
    let status = fx.sync().await;
    assert!(status.scan_gate.is_none());
    assert!(take_all(&fx, PRIORITY).await.is_empty());
}

#[tokio::test]
async fn scan_gate_fails_closed_without_a_fetched_list() {
    let fx = fixture(true).await;
    no_fetched_list(&fx).await;
    assert!(!fx.gate().await.is_known());

    // A dry run counts the page as waiting and writes nothing.
    let r = ask_for(&fx, &[4], true).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&1)));
    assert!(awaiting_files(&fx).await.is_empty());
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .outstanding(&key(4).doc_id())
        .is_none());

    let r = ask_for(&fx, &[4], false).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&1)));
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    assert_eq!(awaiting_files(&fx).await.len(), 1);

    // Still no list: sync sends nothing and keeps the page waiting.
    let status = fx.sync().await;
    assert!(status.scan_gate.is_none());
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    assert_eq!(awaiting_files(&fx).await.len(), 1);

    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    let status = fx.sync().await;
    assert_eq!(status.scan_gate.unwrap().released, 1);
    assert_eq!(take_all(&fx, PRIORITY).await, [key(4)]);
}

/// A hand-off container whose held-pages list (the controller's settled
/// pages, #1754) has these pages.
async fn settled_handoff(fx: &Fx, seqs: &[u16]) -> Arc<dyn ObjectStore> {
    let handoff = open(fx._dir.path(), "handoff");
    let digest = usnm_ocr_contract::boinc::sha256(b"a message");
    let pages: std::collections::BTreeMap<String, Vec<String>> = seqs
        .iter()
        .map(|&s| (key(s).doc_id(), vec![digest.clone()]))
        .collect();
    let body = serde_json::json!({"schema_version": 1, "pages": pages});
    handoff
        .put_new(
            &format!(
                "{}queue-feed-13.0000.json",
                crate::held_pages::HELD_PAGES_PREFIX
            ),
            serde_json::to_vec(&body).unwrap(),
            "application/json",
        )
        .await
        .unwrap();
    handoff
}

async fn stored_status(fx: &Fx) -> Status {
    serde_json::from_slice(&fx.stores.reference.get(STATUS_PATH).await.unwrap().unwrap()).unwrap()
}

#[tokio::test]
async fn scan_gate_never_releases_a_page_the_controller_has_settled() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    let r = ask_for(&fx, &[5, 6], false).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&2)));

    // While the page waited, the controller settled it.
    let handoff = settled_handoff(&fx, &[5]).await;
    hold_scans(&fx, "20261003T000000Z", &[4, 5, 6]).await;
    let stores = Stores {
        handoff: Some(Arc::clone(&handoff)),
        ..fx.stores.clone()
    };
    let status = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!(
        (gate.released, gate.settled, gate.awaiting),
        (1, 1, 0),
        "{gate:?}"
    );
    assert_eq!(take_all(&fx, PRIORITY).await, [key(6)]);
    // Its row is recorded not sent, so it holds no slot, and its record is spent.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&key(5).doc_id()).is_none());
    assert!(awaiting_files(&fx).await.is_empty());
    sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap();
    assert!(take_all(&fx, PRIORITY).await.is_empty());
}

#[tokio::test]
async fn scan_gate_releases_nothing_while_settled_pages_are_unknown() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    ask_for(&fx, &[5], false).await;
    let handoff = open(fx._dir.path(), "handoff");
    handoff
        .put_new(
            &format!(
                "{}queue-feed-13.0000.json",
                crate::held_pages::HELD_PAGES_PREFIX
            ),
            b"not json".to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    hold_scans(&fx, "20261003T000000Z", &[4, 5]).await;
    let stores = Stores {
        handoff: Some(handoff),
        ..fx.stores.clone()
    };
    let status = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!(
        (gate.released, gate.settled_unknown, gate.awaiting),
        (0, 1, 1),
        "{gate:?}"
    );
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    assert_eq!(awaiting_files(&fx).await.len(), 1);

    // Readable again (here: none configured): it goes.
    let status = fx.sync().await;
    assert_eq!(status.scan_gate.unwrap().released, 1);
    assert_eq!(take_all(&fx, PRIORITY).await, [key(5)]);
}

#[tokio::test]
async fn scan_gate_keeps_pages_a_failed_release_never_sent_and_never_resends_the_ambiguous_one() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    let r = ask_for(&fx, &[5, 6, 7], false).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&3)));
    hold_scans(&fx, "20261003T000000Z", &[4, 5, 6, 7]).await;

    // The first put fails: page 5 may have gone out, 6 and 7 surely didn't.
    let stores = Stores {
        queue: Arc::new(FailFirstQueue {
            inner: Arc::clone(&fx.queue),
            failed: std::sync::atomic::AtomicBool::new(false),
        }),
        ..fx.stores.clone()
    };
    let error = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap_err();
    assert!(format!("{error:#}").contains("injected first-send failure"));
    assert!(take_all(&fx, PRIORITY).await.is_empty());
    // All three stay outstanding: 5 on its ambiguous row, 6 and 7 waiting.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    for s in [5, 6, 7] {
        assert!(l.outstanding(&key(s).doc_id()).is_some(), "page {s}");
    }
    assert_eq!(stored_status(&fx).await.outstanding, 3);

    // The next run sends 6 and 7, and never 5 again.
    let status = fx.sync().await;
    let gate = status.scan_gate.unwrap();
    assert_eq!(gate.released, 2, "{gate:?}");
    assert_eq!(take_all(&fx, PRIORITY).await, [key(6), key(7)]);
    // 5's old record no longer matches its row, so every record is spent.
    assert!(awaiting_files(&fx).await.is_empty());
    let status = fx.sync().await;
    assert!(status.scan_gate.is_none());
    assert!(take_all(&fx, PRIORITY).await.is_empty());
}

#[tokio::test]
async fn scan_gate_status_rereads_the_ledger_after_a_failed_release() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    ask_for(&fx, &[5, 6], false).await;
    let handoff = settled_handoff(&fx, &[5]).await;
    hold_scans(&fx, "20261003T000000Z", &[4, 5, 6]).await;
    // No requests store and no seeding: only the release writes the ledger.
    let stores = Stores {
        requests: None,
        handoff: Some(handoff),
        queue: Arc::new(FailFirstQueue {
            inner: Arc::clone(&fx.queue),
            failed: std::sync::atomic::AtomicBool::new(false),
        }),
        ..fx.stores.clone()
    };
    sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap_err();
    // 5 was recorded not sent (settled); 6's ambiguous row is outstanding.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding_count(), 1);
    assert_eq!(stored_status(&fx).await.outstanding, 1);
}

/// A page parked under the scan gate `age_days` ago: its ledger row (bulk,
/// plan `seed-plan`) and its awaiting record.
fn parked(
    seq: u16,
    batch: &str,
    batch_version: u16,
    age_days: i64,
    seeded: bool,
) -> super::scan_gate::Awaiting {
    let q = Queued {
        batch_version,
        plan: "seed-plan".into(),
        // Whole microseconds, as the ledger keeps them.
        queued_at: DateTime::from_timestamp_micros(
            (Utc::now() - chrono::Duration::days(age_days)).timestamp_micros(),
        )
        .unwrap(),
        ..queued(&key(seq).doc_id(), batch, "bulk")
    };
    let message = OcrMessage {
        v: 1,
        page: key(seq).to_string(),
        batch: batch.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: q
            .queued_at
            .to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
    };
    super::scan_gate::Awaiting::new(&q, &message, seeded)
}

async fn park(fx: &Fx, records: &[super::scan_gate::Awaiting]) {
    let rows: Vec<Queued> = records
        .iter()
        .map(|r| Queued {
            doc_id: r.doc_id.clone(),
            batch: r.batch.clone(),
            batch_version: r.batch_version,
            reason: r.reason.clone(),
            language: r.language.clone(),
            plan: r.plan.clone(),
            attempt: r.attempt,
            request_day: r.request_day,
            queued_at: r.queued_at,
            retry_message_at: None,
            retry_run: None,
            column_cut_reread: None,
            message_score: None,
        })
        .collect();
    fx.ask(&rows).await;
    super::scan_gate::write_awaiting(fx.stores.curated.as_ref(), records, Utc::now(), "parked")
        .await
        .unwrap();
}

#[tokio::test]
async fn scan_gate_leaves_a_seeded_page_that_timed_out_waiting_to_the_seeder() {
    let fx = fixture(true).await;
    park(
        &fx,
        &[
            // Seeded, timed out while waiting: out of the window, not sent.
            parked(5, BATCH, 1, 15, true),
            // Seeded and still in flight: sent.
            parked(6, BATCH, 1, 2, true),
            // Queued by hand (not bound by the window), as old: sent.
            parked(7, BATCH, 1, 15, false),
        ],
    )
    .await;
    let status = fx.sync().await;
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.expired), (2, 1), "{gate:?}");
    assert_eq!(take_all(&fx, BULK).await, [key(7), key(6)]);
    // Its row is left as it was: the seeder sees it timed out and retries it.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let q = l.outstanding(&key(5).doc_id()).unwrap();
    assert!(Utc::now() - q.queued_at > chrono::Duration::days(14));
    assert!(awaiting_files(&fx).await.is_empty());
}

#[tokio::test]
async fn scan_gate_releases_under_the_published_batch_version_only() {
    let fx = fixture(true).await;
    park(
        &fx,
        &[
            // Published again (version 1) since it was parked under 0.
            parked(5, BATCH, 0, 1, false),
            // Its batch is no longer published.
            parked(6, "nbu_gone", 1, 1, false),
        ],
    )
    .await;
    let status = fx.sync().await;
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.unpublished), (1, 1), "{gate:?}");
    assert_eq!(take_all(&fx, BULK).await, [key(5)]);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding(&key(5).doc_id()).unwrap().batch_version, 1);
    // The unpublished page's row is recorded not sent.
    assert!(l.outstanding(&key(6).doc_id()).is_none());
    assert!(awaiting_files(&fx).await.is_empty());
}

/// Sync options with the frozen page list `sha` pinned and seeding off.
fn frozen_pin(sha: &str) -> Options {
    Options {
        seed: super::seed::Options {
            frozen: Some(sha.to_owned()),
            ..Default::default()
        },
        ..Options::default()
    }
}

#[tokio::test]
async fn scan_gate_never_releases_a_seeded_frozen_page() {
    let fx = fixture(true).await;
    // All parked before the list was pinned; their scans are held now.
    park(
        &fx,
        &[
            // Seeded and frozen: stays waiting.
            parked(5, BATCH, 1, 2, true),
            // Seeded, not frozen: sent.
            parked(6, BATCH, 1, 2, true),
            // Frozen but queued by hand: not bound by the list, sent.
            parked(7, BATCH, 1, 2, false),
        ],
    )
    .await;
    let list = format!("page\tsets\n{}\tdeu:keep\n/{}\tdeu:keep\n", key(5), key(7));
    let sha = crate::alternate::digest(list.as_bytes());
    fx.stores
        .curated
        .put_new(&crate::frozen::path(&sha), list.into_bytes(), "x")
        .await
        .unwrap();
    let opts = frozen_pin(&sha);
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!(
        (
            gate.released,
            gate.frozen,
            gate.frozen_unknown,
            gate.awaiting
        ),
        (2, 1, 0, 1),
        "{gate:?}"
    );
    assert_eq!(take_all(&fx, BULK).await, [key(6), key(7)]);
    // The frozen page's row and record are left as they were, run after run.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&key(5).doc_id()).is_some());
    assert_eq!(awaiting_files(&fx).await.len(), 1);
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.frozen), (0, 1), "{gate:?}");
    assert!(take_all(&fx, BULK).await.is_empty());
}

#[tokio::test]
async fn scan_gate_releases_no_seeded_page_while_the_frozen_list_is_unverified() {
    let fx = fixture(true).await;
    park(
        &fx,
        &[
            parked(5, BATCH, 1, 2, true),
            // Queued by hand: exempt, sent.
            parked(6, BATCH, 1, 2, false),
        ],
    )
    .await;
    let list = format!("page\tsets\n{}\tdeu:keep\n", key(9));
    let sha = crate::alternate::digest(list.as_bytes());
    let opts = frozen_pin(&sha);
    // No list is stored under the pin.
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!(
        (gate.released, gate.frozen_unknown, gate.awaiting),
        (1, 1, 1),
        "{gate:?}"
    );
    assert_eq!(take_all(&fx, BULK).await, [key(6)]);
    // Stored bytes that don't hash to the pin: still unverified.
    fx.stores
        .curated
        .put_new(&crate::frozen::path(&sha), b"page\tsets\n".to_vec(), "x")
        .await
        .unwrap();
    let status = sync::run(&fx.state, "test", &fx.stores, &opts)
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.frozen_unknown), (0, 1), "{gate:?}");
    assert!(take_all(&fx, BULK).await.is_empty());
    assert_eq!(awaiting_files(&fx).await.len(), 1);

    // No pin (or a verified list without the page): it goes.
    let status = fx.sync().await;
    assert_eq!(status.scan_gate.unwrap().released, 1);
    assert_eq!(take_all(&fx, BULK).await, [key(5)]);
}

#[tokio::test]
async fn scan_gate_counts_pages_released_before_a_failed_put() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    ask_for(&fx, &[5, 6, 7], false).await;
    hold_scans(&fx, "20261003T000000Z", &[4, 5, 6, 7]).await;
    // The second put fails: 5 went out, 6 may have, 7 didn't.
    let stores = Stores {
        queue: Arc::new(FailSecondQueue {
            inner: Arc::clone(&fx.queue),
            attempts: std::sync::atomic::AtomicUsize::new(0),
        }),
        ..fx.stores.clone()
    };
    sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap_err();
    let status = stored_status(&fx).await;
    assert_eq!(status.last_run.awaiting_released, 1);
    assert_eq!(status.scan_gate.unwrap().released, 1);
    assert_eq!(take_all(&fx, PRIORITY).await, [key(5)]);

    let status = fx.sync().await;
    assert_eq!(status.last_run.awaiting_released, 1);
    assert_eq!(status.totals.awaiting_released, 2);
    assert_eq!(take_all(&fx, PRIORITY).await, [key(7)]);
}

/// A store whose writes of the scan gate's `-dropped` outcomes fail while
/// `fail` is set. It can delete, so a kept awaiting file was kept on purpose.
#[derive(Debug)]
struct FailDroppedOutcomes {
    inner: Arc<dyn ObjectStore>,
    fail: std::sync::atomic::AtomicBool,
}

impl FailDroppedOutcomes {
    fn check(&self, path: &str) -> Result<(), usnm_store::StoreError> {
        if self.fail.load(std::sync::atomic::Ordering::SeqCst)
            && path.starts_with(&format!("{ROOT}/outcomes/"))
            && path.contains("-dropped")
        {
            return Err(usnm_store::StoreError::Io(
                "injected outcome failure".into(),
            ));
        }
        Ok(())
    }
}

#[async_trait]
impl ObjectStore for FailDroppedOutcomes {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get(path).await
    }

    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.check(path)?;
        self.inner.put_new(path, body, kind).await
    }

    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.check(path)?;
        self.inner.put(path, body, kind).await
    }

    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }

    async fn list_info(
        &self,
        prefix: &str,
    ) -> Result<Vec<usnm_store::ObjectInfo>, usnm_store::StoreError> {
        self.inner.list_info(prefix).await
    }

    async fn get_if_match(
        &self,
        path: &str,
        etag: &str,
        max_bytes: u64,
    ) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get_if_match(path, etag, max_bytes).await
    }

    async fn delete_if_match(
        &self,
        path: &str,
        etag: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.inner.delete_if_match(path, etag).await
    }
}

#[tokio::test]
async fn scan_gate_keeps_the_records_of_pages_whose_not_sent_outcome_was_not_stored() {
    let fx = fixture(true).await;
    hold_scans(&fx, "20261002T000000Z", &[4]).await;
    let r = ask_for(&fx, &[5, 6], false).await;
    assert_eq!((r.queued, r.skipped.get("awaiting_scan")), (0, Some(&2)));

    // The controller settled page 5 while it waited, and the write of its
    // `not_sent` outcome fails.
    let handoff = settled_handoff(&fx, &[5]).await;
    hold_scans(&fx, "20261003T000000Z", &[4, 5, 6]).await;
    let failing = Arc::new(FailDroppedOutcomes {
        inner: fx.stores.curated.clone(),
        fail: std::sync::atomic::AtomicBool::new(true),
    });
    let stores = Stores {
        curated: failing.clone(),
        handoff: Some(Arc::clone(&handoff)),
        ..fx.stores.clone()
    };
    let before = awaiting_files(&fx).await;
    let error = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap_err();
    assert!(
        format!("{error:#}").contains("injected outcome failure"),
        "{error:#}"
    );
    // Page 5 still holds its reservation, and its record is kept to settle it.
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&key(5).doc_id()).is_some());
    assert_eq!(awaiting_files(&fx).await, before);
    assert!(take_all(&fx, PRIORITY).await.is_empty());

    // Once the store takes the write, the next run settles 5 and sends 6.
    failing
        .fail
        .store(false, std::sync::atomic::Ordering::SeqCst);
    let status = sync::run(&fx.state, "test", &stores, &Options::default())
        .await
        .unwrap();
    let gate = status.scan_gate.unwrap();
    assert_eq!((gate.released, gate.settled), (1, 1), "{gate:?}");
    assert_eq!(take_all(&fx, PRIORITY).await, [key(6)]);
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&key(5).doc_id()).is_none());
    assert!(awaiting_files(&fx).await.is_empty());
}

/// A store that loses the caller's lease as an awaiting record is written.
#[derive(Debug)]
struct LoseLeaseOnAwaiting {
    inner: Arc<dyn ObjectStore>,
    lost: Arc<std::sync::atomic::AtomicBool>,
}

impl LoseLeaseOnAwaiting {
    fn note(&self, path: &str) {
        if path.starts_with(&format!("{ROOT}/awaiting/")) {
            self.lost.store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }
}

#[async_trait]
impl ObjectStore for LoseLeaseOnAwaiting {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get(path).await
    }

    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.note(path);
        self.inner.put_new(path, body, kind).await
    }

    async fn put(
        &self,
        path: &str,
        body: Vec<u8>,
        kind: &str,
    ) -> Result<(), usnm_store::StoreError> {
        self.note(path);
        self.inner.put(path, body, kind).await
    }

    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

#[tokio::test]
async fn a_lease_lost_while_awaiting_records_upload_writes_no_ledger_rows() {
    let fx = fixture(false).await;
    let lease = sync::Lease::take(&fx.state, "lease-test").await.unwrap();
    let curated = LoseLeaseOnAwaiting {
        inner: fx.stores.curated.clone(),
        lost: lease.lost_flag(),
    };
    let q = queued(&key(3).doc_id(), BATCH, "user");
    let message = OcrMessage {
        v: 1,
        page: key(3).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::User,
        score: None,
        queued_at: q.queued_at.to_rfc3339(),
    };
    let mut report = enqueue::QueueReport::default();
    // No scan is held, so the whole batch waits: no per-message check follows.
    let gate = super::scan_gate::ScanGate::Unavailable(String::new());
    let sent = enqueue::send_all(
        &curated,
        &fx.queue,
        enqueue::SendContext {
            lease: Some(&lease),
            run: "run-lease",
            now: Utc::now(),
            private_pages: false,
            deadline: None,
            gate: &gate,
            unsent_wait: false,
            seeded: &enqueue::not_seeded,
        },
        vec![(q, message)],
        &mut report,
    )
    .await;
    assert!(sent.is_err(), "the lost lease must stop the ledger write");
    assert!(report.ledger.is_none(), "{report:?}");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding_count(), 0);
    assert!(take_all(&fx, PRIORITY).await.is_empty());
}

/// #2122: `ocr-requeue` queues a dead-lettered re-read again as one, and
/// skips it, with no new ledger row, while its scan isn't held.
#[tokio::test]
async fn a_dead_lettered_re_read_is_requeued_marked_only_with_its_scan_held() {
    let fx = fixture(false).await;
    let doc = key(5).doc_id();
    let list = "c".repeat(64);
    let mut reserved = queued(&doc, BATCH, "bulk");
    reserved.column_cut_reread = Some(list.clone());
    fx.ask(std::slice::from_ref(&reserved)).await;
    let msg = OcrMessage {
        v: 1,
        page: key(5).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: Some(0.6),
        queued_at: "2026-10-10T12:00:00Z".into(),
    };
    let d = DeadLetter::new(
        "ocr-bulk",
        "m1",
        Some(&msg),
        Cause::Permanent,
        None,
        None,
        "no image",
        6,
        NODE,
    );
    fx.queue.send(DEADLETTER, &d.encode()).await.unwrap();
    let status = fx.sync().await;
    let reserved = ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .queued[&doc]
        .clone();
    assert_eq!(
        status.last_run.dead_letters.get("permanent"),
        Some(&1),
        "{:?}",
        status.last_run
    );
    let opts = RequeueOptions {
        cause: "permanent".into(),
        kind: None,
        since: None,
        plan: "requeue".into(),
        max_pages: 10,
        dry_run: false,
    };
    let requeue = |gate: super::scan_gate::ScanGate| {
        let (fx, opts) = (&fx, &opts);
        async move {
            enqueue::requeue(
                &fx.state,
                fx.stores.curated.as_ref(),
                fx.stores.reference.as_ref(),
                &fx.queue,
                opts,
                &gate,
            )
            .await
            .unwrap()
        }
    };
    let unheld = requeue(super::scan_gate::ScanGate::Unavailable(String::new())).await;
    assert_eq!(unheld.queued, 0, "{unheld:?}");
    assert_eq!(unheld.skipped.get("reread_scan_not_held"), Some(&1));
    assert!(unheld.ledger.is_none(), "no reservation is written");
    assert!(awaiting_files(&fx).await.is_empty(), "nothing is parked");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.queued[&doc], reserved);
    let r = requeue(fx.gate().await).await;
    assert_eq!(r.queued, 1, "{r:?}");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let again = l.outstanding(&doc).unwrap();
    assert_eq!(again.plan, "requeue");
    assert_eq!(again.column_cut_reread.as_deref(), Some(list.as_str()));
    // The row records the score the requeued message carries, so the
    // message rebuilt from it is the one sent.
    assert_eq!(again.message_score, Some(0.6));
    let sent = fx
        .queue
        .receive(BULK, Duration::from_secs(1800))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(again.marked_message().unwrap().encode(), sent.text);
    assert!(fx
        .queue
        .receive(BULK, Duration::from_secs(1800))
        .await
        .unwrap()
        .is_none());
}

/// #2122: `--column-cut-reread` writes the list's sha256 on each ledger row,
/// sends only pages whose scans are held, and refuses `--include-outstanding`
/// and a value that isn't a sha256. A node's unmarked answer doesn't settle
/// the reservation.
#[tokio::test]
async fn a_column_cut_re_read_is_reserved_with_its_list() {
    let fx = fixture(true).await;
    let doc = key(4).doc_id();
    let list = "c".repeat(64);
    let opts = EnqueueOptions {
        pages: vec![doc.clone()],
        reason: Reason::Bulk,
        plan: "colcut-reread".into(),
        batch: None,
        include_outstanding: false,
        column_cut_reread: Some(list.clone()),
        dry_run: false,
    };
    let run = |opts: EnqueueOptions, gate: super::scan_gate::ScanGate| {
        let fx = &fx;
        async move {
            enqueue::enqueue(
                &fx.state,
                fx.stores.curated.as_ref(),
                fx.stores.reference.as_ref(),
                &fx.queue,
                &opts,
                &gate,
                None,
            )
            .await
        }
    };
    let bad = EnqueueOptions {
        column_cut_reread: Some("C".repeat(64)),
        ..opts.clone()
    };
    assert!(run(bad, fx.gate().await).await.is_err());
    // The scan isn't held: skipped, with no ledger row and nothing parked.
    let unheld = run(
        opts.clone(),
        super::scan_gate::ScanGate::Unavailable(String::new()),
    )
    .await
    .unwrap();
    assert_eq!(unheld.queued, 0, "{unheld:?}");
    assert_eq!(unheld.skipped.get("reread_scan_not_held"), Some(&1));
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(!l.queued.contains_key(&doc));
    let r = run(opts.clone(), fx.gate().await).await.unwrap();
    assert_eq!(r.queued, 1, "{r:?}");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let reserved = l.outstanding(&doc).unwrap().clone();
    assert_eq!(reserved.column_cut_reread.as_deref(), Some(list.as_str()));
    let texts = |fx: &Fx| {
        let queue = fx.queue.clone();
        async move {
            let mut out = Vec::new();
            while let Some(m) = queue
                .receive(BULK, Duration::from_secs(1800))
                .await
                .unwrap()
            {
                out.push(m.text.clone());
                queue.delete(&m).await.unwrap();
            }
            out
        }
    };
    let sent = texts(&fx).await;
    assert_eq!(sent.len(), 1);

    // Recovery after a failed send: plain --include-outstanding never
    // replaces the mark.
    let plain = run(
        EnqueueOptions {
            include_outstanding: true,
            column_cut_reread: None,
            ..opts.clone()
        },
        fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(plain.queued, 0, "{plain:?}");
    assert_eq!(plain.skipped.get("outstanding_reread"), Some(&1));
    // With the mark, only that list's reservations under the same plan are
    // recovered: not another plan's, not an unmarked outstanding page, and
    // not a page with no reservation.
    fx.ask(&[queued(&key(5).doc_id(), BATCH, "bulk")]).await;
    let recover = EnqueueOptions {
        include_outstanding: true,
        ..opts.clone()
    };
    for (o, page) in [
        (
            EnqueueOptions {
                plan: "another".into(),
                ..recover.clone()
            },
            doc.clone(),
        ),
        (recover.clone(), key(5).doc_id()),
        (recover.clone(), key(6).doc_id()),
    ] {
        let r = run(
            EnqueueOptions {
                pages: vec![page],
                ..o
            },
            fx.gate().await,
        )
        .await
        .unwrap();
        assert_eq!(r.queued, 0, "{r:?}");
        assert_eq!(r.skipped.get("not_a_marked_reservation"), Some(&1));
    }
    let unheld = run(
        recover.clone(),
        super::scan_gate::ScanGate::Unavailable(String::new()),
    )
    .await
    .unwrap();
    assert_eq!(unheld.skipped.get("reread_scan_not_held"), Some(&1));
    let dry = run(
        EnqueueOptions {
            dry_run: true,
            ..recover.clone()
        },
        fx.gate().await,
    )
    .await
    .unwrap();
    assert_eq!(dry.queued, 1, "{dry:?}");
    assert!(texts(&fx).await.is_empty());
    let again = run(recover, fx.gate().await).await.unwrap();
    assert_eq!(again.queued, 1, "{again:?}");
    assert!(again.ledger.is_none(), "no new ledger row");
    assert_eq!(texts(&fx).await, sent, "the reservation's original message");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding(&doc), Some(&reserved));
    assert!(l.outstanding(&key(6).doc_id()).is_none());
    // A node's ordinary read of the page is refused, and the row stays outstanding.
    fx.node_writes(&row(4, &GERMAN.repeat(4)), ALTO, &stamp(2))
        .await;
    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 0, "{:?}", status.last_run);
    assert_eq!(
        status.last_run.rejected.get("column_cut_reread"),
        Some(&1),
        "{:?}",
        status.last_run
    );
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(l.outstanding(&doc).is_some());
}

/// #2122: recovery resends a marked reservation's whole message as the ledger
/// recorded it, score included, also for the seeder's timeout retry (which
/// sends no score), and never resends a deliberate retry's.
#[tokio::test]
async fn recovery_replays_a_marked_retry_and_skips_a_deliberate_one() {
    let fx = fixture(true).await;
    let doc = key(4).doc_id();
    let list = "c".repeat(64);
    let opts = EnqueueOptions {
        pages: vec![doc.clone()],
        reason: Reason::Bulk,
        plan: "colcut-reread".into(),
        batch: None,
        include_outstanding: false,
        column_cut_reread: Some(list.clone()),
        dry_run: false,
    };
    let run = |opts: EnqueueOptions| {
        let fx = &fx;
        async move {
            enqueue::enqueue(
                &fx.state,
                fx.stores.curated.as_ref(),
                fx.stores.reference.as_ref(),
                &fx.queue,
                &opts,
                &fx.gate().await,
                None,
            )
            .await
            .unwrap()
        }
    };
    let texts = || {
        let queue = fx.queue.clone();
        async move {
            let mut out = Vec::new();
            while let Some(m) = queue
                .receive(BULK, Duration::from_secs(1800))
                .await
                .unwrap()
            {
                out.push(m.text.clone());
                queue.delete(&m).await.unwrap();
            }
            out
        }
    };
    assert_eq!(run(opts.clone()).await.queued, 1);
    let sent = texts().await;
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let reserved = l.outstanding(&doc).unwrap().clone();
    // The score the message carried is kept on the row, and the row rebuilds
    // the message that went out.
    let (first, _) = usnm_ocr_contract::message::decode(&sent[0]).unwrap();
    assert!(first.score.is_some(), "the fixture's page has a score");
    assert_eq!(reserved.message_score, first.score);
    assert_eq!(reserved.marked_message().unwrap().encode(), sent[0]);

    // The seeder's timeout retry of the re-read: a new message with no score.
    let at = reserved.queued_at + chrono::Duration::days(15);
    let retry = Queued {
        attempt: 2,
        queued_at: at,
        retry_message_at: Some(at),
        message_score: None,
        ..reserved.clone()
    };
    ledger::write_queued(
        fx.stores.curated.as_ref(),
        std::slice::from_ref(&retry),
        at,
        "seed",
    )
    .await
    .unwrap();
    let recover = EnqueueOptions {
        include_outstanding: true,
        ..opts.clone()
    };
    let r = run(recover.clone()).await;
    assert_eq!(r.queued, 1, "{r:?}");
    let resent = texts().await;
    assert_eq!(resent, vec![retry.marked_message().unwrap().encode()]);
    assert_eq!(
        usnm_ocr_contract::message::decode(&resent[0])
            .unwrap()
            .0
            .score,
        None
    );

    // A deliberate retry's reservation is left to its own run.
    let later = at + chrono::Duration::hours(1);
    let deliberate = Queued {
        attempt: 3,
        queued_at: later,
        retry_message_at: Some(later),
        retry_run: Some("retry-1".into()),
        ..retry
    };
    ledger::write_queued(fx.stores.curated.as_ref(), &[deliberate], later, "retry")
        .await
        .unwrap();
    let r = run(recover).await;
    assert_eq!(r.queued, 0, "{r:?}");
    assert_eq!(r.skipped.get("deliberate_retry"), Some(&1), "{r:?}");
    assert!(texts().await.is_empty());
}

/// #2122: an old whole-page attempt still outstanding gives way to a
/// column-cut re-read only when the controller's held-pages lists hold that
/// attempt's own message; another message of the page on a list, or no
/// lists, leaves it `outstanding`.
#[tokio::test]
async fn a_held_whole_page_attempt_gives_way_to_its_re_read() {
    held_attempt_case(false).await;
}

/// The same for a manifest-fed attempt, whose row has no
/// `retry_message_at`: its `queued_at` is its message's time.
#[tokio::test]
async fn a_held_manifest_fed_attempt_gives_way_to_its_re_read() {
    held_attempt_case(true).await;
}

async fn held_attempt_case(manifest: bool) {
    let fx = fixture(true).await;
    let doc = key(4).doc_id();
    let list = "c".repeat(64);
    let at = "2026-12-20T01:02:03.456789Z";
    let at_time = DateTime::parse_from_rfc3339(at)
        .unwrap()
        .with_timezone(&Utc);
    let old = if manifest {
        Queued {
            queued_at: at_time,
            ..queued(&doc, BATCH, "bulk")
        }
    } else {
        Queued {
            retry_message_at: Some(at_time),
            ..queued(&doc, BATCH, "bulk")
        }
    };
    // The old attempt's message as the queue held it, built apart from the row.
    let own_message = OcrMessage {
        v: 1,
        page: key(4).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: None,
        queued_at: at.into(),
    };
    fx.ask(std::slice::from_ref(&old)).await;
    let opts = EnqueueOptions {
        pages: vec![doc.clone()],
        reason: Reason::Bulk,
        plan: "colcut-reread".into(),
        batch: None,
        include_outstanding: false,
        column_cut_reread: Some(list.clone()),
        dry_run: true,
    };
    let held = |sha: String| {
        let fx = &fx;
        let doc = doc.clone();
        async move {
            let handoff = open(fx._dir.path(), "handoff");
            let body = serde_json::json!({"schema_version": 1, "pages": {doc: [sha]}});
            handoff
                .put(
                    &format!(
                        "{}queue-feed-13.0000.json",
                        crate::held_pages::HELD_PAGES_PREFIX
                    ),
                    serde_json::to_vec(&body).unwrap(),
                    "application/json",
                )
                .await
                .unwrap();
            handoff
        }
    };
    let run = |opts: EnqueueOptions, handoff: Option<Arc<dyn ObjectStore>>| {
        let fx = &fx;
        async move {
            enqueue::enqueue(
                &fx.state,
                fx.stores.curated.as_ref(),
                fx.stores.reference.as_ref(),
                &fx.queue,
                &opts,
                &fx.gate().await,
                handoff.as_deref(),
            )
            .await
            .unwrap()
        }
    };
    let r = run(opts.clone(), None).await;
    assert_eq!(
        (r.queued, r.skipped.get("outstanding")),
        (0, Some(&1)),
        "{r:?}"
    );
    let other = held(usnm_ocr_contract::boinc::sha256(b"another message")).await;
    let r = run(opts.clone(), Some(other)).await;
    assert_eq!(
        (r.queued, r.skipped.get("outstanding")),
        (0, Some(&1)),
        "{r:?}"
    );
    let own = held(usnm_ocr_contract::boinc::sha256(
        own_message.encode().as_bytes(),
    ))
    .await;
    // Plain enqueue (no mark) still never replaces the outstanding row.
    let r = run(
        EnqueueOptions {
            column_cut_reread: None,
            ..opts.clone()
        },
        Some(Arc::clone(&own)),
    )
    .await;
    assert_eq!(
        (r.queued, r.skipped.get("outstanding")),
        (0, Some(&1)),
        "{r:?}"
    );
    let r = run(
        EnqueueOptions {
            dry_run: false,
            ..opts.clone()
        },
        Some(own),
    )
    .await;
    assert_eq!((r.queued, r.replaced_held), (1, 1), "{r:?}");
    let l = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let reserved = l.outstanding(&doc).unwrap();
    assert_eq!(reserved.column_cut_reread.as_deref(), Some(list.as_str()));
}

/// #2122: a marked manifest-fed reservation (no `retry_message_at`) is
/// settled only by its own message on a held list, never by another message
/// of the page.
#[test]
fn a_marked_manifest_reservation_is_settled_only_by_its_own_message() {
    let doc = key(4).doc_id();
    let at = "2026-12-20T01:02:03.456789Z";
    let row = Queued {
        column_cut_reread: Some("c".repeat(64)),
        message_score: Some(0.25),
        queued_at: DateTime::parse_from_rfc3339(at)
            .unwrap()
            .with_timezone(&Utc),
        ..queued(&doc, BATCH, "bulk")
    };
    let own = OcrMessage {
        v: 1,
        page: key(4).to_string(),
        batch: BATCH.into(),
        language: "deu".into(),
        reason: Reason::Bulk,
        score: Some(0.25),
        queued_at: at.into(),
    };
    let older = OcrMessage {
        score: None,
        queued_at: "2026-11-01T00:00:00.000000Z".into(),
        ..own.clone()
    };
    let lists = |m: &OcrMessage| {
        let sha = usnm_ocr_contract::boinc::sha256(m.encode().as_bytes());
        crate::seed::Settled::Known([(doc.clone(), [sha].into())].into())
    };
    assert!(!lists(&older).holds(&row));
    assert!(lists(&own).holds(&row));
}

/// A package of block readings of `seqs` of the fixture's issue, all read in
/// the same second.
fn readings_package(seqs: &[u32]) -> String {
    seqs.iter()
        .map(|seq| {
            serde_json::json!({
                "doc_id": format!("{LCCN}_1890-05-03_ed-1_seq-{seq}"),
                "batch": BATCH,
                "batch_version": 1,
                "language": "fra",
                "image_url": format!(
                    "https://tile.loc.gov/image-services/iiif/service:ndnp:xx:batch_{BATCH}_ver01:data:{LCCN}:reel:1890050301:{seq:04}"
                ),
                "image_sha256": "a".repeat(64),
                "width": 5000,
                "height": 7000,
                "read_at": "2026-12-23T18:00:00Z",
                "effort": "low",
                "prompt_sha256": crate::readings::PROMPT_SHA256,
                "blocks": [
                    {"box": [10, 20, 900, 400], "text": "Le conseil a décidé\nque l'école", "source": "haiku"},
                    {"box": [10, 420, 900, 800], "text": "sera bâtie", "source": "loc"},
                ],
            })
            .to_string()
                + "\n"
        })
        .collect()
}

async fn import_readings(
    fx: &Fx,
    seqs: &[u32],
    apply: bool,
) -> anyhow::Result<crate::readings::Report> {
    import_package(fx, &readings_package(seqs), seqs, apply).await
}

/// Imports `package` against an archive holding the scans of `archived`.
async fn import_package(
    fx: &Fx,
    package: &str,
    archived: &[u32],
    apply: bool,
) -> anyhow::Result<crate::readings::Report> {
    let scans = tempfile::tempdir().unwrap();
    let dir = scans.path().join(BATCH).join(LCCN).join("1890-05-03/1");
    std::fs::create_dir_all(&dir).unwrap();
    for (seq, line) in archived.iter().zip(readings_package(archived).lines()) {
        let r: serde_json::Value = serde_json::from_str(line).unwrap();
        let side = serde_json::json!({
            "doc_id": r["doc_id"], "batch": BATCH, "batch_version": 1,
            "iiif_base": r["image_url"], "sha256": r["image_sha256"], "format": "jp2",
        });
        std::fs::write(dir.join(format!("{seq}.jp2.json")), side.to_string()).unwrap();
    }
    crate::readings::import(
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
        fx.out.as_ref(),
        open(fx._dir.path(), "handoff").as_ref(),
        &crate::readings::parse(package)?,
        &crate::readings::Options {
            plan: "readings-test".into(),
            scans: vec![scans.path().join("absent"), scans.path().into()],
            apply,
            now: Utc::now(),
        },
    )
    .await
}

#[tokio::test]
async fn block_readings_are_imported_by_the_next_sync() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    let dry = import_readings(&fx, &[1, 2], false).await.unwrap();
    assert_eq!((dry.fresh, dry.written, dry.applied), (2, 0, false));
    assert!(dry.refused.is_empty(), "{dry:?}");
    assert!(fx.out_paths().await.is_empty());
    let ledger = crate::ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap();
    assert!(ledger.queued.is_empty());

    let first = import_readings(&fx, &[1, 2], true).await.unwrap();
    assert_eq!((first.fresh, first.written), (2, 2));
    let paths = fx.out_paths().await;
    assert_eq!(paths.len(), 4, "{paths:?}");
    // A repeat before the sync finds its own rows and the same bytes.
    let again = import_readings(&fx, &[1, 2], true).await.unwrap();
    assert_eq!((again.fresh, again.waiting, again.written), (0, 2, 2));
    assert_eq!(fx.out_paths().await, paths);

    let status = fx.sync().await;
    assert_eq!(status.last_run.imported, 2, "{:?}", fx.records().await);
    assert!(status.last_run.rejected.is_empty());
    let done = import_readings(&fx, &[1, 2], true).await.unwrap();
    assert_eq!((done.imported, done.written), (2, 0));
    assert!(fx.out_paths().await.is_empty());
}

#[tokio::test]
async fn block_readings_answer_waiting_pages_and_leave_settled_ones() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    let curated = fx.stores.curated.as_ref();
    let row = |seq: u32, reason: &str| Queued {
        doc_id: format!("{LCCN}_1890-05-03_ed-1_seq-{seq}"),
        batch: BATCH.into(),
        batch_version: 1,
        reason: reason.into(),
        language: "fra".into(),
        plan: "another-plan".into(),
        attempt: 1,
        request_day: None,
        queued_at: DateTime::from_timestamp(1_790_000_000, 0).unwrap(),
        retry_message_at: None,
        retry_run: None,
        column_cut_reread: None,
        message_score: None,
    };
    let rows = [row(1, "bulk"), row(2, "user"), row(3, "bulk")];
    ledger::write_queued(curated, &rows, rows[0].queued_at, "earlier")
        .await
        .unwrap();
    // Page 3 waits for a deliberate retry's own result.
    let mut retry = row(3, "bulk");
    retry.queued_at += chrono::Duration::days(1);
    retry.attempt = 2;
    retry.retry_message_at = Some(retry.queued_at);
    retry.retry_run = Some("run".into());
    ledger::write_queued(curated, &[retry.clone()], retry.queued_at, "retry")
        .await
        .unwrap();

    let r = import_readings(&fx, &[1, 2, 3], true).await.unwrap();
    assert_eq!(
        (r.fresh, r.waiting, r.prior_work, r.written),
        (0, 2, 1, 2),
        "{r:?}"
    );
    let ledger = ledger::load(curated).await.unwrap();
    assert_eq!(ledger.queued[&rows[0].doc_id], rows[0]);
    assert_eq!(
        fx.sync().await.last_run.imported,
        2,
        "{:?}",
        fx.records().await
    );
    let done = import_readings(&fx, &[1, 2], true).await.unwrap();
    assert_eq!((done.imported, done.written), (2, 0));
}

/// The ledger has a page outstanding for as long as a trust scope holds its result.
#[tokio::test]
async fn block_readings_leave_pages_the_controller_holds() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    let handoff = open(fx._dir.path(), "handoff");
    let list = |name: &str| format!("{}{name}.0000.json", crate::held_pages::HELD_PAGES_PREFIX);
    let body = serde_json::json!({
        "schema_version": 1,
        "pages": {format!("{LCCN}_1890-05-03_ed-1_seq-1"): ["a".repeat(64)]},
    });
    handoff
        .put_new(
            &list("plan"),
            body.to_string().into_bytes(),
            "application/json",
        )
        .await
        .unwrap();
    for apply in [false, true] {
        let r = import_readings(&fx, &[1, 2], apply).await.unwrap();
        assert_eq!((r.fresh, r.prior_work), (1, 1), "{r:?}");
        assert_eq!(r.written, usize::from(apply));
    }
    handoff
        .put_new(&list("broken"), b"not json".to_vec(), "application/json")
        .await
        .unwrap();
    assert!(import_readings(&fx, &[3], true).await.is_err());
    assert_eq!(fx.out_paths().await.len(), 2);
}

#[tokio::test]
async fn block_readings_are_refused_for_a_title_in_an_unchecked_language() {
    let german = fixture(false).await;
    let refused = import_readings(&german, &[1], true).await.unwrap();
    assert_eq!(
        refused.refused.get("engine_language"),
        Some(&1),
        "{refused:?}"
    );
    assert_eq!(refused.written, 0);
    assert!(german.out_paths().await.is_empty());
}

#[tokio::test]
async fn block_readings_are_refused_for_a_page_the_batch_lacks() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    for apply in [false, true] {
        let r = import_readings(&fx, &[1, 99], apply).await.unwrap();
        assert_eq!(r.refused.get("not_in_batch"), Some(&1), "{r:?}");
        assert_eq!((r.fresh, r.written), (1, usize::from(apply)));
    }
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert_eq!(ledger.queued.len(), 1);
}

/// A reel frame isn't a page number: only the archive's sidecar ties a scan to
/// its page.
#[tokio::test]
async fn block_readings_are_refused_for_another_pages_scan() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    let one = readings_package(&[1]);
    for (package, archived, code) in [
        (one.replace(":0001", ":0002"), vec![1, 2], "other_scan"),
        (
            one.replace(&"a".repeat(64), &"b".repeat(64)),
            vec![1],
            "other_scan",
        ),
        (one.clone(), vec![2], "no_scan"),
    ] {
        assert!(package != one || code == "no_scan");
        let r = import_package(&fx, &package, &archived, true)
            .await
            .unwrap();
        assert_eq!(r.refused.get(code), Some(&1), "{r:?}");
        assert_eq!((r.fresh, r.written), (0, 0));
    }
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(ledger.queued.is_empty());
    assert!(fx.out_paths().await.is_empty());
}

/// A conflict in `ocr-out` is found before any page is reserved, and by a dry
/// run too.
#[tokio::test]
async fn block_readings_reserve_nothing_when_an_output_conflicts() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    let other = fixture_with(false, BATCH, &["fre"]).await;
    import_readings(&other, &[2], true).await.unwrap();
    for path in other.out_paths().await {
        fx.out.put(&path, b"other".to_vec(), "x").await.unwrap();
    }
    for apply in [false, true] {
        let e = import_readings(&fx, &[1, 2], apply).await.unwrap_err();
        assert!(e.to_string().contains("other bytes"), "{e:#}");
    }
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(ledger.queued.is_empty());
    assert_eq!(fx.out_paths().await.len(), 2);
}

/// Each cohort is reserved and written under the `ocr-sync` lock, which is
/// free again afterwards, also when the import fails.
#[tokio::test]
async fn block_readings_leave_the_lock_free() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    import_readings(&fx, &[1], true).await.unwrap();
    fx.state
        .lock(crate::LOCK, "after", chrono::Duration::minutes(1))
        .await
        .unwrap();
    fx.state.unlock(crate::LOCK, "after").await.unwrap();
    let part = fx.out.list("pages").await.unwrap().remove(0);
    fx.out.put(&part, b"other".to_vec(), "x").await.unwrap();
    import_readings(&fx, &[1], true).await.unwrap_err();
    fx.state
        .lock(crate::LOCK, "after", chrono::Duration::minutes(1))
        .await
        .unwrap();
}

#[tokio::test]
async fn block_readings_name_the_scans_jp2_in_the_alto() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    import_readings(&fx, &[1], true).await.unwrap();
    let path = fx.out.list("alto").await.unwrap().remove(0);
    let alto = String::from_utf8(fx.out.get(&path).await.unwrap().unwrap()).unwrap();
    let jp2 = format!(
        "https://tile.loc.gov/storage-services/service/ndnp/xx/batch_{BATCH}_ver01/data/{LCCN}/reel/1890050301/0001.jp2"
    );
    assert!(alto.contains(&jp2), "{alto}");
}

#[tokio::test]
async fn block_readings_never_replace_other_bytes() {
    let fx = fixture_with(false, BATCH, &["fre"]).await;
    import_readings(&fx, &[1], true).await.unwrap();
    let part = fx.out.list("pages").await.unwrap().remove(0);
    fx.out.put(&part, b"other".to_vec(), "x").await.unwrap();
    let e = import_readings(&fx, &[1], true).await.unwrap_err();
    assert!(e.to_string().contains("other bytes"), "{e:#}");
}

#[test]
fn a_bad_readings_package_is_refused_without_quoting_it() {
    let good = readings_package(&[1]);
    assert_eq!(crate::readings::parse(&good).unwrap().len(), 1);
    for (from, to) in [
        ("[10,20,900,400]", "[10,20,9000,400]"),
        ("[10,20,900,400]", "[900,20,10,400]"),
        ("\"low\"", "\"high\""),
        (crate::readings::PROMPT_SHA256, &*"b".repeat(64)),
        ("\"haiku\"", "\"loc\""),
        ("\"width\"", "\"wide\""),
        // Another scan's URL: its batch, version, title, issue or host.
        (&*format!("batch_{BATCH}_ver01"), "batch_nbu_other_ver01"),
        ("_ver01", "_ver02"),
        (&*format!(":{LCCN}:"), ":sn99999999:"),
        ("1890050301", "1890050302"),
        ("1890050301", "1890050401"),
        ("https://tile.loc.gov/", "https://evil.example/"),
        ("reel:", "reel:x:"),
        ("reel:", "../:"),
    ] {
        let bad = good.replace(from, to);
        assert_ne!(bad, good, "{from}");
        let e = format!("{:#}", crate::readings::parse(&bad).unwrap_err());
        assert!(e.contains("line 1") && !e.contains("conseil"), "{e}");
    }
    assert!(crate::readings::parse(&(good.clone() + &good)).is_err());
    assert!(crate::readings::parse("").is_err());
}
