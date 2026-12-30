//! In a process of its own, because the page table a process writes to is set once.
use chrono::{DateTime, Utc};
use usnm_ocr_local::{ledger, page_mirror};
use usnm_store::LocalStore;

mod silent;

#[tokio::test]
async fn the_ledger_is_written_when_the_page_table_is_down() {
    let certificates = tempfile::tempdir().unwrap();
    let table = silent::Silent::start(certificates.path());
    page_mirror::install(table.location.clone());
    let dir = tempfile::tempdir().unwrap();
    let store = LocalStore::new(dir.path());
    let at: DateTime<Utc> = DateTime::from_timestamp(1_790_000_000, 0).unwrap();
    let row = ledger::Outcome {
        doc_id: "sn83045462_1890-05-03_ed-1_seq-7".into(),
        outcome: ledger::IMPORTED.into(),
        cause: None,
        kind: None,
        source: "s".into(),
        at,
        run: "r".into(),
        message_sha256: None,
    };
    let started = std::time::Instant::now();
    for run in ["a", "b"] {
        let path = ledger::write_outcomes(&store, std::slice::from_ref(&row), at, run)
            .await
            .unwrap()
            .unwrap();
        assert!(dir.path().join(path).is_file());
    }
    // The first write waited its whole limit for an answer, and the second did not try: two waits
    // take 20 s. A busy CI runner has needed 16 s.
    let waited = started.elapsed().as_secs_f64();
    assert!((9.5..19.0).contains(&waited), "{waited}");
    assert_eq!(table.connections(), 1);
    // The file's own rule still holds.
    assert!(ledger::write_outcomes(&store, &[row], at, "a")
        .await
        .is_err());
}
