//! The seeder against a local exchange: damage tables written directly, a
//! directory queue, and in-memory pipeline state.

use std::sync::Arc;
use std::time::Duration;

use chrono::{DateTime, NaiveDate, Utc};
use usnm_core::ids::PageKey;
use usnm_ocr_contract::message::{decode, OcrMessage};
use usnm_state::docs::MemoryDocs;
use usnm_state::state::{Curated, RunBatch, State};
use usnm_store::queue::{LocalQueue, Queue, BULK};
use usnm_store::ObjectStore;

use super::ledger::{self, Ledger, Outcome, Queued, DEAD_LETTERED, IMPORTED, NOT_SENT, WITHDRAWN};
use super::seed::{self, Options, SeedReport};
use super::supersession;
use super::sync;
use crate::ocr_damage::{self, PageRow, VersionBatch, VersionList};

const GER: &str = "sn00000010";
const ENG: &str = "sn00000020";
const FRE: &str = "sn00000030";
const JPN: &str = "sn00000040";

struct Fx {
    _dir: tempfile::TempDir,
    dir: std::path::PathBuf,
    state: State,
    curated: Arc<dyn ObjectStore>,
    reference: Arc<dyn ObjectStore>,
    queue: Arc<dyn Queue>,
    out: Arc<dyn ObjectStore>,
}

fn open(dir: &std::path::Path, sub: &str) -> Arc<dyn ObjectStore> {
    usnm_store::open(dir.join(sub).to_str().unwrap()).unwrap()
}

fn page(batch: &str, lccn: &str, day: u32, seq: u16, lang: &str, rate: f64) -> PageRow {
    let date = NaiveDate::from_ymd_opt(1890, 5, day).unwrap();
    PageRow {
        doc_id: PageKey::new(lccn, date, 1, seq).unwrap().doc_id(),
        lccn: lccn.into(),
        date,
        edition: 1,
        seq,
        batch: batch.into(),
        batch_version: 1,
        text_status: "ok",
        lang: Some(lang.into()),
        decision: "detected",
        mixed_with: None,
        script: Some("latin"),
        damage_rate: Some(rate),
        function_share: Some(0.3),
        garbage_share: Some(0.01),
        words: 500,
        head: 100,
        near: (rate * 100.0) as u32,
    }
}

fn doc(lccn: &str, day: u32, seq: u16) -> String {
    PageKey::new(lccn, NaiveDate::from_ymd_opt(1890, 5, day).unwrap(), 1, seq)
        .unwrap()
        .doc_id()
}

/// Version `v1`:
/// - `aa_ger`: a German title, 6 pages at 0.5 (two issues, given out of
///   order), rank 2.4;
/// - `zz_dup`: two of `aa_ger`'s pages again (copies the version doesn't
///   keep) and one of its own at 0.4, rank 1.1;
/// - `bb_eng`: an English title, 4 pages at 0.3 and 2 at 0.05, rank 0.8;
/// - `cc_fre`: a French title at 0.9 (not a pilot language);
/// - `dd_jpn`: a Japanese title at 0.9.
async fn fixture() -> Fx {
    let dir = tempfile::tempdir().unwrap();
    let curated = open(dir.path(), "curated");
    let reference = open(dir.path(), "reference");
    let queue: Arc<dyn Queue> = Arc::new(LocalQueue::new(dir.path().join("queue")));
    let out = open(dir.path(), "out");
    let mut tables: Vec<(&str, &str, Vec<PageRow>)> = vec![
        (
            "aa_ger",
            GER,
            [(4, 1), (4, 2), (4, 3), (3, 1), (3, 2), (3, 3)]
                .iter()
                .map(|&(d, s)| page("aa_ger", GER, d, s, "ger", 0.5))
                .collect(),
        ),
        (
            "zz_dup",
            GER,
            vec![
                page("zz_dup", GER, 3, 1, "ger", 0.5),
                page("zz_dup", GER, 3, 2, "ger", 0.5),
                page("zz_dup", GER, 5, 1, "ger", 0.4),
            ],
        ),
        (
            "bb_eng",
            ENG,
            (1..=6)
                .map(|s| page("bb_eng", ENG, 7, s, "eng", if s <= 4 { 0.3 } else { 0.05 }))
                .collect(),
        ),
        ("cc_fre", FRE, vec![page("cc_fre", FRE, 8, 1, "fre", 0.9)]),
        ("dd_jpn", JPN, vec![page("dd_jpn", JPN, 9, 1, "eng", 0.9)]),
    ];
    tables.sort_by(|a, b| a.0.cmp(b.0));
    // Every page's scan is held (the scan gate), unless a test publishes a
    // newer list.
    let held = tables
        .iter()
        .flat_map(|(batch, _, rows)| {
            rows.iter().map(|r| usnm_ocr_contract::fetched::Fetched {
                batch: (*batch).into(),
                doc_id: r.doc_id.clone(),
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
    let mut listed = Vec::new();
    for (batch, lccn, rows) in &tables {
        let table = ocr_damage::table_path(batch, 1);
        curated
            .put_new(&table, ocr_damage::encode_table(rows).unwrap(), "x")
            .await
            .unwrap();
        listed.push(VersionBatch {
            batch: (*batch).into(),
            version: 1,
            table,
            summary: ocr_damage::summary_path(batch, 1),
        });
        batches.push(RunBatch {
            batch: (*batch).into(),
            curated: Curated {
                version: 1,
                parts: vec![],
                counts: String::new(),
                pages: rows.len() as u64,
                ok_pages: rows.len() as u64,
                lccns: vec![(*lccn).into()],
                source_sha256: String::new(),
                first: String::new(),
                last: String::new(),
            },
        });
    }
    let list = VersionList {
        index_version: "v1".into(),
        metric_version: usnm_core::damage::VERSION,
        batches: listed,
    };
    curated
        .put_new(
            &ocr_damage::versions_path("v1"),
            serde_json::to_vec(&list).unwrap(),
            "x",
        )
        .await
        .unwrap();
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
                {"lccn": GER, "languages": ["ger"]},
                {"lccn": ENG, "languages": ["eng"]},
                {"lccn": FRE, "languages": ["fre"]},
                {"lccn": JPN, "languages": ["jpn", "eng"]},
            ]))
            .unwrap(),
            "x",
        )
        .await
        .unwrap();
    let state = State::new(Arc::new(MemoryDocs::default()));
    state.set_current_version("v1").await.unwrap();
    Fx {
        dir: dir.path().to_path_buf(),
        _dir: dir,
        state,
        curated,
        reference,
        queue,
        out,
    }
}

fn plan(window: u64) -> Options {
    Options {
        plan: "bulk-1".into(),
        window,
        ..Options::default()
    }
}

impl Fx {
    async fn seed(&self, opts: &Options) -> anyhow::Result<SeedReport> {
        let stores = seed::Stores {
            curated: self.curated.as_ref(),
            reference: self.reference.as_ref(),
            queue: &self.queue,
            out: Some(self.out.as_ref()),
            american_stories: None,
            handoff: None,
            gate: None,
        };
        seed::run(&self.state, "test", &stores, opts).await
    }

    /// One run with the controller's held-pages lists read from `handoff` (#1754).
    async fn seed_settled(
        &self,
        opts: &Options,
        handoff: &dyn ObjectStore,
    ) -> anyhow::Result<SeedReport> {
        let stores = seed::Stores {
            curated: self.curated.as_ref(),
            reference: self.reference.as_ref(),
            queue: &self.queue,
            out: Some(self.out.as_ref()),
            american_stories: None,
            handoff: Some(handoff),
            gate: None,
        };
        seed::run(&self.state, "test", &stores, opts).await
    }

    /// Take every message off `ocr-bulk`, as workers would.
    async fn drain(&self) -> Vec<OcrMessage> {
        let mut out = Vec::new();
        while let Some(m) = self
            .queue
            .receive(BULK, Duration::from_secs(1800))
            .await
            .unwrap()
        {
            out.push(decode(&m.text).unwrap().0);
            self.queue.delete(&m).await.unwrap();
        }
        out
    }

    async fn outcome(&self, doc_id: &str, outcome: &str, cause: Option<&str>, at: DateTime<Utc>) {
        ledger::write_outcomes(
            self.curated.as_ref(),
            &[Outcome {
                doc_id: doc_id.into(),
                outcome: outcome.into(),
                cause: cause.map(str::to_owned),
                kind: None,
                source: format!("{doc_id}-{}", at.timestamp_micros()),
                at,
                run: "test".into(),
                message_sha256: None,
            }],
            at,
            &super::run_id(at),
        )
        .await
        .unwrap();
    }

    async fn ledger_files(&self) -> Vec<String> {
        self.curated
            .list(&format!("{}/queued", super::ROOT))
            .await
            .unwrap()
    }
}

#[tokio::test]
async fn a_dry_run_ranks_units_and_writes_nothing() {
    let fx = fixture().await;
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    let order: Vec<(&str, u64)> = r
        .units
        .iter()
        .map(|u| (u.batch.as_str(), u.queued))
        .collect();
    // French isn't a pilot language and Japanese titles are never seeded;
    // the 0.05 English pages are under the minimum damage.
    assert_eq!(order, [("aa_ger", 6), ("zz_dup", 1), ("bb_eng", 4)]);
    assert_eq!(r.queued, 11);
    assert_eq!(r.skipped.get("duplicate"), Some(&2));
    // Issue order within a unit.
    assert_eq!(
        r.units[0].pages,
        [
            doc(GER, 3, 1),
            doc(GER, 3, 2),
            doc(GER, 3, 3),
            doc(GER, 4, 1),
            doc(GER, 4, 2),
            doc(GER, 4, 3)
        ]
    );
    assert!((r.units[0].score - 2.4).abs() < 1e-9);
    assert!(fx.ledger_files().await.is_empty());
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 0);
    assert!(fx
        .curated
        .list(&format!("{}/seed", super::ROOT))
        .await
        .unwrap()
        .is_empty());
}

#[tokio::test]
async fn never_more_than_the_window_outstanding() {
    let fx = fixture().await;
    let r = fx.seed(&plan(5)).await.unwrap();
    assert_eq!(r.queued, 5);
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 5);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding_count(), 5);

    // The queue is above the refill threshold (half the window).
    let r = fx.seed(&plan(5)).await.unwrap();
    assert!(!r.refill);
    assert_eq!(r.queued, 0);

    // Workers took every message, but no result is back: still 5 outstanding.
    let msgs = fx.drain().await;
    assert_eq!(msgs.len(), 5);
    assert!(msgs
        .iter()
        .all(|m| m.language == "deu" && m.batch == "aa_ger"));
    assert!(msgs.iter().all(|m| m.score == Some(0.5)));
    let r = fx.seed(&plan(5)).await.unwrap();
    assert!(r.refill);
    assert_eq!(r.in_flight, 5);
    assert_eq!(r.queued, 0);

    // Three come back imported: three more go out, in rank order.
    for m in &msgs[..3] {
        let id = m.key().unwrap().doc_id();
        fx.outcome(&id, IMPORTED, None, Utc::now()).await;
    }
    let r = fx.seed(&plan(5)).await.unwrap();
    assert_eq!(r.in_flight, 2);
    assert_eq!(r.queued, 3);
    let units: Vec<(&str, u64)> = r
        .units
        .iter()
        .map(|u| (u.batch.as_str(), u.queued))
        .collect();
    assert_eq!(units, [("aa_ger", 1), ("zz_dup", 1), ("bb_eng", 1)]);
    // aa_ger and zz_dup are finished for the plan; bb_eng isn't.
    let done = fx
        .curated
        .list(&format!("{}/seed/plans/bulk-1/done", super::ROOT))
        .await
        .unwrap();
    assert_eq!(done.len(), 1);
    let body = fx.curated.get(&done[0]).await.unwrap().unwrap();
    let units: Vec<seed::DoneUnit> = serde_json::from_slice(&body).unwrap();
    let names: Vec<&str> = units.iter().map(|u| u.batch.as_str()).collect();
    assert_eq!(names, ["aa_ger", "zz_dup"]);
}

#[tokio::test]
async fn a_pilot_is_one_group_within_its_budget() {
    let fx = fixture().await;
    let two = Options {
        pilot: true,
        max_pages: Some(3),
        ..plan(100)
    };
    assert!(fx.seed(&two).await.is_err(), "two groups");
    let unbounded = Options {
        pilot: true,
        languages: vec!["deu".into()],
        ..plan(100)
    };
    assert!(fx.seed(&unbounded).await.is_err(), "no budget");
    let too_big = Options {
        max_pages: Some(seed::PILOT_MAX_PAGES + 1),
        ..unbounded.clone()
    };
    assert!(fx.seed(&too_big).await.is_err(), "budget over the cap");

    let pilot = Options {
        plan: "pilot-deu".into(),
        max_pages: Some(4),
        ..unbounded
    };
    let r = fx.seed(&pilot).await.unwrap();
    assert_eq!(r.queued, 4);
    assert_eq!(r.budget_left, Some(4));
    let msgs = fx.drain().await;
    assert!(msgs.iter().all(|m| m.language == "deu"));
    let r = fx.seed(&pilot).await.unwrap();
    assert_eq!(r.budget_left, Some(0));
    assert_eq!(r.queued, 0);

    // A batch list is a group too.
    let batches = Options {
        plan: "pilot-eng".into(),
        pilot: true,
        batches: vec!["bb_eng_ver01".into()],
        max_pages: Some(10),
        dry_run: true,
        ..plan(100)
    };
    let r = fx.seed(&batches).await.unwrap();
    assert_eq!(r.queued, 4);
    assert!(r.units.iter().all(|u| u.batch == "bb_eng"));
    // A batch version that isn't the published one is refused.
    let stale = Options {
        batches: vec!["bb_eng_ver02".into()],
        ..batches
    };
    let err = fx.seed(&stale).await.unwrap_err();
    assert!(format!("{err:#}").contains("publishes bb_eng_ver01"));
}

#[tokio::test]
async fn other_languages_on_request() {
    let fx = fixture().await;
    let r = fx
        .seed(&Options {
            languages: vec!["fra".into()],
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!(r.queued, 1);
    assert_eq!(r.units[0].batch, "cc_fre");
    let bad = Options {
        languages: vec!["xx".into()],
        ..plan(100)
    };
    assert!(fx.seed(&bad).await.is_err());
    let years = Options {
        years: Some((1900, 1910)),
        dry_run: true,
        ..plan(100)
    };
    assert_eq!(fx.seed(&years).await.unwrap().queued, 0);
}

fn mine(doc_id: &str, attempt: u32, at: DateTime<Utc>) -> Queued {
    Queued {
        doc_id: doc_id.into(),
        batch: "aa_ger".into(),
        batch_version: 1,
        reason: "bulk".into(),
        language: "deu".into(),
        plan: "bulk-1".into(),
        attempt,
        request_day: None,
        queued_at: at,
        retry_message_at: None,
        retry_run: None,
        column_cut_reread: None,
        message_score: None,
    }
}

#[tokio::test]
async fn retries_after_14_days_dequeue_count_and_unroutable() {
    let fx = fixture().await;
    let now = Utc::now();
    let old = now - chrono::Duration::days(15);
    let rows = vec![
        // Timed out: queued again.
        mine(&doc(GER, 3, 1), 1, old),
        // Timed out with its three retries spent.
        mine(&doc(GER, 3, 2), 4, old),
        // Dead-lettered after 5 receives: queued again.
        mine(&doc(GER, 3, 3), 1, now - chrono::Duration::hours(3)),
        // Unroutable an hour ago: waits.
        mine(&doc(GER, 4, 1), 1, now - chrono::Duration::hours(3)),
        // Unroutable 7 hours ago: queued again.
        mine(&doc(GER, 4, 2), 1, now - chrono::Duration::hours(9)),
        // Recent, no result: in flight.
        mine(&doc(GER, 4, 3), 1, now - chrono::Duration::hours(1)),
    ];
    ledger::write_queued(fx.curated.as_ref(), &rows, old, "r1")
        .await
        .unwrap();
    fx.outcome(
        &doc(GER, 3, 3),
        DEAD_LETTERED,
        Some("dequeue_count"),
        now - chrono::Duration::hours(2),
    )
    .await;
    fx.outcome(
        &doc(GER, 4, 1),
        DEAD_LETTERED,
        Some("unroutable"),
        now - chrono::Duration::hours(1),
    )
    .await;
    fx.outcome(
        &doc(GER, 4, 2),
        DEAD_LETTERED,
        Some("unroutable"),
        now - chrono::Duration::hours(7),
    )
    .await;
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!(r.in_flight, 1);
    assert_eq!(r.requeued.get("timed_out"), Some(&1));
    assert_eq!(r.requeued.get("dequeue_count"), Some(&1));
    assert_eq!(r.requeued.get("unroutable"), Some(&1));
    assert_eq!(r.skipped.get("retries_spent"), Some(&1));
    let mut again = r.requeue_pages.clone();
    again.sort();
    assert_eq!(again, [doc(GER, 3, 1), doc(GER, 3, 3), doc(GER, 4, 2)]);

    let r = fx.seed(&plan(100)).await.unwrap();
    assert_eq!(r.requeued.values().sum::<u64>(), 3);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.queued[&doc(GER, 3, 1)].attempt, 2);
    assert_eq!(l.unroutable_cycles(&doc(GER, 4, 2)), 1);
}

#[tokio::test]
async fn an_already_imported_reread_is_never_timed_out() {
    let fx = fixture().await;
    let now = Utc::now();
    let old = now - chrono::Duration::days(15);
    let rows = vec![mine(&doc(GER, 3, 1), 1, old)];
    ledger::write_queued(fx.curated.as_ref(), &rows, old, "r1")
        .await
        .unwrap();
    fx.outcome(
        &doc(GER, 3, 1),
        ledger::ALREADY_IMPORTED,
        None,
        now - chrono::Duration::days(1),
    )
    .await;
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!(r.requeued.get("timed_out"), None);
    assert_eq!(r.in_flight, 0);
    assert!(r.requeue_pages.is_empty());
}

/// #2122: a timed-out column-cut re-read is retried as one, keeping its
/// reservation's mark as `ocr-requeue` does, and only with its scan held.
#[tokio::test]
async fn a_timed_out_re_read_keeps_its_mark_and_needs_its_scan() {
    let fx = fixture().await;
    let old = Utc::now() - chrono::Duration::days(15);
    let list = "c".repeat(64);
    let rows: Vec<Queued> = [doc(GER, 3, 1), doc(GER, 3, 2), doc(GER, 4, 1)]
        .iter()
        .map(|d| Queued {
            column_cut_reread: Some(list.clone()),
            retry_message_at: Some(old),
            ..mine(d, 1, old)
        })
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, old, "r1")
        .await
        .unwrap();
    // The controller holds the first page's older whole-page message, which
    // settles that read, not the re-read; it holds the third page's re-read
    // message itself, which settles the re-read.
    let handoff = open(&fx.dir, "handoff");
    let whole = usnm_ocr_contract::boinc::sha256(b"the whole-page message");
    let marked = rows[2].marked_message_sha256().unwrap();
    let body = serde_json::json!({
        "schema_version": 1,
        "pages": {doc(GER, 3, 1): [whole], doc(GER, 4, 1): [marked]},
    });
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
    // Only the first and third pages' scans are held.
    fetched_list(
        &fx,
        "20261002T000000Z",
        &[("aa_ger", doc(GER, 3, 1)), ("aa_ger", doc(GER, 4, 1))],
    )
    .await;
    let r = fx.seed_settled(&plan(3), handoff.as_ref()).await.unwrap();
    assert_eq!(r.requeued.get("timed_out"), Some(&1), "{r:?}");
    assert_eq!(r.skipped.get("reread_scan_not_held"), Some(&1), "{r:?}");
    assert_eq!(r.skipped.get("settled_held"), Some(&1), "{r:?}");
    assert_eq!(r.settled_held, 1, "{r:?}");
    let sent: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert_eq!(sent, [doc(GER, 3, 1)]);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    let retried = &l.queued[&doc(GER, 3, 1)];
    assert_eq!(retried.attempt, 2);
    assert_eq!(retried.column_cut_reread.as_deref(), Some(list.as_str()));
    let left = &l.queued[&doc(GER, 3, 2)];
    assert_eq!(left.attempt, 1, "not parked: no reservation is written");
    assert_eq!(left.column_cut_reread.as_deref(), Some(list.as_str()));
    assert_eq!(l.queued[&doc(GER, 4, 1)].attempt, 1, "settled: left alone");
}

#[tokio::test]
async fn the_scan_gate_holds_back_new_and_timed_out_pages_without_a_scan() {
    let fx = fixture().await;
    let old = Utc::now() - chrono::Duration::days(15);
    ledger::write_queued(
        fx.curated.as_ref(),
        &[mine(&doc(GER, 3, 1), 1, old)],
        old,
        "r1",
    )
    .await
    .unwrap();
    // Only one other page's scan is held.
    fetched_list(&fx, "20261002T000000Z", &[("aa_ger", doc(GER, 3, 2))]).await;

    // A dry run counts the pages that would wait and writes nothing.
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(3)
        })
        .await
        .unwrap();
    assert_eq!(r.requeued.get("timed_out"), Some(&1));
    assert_eq!(r.skipped.get("awaiting_scan"), Some(&2), "{r:?}");
    assert!(fx
        .curated
        .list("ocr-local/awaiting")
        .await
        .unwrap()
        .is_empty());

    let r = fx.seed(&plan(3)).await.unwrap();
    assert_eq!(r.requeued.get("timed_out"), Some(&1));
    assert_eq!(r.skipped.get("awaiting_scan"), Some(&2), "{r:?}");
    // Only the held page is sent; the timed-out one is queued again in the
    // ledger but waits for its scan.
    let sent: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert_eq!(sent, [doc(GER, 3, 2)]);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding(&doc(GER, 3, 1)).unwrap().attempt, 2);
    assert_eq!(l.outstanding_count(), 3);
    assert_eq!(
        fx.curated.list("ocr-local/awaiting").await.unwrap().len(),
        1
    );
    // The seeder's records say so: a timed-out one is left to its retries.
    let files = fx.curated.list("ocr-local/awaiting").await.unwrap();
    let body = fx.curated.get(&files[0]).await.unwrap().unwrap();
    for line in body.split(|b| *b == b'\n').filter(|l| !l.is_empty()) {
        let r: crate::scan_gate::Awaiting = serde_json::from_slice(line).unwrap();
        assert!(r.seeded, "{r:?}");
    }
}

#[tokio::test]
async fn frozen_timeout_and_dead_letter_candidates_are_never_retried() {
    let fx = fixture().await;
    let now = Utc::now();
    let old = now - chrono::Duration::days(15);
    let rows = vec![
        // Timed out, frozen.
        mine(&doc(GER, 3, 1), 1, old),
        // Dead-lettered after 5 receives, frozen.
        mine(&doc(GER, 3, 3), 1, now - chrono::Duration::hours(3)),
        // Timed out, not frozen: the control.
        mine(&doc(GER, 4, 3), 1, old),
    ];
    ledger::write_queued(fx.curated.as_ref(), &rows, old, "r1")
        .await
        .unwrap();
    fx.outcome(
        &doc(GER, 3, 3),
        DEAD_LETTERED,
        Some("dequeue_count"),
        now - chrono::Duration::hours(2),
    )
    .await;
    let mut list = String::from("page\tsets\n");
    for d in [doc(GER, 3, 1), doc(GER, 3, 3)] {
        let key = PageKey::from_doc_id(&d).unwrap().to_string();
        list.push_str(&format!("{key}\tdeu:keep\n"));
    }
    let sha = crate::alternate::digest(list.as_bytes());
    fx.curated
        .put_new(&crate::frozen::path(&sha), list.into_bytes(), "x")
        .await
        .unwrap();
    let r = fx
        .seed(&Options {
            frozen: Some(sha),
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!(r.requeued.get("timed_out"), Some(&1), "{r:?}");
    assert_eq!(r.requeued.get("dequeue_count"), None, "{r:?}");
    assert!(r.skipped.get("frozen").is_some_and(|&n| n >= 2), "{r:?}");
    assert!(!r.requeue_pages.contains(&doc(GER, 3, 1)), "{r:?}");
    assert!(!r.requeue_pages.contains(&doc(GER, 3, 3)), "{r:?}");

    let sent: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(sent.contains(&doc(GER, 4, 3)), "{sent:?}");
    assert!(!sent.contains(&doc(GER, 3, 1)), "{sent:?}");
    assert!(!sent.contains(&doc(GER, 3, 3)), "{sent:?}");

    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.queued[&doc(GER, 3, 1)].attempt, 1);
    assert_eq!(l.queued[&doc(GER, 3, 3)].attempt, 1);
    assert_eq!(l.queued[&doc(GER, 4, 3)].attempt, 2);
}

#[test]
fn unroutable_waits_double_up_to_48_hours() {
    let w: Vec<i64> = (1..=6).map(seed::unroutable_wait_hours).collect();
    assert_eq!(w, [6, 12, 24, 48, 48, 48]);
}

#[tokio::test]
async fn deliberate_retry_never_times_out_into_automatic_seed_work() {
    let fx = fixture().await;
    let old = Utc::now() - chrono::Duration::days(30);
    let previous = mine(&doc(GER, 3, 1), 1, old - chrono::Duration::days(1));
    let retry = super::boinc::next_attempt(&previous, old, "boinc-0123456789ab").unwrap();
    ledger::write_queued(
        fx.curated.as_ref(),
        std::slice::from_ref(&retry),
        old,
        "explicit",
    )
    .await
    .unwrap();
    let report = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert!(!report.requeue_pages.contains(&retry.doc_id));
    assert!(report.in_flight >= 1);
    assert_eq!(
        ledger::load(fx.curated.as_ref()).await.unwrap().queued[&retry.doc_id],
        retry
    );
}

#[test]
fn seed_batch_filters_use_the_message_contract() {
    for batch in [
        "curiv_joshuaTree",
        "lu_Cypher",
        "me_Bissonnette",
        "vi_White",
        "wvu_Quote",
        &format!("nbu_{}", "A".repeat(124)),
    ] {
        for filter in [batch.to_owned(), format!("{batch}_ver01")] {
            let opts = Options {
                batches: vec![filter],
                ..plan(1)
            };
            opts.check().unwrap();
            assert!(opts.batch_set().contains(batch));
        }
    }
    for batch in [
        "NBU_gage",
        "nbu_bad-name",
        "nbu_",
        "nbu_name_ver001",
        &format!("nbu_{}", "A".repeat(125)),
    ] {
        assert!(
            Options {
                batches: vec![batch.into()],
                ..plan(1)
            }
            .check()
            .is_err(),
            "{batch}"
        );
    }
}

#[test]
fn window_and_years() {
    assert_eq!(seed::auto_window(0.0), seed::MIN_AUTO_WINDOW);
    assert_eq!(seed::auto_window(1000.0), 2000);
    assert_eq!(seed::parse_years("").unwrap(), None);
    assert_eq!(seed::parse_years("1890").unwrap(), Some((1890, 1890)));
    assert_eq!(seed::parse_years("1850-1919").unwrap(), Some((1850, 1919)));
    assert!(seed::parse_years("1919-x").is_err());
    assert!(Options {
        years: Some((1919, 1850)),
        ..plan(1)
    }
    .check()
    .is_err());
}

#[tokio::test]
async fn ocr_sync_seeds_after_its_imports() {
    let fx = fixture().await;
    let stores = sync::Stores {
        curated: Arc::clone(&fx.curated),
        reference: Arc::clone(&fx.reference),
        out: open(&fx.dir, "out"),
        quarantine: open(&fx.dir, "quarantine"),
        requests: None,
        queue: Arc::clone(&fx.queue),
        handoff: None,
    };
    // No plan: nothing queued.
    let status = sync::run(&fx.state, "test", &stores, &sync::Options::default())
        .await
        .unwrap();
    assert!(status.seed.is_none());
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 0);

    let opts = sync::Options {
        seed: plan(4),
        ..sync::Options::default()
    };
    let status = sync::run(&fx.state, "test", &stores, &opts).await.unwrap();
    assert_eq!(status.seed.as_ref().map(|s| s.queued), Some(4));
    assert_eq!(status.queues.get(BULK), Some(&4));
    assert_eq!(status.outstanding, 4);
}

/// A queue whose puts fail after `ok` of them.
#[derive(Debug)]
struct Flaky {
    inner: Arc<dyn Queue>,
    ok: std::sync::atomic::AtomicUsize,
}

#[async_trait::async_trait]
impl Queue for Flaky {
    async fn receive(
        &self,
        queue: &str,
        visibility: Duration,
    ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
        self.inner.receive(queue, visibility).await
    }
    async fn delete(&self, msg: &usnm_store::queue::Received) -> anyhow::Result<()> {
        self.inner.delete(msg).await
    }
    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        use std::sync::atomic::Ordering;
        // Sends in these tests are sequential.
        if self.ok.load(Ordering::SeqCst) == 0 {
            anyhow::bail!("queue unavailable");
        }
        self.ok.fetch_sub(1, Ordering::SeqCst);
        self.inner.send(queue, text).await
    }
    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        self.inner.approximate_count(queue).await
    }
}

#[tokio::test]
async fn a_failed_put_leaves_the_rest_not_sent_and_they_go_out_next_run() {
    let fx = fixture().await;
    let flaky: Arc<dyn Queue> = Arc::new(Flaky {
        inner: Arc::clone(&fx.queue),
        ok: 2.into(),
    });
    let stores = seed::Stores {
        curated: fx.curated.as_ref(),
        reference: fx.reference.as_ref(),
        queue: &flaky,
        out: Some(fx.out.as_ref()),
        american_stories: None,
        handoff: None,
        gate: None,
    };
    let err = seed::run(&fx.state, "test", &stores, &plan(5))
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("2 pages after it are recorded as not sent"));
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    // Two sent, one that may have gone out, two never sent.
    assert_eq!(l.outstanding_count(), 3);
    assert_eq!(
        l.outcomes
            .values()
            .filter(|o| o.outcome == NOT_SENT)
            .count(),
        2
    );
    // The lock was given back, and the next run sends the two.
    let r = fx
        .seed(&Options {
            refill_below: 5,
            ..plan(5)
        })
        .await
        .unwrap();
    assert_eq!(r.requeued.get(NOT_SENT), Some(&2));
    assert_eq!(r.queued, 0);
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 4);
}

#[tokio::test]
async fn an_unroutable_dead_letter_drained_twice_is_one_cycle() {
    let fx = fixture().await;
    let id = doc(GER, 3, 1);
    let at = Utc::now() - chrono::Duration::hours(8);
    ledger::write_queued(
        fx.curated.as_ref(),
        &[mine(&id, 1, at - chrono::Duration::hours(1))],
        at,
        "r1",
    )
    .await
    .unwrap();
    for run in ["a", "b"] {
        let o = Outcome {
            doc_id: id.clone(),
            outcome: DEAD_LETTERED.into(),
            cause: Some("unroutable".into()),
            kind: None,
            source: "message-1".into(),
            at,
            run: run.into(),
            message_sha256: None,
        };
        ledger::write_outcomes(fx.curated.as_ref(), &[o], at, run)
            .await
            .unwrap();
    }
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.unroutable_cycles(&id), 1);
    // One cycle waits 6 hours, not 12: queued again after 8.
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!(r.requeue_pages, [id]);
}

#[tokio::test]
async fn the_automatic_window_follows_the_imports() {
    let fx = fixture().await;
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(0)
        })
        .await
        .unwrap();
    assert_eq!(r.window, seed::MIN_AUTO_WINDOW);
    assert_eq!(r.refill_below, seed::MIN_AUTO_WINDOW / 2);
    // 1,400 pages imported over two days: 700 a day, a window of 1,400.
    let now = Utc::now();
    let rows: Vec<Outcome> = (0..1400)
        .map(|i| Outcome {
            doc_id: format!("sn99999999_1890-01-01_ed-1_seq-{i}"),
            outcome: IMPORTED.into(),
            cause: None,
            kind: None,
            source: format!("pages/p{i}.parquet"),
            at: now - chrono::Duration::hours(if i % 2 == 0 { 47 } else { 1 }),
            run: "imp".into(),
            message_sha256: None,
        })
        .collect();
    ledger::write_outcomes(fx.curated.as_ref(), &rows, now, "imp")
        .await
        .unwrap();
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(0)
        })
        .await
        .unwrap();
    assert!((1400..=1440).contains(&r.window), "{}", r.window);
}

#[tokio::test]
async fn tables_of_another_metric_version_are_refused() {
    let fx = fixture().await;
    let path = ocr_damage::versions_path("v1");
    let mut list: VersionList =
        serde_json::from_slice(&fx.curated.get(&path).await.unwrap().unwrap()).unwrap();
    list.metric_version += 1;
    fx.curated
        .put(&path, serde_json::to_vec(&list).unwrap(), "x")
        .await
        .unwrap();
    let err = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("run ocr-damage again"));
}

/// The prefetch manifest for `v1`: `aa_ger`'s six pages (keep set, German
/// before the 1920s), `bb_eng`'s (buffer set) and `cc_fre`'s (keep set,
/// not asked for).
async fn manifest(fx: &Fx) {
    use usnm_ocr_contract::prefetch::{encode, sort, ManifestRow};
    let mut rows: Vec<ManifestRow> = Vec::new();
    let row = |batch: &str, lccn: &str, day: u32, seq: u16, lang: &str, rate: f64| {
        let key = PageKey::from_doc_id(&doc(lccn, day, seq)).unwrap();
        ManifestRow::new(&key, batch, 1, Some(lang.into()), "detected", rate)
    };
    for (d, s) in [(4, 1), (4, 2), (4, 3), (3, 1), (3, 2), (3, 3)] {
        rows.push(row("aa_ger", GER, d, s, "ger", 0.5));
    }
    for s in 1..=4 {
        rows.push(row("bb_eng", ENG, 7, s, "eng", 0.3));
    }
    rows.push(row("cc_fre", FRE, 8, 1, "fre", 0.9));
    sort(&mut rows);
    fx.curated
        .put_new(
            &format!("{}/manifest.parquet", crate::ocr_prefetch::dir("v1", None)),
            encode(&rows).unwrap(),
            "x",
        )
        .await
        .unwrap();
}

/// Remove the fixture's list that holds every page.
async fn no_fetched_list(fx: &Fx) {
    let path = usnm_ocr_contract::fetched::path("v1", "node0", "20261001T000000Z");
    let info = fx.out.list_info("fetched/v1").await.unwrap();
    let info = info.iter().find(|i| i.path == path).unwrap();
    assert!(fx.out.delete_if_match(&path, &info.etag).await.unwrap());
}

async fn fetched_list(fx: &Fx, stamp: &str, pages: &[(&str, String)]) {
    use usnm_ocr_contract::fetched::{encode, path, Fetched};
    let set = pages
        .iter()
        .map(|(b, d)| Fetched {
            batch: (*b).into(),
            doc_id: d.clone(),
        })
        .collect();
    fx.out
        .put_new(
            &path("v1", "node2", stamp),
            encode("v1", &set).unwrap(),
            "x",
        )
        .await
        .unwrap();
}

fn fetched_plan() -> Options {
    Options {
        plan: "pilot-german-frak2021".into(),
        languages: vec!["ger".into()],
        max_pages: Some(3),
        window: 100,
        source: seed::Source::Fetched,
        ..Options::default()
    }
}

#[tokio::test]
async fn the_fetched_source_queues_keep_pages_on_the_newest_list_in_fetch_order() {
    let fx = fixture().await;
    manifest(&fx).await;
    no_fetched_list(&fx).await;
    // No list yet: nothing is queued, and the error says what to run.
    let err = fx.seed(&fetched_plan()).await.unwrap_err();
    assert!(format!("{err:#}").contains("publish-fetched"), "{err:#}");

    // An older list has every page; the newest lacks issue 3's seq 2, and
    // has an English (buffer) page and one that isn't in the manifest.
    let all: Vec<(&str, String)> = [(3, 1), (3, 2), (3, 3), (4, 1), (4, 2), (4, 3)]
        .iter()
        .map(|&(d, s)| ("aa_ger", doc(GER, d, s)))
        .collect();
    fetched_list(&fx, "20261012T000000Z", &all).await;
    let mut newest: Vec<(&str, String)> = all
        .iter()
        .filter(|(_, d)| *d != doc(GER, 3, 2))
        .cloned()
        .collect();
    newest.push(("bb_eng", doc(ENG, 7, 1)));
    newest.push(("aa_ger", doc(GER, 9, 9)));
    fetched_list(&fx, "20261012T010000Z", &newest).await;

    let r = fx.seed(&fetched_plan()).await.unwrap();
    let f = r.fetched.as_ref().unwrap();
    assert_eq!((f.listed, f.keep_pages, f.on_list), (7, 6, 5));
    assert!(f.list.ends_with("node2.20261012T010000Z.parquet"));
    assert_eq!(r.queued, 3, "{r:?}");
    let msgs = fx.drain().await;
    let pages: Vec<String> = msgs
        .iter()
        .map(|m| m.page.parse::<PageKey>().unwrap().doc_id())
        .collect();
    assert_eq!(pages, [doc(GER, 3, 1), doc(GER, 3, 3), doc(GER, 4, 1)]);
    assert!(msgs
        .iter()
        .all(|m| m.language == "deu" && m.batch == "aa_ger"));

    // The budget is spent.
    let r = fx.seed(&fetched_plan()).await.unwrap();
    assert_eq!(r.queued, 0);
    assert_eq!(r.budget_left, Some(0));
}

#[tokio::test]
async fn the_buffer_set_is_opt_in_and_a_frozen_page_is_never_queued() {
    let fx = fixture().await;
    manifest(&fx).await;
    let eng: Vec<(&str, String)> = (1..=4).map(|s| ("bb_eng", doc(ENG, 7, s))).collect();
    fetched_list(&fx, "20261012T000000Z", &eng).await;
    let english = |buffer: bool| Options {
        plan: "eng-buffer".into(),
        languages: vec!["eng".into()],
        window: 100,
        source: seed::Source::Fetched,
        fetched_buffer: buffer,
        dry_run: true,
        ..Options::default()
    };
    // Keep only: bb_eng isn't one of the worst English batches, so nothing.
    let r = fx.seed(&english(false)).await.unwrap();
    assert_eq!(r.queued, 0, "{r:?}");
    assert_eq!(r.fetched.as_ref().unwrap().buffer_pages, 0);

    // The buffer set needs the fetched source.
    let mut damage = english(true);
    damage.source = seed::Source::Damage;
    assert!(damage.check().is_err());

    // A pinned list that isn't stored fails the run.
    let frozen_key = PageKey::from_doc_id(&doc(ENG, 7, 2)).unwrap().to_string();
    let list = format!("page\tsets\n/{frozen_key}\teng:buffer\n");
    let sha = crate::alternate::digest(list.as_bytes());
    let mut pinned = english(true);
    pinned.frozen = Some(sha.clone());
    let err = fx.seed(&pinned).await.unwrap_err();
    assert!(
        format!("{err:#}").contains("no frozen page list"),
        "{err:#}"
    );

    // Stored: the buffer pages are queued except the frozen one.
    fx.curated
        .put_new(&crate::frozen::path(&sha), list.into_bytes(), "x")
        .await
        .unwrap();
    let r = fx.seed(&pinned).await.unwrap();
    let f = r.fetched.as_ref().unwrap();
    assert_eq!(
        (f.keep_pages, f.buffer_pages, f.on_list),
        (0, 4, 4),
        "{r:?}"
    );
    assert_eq!(r.queued, 3, "{r:?}");
    assert_eq!(r.skipped.get("frozen"), Some(&1));
    let fr = r.frozen.as_ref().unwrap();
    assert_eq!((fr.entries, fr.reached), (1, 1));
    assert_eq!(fr.pages, [doc(ENG, 7, 2)]);
}

#[tokio::test]
async fn an_unselected_manifest_seeds_worst_first_from_its_base_versions_fetched_list() {
    use usnm_ocr_contract::prefetch::{encode_with_selection, ManifestRow, UNSELECTED_V1};
    let fx = fixture().await;
    let row = |seq: u16, lang: Option<&str>, decision: &str, rate: f64| {
        let key = PageKey::from_doc_id(&doc(ENG, 9, seq)).unwrap();
        ManifestRow::new(&key, "bb_eng", 1, lang.map(Into::into), decision, rate)
    };
    // Stored in page order; an und page carries NaN for its missing rate.
    let rows = vec![
        row(5, Some("eng"), "detected", 0.05),
        row(6, Some("eng"), "detected", 0.2),
        row(7, None, "und", f64::NAN),
        row(8, Some("eng"), "detected", 0.0),
    ];
    fx.curated
        .put_new(
            &format!(
                "{}/manifest.parquet",
                crate::ocr_prefetch::dir("v1-unselected", None)
            ),
            encode_with_selection(&rows, Some(UNSELECTED_V1)).unwrap(),
            "x",
        )
        .await
        .unwrap();
    let pages: Vec<(&str, String)> = (5..=8).map(|s| ("bb_eng", doc(ENG, 9, s))).collect();
    fetched_list(&fx, "20261012T000000Z", &pages).await;
    let plan = |fetched_list: &str| Options {
        plan: "fetched-eng-unselected".into(),
        languages: vec!["eng".into()],
        window: 100,
        source: seed::Source::Fetched,
        manifest: "v1-unselected".into(),
        fetched_list: fetched_list.into(),
        // Would drop every page of an ordinary manifest here.
        min_damage: 0.3,
        ..Options::default()
    };

    // By default the list is the manifest's own, and none is published
    // under the unselected name.
    let err = fx.seed(&plan("")).await.unwrap_err();
    assert!(format!("{err:#}").contains("publish-fetched"), "{err:#}");
    assert!(fx.drain().await.is_empty());

    // Paired with the base version's list: every page, worst first, the
    // und page last and without a score.
    let r = fx.seed(&plan("v1")).await.unwrap();
    let f = r.fetched.as_ref().unwrap();
    assert_eq!(f.selection.as_deref(), Some(UNSELECTED_V1));
    assert!(f.list.contains("fetched/v1/"), "{}", f.list);
    assert_eq!(
        (
            f.keep_pages,
            f.buffer_pages,
            f.unselected_pages,
            f.unrated_pages,
            f.on_list
        ),
        (0, 0, 3, 1, 4),
        "{r:?}"
    );
    assert_eq!(r.queued, 4, "{r:?}");
    let msgs = fx.drain().await;
    let order: Vec<(String, Option<f64>)> = msgs
        .iter()
        .map(|m| (m.page.parse::<PageKey>().unwrap().doc_id(), m.score))
        .collect();
    assert_eq!(
        order,
        [
            (doc(ENG, 9, 6), Some(0.2)),
            (doc(ENG, 9, 5), Some(0.05)),
            (doc(ENG, 9, 8), Some(0.0)),
            (doc(ENG, 9, 7), None),
        ]
    );
    assert!(msgs
        .iter()
        .all(|m| m.language == "eng" && m.batch == "bb_eng"));
}

#[tokio::test]
async fn a_unit_with_a_frozen_page_is_never_marked_finished() {
    let fx = fixture().await;
    let key = PageKey::from_doc_id(&doc(GER, 4, 2)).unwrap().to_string();
    let list = format!("page\tsets\n{key}\tdeu:keep\n");
    let sha = crate::alternate::digest(list.as_bytes());
    fx.curated
        .put_new(&crate::frozen::path(&sha), list.into_bytes(), "x")
        .await
        .unwrap();
    let frozen = Options {
        frozen: Some(sha),
        ..plan(100)
    };
    let r = fx.seed(&frozen).await.unwrap();
    assert_eq!(r.skipped.get("frozen"), Some(&1), "{r:?}");
    let done = fx
        .curated
        .list(&format!("{}/seed/plans/bulk-1/done", super::ROOT))
        .await
        .unwrap();
    let mut finished = Vec::new();
    for path in &done {
        let body = fx.curated.get(path).await.unwrap().unwrap();
        let units: Vec<seed::DoneUnit> = serde_json::from_slice(&body).unwrap();
        finished.extend(units.into_iter().map(|u| u.batch));
    }
    assert!(!finished.iter().any(|b| b == "aa_ger"), "{finished:?}");

    // Unpinned, the same plan and filters queue the page.
    let r = fx.seed(&plan(100)).await.unwrap();
    assert_eq!(r.queued, 1, "{r:?}");
    let msgs = fx.drain().await;
    assert!(msgs
        .iter()
        .any(|m| m.key().unwrap().doc_id() == doc(GER, 4, 2)));
}

#[test]
fn marc_codes_are_taken_as_iso() {
    let o = Options {
        languages: vec!["ger".into(), "cze".into(), "eng".into()],
        ..Options::default()
    };
    assert_eq!(
        o.language_set().into_iter().collect::<Vec<_>>(),
        ["ces", "deu", "eng"]
    );
    assert!("fetched".parse::<seed::Source>().unwrap() == seed::Source::Fetched);
    assert!("nope".parse::<seed::Source>().is_err());
}

/// American Stories' texts for the pages it is told about, by doc id.
#[derive(Debug)]
struct Texts(std::collections::HashMap<String, String>);

#[async_trait::async_trait]
impl seed::AmericanStories for Texts {
    async fn texts(
        &self,
        _curated: &dyn ObjectStore,
        _batch: &RunBatch,
        lccn: &str,
    ) -> anyhow::Result<std::collections::HashMap<String, String>> {
        Ok(self
            .0
            .iter()
            .filter(|(id, _)| id.starts_with(lccn))
            .map(|(id, text)| (id.clone(), text.clone()))
            .collect())
    }
}

const CLEAN: &str = "The committee of the house met on the following morning to consider the \
    bill which had been laid before them by the governor of the state, and after a long \
    debate upon the question of the public lands they agreed that the measure should be \
    sent to the senate with the amendments that had been proposed by the members from the \
    northern counties, who thought that the money would be better spent upon the roads.";

#[tokio::test]
async fn skipping_by_american_stories_needs_its_texts_from_the_caller() {
    let fx = fixture().await;
    let opts = Options {
        skip_american_stories: true,
        ..plan(100)
    };
    let err = fx.seed(&opts).await.unwrap_err();
    assert!(
        format!("{err:#}").contains("needs American Stories' texts"),
        "{err:#}"
    );
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 0);
}

#[tokio::test]
async fn a_page_whose_american_stories_text_is_undamaged_is_skipped() {
    let fx = fixture().await;
    let texts = Texts(
        [doc(ENG, 7, 1), doc(ENG, 7, 2)]
            .into_iter()
            .map(|id| (id, CLEAN.to_owned()))
            .collect(),
    );
    let stores = seed::Stores {
        curated: fx.curated.as_ref(),
        reference: fx.reference.as_ref(),
        queue: &fx.queue,
        out: Some(fx.out.as_ref()),
        american_stories: Some(&texts),
        handoff: None,
        gate: None,
    };
    let opts = Options {
        skip_american_stories: true,
        ..plan(100)
    };
    let r = seed::run(&fx.state, "test", &stores, &opts).await.unwrap();
    // The two English pages American Stories reads cleanly stay home; the
    // rest of the fixture goes out as in `a_dry_run_ranks_units_and_writes_nothing`.
    assert_eq!(r.skipped.get("american_stories_undamaged"), Some(&2));
    assert_eq!(r.queued, 9);
    let queued: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(!queued.contains(&doc(ENG, 7, 1)));
    assert!(queued.contains(&doc(ENG, 7, 3)));
}

/// Stage a synthetic, rights-cleared reading of `doc_id` and select it with
/// a synthetic paired comparison: the entry a supersession list would hold.
async fn select_alternate(fx: &Fx, doc_id: &str, batch: &str) -> supersession::Entry {
    use crate::alternate::{self, digest, tests::Fixture};
    use crate::alternate_decisions::{self as decisions, Action, Decision, Subject};
    let mut f = Fixture::page(doc_id, "synthetic selected reading");
    f.clear_synthetic_rights();
    let staged = alternate::stage(
        &fx.state,
        "stage",
        fx.curated.as_ref(),
        &f.binding,
        &f.inputs(),
    )
    .await
    .unwrap();
    let subject = Subject {
        doc_id: doc_id.into(),
        source_image_sha256: f.binding.source_image_sha256.clone(),
        baseline_sha256: f.binding.baseline_sha256.clone(),
    };
    let comparison = serde_json::to_vec(&serde_json::json!({
        "subject": subject, "candidate": staged.candidate,
        "reference_sha256": digest(b"synthetic human reference"),
        "reference_status": "human-verified", "reviewed_by": "synthetic-fixture-only",
        "compatibility_accepted": true,
        "legacy_ws_v1": {"reference_chars": 100, "baseline_edits": 20, "candidate_edits": 10},
        "raw_v1": {"reference_chars": 110, "baseline_edits": 25, "candidate_edits": 12}
    }))
    .unwrap();
    let decision = Decision {
        subject: subject.clone(),
        previous: None,
        action: Action::Select {
            candidate: staged.candidate.clone(),
            comparison_sha256: digest(&comparison),
        },
        reason: "Synthetic reviewed comparison, not production acceptance".into(),
        evidence: "https://example.invalid/synthetic-review".into(),
    };
    let record = decisions::decide(
        &fx.state,
        "decide",
        fx.curated.as_ref(),
        &decision,
        Some(&comparison),
    )
    .await
    .unwrap();
    supersession::Entry {
        doc_id: doc_id.into(),
        batch: batch.into(),
        batch_version: 1,
        source_image_sha256: subject.source_image_sha256,
        baseline_sha256: subject.baseline_sha256,
        candidate: staged.candidate,
        selection: record.id,
    }
}

fn supersession_list(entries: Vec<supersession::Entry>) -> Vec<u8> {
    serde_json::to_vec(&supersession::List {
        format: supersession::FORMAT.into(),
        reason: "Synthetic fixture, not a production eligibility change".into(),
        evidence: "https://example.invalid/synthetic-review".into(),
        entries,
    })
    .unwrap()
}

#[tokio::test]
async fn a_pinned_verified_selection_leaves_out_only_its_new_page_until_revoked() {
    use crate::alternate_decisions::{self as decisions, Action, Decision};
    let fx = fixture().await;
    let page = doc(GER, 3, 1);
    let entry = select_alternate(&fx, &page, "aa_ger").await;
    // Listed for a version the fixture doesn't publish: queued as usual.
    let mut other = select_alternate(&fx, &doc(GER, 5, 1), "zz_dup").await;
    other.batch_version = 2;
    let sha = supersession::publish(
        fx.curated.as_ref(),
        &supersession_list(vec![entry.clone(), other]),
    )
    .await
    .unwrap();

    // Off by default: a selection alone changes nothing.
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert_eq!((r.queued, r.supersession.as_ref()), (11, None));

    let pinned = Options {
        supersession: Some(sha.clone()),
        ..plan(100)
    };
    let r = fx.seed(&pinned).await.unwrap();
    let s = r.supersession.as_ref().unwrap();
    assert_eq!((s.list.as_str(), s.entries), (sha.as_str(), 2));
    assert_eq!((s.superseded, s.unverified, s.other_copy), (1, 0, 1));
    assert_eq!(r.skipped.get("superseded_alternate"), Some(&1));
    assert_eq!(r.queued, 10);
    let queued: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(!queued.contains(&page) && queued.contains(&doc(GER, 5, 1)));

    // Evidence that no longer revalidates never suppresses work.
    let evidence = fx
        .curated
        .list(&format!("{}/alternate-decisions/{page}", super::ROOT))
        .await
        .unwrap()
        .into_iter()
        .find(|p| p.contains("/evidence/"))
        .unwrap();
    let good = fx.curated.get(&evidence).await.unwrap().unwrap();
    fx.curated
        .put(&evidence, b"{}".to_vec(), "application/json")
        .await
        .unwrap();
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..pinned.clone()
        })
        .await
        .unwrap();
    assert_eq!(r.units[0].pages, std::slice::from_ref(&page));
    assert_eq!(r.supersession.as_ref().unwrap().unverified, 1);
    fx.curated
        .put(&evidence, good, "application/json")
        .await
        .unwrap();

    // Revoked: the unit was never marked finished, so the page goes out.
    decisions::decide(
        &fx.state,
        "decide",
        fx.curated.as_ref(),
        &Decision {
            subject: entry.subject(),
            previous: Some(entry.selection.clone()),
            action: Action::Revoke {
                candidate: entry.candidate.clone(),
            },
            reason: "Synthetic revocation".into(),
            evidence: "https://example.invalid/synthetic-review".into(),
        },
        None,
    )
    .await
    .unwrap();
    let r = fx.seed(&pinned).await.unwrap();
    assert_eq!((r.queued, r.supersession.unwrap().unverified), (1, 1));
    let msgs = fx.drain().await;
    assert_eq!(msgs[0].key().unwrap().doc_id(), page);
}

#[tokio::test]
async fn the_fetched_source_leaves_out_a_verified_page() {
    let fx = fixture().await;
    manifest(&fx).await;
    let all: Vec<(&str, String)> = [(3, 1), (3, 2), (3, 3), (4, 1), (4, 2), (4, 3)]
        .iter()
        .map(|&(d, s)| ("aa_ger", doc(GER, d, s)))
        .collect();
    fetched_list(&fx, "20261012T000000Z", &all).await;
    let entry = select_alternate(&fx, &doc(GER, 3, 1), "aa_ger").await;
    let sha = supersession::publish(fx.curated.as_ref(), &supersession_list(vec![entry]))
        .await
        .unwrap();
    let r = fx
        .seed(&Options {
            supersession: Some(sha),
            ..fetched_plan()
        })
        .await
        .unwrap();
    assert_eq!(r.skipped.get("superseded_alternate"), Some(&1));
    let pages: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert_eq!(pages, [doc(GER, 3, 2), doc(GER, 3, 3), doc(GER, 4, 1)]);
}

#[tokio::test]
async fn a_pinned_supersession_list_must_exist_match_its_hash_and_verify() {
    let fx = fixture().await;
    let entry = select_alternate(&fx, &doc(GER, 3, 1), "aa_ger").await;
    for bad in [
        vec![supersession::Entry {
            selection: "0".repeat(64),
            ..entry.clone()
        }],
        vec![entry.clone(), entry.clone()],
    ] {
        assert!(
            supersession::publish(fx.curated.as_ref(), &supersession_list(bad))
                .await
                .is_err()
        );
    }
    let pinned = |sha: String| Options {
        supersession: Some(sha),
        dry_run: true,
        ..plan(100)
    };
    let err = fx.seed(&pinned("0".repeat(64))).await.unwrap_err();
    assert!(
        format!("{err:#}").contains("no supersession list"),
        "{err:#}"
    );
    // Bytes that don't hash to the pinned name.
    let renamed = "1".repeat(64);
    fx.curated
        .put_new(
            &supersession::path(&renamed),
            supersession_list(vec![entry]),
            "application/json",
        )
        .await
        .unwrap();
    let err = fx.seed(&pinned(renamed)).await.unwrap_err();
    assert!(format!("{err:#}").contains("checksum mismatch"), "{err:#}");
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 0);
}

#[tokio::test]
async fn accounting_counts_only_never_queued_verified_pages_as_avoidable() {
    use crate::alternate_decisions::{self as decisions, Action, Decision};
    use supersession::Standing;
    let fx = fixture().await;
    let pages = [
        doc(GER, 3, 1),
        doc(GER, 3, 2),
        doc(GER, 3, 3),
        doc(GER, 4, 1),
        doc(GER, 4, 2),
    ];
    let mut entries = Vec::new();
    for page in &pages {
        entries.push(select_alternate(&fx, page, "aa_ger").await);
    }
    let sha = supersession::publish(fx.curated.as_ref(), &supersession_list(entries.clone()))
        .await
        .unwrap();
    let now = Utc::now();
    let then = now - chrono::Duration::hours(3);
    ledger::write_queued(
        fx.curated.as_ref(),
        &[
            mine(&pages[1], 1, then),
            mine(&pages[2], 1, then),
            mine(&pages[3], 1, then),
        ],
        then,
        "r1",
    )
    .await
    .unwrap();
    fx.outcome(&pages[1], IMPORTED, None, now).await;
    fx.outcome(&pages[3], DEAD_LETTERED, Some("dequeue_count"), now)
        .await;
    decisions::decide(
        &fx.state,
        "decide",
        fx.curated.as_ref(),
        &Decision {
            subject: entries[4].subject(),
            previous: Some(entries[4].selection.clone()),
            action: Action::Revoke {
                candidate: entries[4].candidate.clone(),
            },
            reason: "Synthetic revocation".into(),
            evidence: "https://example.invalid/synthetic-review".into(),
        },
        None,
    )
    .await
    .unwrap();

    let listing = || async {
        let mut paths = fx.curated.list(super::ROOT).await.unwrap();
        paths.sort();
        paths
    };
    let before = listing().await;
    let led = ledger::load(fx.curated.as_ref()).await.unwrap();
    let a = supersession::account(fx.curated.as_ref(), &led, &sha)
        .await
        .unwrap();
    assert_eq!(listing().await, before, "accounting writes nothing");
    assert_eq!((a.list.as_str(), a.entries), (sha.as_str(), 5));
    assert_eq!(
        (
            a.avoidable,
            a.imported,
            a.in_flight,
            a.settled,
            a.unverified
        ),
        (1, 1, 1, 1, 1)
    );
    let standings: Vec<_> = a
        .pages
        .iter()
        .map(|p| (p.doc_id.as_str(), p.standing))
        .collect();
    assert_eq!(
        standings,
        [
            (pages[0].as_str(), Standing::Avoidable),
            (pages[1].as_str(), Standing::Imported),
            (pages[2].as_str(), Standing::InFlight),
            (pages[3].as_str(), Standing::Settled),
            (pages[4].as_str(), Standing::Unverified),
        ]
    );
    assert_eq!(a.recognition_cost, "unknown");

    // The seeder agrees: it leaves out the avoidable page and queues the
    // unverified one; the ledger's pages never reach the list.
    let r = fx
        .seed(&Options {
            dry_run: true,
            supersession: Some(sha),
            ..plan(100)
        })
        .await
        .unwrap();
    let s = r.supersession.unwrap();
    assert_eq!((s.superseded, s.unverified), (a.avoidable, a.unverified));
    assert_eq!(s.pages, [pages[0].clone()]);
}

/// A hand-off container holding one plan's held-pages list, as the controller writes it
/// (`publish_held`): doc id -> message sha256s.
async fn handoff_with(fx: &Fx, plan: &str, pages: &[String]) -> Arc<dyn ObjectStore> {
    let handoff = open(&fx.dir, "handoff");
    put_held_list(handoff.as_ref(), plan, pages).await;
    handoff
}

async fn put_held_list(handoff: &dyn ObjectStore, plan: &str, pages: &[String]) {
    let digest = usnm_ocr_contract::boinc::sha256(b"a message");
    let body = serde_json::json!({
        "schema_version": 1,
        "pages": pages.iter().map(|p| (p.clone(), vec![digest.clone()])).collect::<std::collections::BTreeMap<_, _>>(),
    });
    handoff
        .put_new(
            &format!("{}{plan}.0000.json", crate::held_pages::HELD_PAGES_PREFIX),
            serde_json::to_vec(&body).unwrap(),
            "application/json",
        )
        .await
        .unwrap();
}

/// A page the plan queued 15 days ago with no result (settled or not, it timed out), a
/// recent one, and one dead-lettered `dequeue_count`.
async fn settled_fixture(fx: &Fx) -> DateTime<Utc> {
    let now = Utc::now();
    let old = now - chrono::Duration::days(15);
    let rows = vec![
        // Held and settled, 15 days old: was queued again with a new message.
        mine(&doc(GER, 3, 1), 1, old),
        // Settled by a published journal, recent.
        mine(&doc(GER, 3, 2), 1, now - chrono::Duration::days(2)),
        // Not settled and timed out: still queued again.
        mine(&doc(GER, 3, 3), 1, old),
        // In flight, recent.
        mine(&doc(GER, 4, 1), 1, now - chrono::Duration::hours(5)),
        // Failed (dead-lettered, `dequeue_count`): still queued again.
        mine(&doc(GER, 4, 2), 1, now - chrono::Duration::hours(9)),
    ];
    ledger::write_queued(fx.curated.as_ref(), &rows, old, "r1")
        .await
        .unwrap();
    fx.outcome(
        &doc(GER, 4, 2),
        DEAD_LETTERED,
        Some("dequeue_count"),
        now - chrono::Duration::hours(8),
    )
    .await;
    now
}

#[tokio::test]
async fn a_settled_page_is_never_queued_again_after_14_days() {
    let fx = fixture().await;
    settled_fixture(&fx).await;
    let handoff = handoff_with(&fx, "queue-feed-13", &[doc(GER, 3, 1)]).await;

    // Without the lists (before #1754) the 15-day-old page is queued again.
    let r = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    assert!(r.requeue_pages.contains(&doc(GER, 3, 1)));

    let r = fx.seed_settled(&plan(100), handoff.as_ref()).await.unwrap();
    assert_eq!(r.skipped.get("settled_held"), Some(&1));
    assert_eq!(r.settled_held, 1);
    assert!(!r.settled_unreadable);
    // The unsettled timed-out page and the dead letter are queued again as before.
    assert_eq!(r.requeued.get("timed_out"), Some(&1));
    assert_eq!(r.requeued.get("dequeue_count"), Some(&1));
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(
        l.queued[&doc(GER, 3, 1)].attempt,
        1,
        "no new message or row"
    );
    assert_eq!(l.queued[&doc(GER, 3, 3)].attempt, 2);
    assert_eq!(l.queued[&doc(GER, 4, 2)].attempt, 2);
    // Nothing for the in-flight page.
    assert_eq!(l.queued[&doc(GER, 4, 1)].attempt, 1);
    let sent: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(!sent.contains(&doc(GER, 3, 1)));
    assert!(sent.contains(&doc(GER, 3, 3)));
    assert!(sent.contains(&doc(GER, 4, 2)));

    // Another run, later: still left alone.
    let r = fx.seed_settled(&plan(100), handoff.as_ref()).await.unwrap();
    assert_eq!(r.skipped.get("settled_held"), Some(&1));
    assert_eq!(
        ledger::load(fx.curated.as_ref()).await.unwrap().queued[&doc(GER, 3, 1)].attempt,
        1
    );
}

#[tokio::test]
async fn settled_pages_take_no_window_slot() {
    let fx = fixture().await;
    settled_fixture(&fx).await;
    // Lists of two plans, merged: a recent settled page and an old one.
    let handoff = handoff_with(&fx, "queue-feed-13", &[doc(GER, 3, 2)]).await;
    put_held_list(handoff.as_ref(), "queue-feed-11", &[doc(GER, 3, 1)]).await;

    let before = fx
        .seed(&Options {
            dry_run: true,
            ..plan(100)
        })
        .await
        .unwrap();
    // The recent settled page and the recent in-flight page both count; the old one has
    // timed out and the failed one is waiting to be queued again.
    assert_eq!(before.in_flight, 2);
    assert_eq!(before.settled_held, 0);

    let r = fx
        .seed_settled(
            &Options {
                dry_run: true,
                ..plan(100)
            },
            handoff.as_ref(),
        )
        .await
        .unwrap();
    // Only the page in flight holds a slot; the two settled ones (the old one is a retry
    // candidate, so it is skipped too) are counted apart.
    assert_eq!(r.in_flight, 1);
    assert_eq!(r.settled_held, 2);
    assert_eq!(r.window - r.in_flight.max(r.queue_depth), 99);
}

#[tokio::test]
async fn a_settled_page_frees_its_slot_for_a_new_one() {
    let fx = fixture().await;
    let now = Utc::now();
    let rows: Vec<Queued> = [(3, 1), (3, 2), (3, 3)]
        .iter()
        .map(|&(d, s)| mine(&doc(GER, d, s), 1, now - chrono::Duration::days(1)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    let handoff = handoff_with(&fx, "queue-feed-13", &[doc(GER, 3, 1), doc(GER, 3, 2)]).await;
    // A window of 3 is full of recent pages; two settled ones leave two slots.
    let full = fx.seed(&plan(3)).await.unwrap();
    assert_eq!(full.queued, 0);
    let r = fx.seed_settled(&plan(3), handoff.as_ref()).await.unwrap();
    assert_eq!(r.in_flight, 1);
    assert_eq!(r.queued, 2);
}

#[tokio::test]
async fn held_pages_hidden_messages_do_not_hold_back_a_refill() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(GER, 3, 1), doc(GER, 3, 2), doc(GER, 3, 3)];
    let rows: Vec<Queued> = docs
        .iter()
        .map(|d| mine(d, 1, now - chrono::Duration::days(1)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    // The held pages' messages sit hidden on the queue and still count in its depth.
    for _ in &docs {
        fx.queue.send(BULK, "held").await.unwrap();
    }
    // The window equals the raw depth: held messages would fill it.
    let opts = Options {
        refill_below: 2,
        ..plan(3)
    };
    let without = fx.seed(&opts).await.unwrap();
    assert_eq!(without.queue_depth, 3);
    assert_eq!(without.queue_ready, 3);
    assert!(!without.refill);
    assert_eq!(without.queued, 0);

    let handoff = handoff_with(&fx, "queue-feed-13", &docs).await;
    let r = fx.seed_settled(&opts, handoff.as_ref()).await.unwrap();
    assert_eq!(r.queue_depth, 3);
    assert_eq!(r.settled_held, 3);
    assert_eq!(r.settled_hidden, 3);
    assert_eq!(r.queue_ready, 0);
    assert!(r.refill);
    assert!(
        r.queued > 0,
        "the window has room once held messages are discounted"
    );
}

/// A bulk page in French, queued by an earlier plan that seeded it.
fn french(doc_id: &str, at: DateTime<Utc>) -> Queued {
    Queued {
        language: "fra".into(),
        plan: "bulk-0".into(),
        ..mine(doc_id, 1, at)
    }
}

#[tokio::test]
async fn messages_in_languages_the_run_does_not_seed_do_not_hold_back_a_refill() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(FRE, 3, 1), doc(FRE, 3, 2), doc(FRE, 3, 3)];
    // Queued 20 days ago and never claimed: no plan reads French, so the messages stay.
    let rows: Vec<Queued> = docs
        .iter()
        .map(|d| french(d, now - chrono::Duration::days(20)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    for _ in &docs {
        fx.queue.send(BULK, "french").await.unwrap();
    }
    // The window equals the raw depth: the French messages would fill it.
    let opts = Options {
        refill_below: 2,
        ..plan(3)
    };
    let r = fx.seed(&opts).await.unwrap();
    assert_eq!(r.queue_depth, 3);
    assert_eq!(r.other_languages, 3);
    assert_eq!(r.queue_ready, 0);
    assert_eq!(r.in_flight, 0);
    assert!(r.refill);
    assert!(
        r.queued > 0,
        "the window has room once the French messages are discounted"
    );
}

#[tokio::test]
async fn messages_in_a_language_the_run_seeds_still_count() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(FRE, 3, 1), doc(FRE, 3, 2), doc(FRE, 3, 3)];
    let rows: Vec<Queued> = docs
        .iter()
        .map(|d| french(d, now - chrono::Duration::days(20)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    for _ in &docs {
        fx.queue.send(BULK, "french").await.unwrap();
    }
    // This run seeds French, so the same messages are work waiting for a worker.
    let opts = Options {
        refill_below: 2,
        languages: vec!["deu".into(), "fre".into()],
        ..plan(3)
    };
    let r = fx.seed(&opts).await.unwrap();
    assert_eq!(r.queue_depth, 3);
    assert_eq!(r.other_languages, 0);
    assert_eq!(r.queue_ready, 3);
    assert!(!r.refill);
    assert_eq!(r.queued, 0);
}

#[tokio::test]
async fn other_language_pages_with_a_result_or_a_held_message_are_not_discounted_twice() {
    let fx = fixture().await;
    let now = Utc::now();
    let old = now - chrono::Duration::days(20);
    let waiting = doc(FRE, 3, 1);
    let unroutable = doc(FRE, 3, 2);
    let imported = doc(FRE, 3, 3);
    let held = doc(FRE, 3, 4);
    let nameless = doc(FRE, 3, 5);
    let rows = vec![
        french(&waiting, old),
        french(&unroutable, old),
        french(&imported, old),
        // Settled a day after it was queued: `settled_hidden` takes its message off.
        french(&held, now - chrono::Duration::days(1)),
        // A row with no language is not known to be in another language.
        Queued {
            language: String::new(),
            ..french(&nameless, old)
        },
    ];
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    let at = now - chrono::Duration::days(2);
    let outcomes: Vec<Outcome> = [
        (&unroutable, DEAD_LETTERED, Some("unroutable")),
        (&imported, IMPORTED, None),
    ]
    .into_iter()
    .map(|(id, outcome, cause)| Outcome {
        doc_id: id.clone(),
        outcome: outcome.into(),
        cause: cause.map(str::to_owned),
        kind: None,
        source: "message-1".into(),
        at,
        run: "s1".into(),
        message_sha256: None,
    })
    .collect();
    ledger::write_outcomes(fx.curated.as_ref(), &outcomes, at, "s1")
        .await
        .unwrap();
    // On the queue: the waiting page, the held page and the page with no language. The
    // dead-lettered and imported pages' messages are gone.
    for _ in 0..3 {
        fx.queue.send(BULK, "french").await.unwrap();
    }
    let handoff = handoff_with(&fx, "queue-feed-13", std::slice::from_ref(&held)).await;
    let opts = Options {
        refill_below: 1,
        ..plan(10)
    };
    let r = fx.seed_settled(&opts, handoff.as_ref()).await.unwrap();
    assert_eq!(r.queue_depth, 3);
    assert_eq!(r.settled_hidden, 1);
    assert_eq!(r.other_languages, 1);
    assert_eq!(r.queue_ready, 1);
    assert!(!r.refill);
}

#[tokio::test]
async fn other_language_pages_in_flight_still_fill_the_window() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(FRE, 3, 1), doc(FRE, 3, 2), doc(FRE, 3, 3)];
    // Queued yesterday and claimed since: their messages have left the queue.
    let rows: Vec<Queued> = docs
        .iter()
        .map(|d| french(d, now - chrono::Duration::days(1)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    let opts = Options {
        refill_below: 2,
        ..plan(3)
    };
    let r = fx.seed(&opts).await.unwrap();
    assert_eq!(r.queue_depth, 0);
    assert_eq!(r.other_languages, 3);
    assert_eq!(r.queue_ready, 0);
    assert_eq!(r.in_flight, 3);
    assert!(r.refill);
    assert_eq!(r.queued, 0, "the ledger's count still bounds the window");
}

#[tokio::test]
async fn held_pages_whose_messages_are_gone_do_not_discount_live_work() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(GER, 3, 1), doc(GER, 3, 2), doc(GER, 3, 3)];
    // Held pages queued 30 days ago: a claim has deleted their messages since. The three
    // messages on the queue are other work.
    let mut rows: Vec<Queued> = docs
        .iter()
        .map(|d| mine(d, 1, now - chrono::Duration::days(30)))
        .collect();
    // One more in a language the run does not seed: settled, so its message is gone too
    // and it is not taken off as an other-language message (#2438).
    let settled_french = doc(FRE, 3, 1);
    rows.push(french(&settled_french, now - chrono::Duration::days(30)));
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    for _ in &docs {
        fx.queue.send(BULK, "ready").await.unwrap();
    }
    let mut listed = docs.to_vec();
    listed.push(settled_french);
    let handoff = handoff_with(&fx, "queue-feed-13", &listed).await;
    let opts = Options {
        refill_below: 2,
        ..plan(10)
    };
    let r = fx.seed_settled(&opts, handoff.as_ref()).await.unwrap();
    assert_eq!(r.settled_held, 4);
    assert_eq!(r.settled_hidden, 0);
    assert_eq!(r.other_languages, 0);
    assert_eq!(r.queue_ready, 3);
    assert!(!r.refill);
}

#[tokio::test]
async fn unreadable_held_lists_hold_back_only_timed_out_retries() {
    let fx = fixture().await;
    settled_fixture(&fx).await;
    let handoff = open(&fx.dir, "handoff");
    handoff
        .put_new(
            &format!("{}broken.0000.json", crate::held_pages::HELD_PAGES_PREFIX),
            b"not json".to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    let r = fx.seed_settled(&plan(100), handoff.as_ref()).await.unwrap();
    assert!(r.settled_unreadable);
    assert_eq!(r.settled_held, 0);
    // Both timed-out pages wait; the dead letter is queued again as always.
    assert_eq!(r.skipped.get("settled_unknown"), Some(&2));
    assert_eq!(r.requeued.get("timed_out"), None);
    assert_eq!(r.requeued.get("dequeue_count"), Some(&1));
    // New pages still go out.
    assert!(r.queued > 0);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.queued[&doc(GER, 3, 1)].attempt, 1);
    assert_eq!(l.queued[&doc(GER, 3, 3)].attempt, 1);
}

#[tokio::test]
async fn the_log_names_how_the_held_lists_were_read() {
    use super::seed::Settled;
    let fx = fixture().await;
    // No hand-off store: nothing is read, which the log tells apart from an empty list.
    assert_eq!(Settled::load(None).await.lists(), "off");
    let handoff = open(&fx.dir, "handoff");
    assert_eq!(Settled::load(Some(handoff.as_ref())).await.lists(), "read");
    handoff
        .put_new(
            &format!("{}broken.0000.json", crate::held_pages::HELD_PAGES_PREFIX),
            b"not json".to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    assert_eq!(
        Settled::load(Some(handoff.as_ref())).await.lists(),
        "unreadable"
    );
}

#[tokio::test]
async fn no_held_lists_behaves_as_without_a_hand_off() {
    let fx = fixture().await;
    settled_fixture(&fx).await;
    let handoff = open(&fx.dir, "handoff");
    let r = fx.seed_settled(&plan(100), handoff.as_ref()).await.unwrap();
    assert!(!r.settled_unreadable);
    assert_eq!(r.settled_held, 0);
    assert_eq!(r.requeued.get("timed_out"), Some(&2));
}

#[tokio::test]
async fn ocr_sync_passes_the_hand_off_to_its_seeding() {
    let fx = fixture().await;
    settled_fixture(&fx).await;
    let handoff = handoff_with(&fx, "queue-feed-13", &[doc(GER, 3, 1)]).await;
    let stores = sync::Stores {
        curated: Arc::clone(&fx.curated),
        reference: Arc::clone(&fx.reference),
        out: open(&fx.dir, "out"),
        quarantine: open(&fx.dir, "quarantine"),
        requests: None,
        queue: Arc::clone(&fx.queue),
        handoff: Some(handoff),
    };
    let opts = sync::Options {
        seed: plan(100),
        ..sync::Options::default()
    };
    let status = sync::run(&fx.state, "test", &stores, &opts).await.unwrap();
    let seed = status.seed.unwrap();
    assert_eq!(seed.settled_held, 1);
    assert_eq!(seed.skipped.get("settled_held"), Some(&1));
}

#[tokio::test]
async fn a_held_page_claimed_late_is_still_discounted() {
    let fx = fixture().await;
    let now = Utc::now();
    let docs = [doc(GER, 3, 1), doc(GER, 3, 2), doc(GER, 3, 3)];
    // Queued 10 days ago, claimed on day 9 and held under a 7-day lease: its message stays
    // hidden until day 16.
    let rows: Vec<Queued> = docs
        .iter()
        .map(|d| mine(d, 1, now - chrono::Duration::days(10)))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    for _ in &docs {
        fx.queue.send(BULK, "held").await.unwrap();
    }
    let handoff = handoff_with(&fx, "queue-feed-13", &docs).await;
    let opts = Options {
        refill_below: 2,
        ..plan(3)
    };
    let r = fx.seed_settled(&opts, handoff.as_ref()).await.unwrap();
    assert_eq!(r.settled_hidden, 3);
    assert_eq!(r.queue_ready, 0);
    assert!(r.refill);
}

#[tokio::test]
async fn withdrawn_pages_still_queued_do_not_hold_back_a_refill() {
    use super::enqueue::{withdraw, WithdrawOptions};
    let fx = fixture().await;
    assert_eq!(fx.seed(&plan(5)).await.unwrap().queued, 5);
    // The five messages stay on the queue: above the threshold, no refill.
    let opts = Options {
        refill_below: 2,
        ..plan(50)
    };
    let before = fx.seed(&opts).await.unwrap();
    assert_eq!(before.queue_ready, 5);
    assert!(!before.refill);
    let w = WithdrawOptions {
        plan: "bulk-1".into(),
        dry_run: false,
    };
    let r = withdraw(&fx.state, fx.curated.as_ref(), None, &w)
        .await
        .unwrap();
    assert_eq!(r.withdrawn.values().sum::<usize>(), 5);
    // Withdrawal wrote only the ledger: the messages are still there, but
    // they no longer count against the threshold and the plan refills.
    let r = fx.seed(&opts).await.unwrap();
    assert_eq!(r.withdrawn_queued, 5);
    assert_eq!(r.queue_ready, 0);
    assert!(r.refill);
    assert!(r.queued > 0);
    assert_eq!(fx.drain().await.len() as u64, 5 + r.queued);
}

#[tokio::test]
async fn a_withdrawn_plan_frees_the_window_and_its_pages_go_to_another_plan() {
    use super::enqueue::{withdraw, WithdrawOptions};
    use std::collections::HashSet;
    let fx = fixture().await;
    assert_eq!(fx.seed(&plan(5)).await.unwrap().queued, 5);
    let first: HashSet<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert_eq!(first.len(), 5);

    // A dry run counts the pages and writes nothing.
    let mut opts = WithdrawOptions {
        plan: "bulk-1".into(),
        dry_run: true,
    };
    let r = withdraw(&fx.state, fx.curated.as_ref(), None, &opts)
        .await
        .unwrap();
    assert_eq!(r.withdrawn.get("deu"), Some(&5));
    assert_eq!(r.ledger, None);
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding_count(), 5);

    // Another plan's name withdraws nothing.
    opts.dry_run = false;
    opts.plan = "bulk-9".into();
    let r = withdraw(&fx.state, fx.curated.as_ref(), None, &opts)
        .await
        .unwrap();
    assert!(r.withdrawn.is_empty() && r.ledger.is_none());

    opts.plan = "bulk-1".into();
    let r = withdraw(&fx.state, fx.curated.as_ref(), None, &opts)
        .await
        .unwrap();
    assert_eq!(r.withdrawn.values().sum::<usize>(), 5);
    assert!(r.ledger.is_some());
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert_eq!(l.outstanding_count(), 0);
    assert!(first
        .iter()
        .all(|d| l.withdrawn_from(d) == Some("bulk-1") && l.outcomes[d].outcome == WITHDRAWN));

    // A second run finds them already withdrawn.
    let r = withdraw(&fx.state, fx.curated.as_ref(), None, &opts)
        .await
        .unwrap();
    assert!(r.withdrawn.is_empty());
    assert_eq!(r.kept.get("withdrawn"), Some(&5));

    // The plan's window is free, and it never sends the withdrawn pages again.
    let r = fx.seed(&plan(50)).await.unwrap();
    assert_eq!(r.in_flight, 0);
    assert_eq!(r.withdrawn_queued, 5);
    assert!(r.queued > 0);
    assert!(r.requeued.is_empty());
    let again: HashSet<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(again.is_disjoint(&first));

    // Another plan may queue them.
    let other = Options {
        plan: "bulk-2".into(),
        window: 50,
        ..Options::default()
    };
    fx.seed(&other).await.unwrap();
    let theirs: HashSet<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    assert!(first.is_subset(&theirs));
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert!(first
        .iter()
        .all(|d| l.withdrawn_from(d).is_none()
            && l.outstanding(d).is_some_and(|q| q.plan == "bulk-2")));
}

fn withdrawn_outcome(doc_id: &str, plan: &str, at: DateTime<Utc>) -> Outcome {
    Outcome {
        doc_id: doc_id.into(),
        outcome: WITHDRAWN.into(),
        cause: None,
        kind: None,
        source: plan.into(),
        at,
        run: "r".into(),
        message_sha256: None,
    }
}

#[test]
fn a_plan_never_resends_a_page_withdrawn_from_it_even_after_another_plan_had_it() {
    let t = Utc::now() - chrono::Duration::hours(10);
    let h = chrono::Duration::hours(1);
    let d = "sn1_1890-05-03_ed-1_seq-1";
    let mut l = Ledger::default();
    // Queued and withdrawn under bulk-1, then under bulk-2.
    l.add_queued(mine(d, 1, t));
    l.add_outcome(withdrawn_outcome(d, "bulk-1", t + h));
    assert_eq!(seed::ledger_skip(&l, d, "bulk-1"), Some("withdrawn"));
    assert_eq!(seed::ledger_skip(&l, d, "bulk-2"), None);
    l.add_queued(Queued {
        plan: "bulk-2".into(),
        ..mine(d, 1, t + h * 2)
    });
    assert_eq!(seed::ledger_skip(&l, d, "bulk-3"), Some("outstanding"));
    l.add_outcome(withdrawn_outcome(d, "bulk-2", t + h * 3));
    assert_eq!(l.withdrawn_from(d), Some("bulk-2"));
    assert_eq!(seed::ledger_skip(&l, d, "bulk-1"), Some("withdrawn"));
    assert_eq!(seed::ledger_skip(&l, d, "bulk-2"), Some("withdrawn"));
    assert_eq!(seed::ledger_skip(&l, d, "bulk-3"), None);
}

#[test]
fn a_unit_with_a_page_withdrawn_from_another_plan_is_reopened() {
    let t = Utc::now() - chrono::Duration::hours(10);
    let h = chrono::Duration::hours(1);
    let d = "sn1_1890-05-03_ed-1_seq-1";
    let unit = "sn1".to_owned();
    let mut l = Ledger::default();
    // Queued from a batch whose copy the seeder passes over as a duplicate:
    // the finished unit to reopen is the title's unit in another batch.
    l.add_queued(Queued {
        batch: "zz_dup".into(),
        ..mine(d, 1, t)
    });
    // Outstanding under bulk-1: bulk-2 skips the page and may list the unit as finished.
    assert!(seed::reopened_units(&l, "bulk-2").is_empty());
    l.add_outcome(withdrawn_outcome(d, "bulk-1", t + h));
    // After the withdrawal bulk-2 goes through the unit again; bulk-1 does not.
    let reopened = seed::reopened_units(&l, "bulk-2");
    assert_eq!(reopened.get(&unit), Some(&(t + h)));
    assert!(seed::reopened_units(&l, "bulk-1").is_empty());
    // The finished unit in the other batch is gone through once: a pass
    // recorded for this withdrawal closes it until the title has a newer one.
    let finished = seed::DoneUnit {
        batch: "aa_ger".into(),
        batch_version: 1,
        lccn: unit.clone(),
    };
    let mut passes = std::collections::HashMap::new();
    assert!(seed::reopens(&reopened, &passes, &finished));
    passes.insert(finished.clone(), t + h);
    assert!(!seed::reopens(&reopened, &passes, &finished));
    passes.insert(finished.clone(), t);
    assert!(seed::reopens(&reopened, &passes, &finished));
    // Once bulk-2 has queued the page the unit is no longer reopened.
    l.add_queued(Queued {
        plan: "bulk-2".into(),
        batch: "aa_ger".into(),
        ..mine(d, 1, t + h * 2)
    });
    assert!(seed::reopened_units(&l, "bulk-2").is_empty());
}

#[tokio::test]
async fn withdraw_keeps_pages_the_controller_has_settled() {
    use super::enqueue::{withdraw, WithdrawOptions};
    let fx = fixture().await;
    assert_eq!(fx.seed(&plan(5)).await.unwrap().queued, 5);
    let docs: Vec<String> = fx
        .drain()
        .await
        .iter()
        .map(|m| m.key().unwrap().doc_id())
        .collect();
    let handoff = handoff_with(&fx, "bulk-1", &docs[..2]).await;
    let opts = WithdrawOptions {
        plan: "bulk-1".into(),
        dry_run: false,
    };
    let r = withdraw(
        &fx.state,
        fx.curated.as_ref(),
        Some(handoff.as_ref()),
        &opts,
    )
    .await
    .unwrap();
    assert_eq!(r.withdrawn.values().sum::<usize>(), 3);
    assert_eq!(r.kept.get("controller_settled"), Some(&2));
    let l = ledger::load(fx.curated.as_ref()).await.unwrap();
    assert!(docs[..2].iter().all(|d| l.outstanding(d).is_some()));
    assert!(docs[2..].iter().all(|d| l.withdrawn_from(d).is_some()));
}

#[tokio::test]
async fn a_run_waits_for_another_holder_of_the_sync_lock() {
    let fx = fixture().await;
    fx.state
        .lock(crate::LOCK, "other", chrono::Duration::milliseconds(300))
        .await
        .unwrap();
    let r = fx.seed(&plan(5)).await.unwrap();
    assert!(r.queued > 0);
    // Released again at the end.
    fx.state
        .lock(crate::LOCK, "next", chrono::Duration::hours(1))
        .await
        .unwrap();
}

#[tokio::test]
async fn a_run_gives_up_on_the_lock_with_time_left_and_queues_nothing() {
    let fx = fixture().await;
    fx.state
        .lock(crate::LOCK, "other", chrono::Duration::days(1))
        .await
        .unwrap();
    tokio::time::pause();
    let started = tokio::time::Instant::now();
    let err = fx.seed(&plan(5)).await.unwrap_err();
    let waited = started.elapsed();
    assert!(err.to_string().contains("still held"), "{err:#}");
    let minute = Duration::from_secs(60);
    assert!(waited > 14 * minute && waited <= 15 * minute, "{waited:?}");
    assert_eq!(fx.queue.approximate_count(BULK).await.unwrap(), 0);
}

#[tokio::test]
async fn a_run_past_its_ranking_deadline_still_takes_the_lock() {
    let fx = fixture().await;
    // Ranks and stores the units.
    fx.seed(&plan(1)).await.unwrap();
    let late = Options {
        deadline: Some(tokio::time::Instant::now()),
        ..plan(5)
    };
    let r = fx.seed(&late).await.unwrap();
    assert!(r.queued > 0);
}

/// The fixture's queue, able to say how many of its messages are visible.
#[derive(Debug)]
struct Counting {
    inner: Arc<dyn Queue>,
    visible: u64,
}

#[async_trait::async_trait]
impl Queue for Counting {
    async fn receive(
        &self,
        queue: &str,
        visibility: std::time::Duration,
    ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
        self.inner.receive(queue, visibility).await
    }
    async fn delete(&self, msg: &usnm_store::queue::Received) -> anyhow::Result<()> {
        self.inner.delete(msg).await
    }
    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        self.inner.send(queue, text).await
    }
    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        self.inner.approximate_count(queue).await
    }
    async fn visible_count(&self, _: &str) -> anyhow::Result<Option<u64>> {
        Ok(Some(self.visible))
    }
}

/// A fixture with three of the plan's pages claimed for jobs: outstanding in the ledger,
/// their messages on the queue. Seeds with `visible` messages left to claim.
async fn seed_with_visible(visible: u64, opts: &Options) -> SeedReport {
    let fx = fixture().await;
    let now = Utc::now();
    let rows: Vec<Queued> = [doc(GER, 3, 1), doc(GER, 3, 2), doc(GER, 3, 3)]
        .iter()
        .map(|d| mine(d, 1, now))
        .collect();
    ledger::write_queued(fx.curated.as_ref(), &rows, now, "r1")
        .await
        .unwrap();
    for _ in &rows {
        fx.queue.send(BULK, "claimed").await.unwrap();
    }
    let queue: Arc<dyn Queue> = Arc::new(Counting {
        inner: Arc::clone(&fx.queue),
        visible,
    });
    let stores = seed::Stores {
        curated: fx.curated.as_ref(),
        reference: fx.reference.as_ref(),
        queue: &queue,
        out: Some(fx.out.as_ref()),
        american_stories: None,
        handoff: None,
        gate: None,
    };
    seed::run(&fx.state, "test", &stores, opts).await.unwrap()
}

#[tokio::test]
async fn claimed_pages_do_not_hold_back_a_refill_to_the_visible_target() {
    // Without a target the three claimed pages' messages look like enough work.
    let by_depth = Options {
        refill_below: 2,
        ..plan(100)
    };
    let r = seed_with_visible(0, &by_depth).await;
    assert_eq!((r.refill, r.queued, r.queue_visible), (false, 0, None));

    let to_target = Options {
        visible_target: 2,
        ..by_depth
    };
    let r = seed_with_visible(0, &to_target).await;
    assert_eq!((r.refill, r.queued, r.queue_visible), (true, 2, Some(0)));
    // One is there to claim already: only the other is added.
    let r = seed_with_visible(1, &to_target).await;
    assert_eq!((r.refill, r.queued), (true, 1));
    let r = seed_with_visible(2, &to_target).await;
    assert_eq!((r.refill, r.queued), (false, 0));
}

#[tokio::test]
async fn the_window_still_limits_a_refill_to_the_visible_target() {
    let opts = Options {
        visible_target: 50,
        ..plan(4)
    };
    let r = seed_with_visible(0, &opts).await;
    assert_eq!((r.in_flight, r.queued), (3, 1));
}

#[tokio::test]
async fn a_visible_target_fails_on_a_queue_that_cannot_count_visible_messages() {
    let fx = fixture().await;
    let err = fx
        .seed(&Options {
            visible_target: 2,
            ..plan(5)
        })
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("can't count visible messages"));
}
