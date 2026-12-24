//! Shared prefetch fixtures and unchanged regression tests.

use super::*;
use crate::batch;
use crate::loc::LocConfig;
use chrono::NaiveDate;
use std::sync::atomic::AtomicUsize;
use usnm_core::ids::PageKey;

mod inventory_tests;

fn row(lccn: &str, y: i32, seq: u16, lang: &str) -> ManifestRow {
    let key = PageKey::new(lccn, NaiveDate::from_ymd_opt(y, 5, 3).unwrap(), 1, seq).unwrap();
    ManifestRow::new(&key, "batch_x", 1, Some(lang.into()), "detected", 0.5)
}

/// The run's status file once `ready` holds for it. The file is rewritten as the run advances,
/// so a read can catch it half-written; that read is tried again. Waiting on the status
/// instead of sleeping keeps the test from depending on how busy the machine is.
async fn wait_status(out: &Path, what: &str, ready: impl Fn(&Status) -> bool) -> Status {
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    loop {
        let found = std::fs::read(out.join("status-full.json"))
            .ok()
            .and_then(|b| serde_json::from_slice::<Status>(&b).ok());
        if let Some(st) = found.filter(|st| ready(st)) {
            return st;
        }
        assert!(std::time::Instant::now() < deadline, "never saw: {what}");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

#[test]
fn samples_every_stratum_and_the_rest_in_proportion() {
    let mut rows = Vec::new();
    for i in 1..=80 {
        rows.push(row("sn1", 1885, i, "deu"));
    }
    for i in 1..=15 {
        rows.push(row("sn2", 1912, i, "eng"));
    }
    for i in 1..=5 {
        rows.push(row("sn3", 1907, i, "srp"));
    }
    let s = sample(&rows, 20);
    assert_eq!(s.len(), 20);
    let n = |l: &str| s.iter().filter(|r| r.lang_or_und() == l).count();
    // One each, then 17 shared 80:15:5 (13.6, 2.55, 0.85; the two
    // largest remainders get the last two).
    assert_eq!((n("deu"), n("eng"), n("srp")), (15, 3, 2));
    assert_eq!(sample(&rows, 20), s, "the same sample every time");
    // Fewer than the strata: the largest ones.
    let s = sample(&rows, 2);
    assert_eq!((n2(&s, "deu"), n2(&s, "eng"), n2(&s, "srp")), (1, 1, 0));
    // More than there are: everything.
    assert_eq!(sample(&rows, 500).len(), 100);
}

#[test]
fn fills_the_sample_when_small_strata_are_full() {
    // One 100-row stratum and 100 one-row strata: 150 asked, 150 given.
    let mut rows: Vec<ManifestRow> = (1..=100).map(|i| row("sn1", 1885, i, "deu")).collect();
    for y in 0..100 {
        rows.push(row("sn2", 1700 + y * 10, 1, "eng"));
    }
    assert_eq!(sample(&rows, 150).len(), 150);
}

#[test]
fn priority_reads_marc_and_iso_codes() {
    let mut r = row("sn1", 1890, 1, "ger");
    assert_eq!(priority(&r), 0);
    r.lang = Some("deu".into());
    assert_eq!(priority(&r), 0);
    r.date = NaiveDate::from_ymd_opt(1925, 1, 1).unwrap();
    assert_eq!(priority(&r), 5);
    for (code, want) in [("cze", 2), ("ces", 2), ("srp", 3), ("rus", 4), ("eng", 5)] {
        assert_eq!(priority(&row("sn1", 1890, 1, code)), want, "{code}");
    }
    let mut r = row("sn1", 1890, 1, "eng");
    r.batch = "nn_kant".into();
    assert_eq!(priority(&r), 1);
}

#[test]
fn priority_order_keeps_an_issue_together() {
    let mut rows = vec![
        row("sn1", 1890, 1, "pol"),
        row("sn1", 1890, 2, "deu"),
        row("sn2", 1890, 1, "deu"),
        row("sn3", 1890, 1, "ces"),
    ];
    // The German page came from another batch, which sorts first.
    rows[1].batch = "aaa_other".into();
    prefetch::sort(&mut rows);
    let picked = select(rows, &Options::default());
    let ids: Vec<String> = picked.iter().map(|r| r.doc_id.clone()).collect();
    // sn1's Polish page goes with its German one, in the German group.
    assert_eq!(
        ids,
        [
            "sn1_1890-05-03_ed-1_seq-1",
            "sn1_1890-05-03_ed-1_seq-2",
            "sn2_1890-05-03_ed-1_seq-1",
            "sn3_1890-05-03_ed-1_seq-1"
        ]
    );
}

#[test]
fn only_the_awardees_asked_for() {
    let mut rows = vec![
        row("sn1", 1890, 1, "deu"),
        row("sn2", 1890, 1, "deu"),
        row("sn3", 1890, 1, "eng"),
    ];
    rows[0].batch = "nbu_irons".into();
    rows[1].batch = "nbuu_other".into();
    rows[2].batch = "scu_jinx".into();
    let o = Options {
        awardees: vec!["nbu".into(), "scu".into()],
        ..Options::default()
    };
    let ids: Vec<String> = select(rows.clone(), &o)
        .into_iter()
        .map(|r| r.lccn)
        .collect();
    assert_eq!(ids, ["sn1", "sn3"], "the awardee is the whole first part");
    assert_eq!(select(rows, &Options::default()).len(), 3);
}

fn n2(s: &[ManifestRow], l: &str) -> usize {
    s.iter().filter(|r| r.lang_or_und() == l).count()
}

#[test]
fn lays_scans_out_by_set_batch_title_issue_and_page() {
    let r = row("sn83045462", 1890, 7, "ger");
    let p = scan_path(
        Path::new("/tank/ocr/scans"),
        &r,
        ImageSize::Full,
        ScanFormat::Jpeg,
    );
    assert_eq!(
        p,
        Path::new("/tank/ocr/scans/keep/batch_x/sn83045462/1890-05-03/1/7.jpg")
    );
    let e = row("sn83045462", 1890, 7, "eng");
    let p = scan_path(Path::new("/t"), &e, ImageSize::Pct(50), ScanFormat::Jpeg);
    assert_eq!(
        p,
        Path::new("/t/buffer/batch_x/sn83045462/1890-05-03/1/7.pct50.jpg")
    );
    assert_eq!(
        sidecar_path(&p),
        Path::new("/t/buffer/batch_x/sn83045462/1890-05-03/1/7.pct50.jpg.json")
    );
}

#[test]
fn keeps_non_english_and_the_worst_english_batches() {
    assert_eq!(set_of(&row("sn1", 1890, 1, "ger")), Set::Keep);
    assert_eq!(set_of(&row("sn1", 1890, 1, "yid")), Set::Keep);
    assert_eq!(set_of(&row("sn1", 1890, 1, "eng")), Set::Buffer);
    let mut r = row("sn1", 1890, 1, "eng");
    r.batch = "txdn_japan".into();
    assert_eq!(set_of(&r), Set::Keep);
    // Keep pages first, whatever the order; one set alone on request.
    let rows = vec![row("sn1", 1890, 1, "eng"), row("sn2", 1890, 1, "pol")];
    let ids = |o: &Options| -> Vec<String> {
        select(rows.clone(), o)
            .into_iter()
            .map(|r| r.lccn)
            .collect()
    };
    let issue = Options {
        order: Order::Issue,
        ..Options::default()
    };
    assert_eq!(ids(&issue), ["sn2", "sn1"]);
    let only = Options {
        sets: Sets::Buffer,
        ..Options::default()
    };
    assert_eq!(ids(&only), ["sn1"]);
}

#[tokio::test]
async fn a_buffer_at_its_cap_doesnt_block_pages_already_there() {
    let dir = tempfile::tempdir().unwrap();
    let r = row("sn1", 1890, 1, "eng");
    let manifest = dir.path().join("m.parquet");
    std::fs::write(
        &manifest,
        prefetch::encode(std::slice::from_ref(&r)).unwrap(),
    )
    .unwrap();
    let out = dir.path().join("scans");
    let path = scan_path(&out, &r, ImageSize::Full, ScanFormat::Jpeg);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, b"jpeg").unwrap();
    let side = Sidecar {
        doc_id: r.doc_id.clone(),
        batch: r.batch.clone(),
        batch_version: 1,
        loc_url: String::new(),
        iiif_base: String::new(),
        resolution: "full".into(),
        fetched_at: Utc::now(),
        bytes: 4,
        sha256: sha256(b"jpeg"),
        download_ms: 0,
        user_agent: String::new(),
        format: "jpeg".into(),
        md5: None,
    };
    std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
    let opts = Options {
        manifest,
        out,
        buffer_cap: 1,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let s = run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    )
    .await
    .unwrap();
    assert_eq!((s.state.as_str(), s.already_there), ("done", 1));
}

#[tokio::test]
async fn a_consumed_buffer_page_isnt_fetched_again() {
    let dir = tempfile::tempdir().unwrap();
    let r = row("sn1", 1890, 1, "eng");
    let manifest = dir.path().join("m.parquet");
    std::fs::write(
        &manifest,
        prefetch::encode(std::slice::from_ref(&r)).unwrap(),
    )
    .unwrap();
    let out = dir.path().join("scans");
    let path = scan_path(&out, &r, ImageSize::Full, ScanFormat::Jpeg);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(consumed_path(&path), b"{}").unwrap();
    let opts = Options {
        manifest,
        out,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    // Nothing listens: a fetch would fail.
    let s = run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    )
    .await
    .unwrap();
    assert_eq!((s.already_there, s.fetched, s.failed_transient), (1, 0, 0));
}

/// A page whose verified copy sits in the other set (its set changed
/// between manifests) isn't fetched again, and neither is a page whose
/// scan is on disk without a sidecar (2026-11-08).
#[tokio::test]
async fn a_page_on_disk_anywhere_isnt_fetched_again() {
    let dir = tempfile::tempdir().unwrap();
    let moved = row("sn1", 1890, 1, "eng");
    let bare = row("sn1", 1890, 2, "eng");
    // A page promoted to the keep set while its copy sits in the buffer.
    let promoted = row("sn1", 1890, 3, "deu");
    assert_eq!(set_of(&moved), Set::Buffer);
    assert_eq!(set_of(&promoted), Set::Keep);
    let manifest = dir.path().join("m.parquet");
    std::fs::write(
        &manifest,
        prefetch::encode(&[moved.clone(), bare.clone(), promoted.clone()]).unwrap(),
    )
    .unwrap();
    let out = dir.path().join("scans");
    let buffer = scan_path(&out, &moved, ImageSize::Full, ScanFormat::Jpeg);
    let keep = out
        .join("keep")
        .join(buffer.strip_prefix(out.join("buffer")).unwrap());
    std::fs::create_dir_all(keep.parent().unwrap()).unwrap();
    std::fs::write(&keep, b"jpeg").unwrap();
    let side = Sidecar {
        doc_id: moved.doc_id.clone(),
        batch: moved.batch.clone(),
        batch_version: 1,
        loc_url: String::new(),
        iiif_base: String::new(),
        resolution: "full".into(),
        fetched_at: Utc::now(),
        bytes: 4,
        sha256: sha256(b"jpeg"),
        download_ms: 0,
        user_agent: String::new(),
        format: "jpeg".into(),
        md5: None,
    };
    std::fs::write(sidecar_path(&keep), serde_json::to_vec(&side).unwrap()).unwrap();
    let kept = scan_path(&out, &promoted, ImageSize::Full, ScanFormat::Jpeg);
    let buffered = out
        .join("buffer")
        .join(kept.strip_prefix(out.join("keep")).unwrap());
    std::fs::create_dir_all(buffered.parent().unwrap()).unwrap();
    std::fs::write(&buffered, b"jpeg").unwrap();
    let side3 = Sidecar {
        doc_id: promoted.doc_id.clone(),
        ..side.clone()
    };
    std::fs::write(sidecar_path(&buffered), serde_json::to_vec(&side3).unwrap()).unwrap();
    let no_side = scan_path(&out, &bare, ImageSize::Full, ScanFormat::Jpeg);
    std::fs::create_dir_all(no_side.parent().unwrap()).unwrap();
    std::fs::write(&no_side, b"jpeg without a sidecar").unwrap();
    let opts = Options {
        manifest,
        out,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    // Nothing listens: a fetch would fail.
    let s = run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    )
    .await
    .unwrap();
    assert_eq!(
        (
            s.already_there,
            s.kept_unverified,
            s.fetched,
            s.failed_transient
        ),
        (2, 1, 0, 0)
    );
    assert!(!buffer.exists());
    // The promoted page's keep copy comes from the buffer's bytes, which stay.
    assert_eq!(std::fs::read(&kept).unwrap(), b"jpeg");
    assert!(sidecar_path(&kept).exists() && buffered.exists());
    assert_eq!(std::fs::read(&no_side).unwrap(), b"jpeg without a sidecar");
}

/// A promotion links only into empty names: a conflicting image or an
/// orphaned sidecar at the keep path is left as it is, and nothing is paired.
#[tokio::test]
async fn a_promotion_never_links_over_a_conflicting_keep_file() {
    let dir = tempfile::tempdir().unwrap();
    let from = dir.path().join("buffer/1.jpg");
    std::fs::create_dir_all(from.parent().unwrap()).unwrap();
    std::fs::write(&from, b"buffer").unwrap();
    std::fs::write(sidecar_path(&from), b"buffer side").unwrap();
    // An image already at the keep path.
    let to = dir.path().join("keep/1.jpg");
    std::fs::create_dir_all(to.parent().unwrap()).unwrap();
    std::fs::write(&to, b"other").unwrap();
    assert!(!super::layout::link_into(&from, &to).await.unwrap());
    assert_eq!(std::fs::read(&to).unwrap(), b"other");
    assert!(!sidecar_path(&to).exists());
    // An orphaned sidecar there instead.
    let to2 = dir.path().join("keep/2.jpg");
    std::fs::write(sidecar_path(&to2), b"orphan").unwrap();
    assert!(!super::layout::link_into(&from, &to2).await.unwrap());
    assert!(!to2.exists());
    assert_eq!(std::fs::read(sidecar_path(&to2)).unwrap(), b"orphan");
    // Empty names: both linked.
    let to3 = dir.path().join("keep/3.jpg");
    assert!(super::layout::link_into(&from, &to3).await.unwrap());
    assert_eq!(std::fs::read(&to3).unwrap(), b"buffer");
    assert_eq!(std::fs::read(sidecar_path(&to3)).unwrap(), b"buffer side");
}

#[test]
fn counts_only_scans_and_a_missing_buffer_as_empty() {
    let dir = tempfile::tempdir().unwrap();
    assert_eq!(dir_scan_bytes(&dir.path().join("none")).unwrap(), 0);
    std::fs::create_dir_all(dir.path().join("a/b")).unwrap();
    std::fs::write(dir.path().join("a/b/1.jpg"), b"1234").unwrap();
    std::fs::write(dir.path().join("a/b/1.jpg.json"), b"{}").unwrap();
    std::fs::write(dir.path().join("a/2.jpg.done"), b"{}").unwrap();
    assert_eq!(dir_scan_bytes(dir.path()).unwrap(), 4);
}

#[test]
fn the_last_runs_buffer_count_stands_in_only_when_recent_and_under_the_cap() {
    let dir = tempfile::tempdir().unwrap();
    let p = dir.path().join("status-full.json");
    let write = |at: DateTime<Utc>, n: u64| {
        let st = serde_json::json!({
            "updated_at": at.to_rfc3339_opts(SecondsFormat::Secs, true),
            "buffer_bytes": n,
        });
        std::fs::write(&p, serde_json::to_vec(&st).unwrap()).unwrap();
    };
    assert_eq!(previous_buffer_bytes(&p, 1000), None, "no status yet");
    write(Utc::now() - chrono::Duration::minutes(5), 400);
    assert_eq!(previous_buffer_bytes(&p, 1000), Some(400));
    // Within a tenth of the cap: counted first, as before.
    write(Utc::now(), 901);
    assert_eq!(previous_buffer_bytes(&p, 1000), None);
    // Too old.
    write(Utc::now() - chrono::Duration::hours(25), 400);
    assert_eq!(previous_buffer_bytes(&p, 1000), None);
    std::fs::write(&p, b"not json").unwrap();
    assert_eq!(previous_buffer_bytes(&p, 1000), None);
    // Another resolution's run wrote its status later: it may have filled
    // the shared buffer since, so this count doesn't stand in.
    write(Utc::now() - chrono::Duration::minutes(5), 400);
    let other = dir.path().join("status-1024.json");
    let st = serde_json::json!({
        "updated_at": now_rfc3339(), "buffer_bytes": 900
    });
    std::fs::write(&other, serde_json::to_vec(&st).unwrap()).unwrap();
    assert_eq!(previous_buffer_bytes(&p, 1000), None);
    // One written in the same second might be later.
    let same = now_rfc3339();
    for f in [&p, &other] {
        let st = serde_json::json!({ "updated_at": same, "buffer_bytes": 400 });
        std::fs::write(f, serde_json::to_vec(&st).unwrap()).unwrap();
    }
    assert_eq!(previous_buffer_bytes(&p, 1000), None);
    // One written earlier doesn't matter.
    write(Utc::now(), 400);
    let st = serde_json::json!({
        "updated_at": (Utc::now() - chrono::Duration::hours(1)).to_rfc3339(), "buffer_bytes": 900
    });
    std::fs::write(&other, serde_json::to_vec(&st).unwrap()).unwrap();
    assert_eq!(previous_buffer_bytes(&p, 1000), Some(400));
}

/// With a recent count from the last run, fetching starts at once and the
/// walk's result replaces the stand-in.
#[tokio::test]
async fn a_recent_count_lets_the_run_start_before_the_walk() {
    let dir = tempfile::tempdir().unwrap();
    let rows: Vec<ManifestRow> = (1..=1).map(|i| row("sn1", 1890, i, "eng")).collect();
    let manifest = dir.path().join("m.parquet");
    std::fs::write(&manifest, prefetch::encode(&rows).unwrap()).unwrap();
    let out = dir.path().join("scans");
    std::fs::create_dir_all(out.join("buffer/x")).unwrap();
    std::fs::write(out.join("buffer/x/1.jpg"), b"jpeg").unwrap();
    // The last run said 10 bytes, under a cap of 100.
    std::fs::write(
        out.join("status-full.json"),
        serde_json::to_vec(&serde_json::json!({
            "updated_at": now_rfc3339(), "buffer_bytes": 10
        }))
        .unwrap(),
    )
    .unwrap();
    let opts = Options {
        manifest,
        out: out.clone(),
        buffer_cap: 100,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let s = run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    )
    .await
    .unwrap();
    // The walk (4 bytes) ran alongside; nothing this run fetched.
    assert!(
        s.buffer_bytes == 4 || s.buffer_bytes == 10,
        "{}",
        s.buffer_bytes
    );
}

#[tokio::test]
async fn waits_at_the_buffer_cap_until_stopped() {
    let dir = tempfile::tempdir().unwrap();
    let rows: Vec<ManifestRow> = (1..=2).map(|i| row("sn1", 1890, i, "eng")).collect();
    let manifest = dir.path().join("m.parquet");
    std::fs::write(&manifest, prefetch::encode(&rows).unwrap()).unwrap();
    let out = dir.path().join("scans");
    // Something in the buffer already, over a cap of 1 byte.
    std::fs::create_dir_all(out.join("buffer/x")).unwrap();
    std::fs::write(out.join("buffer/x/1.jpg"), b"jpeg").unwrap();
    let opts = Options {
        manifest,
        out: out.clone(),
        buffer_cap: 1,
        ..Options::default()
    };
    let (tx, rx) = watch::channel(false);
    let run = tokio::spawn(run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    ));
    let status = wait_status(&out, "waiting on a full buffer", |s| s.state == "waiting").await;
    assert_eq!(status.buffer_bytes, 4);
    tx.send_replace(true);
    let s = run.await.unwrap().unwrap();
    assert_eq!((s.state.as_str(), s.fetched), ("stopped", 0));
}

#[test]
fn projects_by_stratum() {
    let manifest: Vec<ManifestRow> = (1..=10)
        .map(|i| row("sn1", 1885, i, "deu"))
        .chain((1..=10).map(|i| row("sn2", 1912, i, "eng")))
        .chain((1..=4).map(|i| row("sn3", 1907, i, "srp")))
        .collect();
    let line = |r: &ManifestRow, bytes: u64| Sidecar {
        doc_id: r.doc_id.clone(),
        batch: r.batch.clone(),
        batch_version: 1,
        loc_url: String::new(),
        iiif_base: String::new(),
        resolution: "full".into(),
        fetched_at: Utc::now(),
        bytes,
        sha256: String::new(),
        download_ms: 3000,
        user_agent: USER_AGENT.into(),
        format: "jpeg".into(),
        md5: None,
    };
    let index = vec![
        line(&manifest[0], 4_000_000),
        line(&manifest[1], 2_000_000),
        line(&manifest[10], 1_000_000),
    ];
    let e = estimate(
        &manifest,
        &index,
        Duration::from_millis(3500),
        Duration::from_secs(1),
    )
    .unwrap();
    // deu: 10 × 3 MB; eng: 10 × 1 MB; srp unsampled: 4 × the mean (7/3 MB).
    let want = 30e6 + 10e6 + 4.0 * 7e6 / 3.0;
    assert!(
        (e.projected_bytes - want).abs() < 1.0,
        "{}",
        e.projected_bytes
    );
    assert_eq!((e.unsampled_strata, e.unsampled_pages), (1, 4));
    assert_eq!(e.manifest_issues, 3);
    // 3 s downloads: 3 s a page alone, 1.5 s with two in flight.
    assert!((e.image_hours_c1 - 24.0 * 3.0 / 3600.0).abs() < 1e-9);
    assert!((e.image_hours_c2 - 24.0 * 1.5 / 3600.0).abs() < 1e-9);
    assert!((e.api_hours - 3.0 * 3.5 / 3600.0).abs() < 1e-9);
}

/// A stand-in loc.gov with one issue of three pages. The image server
/// answers its first request 429 with `Retry-After: 2`, serves page 3's
/// image as missing (404), and records when each image request came.
async fn fake_loc(times: Arc<Mutex<Vec<std::time::Instant>>>, hits: Arc<AtomicUsize>) -> String {
    use axum::http::StatusCode as S;
    use axum::response::IntoResponse;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let root = format!("http://{}", listener.local_addr().unwrap());
    let jp2 = |n: &str| {
        format!("https://tile.loc.gov/storage-services/service/ndnp/x/batch_x/data/sn1/1/1890050301/{n}.jp2")
    };
    let item = serde_json::json!({"resources": [{"files": [
        [{"mimetype": "image/jp2", "url": jp2("0001")}],
        [{"mimetype": "image/jp2", "url": jp2("0002")}],
        [{"mimetype": "image/jp2", "url": jp2("0003")}],
    ]}]});
    let app = axum::Router::new()
        .route(
            "/item/sn1/1890-05-03/ed-1/",
            axum::routing::get(move || {
                let item = item.clone();
                async move { axum::Json(item) }
            }),
        )
        .route(
            "/iiif/{service}/full/{size}/0/default.jpg",
            axum::routing::get(
                move |axum::extract::Path((service, size)): axum::extract::Path<(
                    String,
                    String,
                )>,
                      headers: axum::http::HeaderMap| {
                    let times = times.clone();
                    let hits = hits.clone();
                    async move {
                        assert!(headers["user-agent"]
                            .to_str()
                            .unwrap()
                            .starts_with("usnewsmap-ocr-worker/"));
                        // The stamp and the count are taken together, so the first stamp is
                        // always the request that got the 429, however the handlers interleave.
                        let first = {
                            let mut times = times.lock().unwrap();
                            times.push(std::time::Instant::now());
                            hits.fetch_add(1, Ordering::SeqCst) == 0
                        };
                        if first {
                            return (S::TOO_MANY_REQUESTS, [("retry-after", "2")]).into_response();
                        }
                        if service.ends_with("0003") {
                            return S::NOT_FOUND.into_response();
                        }
                        format!("jpeg {service} {size}")
                            .into_bytes()
                            .into_response()
                    }
                },
            ),
        );
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    root
}

fn client(root: &str, tile_gap: Duration) -> Arc<LocClient> {
    Arc::new(
        LocClient::new(LocConfig {
            api_gap: Duration::from_millis(10),
            tile_gap,
            storage_gap: tile_gap,
            attempts: 3,
            backoff: Duration::from_millis(10),
            api_root: root.to_owned(),
            iiif_root: format!("{root}/iiif/"),
            storage_root: format!("{root}/storage-services/service/ndnp/"),
            batches_root: format!("{root}/data/batches/"),
            ..LocConfig::default()
        })
        .unwrap(),
    )
}

async fn manifest(dir: &Path) -> PathBuf {
    let rows: Vec<ManifestRow> = (1..=3).map(|i| row("sn1", 1890, i, "deu")).collect();
    let p = dir.join("manifest.parquet");
    std::fs::write(&p, prefetch::encode(&rows).unwrap()).unwrap();
    p
}

/// While the host's global pacer is slowed a run doesn't start: it asks LoC nothing,
/// writes no status, and ends as `NotStarted` (`main` exits 75 on it for the fetch queue).
/// The slow-down ends on its own, and then nothing holds a run back.
#[tokio::test]
async fn a_slowed_global_pacer_means_not_starting() {
    let dir = tempfile::tempdir().unwrap();
    let times = Arc::new(Mutex::new(Vec::new()));
    let hits = Arc::new(AtomicUsize::new(0));
    let root = fake_loc(times, hits.clone()).await;
    let pacer = dir.path().join("pacer.json");
    let g = crate::loc::global::GlobalPacer::new(pacer.clone());
    g.slow_down("HTTP 503 (challenge page)");
    let loc = Arc::new(
        LocClient::new(LocConfig {
            global_pacer: Some(pacer.clone()),
            api_root: root.clone(),
            iiif_root: format!("{root}/iiif/"),
            storage_root: format!("{root}/storage-services/service/ndnp/"),
            batches_root: format!("{root}/data/batches/"),
            ..LocConfig::default()
        })
        .unwrap(),
    );
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: manifest(dir.path()).await,
        out: out.clone(),
        size: ImageSize::Pct(50),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let e = run(opts, Arc::clone(&loc), rx).await.unwrap_err();
    let ns = e
        .downcast_ref::<crate::loc::global::NotStarted>()
        .expect("a NotStarted");
    let until = ns.0.until().expect("an end time");
    assert_eq!(
        e.to_string(),
        format!("LoC pacer slowed until {until} (HTTP 503 (challenge page)); not starting")
    );
    assert_eq!(hits.load(Ordering::SeqCst), 0);
    assert!(!out.exists(), "nothing written");
    let mut st = g.state().unwrap();
    st.slowed.as_mut().unwrap().until_ms = Some(1);
    std::fs::write(&pacer, serde_json::to_vec(&st).unwrap()).unwrap();
    assert!(loc.slowed().unwrap().is_none());
}

/// A no-LoC manifest still starts while the pacer is slowed (its JP2s come only from the
/// bucket or a mirror), and it asks LoC nothing while the slow-down lasts.
#[tokio::test]
async fn a_no_loc_manifest_starts_while_slowed() {
    let dir = tempfile::tempdir().unwrap();
    let times = Arc::new(Mutex::new(Vec::new()));
    let hits = Arc::new(AtomicUsize::new(0));
    let root = fake_loc(times, hits.clone()).await;
    let pacer = dir.path().join("pacer.json");
    crate::loc::global::GlobalPacer::new(pacer.clone()).slow_down("HTTP 503 (challenge page)");
    let loc = Arc::new(
        LocClient::new(LocConfig {
            global_pacer: Some(pacer.clone()),
            api_root: root.clone(),
            iiif_root: format!("{root}/iiif/"),
            storage_root: format!("{root}/storage-services/service/ndnp/"),
            batches_root: format!("{root}/data/batches/"),
            ..LocConfig::default()
        })
        .unwrap(),
    );
    let qdir = dir.path().join("queue-ocr-bucket-20261206");
    std::fs::create_dir_all(&qdir).unwrap();
    let opts = Options {
        manifest: manifest(&qdir).await,
        out: dir.path().join("scans"),
        size: ImageSize::Pct(50),
        no_loc_prefixes: vec!["queue-ocr-bucket-".into()],
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = tokio::time::timeout(Duration::from_secs(60), run(opts, Arc::clone(&loc), rx))
        .await
        .expect("no request waited on the slowed pacer")
        .expect("a no-LoC manifest starts");
    assert!(st.no_loc);
    assert_eq!((st.finished, st.fetched, st.deferred_needs_loc), (3, 0, 3));
    assert_eq!(hits.load(Ordering::SeqCst), 0, "nothing reached LoC");
}

#[tokio::test]
async fn fetches_paced_honours_retry_after_and_resumes() {
    let dir = tempfile::tempdir().unwrap();
    let times = Arc::new(Mutex::new(Vec::new()));
    let hits = Arc::new(AtomicUsize::new(0));
    let root = fake_loc(times.clone(), hits.clone()).await;
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: manifest(dir.path()).await,
        out: out.clone(),
        size: ImageSize::Pct(50),
        concurrency: 2,
        progress_every: 1,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let t0 = std::time::Instant::now();
    let s = run(
        opts.clone(),
        client(&root, Duration::from_millis(300)),
        rx.clone(),
    )
    .await
    .unwrap();
    assert!(
        t0.elapsed() >= Duration::from_secs(2),
        "waited out Retry-After"
    );
    assert_eq!(s.state, "done");
    assert_eq!((s.fetched, s.failed_permanent, s.already_there), (2, 1, 0));
    // The request that got the 429 was asked again no sooner than Retry-After. (Another request
    // can already be on its way when the 429 comes back, so only the last stamp is held to it.)
    // The gap between later requests is not checked here: the server stamps a request when its
    // handler runs, and a handler delayed by a busy machine moves one stamp and not the next.
    // The pacer's spacing is checked on a paused clock in `the_pacer_spaces_concurrent_callers`
    // (`loc/tests/pacer_and_route.rs`).
    let t = times.lock().unwrap().clone();
    assert_eq!(t.len(), 4);
    assert!(t[3] - t[0] >= Duration::from_secs(2));
    let r = row("sn1", 1890, 1, "deu");
    let scan = scan_path(&out, &r, ImageSize::Pct(50), ScanFormat::Jpeg);
    let body = std::fs::read(&scan).unwrap();
    assert!(String::from_utf8_lossy(&body).ends_with("0001 pct:50"));
    let side: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&scan)).unwrap()).unwrap();
    assert_eq!(side.sha256, sha256(&body));
    assert_eq!(side.bytes, body.len() as u64);
    assert!(side.loc_url.ends_with(":0001/full/pct:50/0/default.jpg"));
    assert_eq!(side.resolution, "scaled:50");
    let index =
        read_index(&std::fs::read_to_string(out.join("index-pct50.jsonl")).unwrap()).unwrap();
    assert_eq!(index.len(), 2);
    let failures = std::fs::read_to_string(out.join("failures-pct50.jsonl")).unwrap();
    assert!(failures.contains("sn1_1890-05-03_ed-1_seq-3") && failures.contains("permanent"));
    let status: Status =
        serde_json::from_slice(&std::fs::read(out.join("status-pct50.json")).unwrap()).unwrap();
    assert_eq!(status.state, "done");

    // Again: the two scans are there and verified, so only page 3 is asked for.
    let before = hits.load(Ordering::SeqCst);
    let s = run(
        opts.clone(),
        client(&root, Duration::from_millis(10)),
        rx.clone(),
    )
    .await
    .unwrap();
    assert_eq!((s.already_there, s.fetched, s.failed_permanent), (2, 0, 1));
    assert_eq!(hits.load(Ordering::SeqCst), before + 1);

    // A scan that no longer matches its sidecar is kept as it is and not
    // fetched again (2026-11-08): only page 3 is asked for.
    std::fs::write(&scan, b"changed").unwrap();
    let before = hits.load(Ordering::SeqCst);
    let s = run(opts, client(&root, Duration::from_millis(10)), rx)
        .await
        .unwrap();
    assert_eq!((s.already_there, s.fetched, s.kept_unverified), (1, 0, 1));
    assert_eq!(hits.load(Ordering::SeqCst), before + 1);
    assert_eq!(std::fs::read(&scan).unwrap(), b"changed");
}

#[tokio::test]
async fn one_process_at_a_time_and_a_run_of_failures_stops_it() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("scans");
    std::fs::create_dir_all(&out).unwrap();
    let path = out.join(".prefetch.lock");
    let held = lock(&path).unwrap();
    // flock is per open file description, so a second open file is refused.
    assert!(lock(&path).is_err());
    drop(held);
    // Nothing listens here: every page fails, transiently.
    let opts = Options {
        manifest: manifest(dir.path()).await,
        out: out.clone(),
        concurrency: 1,
        max_failures_in_a_row: 2,
        stop_min_titles: 1,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let err = run(
        opts,
        client("http://127.0.0.1:9", Duration::from_millis(1)),
        rx,
    )
    .await
    .unwrap_err();
    assert!(err.to_string().contains("failed in a row"), "{err}");
    let status: Status =
        serde_json::from_slice(&std::fs::read(out.join("status-full.json")).unwrap()).unwrap();
    assert_eq!(status.state, "failed");
    assert_eq!(status.failed_transient, 2);
}

fn dated(lccn: &str, date: &str, seq: u16) -> ManifestRow {
    let key = PageKey::new(lccn, date.parse().unwrap(), 1, seq).unwrap();
    ManifestRow::new(&key, "batch_x", 1, Some("deu".into()), "detected", 0.5)
}

fn write_manifest(dir: &Path, mut rows: Vec<ManifestRow>) -> PathBuf {
    prefetch::sort(&mut rows);
    let p = dir.join("manifest.parquet");
    std::fs::write(&p, prefetch::encode(&rows).unwrap()).unwrap();
    p
}

/// A stand-in loc.gov whose items answer 200 (one page each) unless
/// their `<lccn>/<date>` is in `bare_503` (503 at once, no
/// Retry-After) or `err_500`; counts item requests by `<lccn>/<date>`.
async fn titles_loc(
    bare_503: &'static [&'static str],
    err_500: &'static [&'static str],
    hits: Arc<Mutex<BTreeMap<String, u32>>>,
) -> String {
    use axum::http::StatusCode as S;
    use axum::response::IntoResponse;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let root = format!("http://{}", listener.local_addr().unwrap());
    let app = axum::Router::new()
        .route(
            "/item/{lccn}/{date}/{ed}/",
            axum::routing::get(
                move |axum::extract::Path((lccn, date, _)): axum::extract::Path<(
                    String,
                    String,
                    String,
                )>| {
                    let hits = hits.clone();
                    async move {
                        let k = format!("{lccn}/{date}");
                        *hits.lock().unwrap().entry(k.clone()).or_default() += 1;
                        if bare_503.contains(&k.as_str()) {
                            return S::SERVICE_UNAVAILABLE.into_response();
                        }
                        if err_500.contains(&k.as_str()) {
                            return S::INTERNAL_SERVER_ERROR.into_response();
                        }
                        let jp2 = |n: &str| format!("https://tile.loc.gov/storage-services/service/ndnp/x/batch_x/data/{lccn}/1/{date}/{n}.jp2");
                        axum::Json(serde_json::json!({"resources": [{"files": [
                            [{"mimetype": "image/jp2", "url": jp2("0001")}],
                            [{"mimetype": "image/jp2", "url": jp2("0002")}],
                        ]}]}))
                        .into_response()
                    }
                },
            ),
        )
        .route(
            "/iiif/{service}/full/{size}/0/default.jpg",
            axum::routing::get(|| async { b"jpeg".to_vec() }),
        );
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    root
}

fn failures_of(out: &Path) -> Vec<Failure> {
    std::fs::read_to_string(out.join("failures-full.jsonl"))
        .unwrap_or_default()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

#[tokio::test]
async fn one_titles_broken_items_are_skipped_cooled_off_and_dont_stop_the_run() {
    let dir = tempfile::tempdir().unwrap();
    // sn1 answers, sn2's three issues are broken, sn3 answers.
    let mut rows = vec![dated("sn1", "1904-07-29", 1), dated("sn1", "1904-07-29", 2)];
    for d in ["1904-07-30", "1904-07-31", "1904-08-01"] {
        rows.push(dated("sn2", d, 1));
        rows.push(dated("sn2", d, 2));
    }
    rows.push(dated("sn3", "1904-08-02", 1));
    let hits: Arc<Mutex<BTreeMap<String, u32>>> = Arc::default();
    let root = titles_loc(
        &["sn2/1904-07-30", "sn2/1904-07-31", "sn2/1904-08-01"],
        &[],
        hits.clone(),
    )
    .await;
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        // Without the titles rule, sn2 alone would stop the run.
        max_failures_in_a_row: 2,
        // Longer than one pass over the six pages takes on a busy machine: a cool-off that ended
        // during the pass would let a page be asked again instead of skipped, and change the
        // counts below. The run waits it out once, at the end.
        item_cooloff: Duration::from_secs(5),
        item_max_cooloffs: 1,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let s = run(
        opts.clone(),
        client(&root, Duration::from_millis(1)),
        rx.clone(),
    )
    .await
    .unwrap();
    assert_eq!(s.state, "done");
    assert_eq!(s.fetched, 3);
    // Each sn2 page skipped once while cooling (6), then permanent (6).
    assert_eq!(
        (s.failed_item_error, s.failed_permanent, s.failed_transient),
        (6, 6, 0)
    );
    assert_eq!((s.issues_cooling, s.issues_item_permanent), (0, 3));
    // One item request per issue per try, nothing held: the client's
    // backoff (10 ms) and the cool-off are all the waiting there was.
    {
        let h = hits.lock().unwrap();
        for d in ["1904-07-30", "1904-07-31", "1904-08-01"] {
            assert_eq!(h[&format!("sn2/{d}")], 2, "{d}");
        }
        assert_eq!(h["sn3/1904-08-02"], 1);
    }
    assert_eq!(s.loc_hold_secs, None, "nothing was held");
    let f = failures_of(&out);
    let kinds = |k: &str| f.iter().filter(|x| x.kind == k).count();
    assert_eq!((kinds("loc_item_error"), kinds("permanent")), (6, 6));
    let errs: BTreeMap<String, ItemError> =
        serde_json::from_slice(&std::fs::read(out.join("item-errors.json")).unwrap()).unwrap();
    assert_eq!(errs.len(), 3);
    assert!(errs
        .values()
        .all(|e| e.errors == 2 && e.retry_after.is_none()));

    // Again: the permanent issues aren't asked for.
    let before = hits.lock().unwrap().clone();
    let s = run(opts, client(&root, Duration::from_millis(1)), rx)
        .await
        .unwrap();
    assert_eq!((s.already_there, s.failed_permanent, s.fetched), (3, 6, 0));
    assert_eq!(*hits.lock().unwrap(), before);
}

#[tokio::test]
async fn waits_for_cooling_issues_and_keeps_them_across_a_restart() {
    let dir = tempfile::tempdir().unwrap();
    let rows = vec![
        dated("sn1", "1904-07-29", 1),
        dated("sn2", "1904-07-30", 1),
        dated("sn2", "1904-07-30", 2),
    ];
    let hits: Arc<Mutex<BTreeMap<String, u32>>> = Arc::default();
    let root = titles_loc(&["sn2/1904-07-30"], &[], hits.clone()).await;
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        ..Options::default()
    };
    let (tx, rx) = watch::channel(false);
    let r = tokio::spawn(run(
        opts.clone(),
        client(&root, Duration::from_millis(1)),
        rx,
    ));
    let status = wait_status(&out, "one issue cooling", |s| {
        s.state == "cooling" && s.issues_cooling == 1 && s.fetched == 1
    })
    .await;
    assert_eq!(status.issues_cooling, 1);
    tx.send_replace(true);
    let s = r.await.unwrap().unwrap();
    assert_eq!((s.state.as_str(), s.fetched), ("stopped", 1));

    // A new process: the issue is still cooling, so it isn't asked for,
    // and the known-good item comes from the index.
    let asked = hits.lock().unwrap()["sn2/1904-07-30"];
    let (tx, rx) = watch::channel(false);
    let r = tokio::spawn(run(opts, client(&root, Duration::from_millis(1)), rx));
    // The first process left "stopped" in the file, so "cooling" is this one.
    wait_status(&out, "the cooling issue skipped again", |s| {
        s.state == "cooling" && (s.already_there, s.failed_item_error) == (1, 2)
    })
    .await;
    tx.send_replace(true);
    let s = r.await.unwrap().unwrap();
    assert_eq!((s.already_there, s.failed_item_error), (1, 2));
    assert_eq!(hits.lock().unwrap()["sn2/1904-07-30"], asked);
}

#[tokio::test]
async fn the_stop_guard_needs_failures_from_several_titles() {
    let dir = tempfile::tempdir().unwrap();
    // A fails twice, B answers (the run of failures starts again),
    // then C, D and E fail: 3 pages from 3 titles. F is never reached.
    let rows = vec![
        dated("sna", "1890-01-01", 1),
        dated("sna", "1890-01-02", 1),
        dated("snb", "1890-01-01", 1),
        dated("snc", "1890-01-01", 1),
        dated("snd", "1890-01-01", 1),
        dated("sne", "1890-01-01", 1),
        dated("snf", "1890-01-01", 1),
    ];
    let hits: Arc<Mutex<BTreeMap<String, u32>>> = Arc::default();
    let root = titles_loc(
        &[],
        &[
            "sna/1890-01-01",
            "sna/1890-01-02",
            "snc/1890-01-01",
            "snd/1890-01-01",
            "sne/1890-01-01",
            "snf/1890-01-01",
        ],
        hits.clone(),
    )
    .await;
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        max_failures_in_a_row: 3,
        stop_min_titles: 3,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let err = run(opts, client(&root, Duration::from_millis(1)), rx)
        .await
        .unwrap_err();
    assert!(
        err.to_string()
            .contains("3 pages from 3 titles failed in a row"),
        "{err}"
    );
    let status: Status =
        serde_json::from_slice(&std::fs::read(out.join("status-full.json")).unwrap()).unwrap();
    assert_eq!((status.fetched, status.failed_transient), (1, 5));
    assert!(!hits.lock().unwrap().contains_key("snf/1890-01-01"));

    // Many pages of one title failing don't stop it.
    let dir = tempfile::tempdir().unwrap();
    let rows: Vec<ManifestRow> = (1..=6).map(|s| dated("sna", "1890-01-01", s)).collect();
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: dir.path().join("scans"),
        concurrency: 1,
        max_failures_in_a_row: 3,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let s = run(opts, client(&root, Duration::from_millis(1)), rx)
        .await
        .unwrap();
    assert_eq!((s.state.as_str(), s.failed_transient), ("done", 6));
}

use crate::standin::{Page, Scripted, StandIn};

const BATCH: &str = "/storage-services/service/ndnp/xx/batch_xx_test_ver01/";

fn batch_row(lccn: &str, date: &str, seq: u16) -> ManifestRow {
    let key = PageKey::new(lccn, date.parse().unwrap(), 1, seq).unwrap();
    ManifestRow::new(&key, "xx_test", 1, Some("deu".into()), "detected", 0.5)
}

fn batch_cfg(s: &StandIn, cache: &Path) -> LocConfig {
    LocConfig {
        api_gap: Duration::from_millis(10),
        tile_gap: Duration::from_millis(10),
        storage_gap: Duration::from_millis(10),
        attempts: 3,
        backoff: Duration::from_millis(10),
        api_root: s.root.clone(),
        iiif_root: s.iiif_root(),
        storage_root: s.storage_root(),
        batches_root: s.batches_root(),
        batch_cache: Some(cache.to_owned()),
        ..LocConfig::default()
    }
}

fn batch_loc(s: &StandIn, cache: &Path) -> Arc<LocClient> {
    Arc::new(LocClient::new(batch_cfg(s, cache)).unwrap())
}

#[test]
fn no_loc_goes_by_the_manifests_directory_name() {
    let p = |s: &str| Path::new(s).to_path_buf();
    let pre = vec!["queue-quality-".to_owned(), " ".to_owned()];
    assert!(no_loc_for(
        &p("/m/queue-quality-20261025/manifest.parquet"),
        &pre
    ));
    assert!(!no_loc_for(
        &p("/m/queue-ocr-20261025/manifest.parquet"),
        &pre
    ));
    // The directory's name, not the file's or a parent's further up.
    assert!(!no_loc_for(&p("/queue-quality-x/m/manifest.parquet"), &pre));
    // A relative path is read from the current directory.
    let here = std::env::current_dir().unwrap();
    let here = here.file_name().unwrap().to_str().unwrap().to_owned();
    assert!(no_loc_for(
        &p("manifest.parquet"),
        std::slice::from_ref(&here)
    ));
    assert!(no_loc_for(&p("./manifest.parquet"), &[here]));
    // Off by default; a blank prefix matches nothing.
    assert!(!no_loc_for(&p("/m/queue-quality-1/manifest.parquet"), &[]));
    assert!(!no_loc_for(&p("/m/x/manifest.parquet"), &[" ".into()]));
}

#[tokio::test]
async fn a_no_loc_manifest_defers_what_only_loc_has_and_a_later_run_fetches_it() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[Page {
            seq: 1,
            frame: "0011",
            jp2: b"jp2 one",
        }],
    );
    let item = serde_json::json!({"resources": [{"files": [
        [],
        [{"mimetype": "image/jp2", "url": format!("{}{BATCH}data/sn1/0001A/1890050301/0012.jp2", s.root)}],
    ]}]});
    s.put(
        "/item/sn1/1890-05-03/ed-1/",
        serde_json::to_vec(&item).unwrap(),
    );
    s.put(
        "/iiif/service:ndnp:xx:batch_xx_test_ver01:data:sn1:0001A:1890050301:0012/full/full/0/default.jpg",
        b"iiif jpeg two".to_vec(),
    );
    // Page 1 is in the batch, page 2 only through the item API.
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let qdir = dir.path().join("queue-quality-20261025");
    std::fs::create_dir_all(&qdir).unwrap();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(&qdir, rows.clone()),
        out: out.clone(),
        concurrency: 1,
        // One failure would stop it, if deferring were a failure.
        max_failures_in_a_row: 1,
        stop_min_titles: 1,
        no_loc_prefixes: vec!["queue-quality-".into()],
        ..Options::default()
    };
    let cache = dir.path().join("batches");
    let (_tx, rx) = watch::channel(false);
    let st = run(opts.clone(), batch_loc(&s, &cache), rx.clone())
        .await
        .unwrap();
    assert_eq!(st.state, "done");
    assert!(st.no_loc);
    assert_eq!(
        (
            st.finished,
            st.fetched,
            st.deferred_needs_loc,
            st.failed_transient,
            st.failed_permanent,
            st.issues_cooling
        ),
        (2, 0, 2, 0, 0, 0)
    );
    // The batch manifest and METS came from LoC; no JP2, item or IIIF.
    assert_eq!(s.hits(&format!("{BATCH}manifest-md5.txt")), 1);
    assert_eq!(s.hits(".xml"), 1);
    assert_eq!(
        (s.hits(".jp2"), s.hits("/ed-1/"), s.hits(".jpg")),
        (0, 0, 0)
    );
    // Nothing on disk, no failure lines, no cool-off for either.
    let failures = std::fs::read_to_string(out.join("failures-full.jsonl")).unwrap();
    assert!(failures.is_empty(), "{failures}");
    for r in &rows {
        assert_eq!(there(&out, r, ImageSize::Full).await, None);
    }
    let json = serde_json::to_value(&st).unwrap();
    assert_eq!(json["deferred_needs_loc"], 2);

    // A run that may ask LoC takes both.
    let st = run(
        Options {
            no_loc_prefixes: Vec::new(),
            ..opts
        },
        batch_loc(&s, &cache),
        rx,
    )
    .await
    .unwrap();
    assert_eq!(
        (st.fetched, st.deferred_needs_loc, st.no_loc),
        (2, 0, false)
    );
}

#[tokio::test]
async fn a_no_loc_manifest_asks_loc_for_no_scaled_scan() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let rows = vec![batch_row("sn1", "1890-05-03", 1)];
    let qdir = dir.path().join("queue-quality-1");
    std::fs::create_dir_all(&qdir).unwrap();
    let opts = Options {
        manifest: write_manifest(&qdir, rows),
        out: dir.path().join("scans"),
        size: ImageSize::Pct(50),
        buffer_size: ImageSize::Pct(50),
        concurrency: 1,
        // A full buffer: a page that waited for room would never end.
        buffer_cap: 0,
        no_loc_prefixes: vec!["queue-quality-".into()],
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = run(opts, batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!((st.deferred_needs_loc, st.fetched), (1, 0));
    assert_eq!(s.hits(""), 0, "nothing asked of LoC");
}

#[tokio::test]
async fn fetches_jp2s_through_the_batch_keeps_old_jpegs_and_falls_back_to_the_api() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    // Pages 1 and 2 are in the batch; page 3 isn't in the METS.
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[
            Page {
                seq: 1,
                frame: "0011",
                jp2: b"jp2 one",
            },
            Page {
                seq: 2,
                frame: "0010",
                jp2: b"jp2 two",
            },
        ],
    );
    let item = serde_json::json!({"resources": [{"files": [
        [], [],
        [{"mimetype": "image/jp2", "url": format!("{}{BATCH}data/sn1/0001A/1890050301/0012.jp2", s.root)}],
    ]}]});
    s.put(
        "/item/sn1/1890-05-03/ed-1/",
        serde_json::to_vec(&item).unwrap(),
    );
    s.put(
        "/iiif/service:ndnp:xx:batch_xx_test_ver01:data:sn1:0001A:1890050301:0012/full/full/0/default.jpg",
        b"iiif jpeg three".to_vec(),
    );
    let rows: Vec<ManifestRow> = (1..=3).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    // Page 1 is on disk already as a JPEG, with a sidecar from before
    // the batch route (no format, no md5).
    let old = scan_path(&out, &rows[0], ImageSize::Full, ScanFormat::Jpeg);
    std::fs::create_dir_all(old.parent().unwrap()).unwrap();
    std::fs::write(&old, b"old jpeg").unwrap();
    let side = serde_json::json!({
        "doc_id": rows[0].doc_id, "batch": "xx_test", "batch_version": 1,
        "loc_url": "https://tile.loc.gov/image-services/iiif/service:x/full/full/0/default.jpg",
        "iiif_base": "https://tile.loc.gov/image-services/iiif/service:x",
        "resolution": "full", "fetched_at": "2026-10-11T00:00:00Z", "bytes": 8,
        "sha256": sha256(b"old jpeg"), "download_ms": 1, "user_agent": "x"
    });
    std::fs::write(sidecar_path(&old), serde_json::to_vec(&side).unwrap()).unwrap();
    let opts = Options {
        manifest: write_manifest(dir.path(), rows.clone()),
        out: out.clone(),
        concurrency: 1,
        ..Options::default()
    };
    let cache = dir.path().join("batches");
    let (_tx, rx) = watch::channel(false);
    let st = run(opts.clone(), batch_loc(&s, &cache), rx.clone())
        .await
        .unwrap();
    assert_eq!(
        (
            st.already_there,
            st.fetched,
            st.fetched_jp2,
            st.fetched_item_api
        ),
        (1, 2, 1, 1)
    );
    assert_eq!(std::fs::read(&old).unwrap(), b"old jpeg", "kept");
    // Page 2: the JP2, with the storage URL, the IIIF base and the bag's md5.
    let jp2 = scan_path(&out, &rows[1], ImageSize::Full, ScanFormat::Jp2);
    assert_eq!(std::fs::read(&jp2).unwrap(), b"jp2 two");
    let side: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&jp2)).unwrap()).unwrap();
    assert_eq!(side.format, "jp2");
    assert_eq!(
        side.loc_url,
        format!("{}{BATCH}data/sn1/0001A/1890050301/0010.jp2", s.root)
    );
    assert_eq!(
        side.iiif_base,
        format!(
            "{}service:ndnp:xx:batch_xx_test_ver01:data:sn1:0001A:1890050301:0010",
            s.iiif_root()
        )
    );
    assert_eq!(
        side.md5.as_deref(),
        Some(batch::md5_hex(b"jp2 two").as_str())
    );
    assert_eq!(side.sha256, sha256(b"jp2 two"));
    // Page 3: through the item API, as the IIIF JPEG.
    let p3 = scan_path(&out, &rows[2], ImageSize::Full, ScanFormat::Jpeg);
    assert_eq!(std::fs::read(&p3).unwrap(), b"iiif jpeg three");
    let side3: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&p3)).unwrap()).unwrap();
    assert_eq!(
        (side3.format.as_str(), side3.md5.as_deref()),
        ("jpeg", None)
    );
    // The index holds both formats.
    let index =
        read_index(&std::fs::read_to_string(out.join("index-full.jsonl")).unwrap()).unwrap();
    assert_eq!(index.len(), 2);
    // LoC's bucket is off by default: nothing about it is written.
    assert_eq!((st.fetched_bucket, st.bucket.as_ref()), (0, None));
    assert!(serde_json::to_value(&st).unwrap().get("bucket").is_none());
    assert!(!out.join("sources-full.jsonl").exists());
    // One manifest, one METS, one JP2, one item, one IIIF image.
    assert_eq!(
        (
            s.hits(&format!("{BATCH}manifest-md5.txt")),
            s.hits(".xml"),
            s.hits(".jp2"),
            s.hits("/ed-1/"),
            s.hits(".jpg")
        ),
        (1, 1, 1, 1, 1)
    );

    // Again, in a new process: everything is there, in either format,
    // and nothing is asked of LoC.
    let before = s.hits("");
    let st = run(opts, batch_loc(&s, &cache), rx).await.unwrap();
    assert_eq!((st.already_there, st.fetched), (3, 0));
    assert_eq!(s.hits(""), before);
    // A JP2 that no longer matches its bag md5 isn't taken as there.
    let mut changed = side.clone();
    changed.md5 = Some(batch::md5_hex(b"other"));
    std::fs::write(sidecar_path(&jp2), serde_json::to_vec(&changed).unwrap()).unwrap();
    assert_eq!(there(&out, &rows[1], ImageSize::Full).await, None);
}

/// A JP2 whose 'jp2c' box declares 256 bytes and holds 4 (#1457).
const CUT_SHORT_JP2: &[u8] = b"\x00\x00\x00\x0cjP  \r\n\x87\n\x00\x00\x01\x00jp2c\xff\x4f\xff\x51";

#[tokio::test]
async fn a_jp2_cut_short_at_loc_is_listed_not_written_and_never_asked_again() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[
            Page {
                seq: 1,
                frame: "0011",
                jp2: CUT_SHORT_JP2,
            },
            Page {
                seq: 2,
                frame: "0012",
                jp2: b"jp2 two",
            },
        ],
    );
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows.clone()),
        out: out.clone(),
        concurrency: 1,
        // One failure would stop it, if a cut-short JP2 were a failure.
        max_failures_in_a_row: 1,
        stop_min_titles: 1,
        ..Options::default()
    };
    let cache = dir.path().join("batches");
    let (_tx, rx) = watch::channel(false);
    let st = run(opts.clone(), batch_loc(&s, &cache), rx.clone())
        .await
        .unwrap();
    assert_eq!(st.state, "done");
    assert_eq!(
        (
            st.finished,
            st.fetched,
            st.source_truncated,
            st.failed_permanent,
            st.bytes_fetched
        ),
        (2, 1, 1, 0, 7)
    );
    let reason = "the 'jp2c' box declares 244 bytes past the end of the file";
    // Not on disk and not in the index, so no worker or export reads it.
    let cut = scan_path(&out, &rows[0], ImageSize::Full, ScanFormat::Jp2);
    assert!(!cut.exists() && !sidecar_path(&cut).exists());
    let index =
        read_index(&std::fs::read_to_string(out.join("index-full.jsonl")).unwrap()).unwrap();
    assert_eq!(
        index.iter().map(|i| i.doc_id.as_str()).collect::<Vec<_>>(),
        [rows[1].doc_id.as_str()]
    );
    let listed: Vec<SourceTruncatedLine> =
        std::fs::read_to_string(out.join("source-truncated.jsonl"))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
    assert_eq!(listed.len(), 1);
    let l = &listed[0];
    assert_eq!(
        (
            l.doc_id.as_str(),
            l.batch.as_str(),
            l.batch_version,
            l.reason.as_str()
        ),
        (rows[0].doc_id.as_str(), "xx_test", 1, reason)
    );
    assert_eq!(
        (l.md5.as_deref(), l.sha256.as_str(), l.bytes),
        (
            Some(batch::md5_hex(CUT_SHORT_JP2).as_str()),
            sha256(CUT_SHORT_JP2).as_str(),
            24
        )
    );
    assert_eq!(
        l.loc_url,
        format!("{}{BATCH}data/sn1/0001A/1890050301/0011.jp2", s.root)
    );
    let failures: Vec<Failure> = std::fs::read_to_string(out.join("failures-full.jsonl"))
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(
        failures
            .iter()
            .map(|f| (f.doc_id.as_str(), f.kind.as_str(), f.error.as_str()))
            .collect::<Vec<_>>(),
        [(rows[0].doc_id.as_str(), "source_truncated", reason)]
    );
    assert_eq!(s.hits(".jp2"), 2);

    // Again, in a new process: counted again, and LoC isn't asked.
    let before = s.hits("");
    let st = run(opts, batch_loc(&s, &cache), rx).await.unwrap();
    assert_eq!(
        (st.already_there, st.source_truncated, st.fetched),
        (1, 1, 0)
    );
    assert_eq!(s.hits(""), before);
    assert_eq!(
        std::fs::read_to_string(out.join("source-truncated.jsonl"))
            .unwrap()
            .lines()
            .count(),
        1
    );
}

#[test]
fn a_line_cut_off_mid_write_does_not_take_the_next_run_s_first_line_with_it() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("source-truncated.jsonl");
    let line = |seq: u32| SourceTruncatedLine {
        doc_id: format!("sn1_1890-05-03_ed-1_seq-{seq}"),
        batch: "xx_test".into(),
        batch_version: 1,
        loc_url: "https://example.invalid/0011.jp2".into(),
        md5: None,
        sha256: sha256(CUT_SHORT_JP2),
        bytes: 24,
        reason: "cut short".into(),
        at: "2026-11-05T00:00:00Z".into(),
    };
    let written = format!("{}\n", serde_json::to_string(&line(1)).unwrap());
    std::fs::write(&path, format!("{written}{{\"doc_id\":\"sn1_1890")).unwrap();
    let lines = Lines::open(&path).unwrap();
    lines.push(&line(2)).unwrap();
    drop(lines);
    // A file whose last line is whole is appended to as it is.
    Lines::open(&path).unwrap().push(&line(3)).unwrap();
    let (keys, unreadable) = read_truncated(&path).unwrap();
    let mut keys = keys.into_iter().map(|k| k.0).collect::<Vec<_>>();
    keys.sort();
    assert_eq!(keys, [1, 2, 3].map(|seq| line(seq).doc_id));
    assert_eq!(unreadable, [2]);
    assert_eq!(std::fs::read_to_string(&path).unwrap().lines().count(), 4);
}

#[test]
fn unreadable_source_truncated_lines_are_skipped_and_named() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("source-truncated.jsonl");
    let doc = "sn1_1890-05-03_ed-1_seq-11";
    let line = SourceTruncatedLine {
        doc_id: doc.into(),
        batch: "xx_test".into(),
        batch_version: 1,
        loc_url: "https://example.invalid/0011.jp2".into(),
        md5: None,
        sha256: sha256(CUT_SHORT_JP2),
        bytes: 24,
        reason: "cut short".into(),
        at: "2026-11-05T00:00:00Z".into(),
    };
    let later = SourceTruncatedLine {
        doc_id: "sn1_1890-05-03_ed-1_seq-12".into(),
        ..line.clone()
    };
    // A blank line, a line that isn't JSON, one cut off mid-character, and one
    // cut off mid-write.
    let mut text = format!("{}\n\nnot json\n", serde_json::to_string(&line).unwrap()).into_bytes();
    text.extend_from_slice(b"{\"reason\":\"\xe2\x80\n");
    text.extend_from_slice(format!("{}\n", serde_json::to_string(&later).unwrap()).as_bytes());
    text.extend_from_slice(b"{\"doc_id\":\"sn1_1890-05-03_ed-1_seq-1");
    std::fs::write(&path, text).unwrap();
    let (keys, unreadable) = read_truncated(&path).unwrap();
    let mut keys = keys.into_iter().collect::<Vec<_>>();
    keys.sort();
    assert_eq!(
        keys,
        [
            (doc.to_owned(), "xx_test".to_owned(), 1),
            (later.doc_id.clone(), "xx_test".to_owned(), 1)
        ]
    );
    assert_eq!(unreadable, [3, 4, 6]);
    let (keys, unreadable) = read_truncated(&dir.path().join("absent.jsonl")).unwrap();
    assert!(keys.is_empty() && unreadable.is_empty());
}

#[tokio::test]
async fn a_storage_item_error_cools_off_that_route_only() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[Page {
            seq: 1,
            frame: "0001",
            jp2: b"a",
        }],
    );
    s.add_issue(
        BATCH,
        "sn2",
        "0002A",
        "1890050301",
        &[Page {
            seq: 1,
            frame: "0001",
            jp2: b"b",
        }],
    );
    // sn2's METS answers 503 at once, while sn1's answered.
    for _ in 0..2 {
        s.script(
            &format!("{BATCH}data/sn2/0002A/1890050301/1890050301.xml"),
            Scripted::Status(503),
        );
    }
    let rows = vec![
        batch_row("sn1", "1890-05-03", 1),
        batch_row("sn2", "1890-05-03", 1),
    ];
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        item_cooloff: Duration::from_secs(3600),
        ..Options::default()
    };
    let (tx, rx) = watch::channel(false);
    let r = tokio::spawn(run(opts, batch_loc(&s, &dir.path().join("b")), rx));
    wait_status(&out, "one page fetched and one issue cooling", |s| {
        (s.fetched, s.failed_item_error, s.issues_cooling) == (1, 1, 1)
    })
    .await;
    tx.send_replace(true);
    let st = r.await.unwrap().unwrap();
    assert_eq!(
        (st.fetched, st.failed_item_error, st.issues_cooling),
        (1, 1, 1)
    );
    let errs: BTreeMap<String, ItemError> =
        serde_json::from_slice(&std::fs::read(out.join("item-errors.json")).unwrap()).unwrap();
    assert_eq!(
        errs.keys().collect::<Vec<_>>(),
        ["storage:sn2/1890-05-03/ed-1"]
    );
    // Nothing went round the item API.
    assert_eq!(s.hits("/ed-1/"), 0);
    assert_eq!(st.loc_hold_secs, None);
}

fn partner_mirrors(partner: &StandIn) -> Arc<Mirrors> {
    Arc::new(
        Mirrors::new(mirror::MirrorConfig {
            partners: vec![mirror::Partner {
                awardee: "xx",
                name: "partner",
                root: partner.root.clone(),
                json_names_file: false,
            }],
            partner_gap: Duration::from_millis(10),
            ..mirror::MirrorConfig::default()
        })
        .unwrap(),
    )
}

#[tokio::test]
async fn a_mirrors_jp2_that_is_the_bags_saves_loc_the_image() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[
            Page {
                seq: 1,
                frame: "0011",
                jp2: b"jp2 one",
            },
            Page {
                seq: 2,
                frame: "0010",
                jp2: b"jp2 two",
            },
        ],
    );
    // The partner has page 1 as LoC does, and something else for page 2.
    let partner = StandIn::start().await;
    partner.put("/lccn/sn1/1890-05-03/ed-1/seq-1.jp2", b"jp2 one".to_vec());
    partner.put(
        "/lccn/sn1/1890-05-03/ed-1/seq-2.jp2",
        b"not the bag's".to_vec(),
    );
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows.clone()),
        out: out.clone(),
        concurrency: 1,
        mirrors: Some(partner_mirrors(&partner)),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = run(opts, batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!(
        (
            st.fetched,
            st.fetched_jp2,
            st.fetched_mirror,
            st.fetched_item_api
        ),
        (2, 2, 1, 0)
    );
    let m = &st.mirrors["partner"];
    assert_eq!((m.hits, m.md5_mismatches), (1, 1));
    // LoC placed both pages and sent only page 2's JP2.
    assert_eq!(
        (
            s.hits(&format!("{BATCH}manifest-md5.txt")),
            s.hits(".xml"),
            s.hits("/0011.jp2"),
            s.hits("/0010.jp2")
        ),
        (1, 1, 0, 1)
    );
    // Page 1 is recorded as LoC's file, as if LoC had sent it.
    let jp2 = scan_path(&out, &rows[0], ImageSize::Full, ScanFormat::Jp2);
    assert_eq!(std::fs::read(&jp2).unwrap(), b"jp2 one");
    let side: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&jp2)).unwrap()).unwrap();
    assert_eq!(
        side.loc_url,
        format!("{}{BATCH}data/sn1/0001A/1890050301/0011.jp2", s.root)
    );
    assert_eq!(
        side.md5.as_deref(),
        Some(batch::md5_hex(b"jp2 one").as_str())
    );
    // Page 2 is LoC's own.
    let jp2 = scan_path(&out, &rows[1], ImageSize::Full, ScanFormat::Jp2);
    assert_eq!(std::fs::read(&jp2).unwrap(), b"jp2 two");
    // Where page 1's bytes came from.
    let lines = std::fs::read_to_string(out.join("sources-full.jsonl")).unwrap();
    let got: Vec<SourceLine> = lines
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(got.len(), 1);
    assert_eq!(
        (got[0].doc_id.as_str(), got[0].source.as_str()),
        (rows[0].doc_id.as_str(), "partner")
    );
    assert_eq!(
        got[0].url,
        format!("{}/lccn/sn1/1890-05-03/ed-1/seq-1.jp2", partner.root)
    );
}

#[tokio::test]
async fn a_mirrors_pages_dont_end_a_run_of_loc_failures() {
    let dir = tempfile::tempdir().unwrap();
    let s = StandIn::start().await;
    let pages: Vec<(u16, String, Vec<u8>)> = (1..=3)
        .map(|q| (q, format!("{:04}", 10 + q), format!("jp2 {q}").into_bytes()))
        .collect();
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &pages
            .iter()
            .map(|(q, f, b)| Page {
                seq: *q,
                frame: f,
                jp2: b,
            })
            .collect::<Vec<_>>(),
    );
    // LoC's JP2s for pages 1 and 3 don't match their bag md5 (each a
    // failure); the partner has page 2.
    for f in ["0011", "0013"] {
        s.put(
            &format!("{BATCH}data/sn1/0001A/1890050301/{f}.jp2"),
            b"damaged".to_vec(),
        );
    }
    let partner = StandIn::start().await;
    partner.put("/lccn/sn1/1890-05-03/ed-1/seq-2.jp2", b"jp2 2".to_vec());
    let rows: Vec<ManifestRow> = (1..=3).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        order: Order::Issue,
        max_failures_in_a_row: 2,
        stop_min_titles: 1,
        mirrors: Some(partner_mirrors(&partner)),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    // Page 2 came from the partner, and the two LoC failures still
    // count as two in a row.
    let err = run(opts, batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap_err()
        .to_string();
    assert!(
        err.contains("2 pages from 1 titles failed in a row"),
        "{err}"
    );
    let st: Status =
        serde_json::from_slice(&std::fs::read(out.join("status-full.json")).unwrap()).unwrap();
    assert_eq!((st.state.as_str(), st.fetched_mirror), ("failed", 1));
}

/// The batch in LoC's bucket.
const IN_BUCKET: &str = "/xx_test_ver01/";

fn bucket_loc(s: &StandIn, b: &StandIn, cache: &Path) -> Arc<LocClient> {
    Arc::new(
        LocClient::new(LocConfig {
            bucket: Some(bucket::BucketConfig {
                root: format!("{}/", b.root),
                gap: Duration::from_millis(10),
                ..bucket::BucketConfig::default()
            }),
            ..batch_cfg(s, cache)
        })
        .unwrap(),
    )
}

/// Two pages of sn1 in a batch at `at`.
fn two_pages(s: &StandIn, at: &str) {
    s.add_issue(
        at,
        "sn1",
        "0001A",
        "1890050301",
        &[
            Page {
                seq: 1,
                frame: "0011",
                jp2: b"jp2 one",
            },
            Page {
                seq: 2,
                frame: "0010",
                jp2: b"jp2 two",
            },
        ],
    );
}

/// The two pages in LoC's bucket, whose manifest carries its md5 as S3
/// does.
fn in_bucket(b: &StandIn) {
    two_pages(b, IN_BUCKET);
    let manifest = format!("{IN_BUCKET}manifest-md5.txt");
    let md5 = batch::md5_hex(&b.file(&manifest).unwrap());
    b.header(&manifest, "x-amz-meta-md5", &md5);
}

fn sources(out: &Path) -> Vec<SourceLine> {
    std::fs::read_to_string(out.join("sources-full.jsonl"))
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

#[tokio::test]
async fn locs_bucket_serves_a_public_batch_with_nothing_from_loc() {
    let dir = tempfile::tempdir().unwrap();
    let (s, b) = (StandIn::start().await, StandIn::start().await);
    two_pages(&s, BATCH);
    in_bucket(&b);
    // A partner has page 1 too: the bucket is asked first.
    let partner = StandIn::start().await;
    partner.put("/lccn/sn1/1890-05-03/ed-1/seq-1.jp2", b"jp2 one".to_vec());
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows.clone()),
        out: out.clone(),
        concurrency: 1,
        mirrors: Some(partner_mirrors(&partner)),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = run(opts, bucket_loc(&s, &b, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!(
        (
            st.fetched,
            st.fetched_jp2,
            st.fetched_bucket,
            st.fetched_mirror,
            st.fetched_item_api
        ),
        (2, 2, 2, 0, 0)
    );
    assert_eq!((s.hits(""), partner.hits("")), (0, 0), "nothing from LoC");
    let bs = st.bucket.unwrap();
    assert_eq!((bs.manifests, bs.mets, bs.jp2s, bs.requests), (1, 1, 2, 4));
    // The sidecar is LoC's.
    let jp2 = scan_path(&out, &rows[0], ImageSize::Full, ScanFormat::Jp2);
    assert_eq!(std::fs::read(&jp2).unwrap(), b"jp2 one");
    let side: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&jp2)).unwrap()).unwrap();
    assert_eq!(
        side.loc_url,
        format!("{}{BATCH}data/sn1/0001A/1890050301/0011.jp2", s.root)
    );
    assert_eq!(
        side.iiif_base,
        format!(
            "{}service:ndnp:xx:batch_xx_test_ver01:data:sn1:0001A:1890050301:0011",
            s.iiif_root()
        )
    );
    assert_eq!(
        (side.md5.as_deref(), side.sha256.as_str()),
        (
            Some(batch::md5_hex(b"jp2 one").as_str()),
            sha256(b"jp2 one").as_str()
        )
    );
    // Where the bytes came from.
    let got = sources(&out);
    assert_eq!(got.len(), 2);
    assert!(got.iter().all(|l| l.source == bucket::NAME), "{got:?}");
    let one = got.iter().find(|l| l.doc_id == rows[0].doc_id).unwrap();
    assert_eq!(
        one.url,
        format!("{}{IN_BUCKET}data/sn1/0001A/1890050301/0011.jp2", b.root)
    );
}

#[tokio::test]
async fn a_bucket_jp2_that_isnt_the_bags_goes_to_loc() {
    let dir = tempfile::tempdir().unwrap();
    let (s, b) = (StandIn::start().await, StandIn::start().await);
    two_pages(&s, BATCH);
    in_bucket(&b);
    b.put(
        &format!("{IN_BUCKET}data/sn1/0001A/1890050301/0010.jp2"),
        b"cut short".to_vec(),
    );
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows.clone()),
        out: out.clone(),
        concurrency: 1,
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = run(opts, bucket_loc(&s, &b, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!((st.fetched, st.fetched_jp2, st.fetched_bucket), (2, 2, 1));
    assert_eq!(st.bucket.unwrap().md5_mismatches, 1);
    // Only page 2's JP2 came from LoC, and it is LoC's.
    assert_eq!((s.hits(""), s.hits("/0010.jp2")), (1, 1));
    let jp2 = scan_path(&out, &rows[1], ImageSize::Full, ScanFormat::Jp2);
    assert_eq!(std::fs::read(&jp2).unwrap(), b"jp2 two");
    let got = sources(&out);
    assert_eq!(got.len(), 1);
    assert_eq!(got[0].doc_id, rows[0].doc_id);
}

#[tokio::test]
async fn a_batch_the_bucket_doesnt_hold_still_gets_its_mirrors() {
    let dir = tempfile::tempdir().unwrap();
    // The bucket has nothing of the batch.
    let (s, b) = (StandIn::start().await, StandIn::start().await);
    two_pages(&s, BATCH);
    let partner = StandIn::start().await;
    partner.put("/lccn/sn1/1890-05-03/ed-1/seq-1.jp2", b"jp2 one".to_vec());
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let out = dir.path().join("scans");
    let opts = Options {
        manifest: write_manifest(dir.path(), rows),
        out: out.clone(),
        concurrency: 1,
        mirrors: Some(partner_mirrors(&partner)),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let st = run(opts, bucket_loc(&s, &b, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!(
        (st.fetched, st.fetched_bucket, st.fetched_mirror),
        (2, 0, 1)
    );
    let bs = st.bucket.unwrap();
    assert_eq!((bs.requests, bs.private_batches), (1, 1));
    assert_eq!(
        (
            s.hits("manifest-md5.txt"),
            s.hits(".xml"),
            s.hits("/0011.jp2"),
            s.hits("/0010.jp2")
        ),
        (1, 1, 0, 1)
    );
    let got = sources(&out);
    assert_eq!(got.len(), 1);
    assert_eq!(got[0].source, "partner");
}

#[tokio::test]
async fn a_batch_loc_keeps_elsewhere_has_the_redirects_urls_in_its_sidecars() {
    // LoC keeps the batch under another awardee's directory than its
    // name's first part; Chronicling America's redirect says where.
    const ELSEWHERE: &str = "/storage-services/service/ndnp/yy/batch_xx_test_ver01/";
    const REDIRECT: &str = "/data/batches/xx_test_ver01/manifest-md5.txt";
    let issue = |at: &str, f: &str| format!("{at}data/sn1/0001A/1890050301/{f}");
    // LoC is asked under the guessed URL for the METS (not in the
    // bucket) or for the JP2s (the bucket's aren't the bag's).
    for case in ["mets", "jp2"] {
        let dir = tempfile::tempdir().unwrap();
        let (s, b) = (StandIn::start().await, StandIn::start().await);
        two_pages(&s, ELSEWHERE);
        s.redirect(REDIRECT, &format!("{ELSEWHERE}manifest-md5.txt"));
        in_bucket(&b);
        if case == "mets" {
            b.script(&issue(IN_BUCKET, "1890050301.xml"), Scripted::Status(404));
        } else {
            for f in ["0010.jp2", "0011.jp2"] {
                b.put(&issue(IN_BUCKET, f), b"cut short".to_vec());
            }
        }
        let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
        let out = dir.path().join("scans");
        let opts = Options {
            manifest: write_manifest(dir.path(), rows.clone()),
            out: out.clone(),
            concurrency: 1,
            ..Options::default()
        };
        let (_tx, rx) = watch::channel(false);
        let cache = dir.path().join("batches");
        let st = run(opts, bucket_loc(&s, &b, &cache), rx).await.unwrap();
        let from_bucket = if case == "mets" { 2 } else { 0 };
        assert_eq!(
            (
                st.fetched,
                st.fetched_jp2,
                st.fetched_bucket,
                st.fetched_item_api
            ),
            (2, 2, from_bucket, 0),
            "{case}"
        );
        // Every sidecar names the batch where it is.
        for (row, frame) in rows.iter().zip(["0011", "0010"]) {
            let jp2 = scan_path(&out, row, ImageSize::Full, ScanFormat::Jp2);
            let side: Sidecar =
                serde_json::from_slice(&std::fs::read(sidecar_path(&jp2)).unwrap()).unwrap();
            assert_eq!(
                side.loc_url,
                format!("{}{}", s.root, issue(ELSEWHERE, &format!("{frame}.jp2"))),
                "{case}"
            );
            assert_eq!(
                side.iiif_base,
                format!(
                    "{}service:ndnp:yy:batch_xx_test_ver01:data:sn1:0001A:1890050301:{frame}",
                    s.iiif_root()
                ),
                "{case}"
            );
        }
        // One lookup; the manifest never from LoC; the checked URL kept.
        assert_eq!(
            (
                s.hits(REDIRECT),
                s.hits(&format!("{ELSEWHERE}manifest-md5.txt")),
                s.hits(&format!("{BATCH}manifest-md5.txt"))
            ),
            (1, 0, 0),
            "{case}"
        );
        assert_eq!(
            std::fs::read_to_string(cache.join("xx_test_ver01/url")).unwrap(),
            format!("{}{ELSEWHERE}", s.root),
            "{case}"
        );
        assert!(!cache.join("xx_test_ver01/url.guessed").exists(), "{case}");
    }
}

#[test]
fn a_queue_job_is_named_and_placed_by_the_urls_path() {
    let stage = Path::new("/stage/jp2");
    let url = "https://tile.loc.gov/storage-services/service/ndnp/xx/batch_xx_test_ver01/data/sn1/0001A/1890050301/0011.jp2";
    let job = queue_job(stage, url).unwrap();
    assert_eq!(
        job.name,
        "storage-services:service:ndnp:xx:batch_xx_test_ver01:data:sn1:0001A:1890050301:0011.jp2"
    );
    assert_eq!(
        job.dest,
        Path::new("/stage/jp2/storage-services/service/ndnp/xx/batch_xx_test_ver01/data/sn1/0001A/1890050301/0011.jp2")
    );
    assert_eq!(staged_path(stage, url).as_deref(), Some(job.dest.as_path()));
    assert_eq!(job.sources, vec![url.to_owned()]);
    assert_eq!(job.size, 128 * 1024 * 1024);
    // The line is one `fetch add --urls-file` reads: these names, no other.
    let line = serde_json::to_value(&job).unwrap();
    let mut names: Vec<&str> = line
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    names.sort_unstable();
    assert_eq!(names, ["dest", "name", "size", "sources"]);
    // No path outside the staging directory, and no name the queue refuses.
    for bad in [
        "https://h/a/../b.jp2",
        "https://h/a/./b.jp2",
        "https://h/a//b.jp2",
        "https://h/a/b.jp2?x=1",
        "https://h/a/b.jp2#x",
        "https://h/a\\b.jp2",
        "https://h/a:b.jp2",
        "https://h/a%2Fb.jp2",
        "https://h/.a/b.jp2",
        "https://h/",
        "https://h",
        "no-scheme/a.jp2",
    ] {
        assert_eq!(queue_job(stage, bad), None, "{bad}");
    }
}

/// One issue whose JP2 only LoC has, a manifest for its page, and the
/// options of a run that hands such JP2s to the fetch queue.
async fn queue_fixture(dir: &Path) -> (StandIn, ManifestRow, Options, PathBuf) {
    let s = StandIn::start().await;
    s.add_issue(
        BATCH,
        "sn1",
        "0001A",
        "1890050301",
        &[Page {
            seq: 1,
            frame: "0011",
            jp2: b"jp2 one",
        }],
    );
    let row = batch_row("sn1", "1890-05-03", 1);
    let stage = dir.join("stage");
    let opts = Options {
        manifest: write_manifest(dir, vec![row.clone()]),
        out: dir.join("scans"),
        concurrency: 1,
        // One failure would stop it, if queueing were a failure.
        max_failures_in_a_row: 1,
        stop_min_titles: 1,
        queue: Some(QueueHandoff {
            stage: stage.clone(),
            jobs: dir.join("queue-jobs.jsonl"),
        }),
        ..Options::default()
    };
    let staged = stage.join(format!(
        "{}data/sn1/0001A/1890050301/0011.jp2",
        BATCH.trim_start_matches('/')
    ));
    (s, row, opts, staged)
}

fn queue_jobs(opts: &Options) -> Vec<QueueJob> {
    std::fs::read_to_string(&opts.queue.as_ref().unwrap().jobs)
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

#[tokio::test]
async fn a_jp2_only_loc_has_goes_to_the_fetch_queue_and_a_later_run_takes_the_staged_file() {
    let dir = tempfile::tempdir().unwrap();
    let (s, row, opts, staged) = queue_fixture(dir.path()).await;
    let out = opts.out.clone();
    let cache = dir.path().join("batches");
    let (_tx, rx) = watch::channel(false);
    let st = run(opts.clone(), batch_loc(&s, &cache), rx.clone())
        .await
        .unwrap();
    assert_eq!(st.state, "done");
    assert_eq!(
        (
            st.finished,
            st.fetched,
            st.queued_for_fetch,
            st.deferred_needs_loc,
            st.failed_transient,
            st.failed_permanent,
            st.issues_cooling
        ),
        (1, 0, 1, 0, 0, 0, 0)
    );
    // LoC was asked where the page is, and not for its JP2.
    assert_eq!(s.hits(".jp2"), 0);
    // A run before the file arrives, and before the jobs file is rotated,
    // writes no second line: `fetch add` refuses a name listed twice.
    let st = run(opts.clone(), batch_loc(&s, &cache), rx.clone())
        .await
        .unwrap();
    assert_eq!((st.fetched, st.queued_for_fetch), (0, 1));
    assert_eq!(s.hits(".jp2"), 0);
    let text = std::fs::read_to_string(&opts.queue.as_ref().unwrap().jobs).unwrap();
    let defaults = crate::fetcher::command::Defaults {
        dest_dir: None,
        max_bytes: None,
        priority: 0,
        requested_by: "a test".into(),
        batch: None,
        max_attempts: 1,
    };
    let parsed = crate::fetcher::command::parse_jobs(&text, &defaults).unwrap();
    assert_eq!(parsed.len(), 1);
    assert_eq!(parsed[0].job.dest, staged);
    assert_eq!(parsed[0].job.sha256, None);
    assert_eq!(there(&out, &row, ImageSize::Full).await, None);
    let jobs = queue_jobs(&opts);
    assert_eq!(jobs.len(), 1, "{jobs:?}");
    assert_eq!(jobs[0].dest, staged);
    assert_eq!(
        jobs[0].sources,
        vec![format!(
            "{}{BATCH}data/sn1/0001A/1890050301/0011.jp2",
            s.root
        )]
    );
    assert_eq!(serde_json::to_value(&st).unwrap()["queued_for_fetch"], 1);

    // The queue's fetcher puts the file where the job says.
    std::fs::create_dir_all(staged.parent().unwrap()).unwrap();
    std::fs::write(&staged, b"jp2 one").unwrap();
    let st = run(opts.clone(), batch_loc(&s, &cache), rx).await.unwrap();
    assert_eq!(
        (
            st.fetched,
            st.fetched_mirror,
            st.fetched_queue,
            st.queued_for_fetch
        ),
        (1, 1, 1, 0)
    );
    assert_eq!(s.hits(".jp2"), 0);
    assert!(there(&out, &row, ImageSize::Full).await.is_some());
    assert!(
        !staged.exists(),
        "the staged copy is removed once the scan is written"
    );
    let sources = std::fs::read_to_string(out.join("sources-full.jsonl")).unwrap();
    assert!(sources.contains("\"queue\""), "{sources}");
    // No second job for a page that is done.
    assert_eq!(queue_jobs(&opts).len(), 1);
}

#[tokio::test]
async fn a_staged_jp2_that_is_not_the_bags_is_left_and_not_asked_for_again() {
    let dir = tempfile::tempdir().unwrap();
    let (s, row, opts, staged) = queue_fixture(dir.path()).await;
    std::fs::create_dir_all(staged.parent().unwrap()).unwrap();
    std::fs::write(&staged, b"something else").unwrap();
    let (_tx, rx) = watch::channel(false);
    let st = run(opts.clone(), batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap();
    assert_eq!(
        (
            st.finished,
            st.fetched,
            st.queued_for_fetch,
            st.deferred_needs_loc,
            st.failed_transient,
            st.failed_permanent
        ),
        (1, 0, 0, 1, 0, 0)
    );
    assert_eq!(s.hits(".jp2"), 0);
    assert_eq!(there(&opts.out, &row, ImageSize::Full).await, None);
    assert_eq!(std::fs::read(&staged).unwrap(), b"something else");
    assert!(queue_jobs(&opts).is_empty());
}

/// The relocated batch with the hand-off on, `concurrency` pages at once.
async fn relocated_batch_with_the_queue(
    concurrency: usize,
    no_loc: bool,
) -> (tempfile::TempDir, StandIn, Options, Status) {
    // As the relocated batch above, with the bucket's JP2s not the bag's.
    const ELSEWHERE: &str = "/storage-services/service/ndnp/yy/batch_xx_test_ver01/";
    const REDIRECT: &str = "/data/batches/xx_test_ver01/manifest-md5.txt";
    let dir = tempfile::tempdir().unwrap();
    let (s, b) = (StandIn::start().await, StandIn::start().await);
    two_pages(&s, ELSEWHERE);
    s.redirect(REDIRECT, &format!("{ELSEWHERE}manifest-md5.txt"));
    in_bucket(&b);
    for f in ["0010.jp2", "0011.jp2"] {
        b.put(
            &format!("{IN_BUCKET}data/sn1/0001A/1890050301/{f}"),
            b"cut short".to_vec(),
        );
    }
    let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
    let mdir = dir.path().join("queue-quality-1");
    std::fs::create_dir_all(&mdir).unwrap();
    let opts = Options {
        manifest: write_manifest(&mdir, rows),
        no_loc_prefixes: if no_loc {
            vec!["queue-quality-".into()]
        } else {
            Vec::new()
        },
        out: dir.path().join("scans"),
        concurrency,
        queue: Some(QueueHandoff {
            stage: dir.path().join("stage"),
            jobs: dir.path().join("queue-jobs.jsonl"),
        }),
        ..Options::default()
    };
    let (_tx, rx) = watch::channel(false);
    let cache = dir.path().join("batches");
    let st = run(opts.clone(), bucket_loc(&s, &b, &cache), rx)
        .await
        .unwrap();
    (dir, s, opts, st)
}

#[tokio::test]
async fn a_batch_placed_by_a_guess_is_not_queued_until_loc_settles_where_it_is() {
    const ELSEWHERE: &str = "/storage-services/service/ndnp/yy/batch_xx_test_ver01/";
    let (_dir, s, opts, st) = relocated_batch_with_the_queue(1, false).await;
    // The first page went to LoC under the guess, which found the batch;
    // the second was queued where the batch is.
    assert_eq!((st.fetched, st.queued_for_fetch), (1, 1));
    let jobs = queue_jobs(&opts);
    assert_eq!(jobs.len(), 1, "{jobs:?}");
    assert!(
        jobs[0].sources[0].starts_with(&format!("{}{ELSEWHERE}", s.root)),
        "{jobs:?}"
    );
}

#[tokio::test]
async fn a_job_written_while_another_page_moves_the_batch_has_the_url_loc_gave() {
    // Two pages at once: whichever is queued, and whenever the other finds
    // the batch, no job names the place the batch's name guessed.
    const ELSEWHERE: &str = "/storage-services/service/ndnp/yy/batch_xx_test_ver01/";
    for _ in 0..5 {
        let (_dir, s, opts, st) = relocated_batch_with_the_queue(2, false).await;
        assert_eq!(st.fetched + st.queued_for_fetch, 2, "{st:?}");
        for job in queue_jobs(&opts) {
            assert!(
                job.sources[0].starts_with(&format!("{}{ELSEWHERE}", s.root)),
                "{job:?}"
            );
        }
    }
}

#[tokio::test]
async fn a_no_loc_manifest_whose_batch_is_placed_by_a_guess_is_deferred_and_not_queued() {
    // The no-LoC rule keeps LoC from settling where the batch is, and a job
    // can't be written for a guess: each page is deferred, on every run (#2336).
    let (_dir, s, opts, st) = relocated_batch_with_the_queue(1, true).await;
    assert!(st.no_loc);
    assert_eq!(
        (st.fetched, st.queued_for_fetch, st.deferred_needs_loc),
        (0, 0, 2),
        "{st:?}"
    );
    assert_eq!(s.hits(".jp2"), 0);
    assert!(queue_jobs(&opts).is_empty());
}

#[tokio::test]
async fn a_jobs_file_the_queue_would_refuse_stops_the_run() {
    let dir = tempfile::tempdir().unwrap();
    let (s, _row, opts, _staged) = queue_fixture(dir.path()).await;
    let jobs = &opts.queue.as_ref().unwrap().jobs;
    // A line cut short, as a crash in the middle of a write leaves it.
    std::fs::write(jobs, "{\"sources\":[\"https://loc.example/a").unwrap();
    let (_tx, rx) = watch::channel(false);
    let err = run(opts.clone(), batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap_err();
    assert!(
        format!("{err:#}").contains("would refuse the jobs file"),
        "{err:#}"
    );
    assert_eq!(s.hits(".jp2"), 0);
    assert_eq!(
        std::fs::read_to_string(jobs).unwrap(),
        "{\"sources\":[\"https://loc.example/a"
    );
}

#[tokio::test]
async fn a_staging_directory_the_queue_would_refuse_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let (s, _row, mut opts, _staged) = queue_fixture(dir.path()).await;
    opts.queue.as_mut().unwrap().stage = dir.path().join("scans/../stage");
    let (_tx, rx) = watch::channel(false);
    let err = run(opts.clone(), batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("would refuse"), "{err:#}");
    assert!(!opts.queue.as_ref().unwrap().jobs.exists());
}

#[tokio::test]
async fn a_relative_staging_directory_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let (s, _row, mut opts, _staged) = queue_fixture(dir.path()).await;
    opts.queue.as_mut().unwrap().stage = PathBuf::from("stage");
    let (_tx, rx) = watch::channel(false);
    let err = run(opts, batch_loc(&s, &dir.path().join("batches")), rx)
        .await
        .unwrap_err();
    assert!(
        format!("{err:#}").contains("not an absolute path"),
        "{err:#}"
    );
}

/// A no-LoC run while the host budget is slowed (#2350), full size: the
/// bucket's pages are fetched, and a page whose batch manifest the bucket
/// lacks is deferred with nothing sent to any LoC server, not sent at the
/// slow rate.
#[tokio::test]
async fn a_no_loc_run_while_slowed_takes_the_bucket_and_asks_loc_nothing() {
    for bucket_has_it in [true, false] {
        let dir = tempfile::tempdir().unwrap();
        let (s, b) = (StandIn::start().await, StandIn::start().await);
        two_pages(&s, BATCH);
        if bucket_has_it {
            in_bucket(&b);
        }
        let pacer = dir.path().join("pacer.json");
        crate::loc::global::GlobalPacer::new(pacer.clone()).slow_down("HTTP 503 (challenge page)");
        let loc = Arc::new(
            LocClient::new(LocConfig {
                global_pacer: Some(pacer),
                bucket: Some(bucket::BucketConfig {
                    root: format!("{}/", b.root),
                    gap: Duration::from_millis(10),
                    ..bucket::BucketConfig::default()
                }),
                ..batch_cfg(&s, &dir.path().join("batches"))
            })
            .unwrap(),
        );
        let qdir = dir.path().join("queue-ocr-bucket-20261206");
        std::fs::create_dir_all(&qdir).unwrap();
        let rows: Vec<ManifestRow> = (1..=2).map(|q| batch_row("sn1", "1890-05-03", q)).collect();
        let opts = Options {
            manifest: write_manifest(&qdir, rows),
            out: dir.path().join("scans"),
            concurrency: 1,
            no_loc_prefixes: vec!["queue-ocr-bucket-".into()],
            ..Options::default()
        };
        let (_tx, rx) = watch::channel(false);
        let st = tokio::time::timeout(Duration::from_secs(60), run(opts, loc, rx))
            .await
            .expect("nothing waited on the slowed pacer")
            .expect("a no-LoC manifest starts while slowed");
        let want = if bucket_has_it { (2, 2, 0) } else { (2, 0, 2) };
        assert_eq!(
            (st.finished, st.fetched_bucket, st.deferred_needs_loc),
            want,
            "bucket has it: {bucket_has_it}"
        );
        assert_eq!(st.failed_transient + st.failed_permanent, 0);
        assert_eq!(s.hits(""), 0, "no LoC server was asked anything");
    }
}
