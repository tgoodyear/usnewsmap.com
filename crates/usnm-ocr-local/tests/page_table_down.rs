//! In a process of its own, because the page table a process writes to is set once.
use chrono::{DateTime, Utc};
use usnm_ocr_local::{ledger, page_mirror};
use usnm_store::LocalStore;

#[tokio::test]
async fn the_ledger_is_written_when_the_page_table_is_down() {
    page_mirror::install("postgres://127.0.0.1:1/none?user=nobody".into());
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
    assert!(started.elapsed() < std::time::Duration::from_secs(11));
    // The file's own rule still holds.
    assert!(ledger::write_outcomes(&store, &[row], at, "a")
        .await
        .is_err());
}
