//! `prefetch` with the scan inventory (#2351), against a real database with
//! `scripts/onprem/fetch/setup.sql` applied (`USNM_TEST_FETCH_DB`, a location for
//! `fetch_service`). They skip without it unless `USNM_TEST_FETCH_DB_REQUIRED`
//! is set. Scans come from the stand-in server only.

use sha2::{Digest, Sha256};

use super::*;
use crate::fetcher::Db;

fn live() -> Option<(Arc<Inventory>, Db)> {
    let Ok(location) = std::env::var("USNM_TEST_FETCH_DB") else {
        assert!(
            std::env::var_os("USNM_TEST_FETCH_DB_REQUIRED").is_none(),
            "USNM_TEST_FETCH_DB is required"
        );
        eprintln!("skipping: USNM_TEST_FETCH_DB not set");
        return None;
    };
    Some((
        Arc::new(Inventory::new(&location, "ocr-scans").unwrap()),
        Db::new(&location).unwrap(),
    ))
}

/// An LCCN (at most 16 characters) no other test or run has used.
fn unique_lccn() -> String {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let stamp = chrono::Utc::now().timestamp_millis() as u64;
    let n = NEXT.fetch_add(1, Ordering::SeqCst) as u64;
    format!(
        "pi{:014}",
        (stamp * 1000 + u64::from(std::process::id() % 100) * 10 + n % 10) % 100_000_000_000_000
    )
}

/// `pages` pages of one issue in the stand-in's batch, and their rows.
fn issue(s: &StandIn, lccn: &str, pages: u16) -> Vec<ManifestRow> {
    let frames = ["0011", "0012", "0013"];
    let jp2s: [&[u8]; 3] = [b"jp2 one", b"jp2 two", b"jp2 three"];
    let list: Vec<Page> = (1..=pages)
        .map(|seq| Page {
            seq,
            frame: frames[usize::from(seq) - 1],
            jp2: jp2s[usize::from(seq) - 1],
        })
        .collect();
    s.add_issue(BATCH, lccn, "0001A", "1890050301", &list);
    (1..=pages)
        .map(|seq| batch_row(lccn, "1890-05-03", seq))
        .collect()
}

fn options(dir: &Path, rows: &[ManifestRow], inventory: Option<Arc<Inventory>>) -> Options {
    Options {
        manifest: write_manifest(dir, rows.to_vec()),
        out: dir.join("scans"),
        concurrency: 1,
        inventory,
        ..Options::default()
    }
}

async fn go(s: &StandIn, dir: &Path, opts: Options) -> anyhow::Result<Status> {
    let (_tx, rx) = watch::channel(false);
    run(opts, batch_loc(s, &dir.join("batches")), rx).await
}

/// The page's scan (store, path, SHA-256), if one is held.
async fn held(db: &Db, doc: &str) -> Option<(String, String, String)> {
    db.client()
        .await
        .unwrap()
        .query_opt(
            "SELECT store, relpath, sha256 FROM usnm_fetch.scans \
             WHERE doc_id = $1 AND state = 'held'",
            &[&doc],
        )
        .await
        .unwrap()
        .map(|r| (r.get(0), r.get(1), r.get(2)))
}

/// The page's request: its state, attempts and last error.
async fn request(db: &Db, doc: &str) -> Option<(String, i32, Option<String>)> {
    db.client()
        .await
        .unwrap()
        .query_opt(
            "SELECT state, attempts, last_error FROM usnm_fetch.page_requests WHERE doc_id = $1",
            &[&doc],
        )
        .await
        .unwrap()
        .map(|r| (r.get(0), r.get(1), r.get(2)))
}

#[tokio::test]
async fn pg_fetch_prefetch_stops_before_any_request_when_the_inventory_cant_serve_it() {
    let Some((inventory, _)) = live() else {
        return;
    };
    let location = std::env::var("USNM_TEST_FETCH_DB").unwrap();
    // The same location at a port nothing listens on.
    let free = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = free.local_addr().unwrap().port();
    drop(free);
    let (scheme, rest) = location.split_once("://").unwrap();
    let (host, tail) = rest.split_once('/').unwrap();
    let host = host.rsplit_once(':').map_or(host, |(h, _)| h);
    let nobody = format!("{scheme}://{host}:{port}/{tail}");
    let cases = [
        (
            "unreachable",
            Arc::new(Inventory::new(&nobody, "ocr-scans").unwrap()),
            ImageSize::Full,
            "",
        ),
        (
            "unknown store",
            Arc::new(Inventory::new(&location, "no-such-store").unwrap()),
            ImageSize::Full,
            "no store",
        ),
        ("scaled", inventory.clone(), ImageSize::Pct(50), "full-size"),
        ("queue", inventory, ImageSize::Full, "fetch queue"),
    ];
    for (case, inventory, buffer_size, says) in cases {
        let dir = tempfile::tempdir().unwrap();
        let s = StandIn::start().await;
        let rows = issue(&s, "sn1", 1);
        let opts = Options {
            buffer_size,
            ..options(dir.path(), &rows, Some(inventory))
        };
        // The queue's page would outlive the run's request for it.
        let queue = (case == "queue").then(|| QueueHandoff {
            stage: dir.path().join("stage"),
            jobs: dir.path().join("jobs.jsonl"),
        });
        let opts = Options { queue, ..opts };
        let err = go(&s, dir.path(), opts).await.unwrap_err();
        assert!(format!("{err:#}").contains(says), "{case}: {err:#}");
        assert_eq!(s.hits(""), 0, "{case}: nothing was asked for");
    }
}

#[tokio::test]
async fn pg_fetch_prefetch_asks_only_for_pages_nobody_has_or_is_asking_for() {
    let Some((inventory, db)) = live() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let lccn = unique_lccn();
    let rows = issue(&s, &lccn, 3);
    // Page 2 is held in another store, and page 3 is being asked for.
    let client = db.client().await.unwrap();
    client
        .execute(
            "SELECT usnm_fetch.record_scan($1, $2, 'handoff-scans', $3, 10, $4, 'jp2', NULL, \
             NULL, 'test')",
            &[
                &rows[1].doc_id,
                &rows[1].batch,
                &format!("{lccn}/2.jp2"),
                &format!("{:064x}", 2),
            ],
        )
        .await
        .unwrap();
    client
        .execute(
            "SELECT usnm_fetch.begin_request($1, $2, 'loc', 'test')",
            &[&rows[2].doc_id, &rows[2].batch],
        )
        .await
        .unwrap();
    let opts = options(dir.path(), &rows, Some(inventory));
    let st = go(&s, dir.path(), opts.clone()).await.unwrap();
    assert_eq!(
        (st.finished, st.fetched, st.inventory_refused),
        (3, 1, 2),
        "{st:?}"
    );
    assert_eq!(
        (
            s.hits("/0011.jp2"),
            s.hits("/0012.jp2"),
            s.hits("/0013.jp2")
        ),
        (1, 0, 0)
    );
    let scan = scan_path(&opts.out, &rows[0], ImageSize::Full, ScanFormat::Jp2);
    let rel = scan.strip_prefix(&opts.out).unwrap().to_str().unwrap();
    let (store, relpath, sha256) = held(&db, &rows[0].doc_id).await.unwrap();
    assert_eq!((store.as_str(), relpath.as_str()), ("ocr-scans", rel));
    let bytes = std::fs::read(&scan).unwrap();
    assert_eq!(sha256, usnm_core::digest::hex(&Sha256::digest(&bytes)));
    assert_eq!(
        request(&db, &rows[0].doc_id).await.unwrap(),
        ("fetched".into(), 1, None)
    );
    // Neither refused page was touched.
    assert_eq!(held(&db, &rows[1].doc_id).await.unwrap().0, "handoff-scans");
    assert_eq!(
        request(&db, &rows[2].doc_id).await.unwrap(),
        ("requested".into(), 1, None)
    );
    // The scan on disk is held already: the next run records and asks nothing.
    let st = go(&s, dir.path(), opts).await.unwrap();
    assert_eq!((st.fetched, st.inventory_recorded), (0, 0));
    assert_eq!(s.hits("/0011.jp2"), 1);
}

#[tokio::test]
async fn pg_fetch_prefetch_records_scans_from_before_the_inventory() {
    let Some((inventory, db)) = live() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let rows = issue(&s, &unique_lccn(), 2);
    let opts = options(dir.path(), &rows, None);
    let st = go(&s, dir.path(), opts.clone()).await.unwrap();
    assert_eq!((st.fetched, st.inventory_recorded), (2, 0));
    assert_eq!(held(&db, &rows[0].doc_id).await, None);
    let opts = Options {
        inventory: Some(inventory),
        ..opts
    };
    for recorded in [2, 0] {
        let st = go(&s, dir.path(), opts.clone()).await.unwrap();
        assert_eq!((st.fetched, st.inventory_recorded), (0, recorded));
    }
    for r in &rows {
        assert_eq!(held(&db, &r.doc_id).await.unwrap().0, "ocr-scans");
        assert_eq!(request(&db, &r.doc_id).await, None, "nothing was asked for");
    }
    assert_eq!(s.hits(".jp2"), 2);
}

#[tokio::test]
async fn pg_fetch_prefetch_asks_again_for_a_page_however_often_it_failed() {
    let Some((inventory, db)) = live() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let rows = issue(&s, &unique_lccn(), 1);
    let opts = options(dir.path(), &rows, Some(inventory));
    // Only LoC has the page, so each no-LoC run leaves it: more often than
    // the inventory's own limit of five attempts.
    let no_loc = dir.path().join("queue-quality-1");
    std::fs::create_dir_all(&no_loc).unwrap();
    let deferring = Options {
        manifest: write_manifest(&no_loc, rows.clone()),
        no_loc_prefixes: vec!["queue-quality-".into()],
        ..opts.clone()
    };
    for attempt in 1..=6 {
        let st = go(&s, dir.path(), deferring.clone()).await.unwrap();
        assert_eq!((st.deferred_needs_loc, st.inventory_refused), (1, 0));
        let (state, attempts, error) = request(&db, &rows[0].doc_id).await.unwrap();
        assert_eq!((state.as_str(), attempts), ("failed", attempt));
        assert!(error.is_some());
    }
    let st = go(&s, dir.path(), opts).await.unwrap();
    assert_eq!((st.fetched, st.inventory_refused), (1, 0));
    let (state, attempts, _) = request(&db, &rows[0].doc_id).await.unwrap();
    assert_eq!((state.as_str(), attempts), ("fetched", 7));
}

/// A page promoted to the keep set is held at its keep path, also when the run
/// that linked it stopped before the inventory heard of it.
#[tokio::test]
async fn pg_fetch_prefetch_moves_a_promoted_scan_to_its_keep_path() {
    let Some((inventory, db)) = live() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let kept = issue(&s, &unique_lccn(), 3);
    assert!(kept.iter().all(|r| set_of(r) == Set::Keep));
    // The first manifest has the pages in the buffer set.
    let rows: Vec<ManifestRow> = kept
        .iter()
        .map(|r| ManifestRow {
            lang: Some("eng".into()),
            ..r.clone()
        })
        .collect();
    let opts = options(dir.path(), &rows, Some(inventory));
    let st = go(&s, dir.path(), opts.clone()).await.unwrap();
    assert_eq!(st.fetched, 3);
    let rel = |r: &ManifestRow| {
        let scan = scan_path(&opts.out, r, ImageSize::Full, ScanFormat::Jp2);
        let rel = scan.strip_prefix(&opts.out).unwrap().to_str().unwrap();
        rel.to_owned()
    };
    for r in &rows {
        assert_eq!(set_of(r), Set::Buffer);
        assert_eq!(held(&db, &r.doc_id).await.unwrap().1, rel(r));
    }
    // The next one keeps them. Page 2 was linked by a run that got no further, and
    // page 3 was copied by one, as where no hard link can be made.
    let (from, to) = (opts.out.join(rel(&rows[1])), opts.out.join(rel(&kept[1])));
    assert!(layout::link_into(&from, &to).await.unwrap());
    let (from, to) = (opts.out.join(rel(&rows[2])), opts.out.join(rel(&kept[2])));
    std::fs::copy(sidecar_path(&from), sidecar_path(&to)).unwrap();
    std::fs::copy(&from, &to).unwrap();
    let promoted = dir.path().join("promoted");
    std::fs::create_dir_all(&promoted).unwrap();
    let promoting = Options {
        manifest: write_manifest(&promoted, kept.clone()),
        ..opts.clone()
    };
    for _ in 0..2 {
        let st = go(&s, dir.path(), promoting.clone()).await.unwrap();
        assert_eq!(
            (st.already_there, st.fetched, st.inventory_recorded),
            (3, 0, 0),
            "{st:?}"
        );
        for r in &kept {
            let (store, relpath, _) = held(&db, &r.doc_id).await.unwrap();
            assert_eq!((store, relpath), ("ocr-scans".into(), rel(r)));
        }
    }
    // Only the copied page's buffer file is a second copy.
    let mut copies = Vec::new();
    for r in &kept {
        let found = db
            .client()
            .await
            .unwrap()
            .query(
                "SELECT relpath, purpose FROM usnm_fetch.scan_copies \
                 WHERE doc_id = $1 AND removed_at IS NULL",
                &[&r.doc_id],
            )
            .await
            .unwrap();
        copies.extend(found.iter().map(|c| (c.get(0), c.get(1))));
    }
    let copy: (String, String) = (rel(&rows[2]), "duplicate".into());
    assert_eq!(copies, [copy]);
    // Back in the buffer set, a page stays held at its keep path.
    go(&s, dir.path(), opts.clone()).await.unwrap();
    assert_eq!(held(&db, &rows[0].doc_id).await.unwrap().1, rel(&kept[0]));
    assert_eq!(s.hits(".jp2"), 3);
}
