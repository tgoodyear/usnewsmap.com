use chrono::{NaiveDate, Utc};
use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};
use usnm_boinc::{ExportOptions, Stage};
use usnm_core::ids::PageKey;
use usnm_ocr_contract::{
    boinc::{self, Job, ResultManifest},
    prefetch::{self, ManifestRow},
};
use usnm_ocr_local::{ledger, sync};
use usnm_ocr_worker::{
    loc::{ImageSize, ScanFormat},
    prefetch::{scan_path, sidecar_path, Sidecar},
    testimg,
};
use usnm_overlay::curated::{CuratedRow, PartWriter};
use usnm_state::{
    docs::MemoryDocs,
    state::{Curated, RunBatch, State},
};
use usnm_store::{queue::LocalQueue, ObjectStore};
const IMAGE: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const ALTO: &str = r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><sourceImageInformation><fileName>page</fileName></sourceImageInformation></Description><Layout><Page WIDTH="1000" HEIGHT="1000"><PrintSpace><TextBlock><TextLine><String CONTENT="HELLO"/></TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;
#[cfg(unix)]
#[path = "support/host_trust_followups.rs"]
mod host_trust_followups;
#[path = "support/job_set.rs"]
mod job_set;
struct Fixture {
    tmp: tempfile::TempDir,
    state: State,
    stores: sync::Stores,
    options: ExportOptions,
}
fn store(root: &Path, name: &str) -> Arc<dyn ObjectStore> {
    usnm_store::open(root.join(name).to_str().unwrap()).unwrap()
}
impl Fixture {
    async fn new(language: &str) -> Self {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        let key = PageKey::new(
            "sn00000001",
            NaiveDate::from_ymd_opt(1900, 1, 1).unwrap(),
            1,
            1,
        )
        .unwrap();
        let row = ManifestRow::new(
            &key,
            "test_pilot",
            1,
            Some(language.into()),
            "detected",
            0.5,
        );
        let scan = testimg::text_image("HELLO WORLD");
        let path = scan_path(&root.join("scans"), &row, ImageSize::Full, ScanFormat::Jpeg);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, &scan).unwrap();
        let side = Sidecar {
            doc_id: key.doc_id(),
            batch: "test_pilot".into(),
            batch_version: 1,
            loc_url:
                "https://tile.loc.gov/image-services/iiif/service:ndnp:test/full/full/0/default.jpg"
                    .into(),
            iiif_base: "https://tile.loc.gov/image-services/iiif/service:ndnp:test".into(),
            resolution: "full".into(),
            fetched_at: Utc::now(),
            bytes: scan.len() as u64,
            sha256: boinc::sha256(&scan),
            download_ms: 1,
            user_agent: "synthetic".into(),
            format: "jpeg".into(),
            md5: None,
        };
        std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
        std::fs::write(
            root.join("manifest.parquet"),
            prefetch::encode(&[row]).unwrap(),
        )
        .unwrap();
        std::fs::write(root.join("pages.txt"), key.to_string()).unwrap();
        let curated = store(root, "curated");
        let reference = store(root, "reference");
        let mut writer = PartWriter::new();
        writer
            .push(CuratedRow::from_ocr(
                key,
                "Old text",
                "test_pilot",
                1,
                "loc",
                Utc::now(),
            ))
            .unwrap();
        curated
            .put_new(
                "pages/test_pilot_ver01/part-0.parquet",
                writer.finish_part().unwrap().unwrap(),
                "x",
            )
            .await
            .unwrap();
        let batch = RunBatch {
            batch: "test_pilot".into(),
            curated: Curated {
                version: 1,
                parts: vec!["pages/test_pilot_ver01/part-0.parquet".into()],
                counts: String::new(),
                pages: 1,
                ok_pages: 1,
                lccns: vec!["sn00000001".into()],
                source_sha256: String::new(),
                first: String::new(),
                last: String::new(),
            },
        };
        reference
            .put_new(
                "v1/batches.json",
                serde_json::to_vec(&[batch]).unwrap(),
                "x",
            )
            .await
            .unwrap();
        reference
            .put_new(
                "v1/titles.json",
                serde_json::to_vec(
                    &serde_json::json!([{"lccn":"sn00000001","languages":[language]}]),
                )
                .unwrap(),
                "x",
            )
            .await
            .unwrap();
        let state = State::new(Arc::new(MemoryDocs::default()));
        state.set_current_version("v1").await.unwrap();
        let stores = sync::Stores {
            curated,
            reference,
            out: store(root, "out"),
            quarantine: store(root, "quarantine"),
            requests: None,
            queue: Arc::new(LocalQueue::new(root.join("queue"))),
            handoff: None,
        };
        let options = ExportOptions {
            manifest: root.join("manifest.parquet"),
            pages: root.join("pages.txt"),
            batch: "test_pilot".into(),
            scans: root.join("scans"),
            root: root.join("dispatch"),
            plan: "pilot-test".into(),
            image: IMAGE.into(),
            timeout_secs: 600,
            claims: None,
            deadline_retries: vec![],
            page_batches: None,
            line_read: None,
            loc_alto: None,
            line_boxes: None,
            line_words: false,
            column_cut: false,
            reread_pages: None,
            no_page_copy: false,
        };
        Self {
            tmp,
            state,
            stores,
            options,
        }
    }
    // Selected pages have cached scans; unrelated manifest rows deliberately
    // have neither caches nor a supported language.
    fn cohort(&self, selected: u16, unrelated: u16) {
        let base = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&self.options.manifest).unwrap(),
        ))
        .unwrap()
        .remove(0);
        let source = scan_path(
            &self.options.scans,
            &base,
            ImageSize::Full,
            ScanFormat::Jpeg,
        );
        let scan = std::fs::read(&source).unwrap();
        let side: Sidecar =
            serde_json::from_slice(&std::fs::read(sidecar_path(&source)).unwrap()).unwrap();
        let mut rows = Vec::new();
        let mut pages = Vec::new();
        for seq in 1..=selected + unrelated {
            let key = PageKey::new(&base.lccn, base.date, base.edition, seq).unwrap();
            let row = ManifestRow::new(
                &key,
                &base.batch,
                base.batch_version,
                Some(if seq <= selected { "eng" } else { "jpn" }.into()),
                "detected",
                0.5,
            );
            if seq <= selected {
                let path = scan_path(&self.options.scans, &row, ImageSize::Full, ScanFormat::Jpeg);
                std::fs::write(&path, &scan).unwrap();
                let mut side = side.clone();
                side.doc_id = key.doc_id();
                std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
                pages.push(key.to_string());
            }
            rows.push(row);
        }
        std::fs::write(&self.options.manifest, prefetch::encode(&rows).unwrap()).unwrap();
        std::fs::write(&self.options.pages, pages.join("\n")).unwrap();
    }
    async fn export(&self) -> String {
        usnm_boinc::export(
            &self.options,
            &self.state,
            self.stores.curated.as_ref(),
            self.stores.reference.as_ref(),
        )
        .await
        .unwrap()
        .remove(0)
    }
    fn result(&self, id: &str) -> (PathBuf, PathBuf, PathBuf) {
        self.result_in(&self.options.root, id)
    }
    fn result_in(&self, root: &Path, id: &str) -> (PathBuf, PathBuf, PathBuf) {
        self.result_with_text(root, id, b"HELLO WORLD")
    }
    fn result_with_text(&self, root: &Path, id: &str, text: &[u8]) -> (PathBuf, PathBuf, PathBuf) {
        let job = usnm_boinc::load(root, id).unwrap().job;
        let result = ResultManifest {
            v: 1,
            job_id: id.into(),
            scan_sha256: job.scan.sha256,
            engine: job.engine,
            text_sha256: boinc::sha256(text),
            alto_sha256: boinc::sha256(ALTO.as_bytes()),
            elapsed_ms: 100,
            completed_at: Utc::now().to_rfc3339(),
        };
        let root = self.tmp.path().join("returned");
        std::fs::create_dir_all(&root).unwrap();
        let manifest = root.join("result.json");
        let txt = root.join("text.txt");
        let alto = root.join("layout.xml");
        std::fs::write(&manifest, serde_json::to_vec(&result).unwrap()).unwrap();
        std::fs::write(&txt, text).unwrap();
        std::fs::write(&alto, ALTO).unwrap();
        (manifest, txt, alto)
    }
    async fn import(&self, id: &str, files: &(PathBuf, PathBuf, PathBuf)) -> anyhow::Result<()> {
        usnm_boinc::import(
            &self.options.root,
            id,
            &files.0,
            &files.1,
            &files.2,
            self.stores.curated.as_ref(),
            self.stores.out.as_ref(),
        )
        .await
    }
}
fn rejection_spool(fx: &Fixture, id: &str, empty: bool) -> (PathBuf, [String; 3]) {
    let files = fx.result(id);
    let spool = fx.tmp.path().join("canonical");
    std::fs::create_dir_all(&spool).unwrap();
    let hashes = std::array::from_fn(|i| {
        let name = ["result.json", "text.txt", "layout.xml"][i];
        let source = [&files.0, &files.1, &files.2][i];
        let mut bytes = std::fs::read(source).unwrap();
        if empty {
            bytes.clear();
        } else if i == 2 {
            bytes.extend_from_slice(b"corrupt");
        }
        std::fs::write(spool.join(format!("usnm_{id}__file_{name}")), &bytes).unwrap();
        boinc::sha256(&bytes)
    });
    (spool, hashes)
}

#[tokio::test]
async fn explicit_rejection_preserves_bad_outputs_and_native_reservations() {
    for empty in [false, true] {
        let fx = Fixture::new("eng").await;
        let id = fx.export().await;
        let mut record = usnm_boinc::load(&fx.options.root, &id).unwrap();
        record.stage = Stage::Submitted;
        usnm_boinc::save(&fx.options.root, &record).unwrap();
        let before = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
        let (spool, hashes) = rejection_spool(&fx, &id, empty);
        for _ in 0..2 {
            usnm_boinc::reject::reject(
                &fx.options.root,
                &spool,
                &id,
                hashes.each_ref().map(String::as_str),
            )
            .unwrap();
        }
        let rejected = usnm_boinc::load(&fx.options.root, &id).unwrap();
        assert_eq!(rejected.stage, Stage::Failed);
        let quarantine = fx
            .options
            .root
            .join("quarantine")
            .join(&id)
            .join("rejected");
        assert!(quarantine.join("receipt.json").exists());
        for (i, name) in ["result.json", "text.txt", "layout.xml"].iter().enumerate() {
            assert_eq!(
                boinc::sha256(&std::fs::read(quarantine.join(name)).unwrap()),
                hashes[i]
            );
        }
        let after = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
        let doc = record.job.message.key().unwrap().doc_id();
        assert_eq!(before.outstanding(&doc), after.outstanding(&doc));
        assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
        assert!(fx.stores.out.list("alto").await.unwrap().is_empty());
        std::fs::write(quarantine.join("text.txt"), "changed").unwrap();
        assert!(usnm_boinc::reject::reject(
            &fx.options.root,
            &spool,
            &id,
            hashes.each_ref().map(String::as_str),
        )
        .is_err());
    }
}

#[tokio::test]
async fn rejection_reconciles_interrupted_quarantine_without_overwriting_evidence() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let mut record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    record.stage = Stage::Submitted;
    usnm_boinc::save(&fx.options.root, &record).unwrap();
    let (spool, hashes) = rejection_spool(&fx, &id, true);
    let quarantine = fx
        .options
        .root
        .join("quarantine")
        .join(&id)
        .join("rejected");
    usnm_boinc::atomic(&quarantine.join("text.txt"), b"conflicting evidence").unwrap();
    assert!(usnm_boinc::reject::reject(
        &fx.options.root,
        &spool,
        &id,
        hashes.each_ref().map(String::as_str),
    )
    .unwrap_err()
    .to_string()
    .contains("partial quarantined bytes conflict"));
    assert_eq!(
        std::fs::read(quarantine.join("text.txt")).unwrap(),
        b"conflicting evidence"
    );
    assert!(!quarantine.join("result.json").exists());
    assert!(!quarantine.join("receipt.json").exists());
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Submitted
    );
    std::fs::write(quarantine.join("text.txt"), b"").unwrap();
    usnm_boinc::reject::reject(
        &fx.options.root,
        &spool,
        &id,
        hashes.each_ref().map(String::as_str),
    )
    .unwrap();
    usnm_boinc::save(&fx.options.root, &record).unwrap();
    usnm_boinc::reject::reject(
        &fx.options.root,
        &spool,
        &id,
        hashes.each_ref().map(String::as_str),
    )
    .unwrap();
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Failed
    );
}

#[tokio::test]
async fn rejection_refuses_valid_changed_missing_or_accepted_outputs() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let mut record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    record.stage = Stage::Submitted;
    usnm_boinc::save(&fx.options.root, &record).unwrap();
    let (spool, mut hashes) = rejection_spool(&fx, &id, false);
    let alto = spool.join(format!("usnm_{id}__file_layout.xml"));
    std::fs::write(&alto, ALTO).unwrap();
    let attempt = || {
        usnm_boinc::reject::reject(
            &fx.options.root,
            &spool,
            &id,
            hashes.each_ref().map(String::as_str),
        )
    };
    assert!(attempt()
        .unwrap_err()
        .to_string()
        .contains("output changed"));
    std::fs::remove_file(&alto).unwrap();
    assert!(attempt().is_err());
    std::fs::write(&alto, ALTO).unwrap();
    hashes[2] = boinc::sha256(ALTO.as_bytes());
    assert!(usnm_boinc::reject::reject(
        &fx.options.root,
        &spool,
        &id,
        hashes.each_ref().map(String::as_str),
    )
    .unwrap_err()
    .to_string()
    .contains("contract is valid"));
    let (spool, hashes) = rejection_spool(&fx, &id, true);
    usnm_boinc::atomic(
        &fx.options
            .root
            .join("jobs")
            .join(&id)
            .join("accepted/result.json"),
        b"accepted",
    )
    .unwrap();
    assert!(usnm_boinc::reject::reject(
        &fx.options.root,
        &spool,
        &id,
        hashes.each_ref().map(String::as_str),
    )
    .unwrap_err()
    .to_string()
    .contains("accepted output"));
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Submitted
    );
    assert!(!fx.options.root.join("quarantine").exists());
}

#[tokio::test]
async fn round_trip_through_native_ocr_sync_and_duplicate_import() {
    let fx = Fixture::new("ger").await;
    let id = fx.export().await;
    assert_eq!(fx.export().await, id); // Stable identity and reservation replay.
    let r = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(r.job.engine.profile, "frak2021");
    let files = fx.result(&id);
    fx.import(&id, &files).await.unwrap();
    fx.import(&id, &files).await.unwrap();
    assert_eq!(fx.stores.out.list("pages").await.unwrap().len(), 1);
    let status = sync::run(
        &fx.state,
        "test-boinc",
        &fx.stores,
        &sync::Options::default(),
    )
    .await
    .unwrap();
    assert_eq!(status.last_run.imported, 1);
    assert!(status.last_run.rejected.is_empty());
    let mut pending = usnm_boinc::load(&fx.options.root, &id).unwrap();
    pending.stage = Stage::Submitted;
    usnm_boinc::save(&fx.options.root, &pending).unwrap(); // Lost local commit, but native import is durable.
    fx.import(&id, &files).await.unwrap(); // No re-publication after sync consumes it.
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .outcomes[&r.job.message.key().unwrap().doc_id()]
            .outcome,
        ledger::IMPORTED
    );
}
#[tokio::test]
async fn a_column_cut_plan_sets_the_cut_on_every_job() {
    let whole = Fixture::new("eng").await;
    let whole_id = whole.export().await;
    assert!(
        !usnm_boinc::load(&whole.options.root, &whole_id)
            .unwrap()
            .job
            .engine
            .column_cut
    );
    let mut fx = Fixture::new("eng").await;
    fx.options.column_cut = true;
    let id = fx.export().await;
    assert_ne!(id, whole_id);
    let r = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert!(r.job.engine.column_cut);
    let request: usnm_ocr_contract::boinc::Job = serde_json::from_slice(
        &std::fs::read(fx.options.root.join("jobs").join(&id).join("request.json")).unwrap(),
    )
    .unwrap();
    assert!(request.engine.column_cut);
    assert_eq!(fx.export().await, id);
    let files = fx.result(&id);
    fx.import(&id, &files).await.unwrap();
}

/// A column-cut plan's pinned re-read list (#2122): a listed page's job carries the list's
/// sha256, its published ALTO the note, and `ocr-sync` stores the marker on the page's row.
/// Re-read pages on a plan without the cut, a sha256 that isn't one, a page that isn't
/// selected or a line that isn't a page key are refused; a page exported without them is
/// not marked; a worker's ALTO that names the note is refused.
#[tokio::test]
async fn a_listed_page_of_a_column_cut_plan_is_marked_through_to_the_stored_row() {
    let mut fx = Fixture::new("eng").await;
    let selected = std::fs::read_to_string(&fx.options.pages).unwrap();
    let page: PageKey = selected.trim().parse().unwrap();
    let rereads = fx.tmp.path().join("reread.txt");
    std::fs::write(&rereads, format!("{page}\n")).unwrap();
    let sha = boinc::sha256(b"the pinned list");
    // Refused: a plan without the cut, a sha256 that isn't one, a page --pages doesn't
    // select, a line that isn't a page key.
    fx.options.reread_pages = Some((rereads.clone(), sha.clone()));
    assert!(export_with(&fx, &fx.options).await.is_err());
    fx.options.column_cut = true;
    fx.options.reread_pages = Some((rereads.clone(), "0".repeat(63)));
    assert!(export_with(&fx, &fx.options).await.is_err());
    let unselected = fx.tmp.path().join("unselected.txt");
    std::fs::write(
        &unselected,
        format!("{page}\nsn00000000/1900-01-01/ed-1/seq-9\n"),
    )
    .unwrap();
    fx.options.reread_pages = Some((unselected, sha.clone()));
    assert!(export_with(&fx, &fx.options).await.is_err());
    let bad = fx.tmp.path().join("bad.txt");
    std::fs::write(&bad, "not a page\n").unwrap();
    fx.options.reread_pages = Some((bad, sha.clone()));
    assert!(export_with(&fx, &fx.options).await.is_err());
    assert!(
        !fx.options.root.join("jobs").exists()
            || std::fs::read_dir(fx.options.root.join("jobs"))
                .unwrap()
                .next()
                .is_none()
    );
    // A cut page exported without re-read pages: not marked.
    let mut unlisted = Fixture::new("eng").await;
    unlisted.options.column_cut = true;
    let unmarked = usnm_boinc::load(&unlisted.options.root, &unlisted.export().await).unwrap();
    assert!(unmarked.job.engine.column_cut);
    assert_eq!(unmarked.reread, None);
    // The listed page: marked, and a resumed export keeps the record.
    fx.options.reread_pages = Some((rereads, sha.clone()));
    let id = fx.export().await;
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert!(record.job.engine.column_cut);
    assert_eq!(record.reread.as_deref(), Some(sha.as_str()));
    assert_eq!(fx.export().await, id);
    let alto = usnm_boinc::published_alto(&record, ALTO.as_bytes()).unwrap();
    assert_eq!(
        usnm_ocr_local::pages::column_cut_reread(alto.as_bytes()).as_deref(),
        Some(sha.as_str())
    );
    // A worker's ALTO that names the note is refused, marked job or not.
    let forged = ALTO.replace(
        "<fileName>page</fileName>",
        &format!(
            "<fileName>page</fileName><fileIdentifier fileIdentifierLocation=\"{}\">{sha}</fileIdentifier>",
            usnm_ocr_local::pages::COLUMN_CUT_REREAD_NOTE
        ),
    );
    for r in [&record, &unmarked] {
        assert!(usnm_boinc::published_alto(r, forged.as_bytes()).is_err());
    }
    let files = fx.result(&id);
    fx.import(&id, &files).await.unwrap();
    let status = sync::run(
        &fx.state,
        "test-boinc",
        &fx.stores,
        &sync::Options::default(),
    )
    .await
    .unwrap();
    assert_eq!(status.last_run.imported, 1);
    let parts = fx
        .stores
        .curated
        .list(&format!("ocr-local/pages/{}", page.lccn))
        .await
        .unwrap();
    assert_eq!(parts.len(), 1);
    let rows = usnm_ocr_local::pages::read_scores(bytes::Bytes::from(
        fx.stores.curated.get(&parts[0]).await.unwrap().unwrap(),
    ))
    .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].doc_id, page.doc_id());
    assert_eq!(rows[0].column_cut_reread.as_deref(), Some(sha.as_str()));
}

async fn export_with(fx: &Fixture, options: &ExportOptions) -> anyhow::Result<Vec<String>> {
    usnm_boinc::export(
        options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
}

/// The text `import` published for the job, from its `ocr-out` part.
async fn imported_text(fx: &Fixture) -> String {
    let parts = fx.stores.out.list("pages").await.unwrap();
    assert_eq!(parts.len(), 1);
    let bytes = fx.stores.out.get(&parts[0]).await.unwrap().unwrap();
    let mut rows = usnm_overlay::read_part(bytes::Bytes::from(bytes)).unwrap();
    assert_eq!(rows.len(), 1);
    rows.remove(0).text.unwrap()
}

/// A word broken at a line end with an em dash is rejoined for a German job
/// (frak2021) only; one broken with a `⸗` is rejoined for any job (#1065).
#[tokio::test]
async fn import_rejoins_words_broken_with_a_dash_for_german_jobs_only() {
    let broken = "durch den engen Haus\u{2014}\ngang schritt, wei\u{2E17}\nter ausbaut";
    let german = Fixture::new("ger").await;
    let id = german.export().await;
    let job = usnm_boinc::load(&german.options.root, &id).unwrap().job;
    assert_eq!(job.message.language, "deu");
    assert_eq!(job.engine.profile, "frak2021");
    let files = german.result_with_text(&german.options.root, &id, broken.as_bytes());
    german.import(&id, &files).await.unwrap();
    assert_eq!(
        imported_text(&german).await,
        "durch den engen Hausgang schritt, weiter ausbaut"
    );

    let english = Fixture::new("eng").await;
    let id = english.export().await;
    let job = usnm_boinc::load(&english.options.root, &id).unwrap().job;
    assert_eq!(job.message.language, "eng");
    assert_eq!(job.engine.profile, "eng");
    let files = english.result_with_text(&english.options.root, &id, broken.as_bytes());
    english.import(&id, &files).await.unwrap();
    assert_eq!(
        imported_text(&english).await,
        "durch den engen Haus\u{2014}\ngang schritt, weiter ausbaut"
    );
}
#[tokio::test]
async fn wrong_identity_corrupt_output_and_malformed_alto_never_publish() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    let mut m: ResultManifest = serde_json::from_slice(&std::fs::read(&files.0).unwrap()).unwrap();
    m.job_id = "b".repeat(64);
    std::fs::write(&files.0, serde_json::to_vec(&m).unwrap()).unwrap();
    assert!(fx.import(&id, &files).await.is_err());
    let files = fx.result(&id);
    std::fs::write(&files.1, "Changed text").unwrap();
    assert!(fx.import(&id, &files).await.is_err());
    let files = fx.result(&id);
    let invalid = b"<!DOCTYPE alto><alto/>";
    std::fs::write(&files.2, invalid).unwrap();
    let mut m: ResultManifest = serde_json::from_slice(&std::fs::read(&files.0).unwrap()).unwrap();
    m.alto_sha256 = boinc::sha256(invalid);
    std::fs::write(&files.0, serde_json::to_vec(&m).unwrap()).unwrap();
    assert!(fx.import(&id, &files).await.is_err());
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
}
#[tokio::test]
async fn refuses_prior_native_work_and_changed_scan() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let mut other = fx.options.clone();
    other.root = fx.tmp.path().join("other");
    other.plan = "another-plan".into();
    assert!(usnm_boinc::export(
        &other,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    let r = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let mut job: Job = r.job.clone();
    job.scan.sha256 = "b".repeat(64);
    assert!(job.validate().is_err());
    let path = fx.options.root.join("jobs").join(id).join("request.json");
    assert!(path.exists());
}
#[tokio::test]
async fn restart_after_alto_publish_and_lost_journal_commit() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let (alto_path, part_path) = record.paths().unwrap();
    // The ALTO an interrupted import had put: the worker's, with the scan and the origin (#1956).
    let alto = usnm_boinc::published_alto(&record, ALTO.as_bytes()).unwrap();
    fx.stores
        .out
        .put_new(&alto_path, alto.into_bytes(), "x")
        .await
        .unwrap();
    fx.import(&id, &files).await.unwrap();
    let mut record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    record.stage = Stage::Submitted;
    usnm_boinc::save(&fx.options.root, &record).unwrap();
    fx.import(&id, &files).await.unwrap();
    assert_eq!(fx.stores.out.list("pages").await.unwrap(), vec![part_path]);
}
#[tokio::test]
async fn uncertain_submission_is_not_retried_and_requires_reconciliation() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let project = fx.tmp.path().join("project");
    std::fs::create_dir_all(&project).unwrap();
    assert!(usnm_boinc::submit::submit(&fx.options.root, &project, &id)
        .await
        .is_err());
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Submitting
    );
    assert!(usnm_boinc::submit::submit(&fx.options.root, &project, &id)
        .await
        .is_err());
    usnm_boinc::submit::reconcile(&fx.options.root, &id, false).unwrap();
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Reserved
    );
}
#[test]
fn bounded_files_and_mutually_exclusive_bridge_processes() {
    let root = tempfile::tempdir().unwrap();
    let file = root.path().join("large");
    std::fs::write(&file, b"12345").unwrap();
    assert!(usnm_boinc::read(&file, 4).is_err());
    let lock = usnm_boinc::Lock::take(root.path()).unwrap();
    assert!(usnm_boinc::Lock::take(root.path()).is_err());
    drop(lock);
    assert!(usnm_boinc::Lock::take(root.path()).is_ok());
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(&file, root.path().join("link")).unwrap();
        assert!(usnm_boinc::read(&root.path().join("link"), 10).is_err());
    }
}

#[tokio::test]
async fn stock_spool_and_terminal_failure_are_recognized() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }
    // The spool's host id is the fallback; one saved from `--host-id` takes precedence (#1956).
    std::fs::write(
        spool.join(format!("{}__host_id", record.job.workunit())),
        "41\n",
    )
    .unwrap();
    usnm_boinc::set_origin(&fx.options.root, &id, Some(7), None).unwrap();
    usnm_boinc::collect(
        &fx.options.root,
        &spool,
        &id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .unwrap();
    let (alto_name, _) = record.paths().unwrap();
    let alto = String::from_utf8(fx.stores.out.get(&alto_name).await.unwrap().unwrap()).unwrap();
    assert!(alto.contains(">7</fileIdentifier>"), "{alto}");
    assert!(!alto.contains(">41<"), "{alto}");
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    // With none saved, the spool's host id is used and saved before the put.
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let files = fx.result(&id);
    let spool2 = fx.tmp.path().join("spool2");
    std::fs::create_dir_all(&spool2).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool2.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }
    std::fs::write(
        spool2.join(format!("{}__host_id", record.job.workunit())),
        "41\n",
    )
    .unwrap();
    usnm_boinc::collect(
        &fx.options.root,
        &spool2,
        &id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .unwrap();
    let (alto_name, _) = record.paths().unwrap();
    let alto = String::from_utf8(fx.stores.out.get(&alto_name).await.unwrap().unwrap()).unwrap();
    assert!(
        alto.contains(r#"fileIdentifierLocation="usnm_boinc_host">41</"#),
        "{alto}"
    );
    let saved = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .origin
        .unwrap();
    assert_eq!((saved.host, saved.sealed), (Some(41), true));
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    std::fs::write(spool.join(format!("{workunit}_error")), "0x1").unwrap();
    assert!(usnm_boinc::collect(
        &fx.options.root,
        &spool,
        &id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref()
    )
    .await
    .is_err());
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Failed
    );
    assert!(usnm_boinc::submit::reconcile(&fx.options.root, &id, false).is_err());
    usnm_boinc::submit::reconcile(&fx.options.root, &id, true).unwrap();
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Submitted
    );
}

#[tokio::test]
async fn terminal_marker_corruption_is_preserved_and_read_errors_are_reported() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    let marker = spool.join(format!("{workunit}_error"));
    std::fs::create_dir(&marker).unwrap();
    let error = usnm_boinc::collect(
        &fx.options.root,
        &spool,
        &id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .unwrap_err();
    assert!(error
        .to_string()
        .contains("reading BOINC terminal error marker"));
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Reserved
    );
    std::fs::remove_dir(&marker).unwrap();
    std::fs::write(&marker, b"0x2\nbroken").unwrap();
    assert!(usnm_boinc::collect(
        &fx.options.root,
        &spool,
        &id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .is_err());
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(record.stage, Stage::Failed);
    assert!(record.error.unwrap().contains("error mask unknown"));
}

/// The command gives a page that failed for good a status of its own, after the record is
/// saved as failed, and keeps status 1 for every other error (#2518). The hand-off job's batch
/// collect counts only that status as handled.
#[tokio::test]
async fn the_collect_command_exits_10_for_a_recorded_terminal_failure_and_1_otherwise() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    std::fs::write(spool.join(format!("{workunit}_no_output_files")), "").unwrap();
    let collect = |job: &str| {
        std::process::Command::new(env!("CARGO_BIN_EXE_usnm-boinc"))
            .arg("collect")
            .arg("--root")
            .arg(&fx.options.root)
            .arg("--spool")
            .arg(&spool)
            .args(["--job", job])
            .arg("--curated-url")
            .arg(fx.tmp.path().join("curated"))
            .arg("--out-url")
            .arg(fx.tmp.path().join("out"))
            .output()
            .unwrap()
    };
    assert_eq!(usnm_boinc::TERMINAL_RECORDED_EXIT, 10);
    // Twice: the second run finds the record already failed and ends the same way.
    for _ in 0..2 {
        let output = collect(&id);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(10), "{stderr}");
        assert!(stderr.contains("BOINC terminal failure"), "{stderr}");
        let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
        assert_eq!(record.stage, Stage::Failed);
    }
    // Any other error, here a job with no record, is still status 1.
    let output = collect("no-such-job");
    assert_eq!(
        output.status.code(),
        Some(1),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

/// A group of jobs in one process (`collect --jobs`): each job is collected as it is alone, in
/// its own dispatch root and with its own status, and the ledger is listed once for all of them
/// where a process per job listed it every time. A job that fails doesn't stop the rest. The
/// jobs run on threads of their own: the first two publish together, each waiting in its first
/// put, with the thread held, for the other's.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_group_of_jobs_is_collected_with_one_ledger_and_a_status_for_each() {
    use usnm_boinc::collect_group::{collect_group, GroupJob};
    let fx = Fixture::new("eng").await;
    fx.cohort(3, 0);
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(ids.len(), 3);
    // As the hand-off job lays a group out: a directory for each job, holding its dispatch
    // root (only that job's journal), its spool and its status.
    let group = fx.tmp.path().join("group");
    let mut jobs = Vec::new();
    let mut lines = Vec::new();
    for (n, id) in ids
        .iter()
        .map(String::as_str)
        .chain(["no-such-job"])
        .enumerate()
    {
        let dir = group.join(n.to_string());
        let (root, spool) = (dir.join("dispatch"), dir.join("spool"));
        std::fs::create_dir_all(root.join("jobs")).unwrap();
        std::fs::create_dir_all(&spool).unwrap();
        if n < 3 {
            let journal = root.join("jobs").join(id);
            std::fs::create_dir_all(&journal).unwrap();
            std::fs::copy(
                fx.options.root.join("jobs").join(id).join("record.json"),
                journal.join("record.json"),
            )
            .unwrap();
            let workunit = usnm_boinc::load(&root, id).unwrap().job.workunit();
            if n < 2 {
                let files = fx.result_in(&root, id);
                for (source, logical) in [
                    (&files.0, "result.json"),
                    (&files.1, "text.txt"),
                    (&files.2, "layout.xml"),
                ] {
                    std::fs::copy(source, spool.join(format!("{workunit}__file_{logical}")))
                        .unwrap();
                }
            } else {
                std::fs::write(spool.join(format!("{workunit}_no_output_files")), "").unwrap();
            }
        }
        lines.push(format!(
            r#"{{"job":"{id}","root":"{n}/dispatch","spool":"{n}/spool","status":"{n}/collect.status"}}"#
        ));
        jobs.push(GroupJob {
            job: id.into(),
            root,
            spool,
            trust: None,
            host_id: None,
            host_os_name: None,
            host_p_vendor: None,
            status: Some(dir.join("collect.status")),
        });
    }
    let status_of =
        |n: usize| std::fs::read_to_string(group.join(n.to_string()).join("collect.status")).ok();
    let curated = Arc::new(ObservedStore::new(fx.stores.curated.clone()));
    let out = Arc::new(MeetingStore::new(fx.stores.out.clone(), 2));
    // A status left by an earlier run of the same group is not this run's: it is removed
    // before any job starts, so a process that died would leave none.
    std::fs::write(group.join("3").join("collect.status"), "0").unwrap();
    let statuses = collect_group(&jobs, 2, curated.clone(), out.clone())
        .await
        .unwrap();
    assert_eq!(statuses, [0, 0, 10, 1]);
    assert!(
        out.met(),
        "the two publishing jobs did not run at the same time"
    );
    for (n, status) in ["0", "0", "10", "1"].into_iter().enumerate() {
        assert_eq!(status_of(n).as_deref(), Some(status), "job {n}");
    }
    // The two published jobs each looked their page up. The first loaded the ledger and listed
    // again to see that nothing was written while it read. The second listed once more, or, if
    // it began during the load, shared that second listing. No ledger file was read twice.
    let listings = curated.count("list:ocr-local/queued");
    assert!((2..=3).contains(&listings), "{listings} listings");
    assert_eq!(curated.count("list:ocr-local/outcomes"), listings);
    let read = curated.gets("ocr-local/queued/");
    assert!(!read.is_empty());
    assert_eq!(
        read.iter().collect::<std::collections::HashSet<_>>().len(),
        read.len(),
        "{read:?}"
    );
    assert_eq!(fx.stores.out.list("pages").await.unwrap().len(), 2);
    for (n, stage) in [Stage::Published, Stage::Published, Stage::Failed]
        .into_iter()
        .enumerate()
    {
        assert_eq!(
            usnm_boinc::load(&jobs[n].root, &ids[n]).unwrap().stage,
            stage
        );
    }
    // The command: the file's relative paths are taken from its own directory, each job's
    // status goes to its file, and the process fails only for a job that ends with neither 0
    // nor 10. A second collect of the same jobs ends each the same way.
    let run = |jobs: &[String], extra: &[&str]| {
        for n in 0..4 {
            let _ = std::fs::remove_file(group.join(n.to_string()).join("collect.status"));
        }
        let file = group.join("jobs.jsonl");
        std::fs::write(&file, jobs.join("\n") + "\n").unwrap();
        std::process::Command::new(env!("CARGO_BIN_EXE_usnm-boinc"))
            .arg("collect")
            .arg("--jobs")
            .arg(&file)
            .args(["--parallel", "2"])
            .arg("--curated-url")
            .arg(fx.tmp.path().join("curated"))
            .arg("--out-url")
            .arg(fx.tmp.path().join("out"))
            .args(extra)
            .output()
            .unwrap()
    };
    let output = run(&lines[..3], &[]);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(0), "{stderr}");
    assert_eq!(
        [status_of(0), status_of(1), status_of(2), status_of(3)],
        [Some("0".into()), Some("0".into()), Some("10".into()), None]
    );
    // One timing line a job, with the seconds of the ledger, the puts and the whole collect.
    for (id, status) in ids.iter().zip(["0", "0", "10"]) {
        let line = stderr
            .lines()
            .find(|l| l.starts_with(&format!("boinc_collect_timing job={id} status={status} ")))
            .unwrap_or_else(|| panic!("no timing line for {id}: {stderr}"));
        for field in [
            "ledger_secs=",
            "ledger_listed=",
            "ledger_shared=",
            "put_secs=",
            "total_secs=",
        ] {
            assert!(line.contains(field), "{line}");
        }
    }
    let output = run(&lines, &[]);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    // The hand-off job's own count for its whole run is "collect failed for N of M jobs", and
    // the controller looks for exactly one such line in that job's output: this process, one
    // part of it, words its count differently and names no job as "collect failed for <job>".
    assert!(
        stderr.contains("1 of the group's 4 jobs were not collected"),
        "{stderr}"
    );
    assert!(!stderr.contains("collect failed for"), "{stderr}");
    assert_eq!(
        [status_of(0), status_of(1), status_of(2), status_of(3)],
        [
            Some("0".into()),
            Some("0".into()),
            Some("10".into()),
            Some("1".into())
        ]
    );
    // A group is named by its file alone.
    let output = run(&lines[..1], &["--job", &ids[0]]);
    assert_eq!(output.status.code(), Some(2));
    assert_eq!(status_of(0), None);
    // A job named twice is refused before any job starts: no status is written.
    let output = run(&[lines[0].clone(), lines[1].clone(), lines[0].clone()], &[]);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("more than once"), "{stderr}");
    assert_eq!([status_of(0), status_of(1)], [None, None]);
    // A status from an earlier run that the process can't remove stops it before any job.
    std::fs::create_dir(group.join("0").join("collect.status")).unwrap();
    let file = group.join("jobs.jsonl");
    std::fs::write(&file, lines[..2].join("\n") + "\n").unwrap();
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_usnm-boinc"))
        .arg("collect")
        .arg("--jobs")
        .arg(&file)
        .arg("--curated-url")
        .arg(fx.tmp.path().join("curated"))
        .arg("--out-url")
        .arg(fx.tmp.path().join("out"))
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("removing the old status"), "{stderr}");
    assert_eq!(status_of(1), None);
}

/// A page dead-lettered and queued again while a group runs: the group's ledger was loaded
/// before, and the job's reservation is still the latest row in that copy. Each job brings the
/// shared ledger up to date before it reads its page, so the old job is refused as it would be
/// in a process of its own, and the files read for the first job are not read again.
#[tokio::test]
async fn a_page_requeued_after_the_groups_ledger_load_is_not_published_by_the_old_job() {
    use usnm_boinc::collect_group::{collect_job, GroupJob};
    let fx = Fixture::new("eng").await;
    fx.cohort(3, 0);
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    let root = &fx.options.root;
    let jobs: Vec<GroupJob> = ids
        .iter()
        .map(|id| {
            let spool = fx.tmp.path().join("spool").join(id);
            std::fs::create_dir_all(&spool).unwrap();
            let workunit = usnm_boinc::load(root, id).unwrap().job.workunit();
            let files = fx.result(id);
            for (source, logical) in [
                (&files.0, "result.json"),
                (&files.1, "text.txt"),
                (&files.2, "layout.xml"),
            ] {
                std::fs::copy(source, spool.join(format!("{workunit}__file_{logical}"))).unwrap();
            }
            GroupJob {
                job: id.clone(),
                root: root.clone(),
                spool,
                trust: None,
                host_id: None,
                host_os_name: None,
                host_p_vendor: None,
                status: None,
            }
        })
        .collect();
    let curated = ObservedStore::new(fx.stores.curated.clone());
    let out = fx.stores.out.as_ref();
    let ledgers = usnm_boinc::CollectLedger::default();
    // The first job loads the group's ledger.
    collect_job(&jobs[0], &curated, out, &ledgers)
        .await
        .unwrap();
    assert_eq!(out.list("pages").await.unwrap().len(), 1);
    let loaded = curated.gets("ocr-local/");
    assert!(!loaded.is_empty());
    // The second job's page fails on a node and `ocr-requeue` queues it again: the same batch
    // and reason, no retry run, a later time and the next attempt.
    let old = usnm_boinc::load(root, &ids[1]).unwrap().queued().unwrap();
    let now = Utc::now();
    let dead = ledger::Outcome {
        doc_id: old.doc_id.clone(),
        outcome: ledger::DEAD_LETTERED.into(),
        cause: Some("permanent".into()),
        kind: None,
        source: "message-1".into(),
        at: old.queued_at + chrono::Duration::seconds(1),
        run: "drain".into(),
        message_sha256: None,
    };
    ledger::write_outcomes(fx.stores.curated.as_ref(), &[dead], now, "drain")
        .await
        .unwrap();
    let again = ledger::Queued {
        attempt: old.attempt + 1,
        queued_at: old.queued_at + chrono::Duration::seconds(2),
        retry_message_at: Some(old.queued_at + chrono::Duration::seconds(2)),
        ..old.clone()
    };
    ledger::write_queued(fx.stores.curated.as_ref(), &[again], now, "requeue")
        .await
        .unwrap();
    let error = collect_job(&jobs[1], &curated, out, &ledgers)
        .await
        .unwrap_err();
    assert!(
        format!("{error:#}").contains("native reservation is no longer outstanding"),
        "{error:#}"
    );
    assert_eq!(out.list("pages").await.unwrap().len(), 1);
    assert_ne!(
        usnm_boinc::load(root, &ids[1]).unwrap().stage,
        Stage::Published
    );
    // A page nothing happened to is still published, from the same shared ledger.
    collect_job(&jobs[2], &curated, out, &ledgers)
        .await
        .unwrap();
    assert_eq!(out.list("pages").await.unwrap().len(), 2);
    // The two later jobs read the two new files and nothing they had: no file twice.
    let read = curated.gets("ocr-local/");
    assert_eq!(read.len(), loaded.len() + 2, "{read:?}");
    assert_eq!(
        read.iter().collect::<std::collections::HashSet<_>>().len(),
        read.len(),
        "{read:?}"
    );
}

/// An explicit cohort's page that `ocr-readings-import` answered while the job ran: that answer
/// stands, and the job ends without a part instead of failing at every collect.
#[tokio::test]
async fn a_cohort_page_answered_by_a_readings_import_ends_the_job_without_a_part() {
    use usnm_boinc::collect_group::{collect_job, GroupJob};
    let fx = Fixture::new("eng").await;
    fx.cohort(1, 0);
    let curated = fx.stores.curated.as_ref();
    let out = fx.stores.out.as_ref();
    let id = usnm_boinc::export(
        &fx.options,
        &fx.state,
        curated,
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap()
    .remove(0);
    let root = &fx.options.root;
    let record = usnm_boinc::load(root, &id).unwrap();
    let row = record.queued().unwrap();
    let spool = fx.tmp.path().join("spool").join(&id);
    std::fs::create_dir_all(&spool).unwrap();
    let files = fx.result(&id);
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        let name = format!("{}__file_{logical}", record.job.workunit());
        std::fs::copy(source, spool.join(name)).unwrap();
    }
    let imported = ledger::Outcome {
        doc_id: row.doc_id.clone(),
        outcome: ledger::IMPORTED.into(),
        cause: None,
        kind: None,
        source: format!(
            "pages/{}.haiku-readings.20261224T120000000000Z.parquet",
            row.doc_id.rsplit_once("_seq-").unwrap().0
        ),
        at: row.queued_at + chrono::Duration::seconds(1),
        run: "sync".into(),
        message_sha256: None,
    };
    ledger::write_outcomes(curated, &[imported], Utc::now(), "sync")
        .await
        .unwrap();
    let job = GroupJob {
        job: id.clone(),
        root: root.clone(),
        spool,
        trust: None,
        host_id: None,
        host_os_name: None,
        host_p_vendor: None,
        status: None,
    };
    collect_job(&job, curated, out, &usnm_boinc::CollectLedger::default())
        .await
        .unwrap();
    let after = usnm_boinc::load(root, &id).unwrap();
    assert_eq!(after.stage, Stage::Published);
    assert_eq!(
        after.error.as_deref(),
        Some("superseded: another producer imported this page")
    );
    assert!(out.list("pages").await.unwrap().is_empty());
}

/// The failed result the server read (#1869) goes into the record with the first terminal
/// proof. With none, the record has neither field, as before; one that can't be read is left
/// out and the page is marked failed all the same.
#[tokio::test]
async fn a_failed_result_is_saved_with_the_terminal_proof_and_a_bad_one_never_blocks() {
    use usnm_boinc::failed_result::spool_name;
    let spool_of = |fx: &Fixture| {
        let spool = fx.tmp.path().join("spool");
        std::fs::create_dir_all(&spool).unwrap();
        spool
    };
    let fail = |fx: &Fixture, id: &str, spool: &std::path::Path| {
        let (root, id, spool) = (fx.options.root.clone(), id.to_owned(), spool.to_owned());
        let (curated, out) = (fx.stores.curated.clone(), fx.stores.out.clone());
        async move {
            let error = usnm_boinc::collect(&root, &spool, &id, curated.as_ref(), out.as_ref())
                .await
                .unwrap_err();
            assert_eq!(error.to_string(), "BOINC terminal failure");
            // The typed error is what gives the command its own exit status (#2518).
            assert!(error
                .downcast_ref::<usnm_boinc::TerminalRecorded>()
                .is_some());
            let record = usnm_boinc::load(&root, &id).unwrap();
            assert_eq!(record.stage, Stage::Failed);
            record
        }
    };

    // A unit that returned no files: the server's class, and no exit status when none was read.
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let spool = spool_of(&fx);
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    std::fs::write(spool.join(format!("{workunit}_no_output_files")), "").unwrap();
    std::fs::write(
        spool.join(spool_name(&workunit)),
        r#"{"engine_failure":{"class":"no_output"}}"#,
    )
    .unwrap();
    let record = fail(&fx, &id, &spool).await;
    assert_eq!(record.result_exit_status, None);
    assert_eq!(record.engine_failure.unwrap().class, "no_output");
    assert!(record.terminal.unwrap().no_output_files);

    // No failed result (the server's setting is off): the record is what it was before.
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let spool = spool_of(&fx);
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    std::fs::write(spool.join(format!("{workunit}_error")), "0x2\n").unwrap();
    let record = fail(&fx, &id, &spool).await;
    let json = serde_json::to_value(&record).unwrap();
    assert!(json.get("engine_failure").is_none() && json.get("result_exit_status").is_none());

    // One that can't be read: left out, and the reason and proof are the marker's.
    for bad in [
        &b"not json"[..],
        br#"{"exit_status":"1","engine_failure":{"class":"crashed"}}"#,
        &[b' '; usnm_boinc::failed_result::MAX_OBJECT + 1],
    ] {
        let fx = Fixture::new("eng").await;
        let id = fx.export().await;
        let spool = spool_of(&fx);
        let job = usnm_boinc::load(&fx.options.root, &id).unwrap().job;
        let workunit = job.workunit();
        std::fs::write(spool.join(format!("{workunit}_error")), "0x2\n").unwrap();
        std::fs::write(spool.join(spool_name(&workunit)), bad).unwrap();
        let record = fail(&fx, &id, &spool).await;
        assert!(record.engine_failure.is_none() && record.result_exit_status.is_none());
        assert_eq!(
            record.error,
            Some(usnm_boinc::terminal_reason(
                Some(b"0x2\n"),
                job.engine.timeout_secs
            ))
        );
    }
    // The exit status alone is kept when the failure with it is not valid.
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let spool = spool_of(&fx);
    let workunit = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .workunit();
    std::fs::write(spool.join(format!("{workunit}_error")), "0x2\n").unwrap();
    std::fs::write(
        spool.join(spool_name(&workunit)),
        r#"{"exit_status":117,"engine_failure":{"class":"crashed"}}"#,
    )
    .unwrap();
    let record = fail(&fx, &id, &spool).await;
    assert_eq!(record.result_exit_status, Some(117));
    assert!(record.engine_failure.is_none());
}

#[tokio::test]
async fn unpublished_batch_and_japanese_titles_are_not_reserved() {
    let fx = Fixture::new("eng").await;
    std::fs::write(fx.tmp.path().join("reference/v1/batches.json"), b"[]").unwrap();
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .queued
        .is_empty());
    let fx = Fixture::new("eng").await;
    std::fs::write(
        fx.tmp.path().join("reference/v1/titles.json"),
        br#"[{"lccn":"sn00000001","languages":["jpn"]}]"#,
    )
    .unwrap();
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .queued
        .is_empty());
}

#[tokio::test]
async fn changed_cached_scan_and_oversized_return_are_rejected() {
    let fx = Fixture::new("eng").await;
    let rows = prefetch::decode(bytes::Bytes::from(
        std::fs::read(&fx.options.manifest).unwrap(),
    ))
    .unwrap();
    let path = scan_path(
        &fx.options.scans,
        &rows[0],
        ImageSize::Full,
        ScanFormat::Jpeg,
    );
    std::fs::write(path, b"changed cached bytes").unwrap();
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .queued
        .is_empty());
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    std::fs::write(&files.1, vec![b'a'; boinc::MAX_TEXT + 1]).unwrap();
    assert!(fx.import(&id, &files).await.is_err());
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
}

#[derive(Debug)]
struct ObservedStore {
    inner: Arc<dyn ObjectStore>,
    calls: Mutex<Vec<String>>,
    lose_write_response: AtomicBool,
    /// Fail to write `.sent` markers.
    refuse_sent: AtomicBool,
}
impl ObservedStore {
    fn new(inner: Arc<dyn ObjectStore>) -> Self {
        Self {
            inner,
            calls: Mutex::new(Vec::new()),
            lose_write_response: AtomicBool::new(false),
            refuse_sent: AtomicBool::new(false),
        }
    }
    /// The paths under `prefix` that were read, one for each read.
    fn gets(&self, prefix: &str) -> Vec<String> {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .filter_map(|s| s.strip_prefix("get:"))
            .filter(|path| path.starts_with(prefix))
            .map(str::to_owned)
            .collect()
    }
    fn count(&self, call: &str) -> usize {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .filter(|s| *s == call)
            .count()
    }
}
/// A store whose first `meet` writes each block their thread until all `meet` have arrived,
/// for at most ten seconds, and record whether any gave up. Jobs polled in turn on one thread
/// never meet: the first blocks the thread the others need.
#[derive(Debug)]
struct MeetingStore {
    inner: Arc<dyn ObjectStore>,
    meet: usize,
    arrived: Mutex<usize>,
    all_here: std::sync::Condvar,
    /// One of the first `meet` gave up waiting for the others.
    missed: AtomicBool,
}
impl MeetingStore {
    fn new(inner: Arc<dyn ObjectStore>, meet: usize) -> Self {
        Self {
            inner,
            meet,
            arrived: Mutex::new(0),
            all_here: std::sync::Condvar::new(),
            missed: AtomicBool::new(false),
        }
    }
    /// Whether the first `meet` writes all arrived together.
    fn met(&self) -> bool {
        *self.arrived.lock().unwrap() >= self.meet && !self.missed.load(Ordering::SeqCst)
    }
}
#[async_trait::async_trait]
impl ObjectStore for MeetingStore {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        // A task woken by this one (the next job, once this one's ledger load let it go) waits
        // in this thread's own slot, which no other thread takes: let it run first.
        tokio::task::yield_now().await;
        {
            let mut arrived = self.arrived.lock().unwrap();
            *arrived += 1;
            if *arrived <= self.meet {
                let (_arrived, wait) = self
                    .all_here
                    .wait_timeout_while(arrived, std::time::Duration::from_secs(10), |n| {
                        *n < self.meet
                    })
                    .unwrap();
                if wait.timed_out() {
                    self.missed.store(true, Ordering::SeqCst);
                }
                self.all_here.notify_all();
            }
        }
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

#[async_trait::async_trait]
impl ObjectStore for ObservedStore {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.calls.lock().unwrap().push(format!("get:{path}"));
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        content_type: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        self.calls.lock().unwrap().push(format!("put_new:{path}"));
        if path.ends_with(".sent") && self.refuse_sent.load(Ordering::SeqCst) {
            return Err(usnm_store::StoreError::Io("marker not written".into()));
        }
        let written = self.inner.put_new(path, body, content_type).await?;
        if path.starts_with("ocr-local/queued/")
            && written
            && self.lose_write_response.swap(false, Ordering::SeqCst)
        {
            return Err(usnm_store::StoreError::Io(
                "lost reservation response".into(),
            ));
        }
        Ok(written)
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
        self.calls.lock().unwrap().push(format!("list:{prefix}"));
        self.inner.list(prefix).await
    }
}

#[tokio::test]
async fn an_export_of_500_pages_from_one_batch_reserves_them_all() {
    // 29 Nov: an export step takes up to 500 pages; its cohort reservation takes them all.
    let fx = Fixture::new("eng").await;
    fx.cohort(500, 0);
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(ids.len(), 500);
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .queued
            .len(),
        500
    );
    for id in ids {
        assert_eq!(
            usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
            Stage::Reserved
        );
    }
}

#[tokio::test]
async fn an_export_without_page_copies_builds_the_same_jobs_and_still_checks_each_scan() {
    // More pages than are read side by side, each with its own scan.
    let fx = Fixture::new("eng").await;
    fx.cohort(20, 0);
    let options = ExportOptions {
        no_page_copy: true,
        ..fx.options.clone()
    };
    let export = |options: ExportOptions| {
        let fx = &fx;
        async move {
            usnm_boinc::export(
                &options,
                &fx.state,
                fx.stores.curated.as_ref(),
                fx.stores.reference.as_ref(),
            )
            .await
        }
    };
    let rows = prefetch::decode(bytes::Bytes::from(
        std::fs::read(&fx.options.manifest).unwrap(),
    ))
    .unwrap();
    let scan_of =
        |row: &ManifestRow| scan_path(&fx.options.scans, row, ImageSize::Full, ScanFormat::Jpeg);
    for row in &rows {
        let path = scan_of(row);
        let mut scan = std::fs::read(&path).unwrap();
        scan.push(u8::try_from(row.seq).unwrap());
        let mut side: Sidecar =
            serde_json::from_slice(&std::fs::read(sidecar_path(&path)).unwrap()).unwrap();
        side.sha256 = boinc::sha256(&scan);
        side.bytes = scan.len() as u64;
        side.md5 = None;
        std::fs::write(&path, scan).unwrap();
        std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
    }
    // One changed scan, past the first group read together, stops the export.
    let path = scan_of(rows.last().unwrap());
    let scan = std::fs::read(&path).unwrap();
    std::fs::write(&path, b"changed cached bytes").unwrap();
    let refused = export(options.clone()).await.unwrap_err();
    assert!(
        refused.to_string().contains("does not match"),
        "{refused:#}"
    );
    std::fs::write(&path, scan).unwrap();

    let ids = export(options.clone()).await.unwrap();
    assert_eq!(ids.len(), 20);
    for id in &ids {
        let record = usnm_boinc::load(&options.root, id).unwrap();
        assert_eq!(record.stage, Stage::Reserved);
        assert_eq!(&record.job.identity().unwrap(), id);
        // Each job has its own page's scan, whichever thread read it.
        let row = rows
            .iter()
            .find(|row| row.key().unwrap().to_string() == record.job.message.page)
            .unwrap();
        let bytes = std::fs::read(scan_of(row)).unwrap();
        assert_eq!(record.job.scan.sha256, boinc::sha256(&bytes));
        let dir = options.root.join("jobs").join(id);
        assert!(dir.join("request.json").exists());
        assert!(!dir.join("page").exists());
    }
}

#[tokio::test]
async fn cohort_filters_unrelated_pages_and_reads_snapshot_and_ledger_once() {
    let fx = Fixture::new("eng").await;
    fx.cohort(3, 1000);
    let curated = ObservedStore::new(fx.stores.curated.clone());
    let reference = ObservedStore::new(fx.stores.reference.clone());
    let ids = usnm_boinc::export(&fx.options, &fx.state, &curated, &reference)
        .await
        .unwrap();
    assert_eq!(ids.len(), 3);
    assert_eq!(reference.count("get:v1/batches.json"), 1);
    assert_eq!(reference.count("get:v1/titles.json"), 1);
    assert_eq!(reference.count("get:catalog/titles.json"), 0);
    assert_eq!(curated.count("list:ocr-local/queued"), 1);
    assert_eq!(curated.count("list:ocr-local/outcomes"), 1);
    assert_eq!(
        fx.stores
            .curated
            .list("ocr-local/queued")
            .await
            .unwrap()
            .len(),
        1
    );
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .queued
            .len(),
        3
    );
    for id in ids {
        assert_eq!(
            usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
            Stage::Reserved
        );
    }
}

#[tokio::test]
async fn undetected_language_uses_published_title_fallback() {
    for detected in [None, Some("und".into())] {
        let fx = Fixture::new("ger").await;
        let mut rows = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&fx.options.manifest).unwrap(),
        ))
        .unwrap();
        rows[0].lang = detected;
        std::fs::write(&fx.options.manifest, prefetch::encode(&rows).unwrap()).unwrap();
        let id = fx.export().await;
        let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
        assert_eq!(record.job.message.language, "deu");
        assert_eq!(record.job.engine.profile, "frak2021");
        assert_eq!(
            ledger::load(fx.stores.curated.as_ref())
                .await
                .unwrap()
                .queued[&rows[0].doc_id]
                .language,
            "deu"
        );
    }
}

#[tokio::test]
async fn cohort_reservation_replays_lost_response_and_partial_journal_updates() {
    let fx = Fixture::new("eng").await;
    fx.cohort(3, 0);
    let curated = ObservedStore::new(fx.stores.curated.clone());
    curated.lose_write_response.store(true, Ordering::SeqCst);
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        &curated,
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    let prepared = usnm_boinc::records(&fx.options.root).unwrap();
    assert_eq!(prepared.len(), 3);
    assert!(prepared.iter().all(|r| r.stage == Stage::Prepared));
    let mut first = prepared[0].clone();
    first.stage = Stage::Reserved; // Simulate one journal update succeeding before a crash.
    usnm_boinc::save(&fx.options.root, &first).unwrap();
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        &curated,
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(ids.len(), 3);
    assert_eq!(
        fx.stores
            .curated
            .list("ocr-local/queued")
            .await
            .unwrap()
            .len(),
        1
    );
    assert!(usnm_boinc::records(&fx.options.root)
        .unwrap()
        .iter()
        .all(|r| r.stage == Stage::Reserved));
    for old in prepared {
        assert_eq!(
            usnm_boinc::load(&fx.options.root, &old.job.id)
                .unwrap()
                .queued()
                .unwrap(),
            old.queued().unwrap()
        );
    }
}

#[tokio::test]
async fn conflicting_cohort_does_not_reserve_its_fresh_pages_and_unlocks() {
    let fx = Fixture::new("eng").await;
    fx.cohort(2, 0);
    // Only the second page has prior work: the first row of the next cohort
    // is fresh, so a per-page writer would incorrectly reserve it before failing.
    let second = std::fs::read_to_string(&fx.options.pages)
        .unwrap()
        .lines()
        .nth(1)
        .unwrap()
        .to_owned();
    std::fs::write(&fx.options.pages, second).unwrap();
    fx.export().await;
    fx.cohort(3, 0);
    let mut options = fx.options.clone();
    options.root = fx.tmp.path().join("another-dispatch");
    options.plan = "other-plan".into();
    assert!(usnm_boinc::export(
        &options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref()
    )
    .await
    .is_err());
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .queued
            .len(),
        1
    );
    // Returning to the original plan proves the rejected cohort released its lease.
    usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(
        ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .queued
            .len(),
        3
    );
}

#[tokio::test]
async fn snapshot_change_prevents_reservation() {
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let snapshot = usnm_ocr_local::boinc::Snapshot::load(&fx.state, fx.stores.reference.as_ref())
        .await
        .unwrap();
    let row = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .queued()
        .unwrap();
    fx.state.set_current_version("v2").await.unwrap();
    let error = usnm_ocr_local::boinc::reserve(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &[row],
        "test-changed",
    )
    .await
    .unwrap_err();
    assert!(error.to_string().contains("snapshot changed"));
    assert_eq!(
        fx.stores
            .curated
            .list("ocr-local/queued")
            .await
            .unwrap()
            .len(),
        1
    );
}

#[tokio::test]
async fn snapshot_rejects_unsafe_version_before_reading_reference_paths() {
    for version in ["v1/other", "../v1", "", "/v1", "v1?other"] {
        let fx = Fixture::new("eng").await;
        fx.state.set_current_version(version).await.unwrap();
        let reference = ObservedStore::new(fx.stores.reference.clone());
        let error = usnm_boinc::export(
            &fx.options,
            &fx.state,
            fx.stores.curated.as_ref(),
            &reference,
        )
        .await
        .unwrap_err();
        assert!(
            error.to_string().contains("invalid published version"),
            "{error:#}"
        );
        assert!(reference.calls.lock().unwrap().is_empty());
        assert!(ledger::load(fx.stores.curated.as_ref())
            .await
            .unwrap()
            .queued
            .is_empty());
    }
}

#[tokio::test]
async fn unpublished_catalog_title_cannot_route_or_reserve_a_page() {
    let fx = Fixture::new("eng").await;
    fx.stores
        .reference
        .put("v1/titles.json", b"[]".to_vec(), "application/json")
        .await
        .unwrap();
    fx.stores
        .reference
        .put_new(
            "catalog/titles.json",
            br#"[{"lccn":"sn00000001","languages":["eng"]}]"#.to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    let reference = ObservedStore::new(fx.stores.reference.clone());
    let error = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        &reference,
    )
    .await
    .unwrap_err();
    assert!(
        error.to_string().contains("title is not published"),
        "{error:#}"
    );
    assert_eq!(reference.count("get:catalog/titles.json"), 0);
    assert!(ledger::load(fx.stores.curated.as_ref())
        .await
        .unwrap()
        .queued
        .is_empty());

    // The native helper must enforce the same rule independently of export.
    fx.stores
        .reference
        .put(
            "v1/titles.json",
            br#"[{"lccn":"sn00000001","languages":["eng"]}]"#.to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    let id = fx.export().await;
    let row = usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .queued()
        .unwrap();
    fx.stores
        .reference
        .put("v1/titles.json", b"[]".to_vec(), "application/json")
        .await
        .unwrap();
    let snapshot = usnm_ocr_local::boinc::Snapshot::load(&fx.state, &reference)
        .await
        .unwrap();
    let error = usnm_ocr_local::boinc::reserve(
        &fx.state,
        fx.stores.curated.as_ref(),
        &snapshot,
        &[row],
        "unpublished-title",
    )
    .await
    .unwrap_err();
    assert!(
        error.to_string().contains("title is not published"),
        "{error:#}"
    );
    assert_eq!(
        fx.stores
            .curated
            .list("ocr-local/queued")
            .await
            .unwrap()
            .len(),
        1
    );
}

#[cfg(unix)]
mod download_permissions {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn executable(path: &Path, body: &str) {
        usnm_test_support::write_executable(path, body).unwrap();
    }
    fn shell_path(path: &Path) -> String {
        format!("'{}'", path.to_str().unwrap().replace('\'', "'\\''"))
    }
    fn python_path(path: &Path) -> String {
        // A JSON string is also a Python string literal; this is not shell quoting.
        serde_json::to_string(path.to_str().unwrap()).unwrap()
    }
    /// `fanout` maps inputs two not-yet-created levels below `download/`, like a
    /// new hierarchy bucket, so their creation under the private umask is tested.
    fn project(fx: &Fixture, id: &str, fail_staging: bool, fanout: bool) -> PathBuf {
        let project = fx.tmp.path().join("BOINC project's files");
        std::fs::create_dir_all(project.join("bin")).unwrap();
        std::fs::create_dir_all(project.join("download")).unwrap();
        let new_dirs = if fanout {
            vec![
                project.join("download/fan"),
                project.join("download/fan/3a"),
            ]
        } else {
            Vec::new()
        };
        let download = new_dirs.last().cloned().unwrap_or(project.join("download"));
        let mapping = if fail_staging {
            let blocker = project.join("not-a-directory");
            std::fs::write(&blocker, b"block parent creation").unwrap();
            format!(
                "case \"$*\" in *_request_json) printf '%s\\n' {} ;; *) printf '%s/%s\\n' {} \"$*\" ;; esac",
                shell_path(&blocker.join("request")), shell_path(&download)
            )
        } else {
            format!("printf '%s/%s\\n' {} \"$*\"", shell_path(&download))
        };
        // These fixtures implement the stock tools' interfaces, not new project CLIs.
        executable(
            &project.join("bin/dir_hier_path"),
            &format!("#!/bin/sh\n{mapping}\n"),
        );
        executable(
            &project.join("bin/create_work"),
            &format!(
                r#"#!/usr/bin/env python3
import json, pathlib, stat
source = pathlib.Path({source})
download = pathlib.Path({download})
record = source / "record.json"
assert json.loads(record.read_text())["stage"] == "submitting"
assert stat.S_IMODE(record.stat().st_mode) & 0o077 == 0
for logical, physical in [("page", "{id}_page"), ("request.json", "{id}_request_json")]:
    public = download / physical
    mode = stat.S_IMODE(public.stat().st_mode)
    assert mode & stat.S_IROTH, "web-server identity cannot read staged input"
    assert mode & (stat.S_IWGRP | stat.S_IWOTH) == 0, "public input is writable by another identity"
    assert public.read_bytes() == (source / logical).read_bytes()
    assert stat.S_IMODE((source / logical).stat().st_mode) & 0o077 == 0
for d in {new_dirs}:
    assert stat.S_IMODE(pathlib.Path(d).stat().st_mode) == 0o755, d
pathlib.Path({marker}).write_text("inputs readable when create_work started")
"#,
                source = python_path(&fx.options.root.join("jobs").join(id)),
                download = python_path(&download),
                marker = python_path(&project.join("dispatched")),
                new_dirs = serde_json::to_string(&new_dirs).unwrap(),
            ),
        );
        project
    }
    async fn submit_with_umask(
        fx: &Fixture,
        project: &Path,
        id: &str,
        umask: &str,
    ) -> std::process::Output {
        // Change only the child process's umask; parallel Rust tests keep theirs.
        tokio::process::Command::new("sh")
            .args(["-c", "umask \"$1\"; shift; exec \"$@\"", "boinc-submit"])
            .arg(umask)
            .arg(env!("CARGO_BIN_EXE_usnm-boinc"))
            .arg("submit")
            .arg("--root")
            .arg(&fx.options.root)
            .arg("--project")
            .arg(project)
            .arg("--job")
            .arg(id)
            .output()
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn downloads_are_readable_at_dispatch_with_private_umask_and_replacement() {
        for replace in [false, true] {
            let fx = Fixture::new("eng").await;
            let id = fx.export().await;
            let project = project(&fx, &id, false, false);
            if replace {
                for suffix in ["page", "request_json"] {
                    let path = project.join("download").join(format!("{id}_{suffix}"));
                    usnm_boinc::atomic(&path, b"old private input").unwrap();
                }
            }
            let output = submit_with_umask(&fx, &project, &id, "077").await;
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            assert!(project.join("dispatched").exists());
            assert_eq!(
                usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
                Stage::Submitted
            );
            for name in ["record.json", "request.json", "page"] {
                let mode = std::fs::metadata(fx.options.root.join("jobs").join(&id).join(name))
                    .unwrap()
                    .permissions()
                    .mode();
                assert_eq!(mode & 0o077, 0, "{name} became readable outside its owner");
            }
        }
    }

    #[tokio::test]
    async fn new_fanout_dirs_are_traversable_with_private_umask() {
        let fx = Fixture::new("eng").await;
        let id = fx.export().await;
        let project = project(&fx, &id, false, true);
        assert!(!project.join("download/fan").exists());
        let output = submit_with_umask(&fx, &project, &id, "077").await;
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(project.join("dispatched").exists());
        for name in ["page", "request_json"] {
            let file = project.join(format!("download/fan/3a/{id}_{name}"));
            let mode = std::fs::metadata(file).unwrap().permissions().mode();
            assert_eq!(mode & 0o7777, 0o644);
        }
    }

    #[tokio::test]
    async fn new_fanout_dirs_are_exactly_0755_with_permissive_umask() {
        let fx = Fixture::new("eng").await;
        let id = fx.export().await;
        let project = project(&fx, &id, false, true);
        std::fs::set_permissions(
            project.join("download"),
            std::fs::Permissions::from_mode(0o2770),
        )
        .unwrap();

        let output = submit_with_umask(&fx, &project, &id, "002").await;
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            std::fs::metadata(project.join("download"))
                .unwrap()
                .permissions()
                .mode()
                & 0o7777,
            0o2775
        );
        for dir in ["download/fan", "download/fan/3a"] {
            assert_eq!(
                std::fs::metadata(project.join(dir))
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o7777,
                0o755,
                "{dir}"
            );
        }
    }

    #[tokio::test]
    async fn staging_failure_never_dispatches_or_exposes_the_journal() {
        let fx = Fixture::new("eng").await;
        let id = fx.export().await;
        let project = project(&fx, &id, true, false);
        let output = submit_with_umask(&fx, &project, &id, "077").await;
        assert!(!output.status.success());
        assert!(!project.join("dispatched").exists());
        assert_eq!(
            usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
            Stage::Submitting
        );
        let mode = std::fs::metadata(fx.options.root.join("jobs").join(&id).join("record.json"))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o077, 0);
    }

    #[test]
    fn server_wrapper_keeps_updated_journals_private_and_propagates_submit_exit() {
        for exit_code in [0, 37] {
            let tmp = tempfile::tempdir().unwrap();
            let project = tmp.path().join("project");
            let handoff = tmp.path().join("handoff");
            let bin = tmp.path().join("bin");
            for dir in [&project, &handoff, &bin] {
                std::fs::create_dir_all(dir).unwrap();
            }
            std::fs::write(project.join(".usnm-initialised"), b"fixture").unwrap();
            let library = tmp.path().join("lib.sh");
            std::fs::write(&library, format!(
                "PROJ={}\nfetch_secrets() {{ :; }}\nrender_config() {{ :; }}\nfail() {{ exit 1; }}\n",
                shell_path(&project)
            )).unwrap();
            let journal = handoff.join("record.json");
            executable(
                &bin.join("usnm-boinc"),
                &format!(
                    r#"#!/usr/bin/env python3
import argparse, os, sys
parser = argparse.ArgumentParser()
submit = parser.add_subparsers(dest="command", required=True).add_parser("submit")
submit.add_argument("--root", required=True)
submit.add_argument("--project", required=True)
submit.add_argument("--job", required=True)
args = parser.parse_args()
assert (args.root, args.project, args.job) == ({handoff}, {project}, "fixture")
fd = os.open({journal}, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f: f.write("updated private journal")
sys.exit({exit_code})
"#,
                    handoff = python_path(&handoff),
                    project = python_path(&project),
                    journal = python_path(&journal)
                ),
            );
            // The previous wrapper's chmod ran even if its chgrp target was unavailable.
            // Supply the dependency so this regression does not depend on host groups.
            executable(&bin.join("chgrp"), "#!/bin/sh\nexit 0\n");
            let source = Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("../../boinc/images/server/bridge-job.sh");
            let script = std::fs::read_to_string(source).unwrap();
            let include = ". /usr/local/lib/usnm-boinc/lib.sh";
            assert!(script.contains(include));
            let wrapper = tmp.path().join("bridge-job.sh");
            let replacement = format!(". {}", shell_path(&library));
            let patched = script.replace(include, &replacement);
            assert!(!patched.contains(include) && patched.contains(&replacement));
            std::fs::write(&wrapper, patched).unwrap();
            let output = std::process::Command::new("bash")
                .arg(&wrapper)
                .env(
                    "PATH",
                    format!("{}:{}", bin.display(), std::env::var("PATH").unwrap()),
                )
                .env("JOB_ID", "fixture")
                .env("HANDOFF_DIR", &handoff)
                .env("BRIDGE_STEP", "submit")
                .output()
                .unwrap();
            assert_eq!(
                output.status.code(),
                Some(exit_code),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            assert_eq!(
                std::fs::metadata(&journal).unwrap().permissions().mode() & 0o077,
                0
            );
        }
    }
}

#[tokio::test]
async fn untrusted_host_is_held_back_until_it_passes_gold() {
    use usnm_boinc::trust::{quarantine_dir, Trust};
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }
    let mut trust = Trust {
        hosts: Default::default(),
        manifest_sha256: Some("b".repeat(64)),
        scope: Some(usnm_boinc::trust::Scope {
            language: "eng".into(),
            profile: "eng".into(),
            psm: 3,
            dpi: 300,
        }),
        max_cer: 0.1,
        policies: Vec::new(),
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    };
    let run = |t: Trust| {
        let (root, spool, id) = (fx.options.root.clone(), spool.clone(), id.clone());
        let stores = &fx.stores;
        async move {
            usnm_boinc::trust::collect(
                &root,
                &spool,
                &id,
                &t,
                Some(42),
                stores.curated.as_ref(),
                stores.out.as_ref(),
            )
            .await
        }
    };
    // No host id, or host 0: nothing says whose result it is, so this is a fault, not a hold.
    for missing in [None, Some(0)] {
        assert!(usnm_boinc::trust::collect(
            &fx.options.root,
            &spool,
            &id,
            &trust,
            missing,
            fx.stores.curated.as_ref(),
            fx.stores.out.as_ref(),
        )
        .await
        .is_err());
        assert!(usnm_boinc::load(&fx.options.root, &id)
            .unwrap()
            .held
            .is_none());
    }
    // An untrusted host's complete result is kept and the record settled as held: this
    // succeeds, so the feed goes on and later ticks don't collect it again.
    let reason = match run(trust.clone()).await.unwrap() {
        usnm_boinc::trust::Collected::Held(reason) => reason,
        other => panic!("{other:?}"),
    };
    // The collect worker reads this text (`waits` in crates/usnm-controller/src/trusted.rs).
    let image = &usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .job
        .engine
        .image;
    let rest = reason.strip_prefix(&format!(
        "host 42 has no gold report for {image} with CER <= "
    ));
    let (cer, scope) = rest.unwrap().split_once(" in scope ").unwrap();
    assert!(
        cer.parse::<f64>().is_ok() && scope.split('/').count() == 2,
        "{reason}"
    );
    let q = quarantine_dir(&fx.options.root, &id);
    assert!(q.join("reason.json").exists() && q.join("result.json").exists());
    let kept = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_ne!(kept.stage, Stage::Published);
    assert_eq!(kept.held.as_deref(), Some(reason.as_str()));
    // Collected again, it is still held, with the same record.
    assert!(matches!(
        run(trust.clone()).await.unwrap(),
        usnm_boinc::trust::Collected::Held(_)
    ));
    trust
        .hosts
        .entry(record.job.engine.image.clone())
        .or_default()
        .insert(42);
    for field in ["language", "profile"] {
        let mut wrong_scope = trust.clone();
        let scope = wrong_scope.scope.as_mut().unwrap();
        if field == "language" {
            scope.language = "fra".into();
        } else {
            scope.profile = "fra".into();
        }
        assert!(run(wrong_scope)
            .await
            .unwrap_err()
            .to_string()
            .contains("outside calibrated trust"));
        assert_ne!(
            usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
            Stage::Published
        );
    }
    for field in ["language", "profile", "psm", "dpi", "kind"] {
        let mut job = record.job.clone();
        match field {
            "language" => job.message.language = "fra".into(),
            "profile" => job.engine.profile = "fra".into(),
            "psm" => job.engine.psm = 6,
            "dpi" => job.engine.dpi = 150,
            "kind" => job.engine.kind = usnm_ocr_contract::routing::EngineKind::NdlocrLite,
            _ => unreachable!(),
        }
        assert!(trust.refuse_job(&job, Some(42)).is_some(), "{field}");
    }
    // Once the host passes gold, the held result is collected and published as any other.
    run(trust.clone()).await.unwrap();
    let published = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(published.stage, Stage::Published);
    assert!(published.held.is_none());

    // Coexisting eng/eng + deu/frak2021 policy: a host trusted only for eng/eng (42) is refused
    // when collecting a deu/frak2021 job, while a host trusted for deu/frak2021 (77) succeeds.
    let fx_deu = Fixture::new("ger").await;
    let id_deu = fx_deu.export().await;
    let record_deu = usnm_boinc::load(&fx_deu.options.root, &id_deu).unwrap();
    assert_eq!(record_deu.job.message.language, "deu");
    assert_eq!(record_deu.job.engine.profile, "frak2021");
    let files_deu = fx_deu.result(&id_deu);
    let spool_deu = fx_deu.tmp.path().join("spool-deu");
    std::fs::create_dir_all(&spool_deu).unwrap();
    for (source, logical) in [
        (&files_deu.0, "result.json"),
        (&files_deu.1, "text.txt"),
        (&files_deu.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool_deu.join(format!("{}__file_{logical}", record_deu.job.workunit())),
        )
        .unwrap();
    }
    let deu_trust = Trust {
        hosts: [(record_deu.job.engine.image.clone(), [77].into())].into(),
        manifest_sha256: Some("c".repeat(64)),
        scope: Some(usnm_boinc::trust::Scope {
            language: "deu".into(),
            profile: "frak2021".into(),
            psm: 3,
            dpi: 300,
        }),
        max_cer: 0.08,
        policies: Vec::new(),
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    };
    let coexisting = trust.merge(&deu_trust).unwrap();
    assert!(matches!(
        usnm_boinc::trust::collect(
            &fx_deu.options.root,
            &spool_deu,
            &id_deu,
            &coexisting,
            Some(42),
            fx_deu.stores.curated.as_ref(),
            fx_deu.stores.out.as_ref(),
        )
        .await
        .unwrap(),
        usnm_boinc::trust::Collected::Held(_)
    ));
    assert_ne!(
        usnm_boinc::load(&fx_deu.options.root, &id_deu)
            .unwrap()
            .stage,
        Stage::Published
    );
    usnm_boinc::trust::collect(
        &fx_deu.options.root,
        &spool_deu,
        &id_deu,
        &coexisting,
        Some(77),
        fx_deu.stores.curated.as_ref(),
        fx_deu.stores.out.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(
        usnm_boinc::load(&fx_deu.options.root, &id_deu)
            .unwrap()
            .stage,
        Stage::Published
    );
}

#[tokio::test]
async fn a_held_scope_keeps_german_results_until_a_calibration_lifts_it() {
    use usnm_boinc::trust::{quarantine_dir, Collected, Scope, ScopedPolicy, Trust};
    let fx = Fixture::new("ger").await;
    let id = fx.export().await;
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(
        (
            record.job.message.language.as_str(),
            record.job.engine.profile.as_str()
        ),
        ("deu", "frak2021")
    );
    let files = fx.result(&id);
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }
    let image = record.job.engine.image.clone();
    let deu_scope = Scope {
        language: "deu".into(),
        profile: "frak2021".into(),
        psm: 3,
        dpi: 300,
    };
    let eng = ScopedPolicy {
        hosts: [(image.clone(), [42].into())].into(),
        manifest_sha256: "b".repeat(64),
        scope: Scope {
            language: "eng".into(),
            profile: "eng".into(),
            psm: 3,
            dpi: 300,
        },
        max_cer: 0.1,
        hold: None,
        line_basis: None,
    };
    // The 20 Oct policy trusted every host for German; the hold trusts none and keeps them all.
    let held = Trust {
        hosts: eng.hosts.clone(),
        manifest_sha256: Some(eng.manifest_sha256.clone()),
        scope: Some(eng.scope.clone()),
        max_cer: eng.max_cer,
        policies: vec![
            ScopedPolicy {
                hosts: Default::default(),
                manifest_sha256: "c".repeat(64),
                scope: deu_scope.clone(),
                max_cer: 0.179,
                hold: Some("German pages stay out of publishing until calibrated".into()),
                line_basis: None,
            },
            eng,
        ],
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    };
    let run = |t: Trust, host: Option<u64>| {
        let (root, spool, id) = (fx.options.root.clone(), spool.clone(), id.clone());
        let stores = &fx.stores;
        async move {
            usnm_boinc::trust::collect(
                &root,
                &spool,
                &id,
                &t,
                host,
                stores.curated.as_ref(),
                stores.out.as_ref(),
            )
            .await
        }
    };
    let reason =
        "scope deu/frak2021 is held from publication: German pages stay out of publishing until calibrated";
    // Marked held, a job isn't collected again: an incomplete result, or one that isn't the
    // job's own, fails as publication would, and leaves nothing kept or marked.
    let layout = spool.join(format!("{}__file_layout.xml", record.job.workunit()));
    let text = spool.join(format!("{}__file_text.txt", record.job.workunit()));
    let good_text = std::fs::read(&text).unwrap();
    std::fs::rename(&layout, layout.with_extension("aside")).unwrap();
    assert!(run(held.clone(), Some(42)).await.is_err());
    std::fs::rename(layout.with_extension("aside"), &layout).unwrap();
    std::fs::write(&text, [good_text.as_slice(), b" tampered"].concat()).unwrap();
    assert!(run(held.clone(), Some(42)).await.is_err());
    std::fs::write(&text, &good_text).unwrap();
    assert!(usnm_boinc::load(&fx.options.root, &id)
        .unwrap()
        .held
        .is_none());
    assert!(!quarantine_dir(&fx.options.root, &id).exists());
    for host in [Some(42), Some(77), None] {
        assert_eq!(
            run(held.clone(), host).await.unwrap(),
            Collected::Held(reason.into())
        );
        let kept = usnm_boinc::load(&fx.options.root, &id).unwrap();
        assert_eq!(kept.stage, record.stage);
        assert_eq!(kept.held.as_deref(), Some(reason));
    }
    let q = quarantine_dir(&fx.options.root, &id);
    for kept in ["result.json", "text.txt", "layout.xml"] {
        assert!(q.join(kept).is_file(), "{kept}");
    }
    assert_eq!(std::fs::read(q.join("text.txt")).unwrap(), good_text);
    let why: serde_json::Value =
        serde_json::from_slice(&std::fs::read(q.join("reason.json")).unwrap()).unwrap();
    assert_eq!(why["reason"], reason);
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    assert!(fx.stores.out.list("alto").await.unwrap().is_empty());

    // Lifting the hold takes a calibration at or below its limit; then collecting again
    // publishes from a host that calibration trusts, and the record is no longer held.
    let calibrated = |max_cer: f64| Trust {
        hosts: [(image.clone(), [77].into())].into(),
        manifest_sha256: Some("d".repeat(64)),
        scope: Some(deu_scope.clone()),
        max_cer,
        policies: Vec::new(),
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    };
    assert!(held.merge(&calibrated(1.0)).is_err());
    let lifted = held.merge(&calibrated(0.15)).unwrap();
    assert!(matches!(
        run(lifted.clone(), Some(42)).await.unwrap(),
        Collected::Held(_)
    ));
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    assert_eq!(run(lifted, Some(77)).await.unwrap(), Collected::Published);
    let published = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(published.stage, Stage::Published);
    assert!(published.held.is_none());
    assert_eq!(fx.stores.out.list("pages").await.unwrap().len(), 1);
}

#[tokio::test]
async fn remote_handoff_retry_restores_accepted_bytes_after_partial_publication() {
    use usnm_boinc::handoff;
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let files = fx.result(&id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let (alto_path, part_path) = record.paths().unwrap();
    let blocked = fx.tmp.path().join("out").join(&part_path);
    std::fs::create_dir_all(&blocked).unwrap();
    assert!(fx.import(&id, &files).await.is_err());
    assert!(fx.stores.out.get(&alto_path).await.unwrap().is_some());
    assert!(fx
        .options
        .root
        .join(format!("jobs/{id}/accepted/result.json"))
        .exists());
    std::fs::remove_dir(&blocked).unwrap();
    let container = store(fx.tmp.path(), "retry-handoff");
    handoff::put(
        container.as_ref(),
        &fx.options.root.join(format!("jobs/{id}")),
        &format!("dispatch/jobs/{id}"),
    )
    .await
    .unwrap();
    let retry = fx.tmp.path().join("retry-dispatch");
    handoff::get_file(
        container.as_ref(),
        &format!("dispatch/jobs/{id}/record.json"),
        &retry.join(format!("jobs/{id}/record.json")),
    )
    .await
    .unwrap();
    assert_eq!(
        handoff::get(
            container.as_ref(),
            &format!("dispatch/jobs/{id}/accepted"),
            &retry.join(format!("jobs/{id}/accepted")),
        )
        .await
        .unwrap(),
        3
    );
    assert!(!retry.join(format!("jobs/{id}/page")).exists());
    std::fs::write(&files.1, b"CHANGED SPOOL").unwrap();
    usnm_boinc::import(
        &retry,
        &id,
        &files.0,
        &files.1,
        &files.2,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .unwrap();
    assert_eq!(
        usnm_boinc::load(&retry, &id).unwrap().stage,
        Stage::Published
    );
    assert!(fx.stores.out.get(&part_path).await.unwrap().is_some());
}

#[tokio::test]
async fn handoff_get_file_copies_only_the_named_object_and_rejects_missing_or_unsafe_paths() {
    let fx = Fixture::new("eng").await;
    let container = store(fx.tmp.path(), "exact-handoff");
    container
        .put("selected/record.json", b"selected".to_vec(), "x")
        .await
        .unwrap();
    container
        .put("selected/page", b"unrelated".to_vec(), "x")
        .await
        .unwrap();
    let output = fx.tmp.path().join("exact/record.json");
    usnm_boinc::handoff::get_file(container.as_ref(), "selected/record.json", &output)
        .await
        .unwrap();
    assert_eq!(std::fs::read(&output).unwrap(), b"selected");
    assert!(!output.with_file_name("page").exists());
    assert!(
        usnm_boinc::handoff::get_file(container.as_ref(), "missing/file", &output)
            .await
            .is_err()
    );
    assert!(
        usnm_boinc::handoff::get_file(container.as_ref(), "../escape", &output)
            .await
            .is_err()
    );
}

/// #1159: a page already journaled keeps the deadline it was exported with.
#[tokio::test]
async fn a_resumed_export_keeps_the_journaled_deadline() {
    let mut fx = Fixture::new("eng").await;
    fx.options.timeout_secs = 600;
    let first = fx.export().await;
    fx.options.timeout_secs = 1800;
    assert_eq!(fx.export().await, first);
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &first)
            .unwrap()
            .job
            .engine
            .timeout_secs,
        600
    );
}

/// #2122: a page this plan journaled keeps its column cut, as its deadline, so a resumed
/// export with the other --column-cut builds the same job, either way round.
#[tokio::test]
async fn a_resumed_export_keeps_the_journaled_column_cut() {
    for cut in [true, false] {
        let mut fx = Fixture::new("eng").await;
        fx.options.column_cut = cut;
        let first = fx.export().await;
        fx.options.column_cut = !cut;
        assert_eq!(fx.export().await, first);
        assert_eq!(
            usnm_boinc::load(&fx.options.root, &first)
                .unwrap()
                .job
                .engine
                .column_cut,
            cut
        );
    }
}

/// #1116: an export on the BOINC host puts only the job's record and request in the
/// container; the bridge's pull takes the page from the scans the controller pushed there.
#[cfg(unix)]
#[tokio::test]
async fn an_onprem_export_leaves_the_page_out_of_the_container() {
    use usnm_boinc::handoff::{self, Pulled, DISPATCH};
    let fx = Fixture::new("eng").await;
    let container = store(fx.tmp.path(), "handoff");
    let mut options = fx.options.clone();
    options.root = fx.tmp.path().join("job/dispatch");
    let id = usnm_boinc::export(
        &options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap()
    .remove(0);
    let page = std::fs::read(options.root.join("jobs").join(&id).join("page")).unwrap();
    std::fs::remove_file(options.root.join("jobs").join(&id).join("page")).unwrap();
    handoff::put(container.as_ref(), &options.root, DISPATCH)
        .await
        .unwrap();
    assert!(container
        .get(&format!("{DISPATCH}/jobs/{id}/page"))
        .await
        .unwrap()
        .is_none());

    // Without the staged scans there is no page to submit.
    let server = fx.tmp.path().join("server-handoff");
    assert!(handoff::pull(container.as_ref(), &server, &id)
        .await
        .is_err());
    // A staged file that isn't the exported page is not taken either.
    let other = fx.tmp.path().join("other-scans");
    let staged = other.join("keep/test_pilot/sn00000001/1900-01-01/1/1.jpg");
    std::fs::create_dir_all(staged.parent().unwrap()).unwrap();
    std::fs::write(&staged, vec![0u8; page.len()]).unwrap();
    assert!(
        handoff::pull_with(container.as_ref(), &server, &id, Some(&other))
            .await
            .is_err()
    );
    // The scans the controller pushed hold it, under its keep name.
    let pushed = fx.tmp.path().join("pushed-scans");
    let to = pushed.join("keep/test_pilot/sn00000001/1900-01-01/1/1.jpg");
    std::fs::create_dir_all(to.parent().unwrap()).unwrap();
    std::fs::write(&to, &page).unwrap();
    assert_eq!(
        handoff::pull_with(container.as_ref(), &server, &id, Some(&pushed))
            .await
            .unwrap(),
        Pulled::Reserved
    );
    assert_eq!(
        std::fs::read(server.join("jobs").join(&id).join("page")).unwrap(),
        page
    );

    // A sharing pull (#2653) refers to the staged scan when the kept store has it too, and
    // leaves the page out of the job folder.
    let kept = fx.tmp.path().join("kept-scans");
    let to = kept.join("keep/test_pilot/sn00000001/1900-01-01/1/1.jpg");
    std::fs::create_dir_all(to.parent().unwrap()).unwrap();
    std::fs::write(&to, &page).unwrap();
    let mut scans = usnm_boinc::scan_share::Scans {
        staged: Some(pushed.clone()),
        kept: vec![kept],
        share: true,
    };
    let sharing = fx.tmp.path().join("server-sharing");
    let job = sharing.join("jobs").join(&id);
    let ids = [id.clone()];
    for _ in 0..2 {
        assert_eq!(
            handoff::pull_many(container.clone(), &sharing, &ids, scans.clone(), 1)
                .await
                .unwrap(),
            [Pulled::Reserved]
        );
        assert!(!job.join("page").exists());
        let reference: usnm_boinc::scan_share::Reference =
            serde_json::from_slice(&std::fs::read(job.join("scan.json")).unwrap()).unwrap();
        assert!(reference.path.starts_with(&pushed));
        assert_eq!(reference.bytes, page.len() as u64);
        assert_eq!(reference.sha256, boinc::sha256(&page));
    }
    for name in ["request.json", "record.json"] {
        assert_eq!(
            std::fs::read(job.join(name)).unwrap(),
            std::fs::read(server.join("jobs").join(&id).join(name)).unwrap()
        );
    }
    // With sharing off again and the staged scan unreadable, then pruned, the next pull copies
    // the kept scan.
    scans.share = false;
    let locked = fx.tmp.path().join("locked");
    let staged = locked.join("keep/test_pilot/sn00000001/1900-01-01/1/1.jpg");
    std::fs::create_dir_all(staged.parent().unwrap()).unwrap();
    std::fs::write(&staged, &page).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&staged, std::fs::Permissions::from_mode(0o000)).unwrap();
    }
    for tree in [Some(locked), None] {
        scans.staged = tree;
        assert_eq!(
            handoff::pull_with(container.as_ref(), &sharing, &id, scans.clone())
                .await
                .unwrap(),
            Pulled::Reserved
        );
        assert_eq!(std::fs::read(job.join("page")).unwrap(), page);
        std::fs::remove_file(job.join("page")).unwrap();
    }

    // A scan that was read in place was never staged (#2653): a sharing pull refers to the
    // original, and any other pull copies it. Without the kept store there is nothing to pull.
    let empty = fx.tmp.path().join("nothing-staged");
    std::fs::create_dir_all(&empty).unwrap();
    scans.staged = Some(empty);
    for share in [true, false] {
        scans.share = share;
        let server = fx.tmp.path().join(format!("server-in-place-{share}"));
        let mut bare = scans.clone();
        bare.kept.clear();
        assert!(handoff::pull_with(container.as_ref(), &server, &id, bare)
            .await
            .is_err());
        assert_eq!(
            handoff::pull_with(container.as_ref(), &server, &id, scans.clone())
                .await
                .unwrap(),
            Pulled::Reserved
        );
        let job = server.join("jobs").join(&id);
        assert_eq!(job.join("page").exists(), !share);
        assert_eq!(job.join("scan.json").exists(), share);
        if !share {
            assert_eq!(std::fs::read(job.join("page")).unwrap(), page);
        }
    }

    // After the staged scan is pruned: a retry of the reserved job uses the server's own
    // copy, and a job past reservation needs no page at all.
    std::fs::remove_dir_all(&pushed).unwrap();
    assert_eq!(
        handoff::pull_with(container.as_ref(), &server, &id, Some(&pushed))
            .await
            .unwrap(),
        Pulled::Reserved
    );
    let mut submitted = usnm_boinc::load(&server, &id).unwrap();
    submitted.stage = Stage::Submitted;
    usnm_boinc::save(&server, &submitted).unwrap();
    std::fs::remove_file(server.join("jobs").join(&id).join("page")).unwrap();
    assert_eq!(
        handoff::pull_with(container.as_ref(), &server, &id, Some(&pushed))
            .await
            .unwrap(),
        Pulled::Already(Stage::Submitted)
    );
}

#[cfg(unix)]
#[tokio::test]
async fn local_handoff_process_restart_replays_without_regressing_stage() {
    let fx = Fixture::new("eng").await;
    let id = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap()
    .remove(0);
    let shared = fx.tmp.path().join("shared");
    let server = fx.tmp.path().join("server");
    let invoke = |args: &[&str]| {
        let output = std::process::Command::new(env!("CARGO_BIN_EXE_usnm-boinc"))
            .args(args)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout).unwrap()
    };
    invoke(&[
        "handoff",
        "put",
        "--from",
        fx.options.root.to_str().unwrap(),
        "--to-url",
        shared.to_str().unwrap(),
        "--prefix",
        "dispatch",
    ]);
    let args = [
        "handoff",
        "pull",
        "--from-url",
        shared.to_str().unwrap(),
        "--root",
        server.to_str().unwrap(),
        "--job",
        &id,
    ];
    assert_eq!(invoke(&args).trim(), "reserved");
    let mut record = usnm_boinc::load(&server, &id).unwrap();
    record.stage = Stage::Submitted;
    usnm_boinc::save(&server, &record).unwrap();
    let page = std::fs::read(server.join("jobs").join(&id).join("page")).unwrap();
    for _ in 0..2 {
        assert_eq!(invoke(&args).trim(), "submitted");
        assert_eq!(
            usnm_boinc::load(&server, &id).unwrap().stage,
            Stage::Submitted
        );
        assert_eq!(
            std::fs::read(server.join("jobs").join(&id).join("page")).unwrap(),
            page
        );
    }
    let records = std::fs::read_dir(server.join("jobs")).unwrap().count();
    assert_eq!(records, 1, "replay must not duplicate a submitted job");
}

/// The #469 route on synthetic data, with a local directory standing in for the hand-off
/// container: the fetcher's scans and manifest in, export and the dispatch root put, the
/// bridge's pull and submit, the spool and trust list back, and the trusted collect.
#[cfg(unix)]
#[tokio::test]
async fn remote_handoff_round_trip_through_the_container() {
    use usnm_boinc::handoff::{self, Pulled, DISPATCH};
    use usnm_boinc::trust::Trust;
    let fx = Fixture::new("eng").await;
    let container = store(fx.tmp.path(), "handoff");
    // What scripts/ocr-node/push-boinc-scan.sh uploads.
    let pushed = handoff::put(container.as_ref(), &fx.options.scans, "scans")
        .await
        .unwrap();
    assert_eq!(pushed, 2, "the scan and its sidecar");
    container
        .put(
            "manifests/manifest.parquet",
            std::fs::read(&fx.options.manifest).unwrap(),
            "x",
        )
        .await
        .unwrap();

    // The hand-off job: scans and manifest down, export, dispatch root up.
    let job = fx.tmp.path().join("job");
    handoff::get(container.as_ref(), "scans", &job.join("scans"))
        .await
        .unwrap();
    handoff::get(container.as_ref(), "manifests", &job.join("manifests"))
        .await
        .unwrap();
    let mut options = fx.options.clone();
    options.scans = job.join("scans");
    options.manifest = job.join("manifests/manifest.parquet");
    options.root = job.join("dispatch");
    let id = usnm_boinc::export(
        &options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap()
    .remove(0);
    handoff::put(container.as_ref(), &options.root, DISPATCH)
        .await
        .unwrap();
    assert!(container
        .get(&format!("{DISPATCH}/jobs/{id}/record.json"))
        .await
        .unwrap()
        .is_some());
    // The journal lock stays behind.
    assert!(!container
        .list(DISPATCH)
        .await
        .unwrap()
        .iter()
        .any(|p| p.ends_with(".lock")));

    // The bridge: pull, then the existing submit against stand-ins for the stock tools.
    let server = fx.tmp.path().join("server-handoff");
    assert_eq!(
        handoff::pull(container.as_ref(), &server, &id)
            .await
            .unwrap(),
        Pulled::Reserved
    );
    // The existing submit (tested with the stock tools' stand-ins above) then moves the
    // server's entry on. Spawning them here would race the other tests' journal locks
    // through forked descriptors, so the submission is recorded directly.
    let page = std::fs::read(options.root.join("jobs").join(&id).join("page")).unwrap();
    assert_eq!(
        std::fs::read(server.join("jobs").join(&id).join("page")).unwrap(),
        page
    );
    // Bundle retry marks live only on the server's record. A repeated pull of a requeued page
    // keeps them, so it can't join more bundles than it is allowed.
    let reserved = usnm_boinc::load(&server, &id).unwrap();
    for (unbundled, left_bundle) in [(None, Some("a".repeat(64))), (Some("b".repeat(64)), None)] {
        let mut requeued = reserved.clone();
        (requeued.unbundled, requeued.left_bundle) = (unbundled, left_bundle);
        requeued.error = Some("requeued".into());
        usnm_boinc::save(&server, &requeued).unwrap();
        assert_eq!(
            handoff::pull(container.as_ref(), &server, &id)
                .await
                .unwrap(),
            Pulled::Reserved
        );
        let kept = usnm_boinc::load(&server, &id).unwrap();
        assert_eq!(
            (&kept.unbundled, &kept.left_bundle, &kept.error),
            (&requeued.unbundled, &requeued.left_bundle, &requeued.error)
        );
    }
    usnm_boinc::save(&server, &reserved).unwrap();
    let mut submitted = usnm_boinc::load(&server, &id).unwrap();
    assert_eq!(submitted.stage, Stage::Reserved);
    submitted.stage = Stage::Submitted;
    usnm_boinc::save(&server, &submitted).unwrap();
    // A repeated run submits nothing; the dispatch root's journal stays reserved.
    assert_eq!(
        handoff::pull(container.as_ref(), &server, &id)
            .await
            .unwrap(),
        Pulled::Already(Stage::Submitted)
    );
    assert_eq!(
        usnm_boinc::load(&options.root, &id).unwrap().stage,
        Stage::Reserved
    );

    // The bridge after assimilation: spool, host id and trust list up.
    let record = usnm_boinc::load(&server, &id).unwrap();
    let files = fx.result_in(&server, &id);
    let spool = fx.tmp.path().join("server-spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }

    std::fs::write(spool.join("usnm_unrelated__file_text.txt"), "other job").unwrap();
    let trust = Trust {
        hosts: [(record.job.engine.image.clone(), [42].into())].into(),
        manifest_sha256: Some("b".repeat(64)),
        scope: Some(usnm_boinc::trust::Scope {
            language: "eng".into(),
            profile: "eng".into(),
            psm: 3,
            dpi: 300,
        }),
        max_cer: 0.1,
        policies: Vec::new(),
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    };
    let trust_path = fx.tmp.path().join("gold/trust.json");
    // A trust list that can't be sent leaves nothing for the collector to take.
    usnm_boinc::atomic(&trust_path, b"not a trust list").unwrap();
    let before = container.list(&format!("spool/{id}")).await.unwrap();
    assert!(before.is_empty(), "{before:?}");
    assert!(handoff::put_spool(
        container.as_ref(),
        None,
        &spool,
        &id,
        Some(42),
        Some(&trust_path)
    )
    .await
    .is_err());
    let after = container.list(&format!("spool/{id}")).await.unwrap();
    assert!(after.is_empty(), "{after:?}");
    usnm_boinc::atomic(&trust_path, &serde_json::to_vec_pretty(&trust).unwrap()).unwrap();
    assert_eq!(
        handoff::put_spool(
            container.as_ref(),
            None,
            &spool,
            &id,
            Some(42),
            Some(&trust_path)
        )
        .await
        .unwrap(),
        handoff::Spooled::Files(3)
    );

    // An upload waits for the one before it and then sends the list as it is by then, so a
    // hold recorded meanwhile is not lost to an older read.
    let other = std::fs::File::open(fx.tmp.path().join("gold")).unwrap();
    other.lock().unwrap();
    let mut held = trust.clone();
    held.hosts
        .get_mut(&record.job.engine.image)
        .unwrap()
        .insert(43);
    let sent = handoff::put_spool(
        container.as_ref(),
        None,
        &spool,
        &id,
        Some(42),
        Some(&trust_path),
    );
    let newer = async {
        tokio::time::sleep(std::time::Duration::from_millis(300)).await;
        let there = container.get("gold/trust.json").await.unwrap().unwrap();
        assert_eq!(serde_json::from_slice::<Trust>(&there).unwrap(), trust);
        usnm_boinc::atomic(&trust_path, &serde_json::to_vec_pretty(&held).unwrap()).unwrap();
        other.unlock().unwrap();
    };
    let (sent, ()) = tokio::join!(sent, newer);
    assert_eq!(sent.unwrap(), handoff::Spooled::Files(3));
    let there = container.get("gold/trust.json").await.unwrap().unwrap();
    assert_eq!(serde_json::from_slice::<Trust>(&there).unwrap(), held);
    // A hold recorded after the job's files went up is in the list sent after them (#2738).
    let mut later = held.clone();
    later
        .hosts
        .get_mut(&record.job.engine.image)
        .unwrap()
        .insert(44);
    usnm_boinc::atomic(&trust_path, &serde_json::to_vec_pretty(&later).unwrap()).unwrap();
    handoff::put_trust(container.as_ref(), Some(&trust_path))
        .await
        .unwrap();
    let there = container.get("gold/trust.json").await.unwrap().unwrap();
    assert_eq!(serde_json::from_slice::<Trust>(&there).unwrap(), later);
    // Uploads leave nothing beside the list, which may be mounted read-only.
    assert_eq!(
        std::fs::read_dir(trust_path.parent().unwrap())
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .filter(|n| n.to_string_lossy().contains("trust"))
            .collect::<Vec<_>>(),
        ["trust.json"]
    );
    // The rest of the test reads the first list.
    usnm_boinc::atomic(&trust_path, &serde_json::to_vec_pretty(&trust).unwrap()).unwrap();
    handoff::put_spool(
        container.as_ref(),
        None,
        &spool,
        &id,
        Some(42),
        Some(&trust_path),
    )
    .await
    .unwrap();

    // Collection needs only this journal, never retained scans or unrelated jobs.
    let collect = fx.tmp.path().join("collect");
    handoff::get_file(
        container.as_ref(),
        &format!("{DISPATCH}/jobs/{id}/record.json"),
        &collect.join(format!("dispatch/jobs/{id}/record.json")),
    )
    .await
    .unwrap();
    assert!(!collect.join(format!("dispatch/jobs/{id}/page")).exists());
    let handoff::Spool::Files(host) =
        handoff::get_spool(container.as_ref(), &id, &collect.join("spool"))
            .await
            .unwrap()
    else {
        panic!("expected spool files")
    };
    assert_eq!(host, Some(42));
    assert!(
        handoff::get_trust(container.as_ref(), &collect.join("trust.json"))
            .await
            .unwrap()
    );
    usnm_boinc::trust::collect(
        &collect.join("dispatch"),
        &collect.join("spool"),
        &id,
        &Trust::load(&collect.join("trust.json")).unwrap(),
        host,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await
    .unwrap();
    handoff::put(container.as_ref(), &collect.join("dispatch"), DISPATCH)
        .await
        .unwrap();
    let back: usnm_boinc::Record = serde_json::from_slice(
        &container
            .get(&format!("{DISPATCH}/jobs/{id}/record.json"))
            .await
            .unwrap()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(back.stage, Stage::Published);
}

/// A step's jobs are pulled together (#2387): the results are in the order asked, a job
/// listed twice is refused before anything is copied, and one job that fails is named while
/// the others stay pulled.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pull_many_copies_a_steps_jobs_under_one_lock() {
    use usnm_boinc::handoff::{self, Pulled, DISPATCH};
    let first = Fixture::new("eng").await;
    let second = Fixture::new("ger").await;
    let container = store(first.tmp.path(), "handoff");
    let mut ids = Vec::new();
    for fx in [&first, &second] {
        ids.push(fx.export().await);
        handoff::put(container.as_ref(), &fx.options.root, DISPATCH)
            .await
            .unwrap();
    }
    assert_ne!(ids[0], ids[1]);
    let server = first.tmp.path().join("server-handoff");
    let pull = |ids: Vec<String>, parallel| {
        let (container, server) = (container.clone(), server.clone());
        async move {
            handoff::pull_many(
                container,
                &server,
                &ids,
                usnm_boinc::scan_share::Scans::default(),
                parallel,
            )
            .await
        }
    };

    let twice = pull(vec![ids[0].clone(), ids[1].clone(), ids[0].clone()], 4).await;
    assert!(format!("{:#}", twice.unwrap_err()).contains("listed twice"));
    assert!(!server.join("jobs").exists());
    assert!(pull(ids.clone(), 0).await.is_err());
    assert!(pull(ids.clone(), handoff::MAX_PULL_PARALLEL + 1)
        .await
        .is_err());

    let missing = "0".repeat(64);
    let failed = pull(vec![ids[1].clone(), missing.clone(), ids[0].clone()], 4).await;
    assert!(format!("{:#}", failed.unwrap_err()).contains(&format!("job {missing}")));
    for id in &ids {
        assert_eq!(
            usnm_boinc::load(&server, id).unwrap().stage,
            Stage::Reserved
        );
        assert!(server.join("jobs").join(id).join("page").is_file());
    }

    // Again, in the other order and one at a time: the same jobs, still to submit.
    let again = pull(vec![ids[1].clone(), ids[0].clone()], 1).await.unwrap();
    assert_eq!(again, vec![Pulled::Reserved, Pulled::Reserved]);
    assert_eq!(
        handoff::pull(container.as_ref(), &server, &ids[0])
            .await
            .unwrap(),
        Pulled::Reserved
    );
}

/// The bridge refuses a container copy whose page or record is not the exported job's.
#[tokio::test]
async fn pull_refuses_a_changed_page_or_another_jobs_record() {
    use usnm_boinc::handoff::{self, DISPATCH};
    let fx = Fixture::new("eng").await;
    let id = fx.export().await;
    let container = store(fx.tmp.path(), "handoff");
    handoff::put(container.as_ref(), &fx.options.root, DISPATCH)
        .await
        .unwrap();
    let server = fx.tmp.path().join("server-handoff");
    let page = format!("{DISPATCH}/jobs/{id}/page");
    let mut bytes = container.get(&page).await.unwrap().unwrap();
    bytes[0] ^= 1;
    container.put(&page, bytes, "x").await.unwrap();
    assert!(handoff::pull(container.as_ref(), &server, &id)
        .await
        .is_err());
    assert!(!server.join("jobs").join(&id).exists());
    // A prepared entry (its reservation may have been refused) is never submitted.
    let fresh = fx.tmp.path().join("fresh-handoff");
    let record_path = format!("{DISPATCH}/jobs/{id}/record.json");
    let original = container.get(&record_path).await.unwrap().unwrap();
    let mut prepared: usnm_boinc::Record = serde_json::from_slice(&original).unwrap();
    prepared.stage = Stage::Prepared;
    let mut good = container.get(&page).await.unwrap().unwrap();
    good[0] ^= 1;
    container.put(&page, good, "x").await.unwrap();
    container
        .put(&record_path, serde_json::to_vec(&prepared).unwrap(), "x")
        .await
        .unwrap();
    assert!(handoff::pull(container.as_ref(), &fresh, &id)
        .await
        .is_err());
    assert!(!fresh.join("jobs").join(&id).join("record.json").exists());
    assert!(handoff::pull(container.as_ref(), &server, &"0".repeat(64))
        .await
        .is_err());
    assert!(handoff::get_spool(container.as_ref(), &id, &server)
        .await
        .is_err());
}

// ----- Queue-fed work (#296): BOINC as a second consumer of the work queues.

mod queue_feed {
    use super::*;
    use std::collections::{BTreeSet, HashSet};
    use std::time::Duration;
    use usnm_boinc::claim;
    use usnm_ocr_contract::{
        fetched::{self, Fetched},
        message::{OcrMessage, Reason},
    };
    use usnm_ocr_local::{boinc::Snapshot, seed::newest_fetched};
    use usnm_store::queue::{BULK, PRIORITY};

    const PAGE: &str = "sn00000001/1900-01-01/ed-1/seq-1";
    const DOC: &str = "sn00000001_1900-01-01_ed-1_seq-1";

    struct Fed {
        fx: Fixture,
        handoff: Arc<dyn ObjectStore>,
        message: OcrMessage,
        queued: ledger::Queued,
    }

    /// A German page the seeder has queued: a ledger row and a message on `ocr-bulk`.
    async fn fed(list_it: bool) -> Fed {
        fed_marked(list_it, None).await
    }

    /// [`fed`], its ledger row reserving a column-cut re-read of list `reread` (#2122) or not.
    async fn fed_marked(list_it: bool, reread: Option<String>) -> Fed {
        let fx = Fixture::new("ger").await;
        let queued_at =
            chrono::DateTime::from_timestamp_micros(Utc::now().timestamp_micros()).unwrap();
        let message = OcrMessage {
            v: 1,
            page: PAGE.into(),
            batch: "test_pilot".into(),
            language: "deu".into(),
            reason: Reason::Bulk,
            score: Some(0.5),
            queued_at: queued_at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
        };
        let queued = ledger::Queued {
            doc_id: DOC.into(),
            batch: "test_pilot".into(),
            batch_version: 1,
            reason: "bulk".into(),
            language: "deu".into(),
            plan: "seed-test".into(),
            attempt: 2,
            request_day: None,
            retry_message_at: Some(queued_at),
            retry_run: None,
            column_cut_reread: reread,
            message_score: None,
            queued_at: chrono::DateTime::parse_from_rfc3339(&message.queued_at)
                .unwrap()
                .with_timezone(&Utc),
        };
        ledger::write_queued(
            fx.stores.curated.as_ref(),
            std::slice::from_ref(&queued),
            queued.queued_at,
            "seed-test-run",
        )
        .await
        .unwrap();
        fx.stores.queue.send(BULK, &message.encode()).await.unwrap();
        let pages: HashSet<Fetched> = if list_it {
            [Fetched {
                batch: "test_pilot".into(),
                doc_id: DOC.into(),
            }]
            .into()
        } else {
            HashSet::new()
        };
        fx.stores
            .out
            .put(
                &fetched::path("v1", "node3", "20261016T000000Z"),
                fetched::encode("v1", &pages).unwrap(),
                "application/octet-stream",
            )
            .await
            .unwrap();
        let handoff = store(fx.tmp.path(), "handoff");
        Fed {
            fx,
            handoff,
            message,
            queued,
        }
    }

    async fn pull(f: &Fed, dir: &Path, lease: Duration) -> claim::Report {
        pull_languages(f, dir, lease, None).await
    }

    async fn pull_languages(
        f: &Fed,
        dir: &Path,
        lease: Duration,
        languages: Option<&BTreeSet<String>>,
    ) -> claim::Report {
        pull_options(
            f,
            dir,
            languages,
            &claim::Options {
                queues: vec![BULK.into()],
                max: 5,
                max_receives: 10,
                lease,
            },
        )
        .await
    }

    async fn pull_options(
        f: &Fed,
        dir: &Path,
        languages: Option<&BTreeSet<String>>,
        opts: &claim::Options,
    ) -> claim::Report {
        pull_held(f, dir, languages, opts, None).await
    }

    async fn pull_held(
        f: &Fed,
        dir: &Path,
        languages: Option<&BTreeSet<String>>,
        opts: &claim::Options,
        held: Option<&claim::HeldPages>,
    ) -> claim::Report {
        let snapshot = Snapshot::load(&f.fx.state, f.fx.stores.reference.as_ref())
            .await
            .unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let (_, list) = newest_fetched(f.fx.stores.out.as_ref(), "v1")
            .await
            .unwrap();
        let mut report = claim::Report::default();
        claim::pull(
            &claim::Sources {
                queue: f.fx.stores.queue.as_ref(),
                snapshot: &snapshot,
                ledger: &ledger,
                fetched: &list,
                installed: &usnm_boinc::installed_models(),
                languages,
                held,
            },
            opts,
            dir,
            &mut report,
        )
        .await
        .unwrap();
        report
    }

    async fn publish_claim(f: &Fed, dir: &Path) {
        f.handoff
            .put(
                &claim::path(DOC),
                std::fs::read(dir.join(format!("{DOC}.json"))).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
    }

    /// A second queued page for `f`, in base batch `test_other`: its scan, the published
    /// batch, its ledger row and its message on `ocr-bulk`. Returns the page key.
    async fn second_batch_page(f: &Fed) -> String {
        let fx = &f.fx;
        let key = PageKey::new(
            "sn00000001",
            NaiveDate::from_ymd_opt(1900, 1, 2).unwrap(),
            1,
            1,
        )
        .unwrap();
        let first = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&fx.options.manifest).unwrap(),
        ))
        .unwrap()
        .remove(0);
        let source = scan_path(&fx.options.scans, &first, ImageSize::Full, ScanFormat::Jpeg);
        let row = ManifestRow::new(&key, "test_other", 1, Some("ger".into()), "detected", 0.5);
        let path = scan_path(&fx.options.scans, &row, ImageSize::Full, ScanFormat::Jpeg);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::copy(&source, &path).unwrap();
        let mut side: Sidecar =
            serde_json::from_slice(&std::fs::read(sidecar_path(&source)).unwrap()).unwrap();
        side.doc_id = key.doc_id();
        side.batch = "test_other".into();
        std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
        let batch = |name: &str| RunBatch {
            batch: name.into(),
            curated: Curated {
                version: 1,
                parts: vec![format!("pages/{name}_ver01/part-0.parquet")],
                counts: String::new(),
                pages: 1,
                ok_pages: 1,
                lccns: vec!["sn00000001".into()],
                source_sha256: String::new(),
                first: String::new(),
                last: String::new(),
            },
        };
        fx.stores
            .reference
            .put(
                "v1/batches.json",
                serde_json::to_vec(&[batch("test_pilot"), batch("test_other")]).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let mut message = f.message.clone();
        message.page = key.to_string();
        message.batch = "test_other".into();
        let mut queued = f.queued.clone();
        queued.doc_id = key.doc_id();
        queued.batch = "test_other".into();
        ledger::write_queued(
            fx.stores.curated.as_ref(),
            std::slice::from_ref(&queued),
            queued.queued_at,
            "seed-test-run-2",
        )
        .await
        .unwrap();
        fx.stores.queue.send(BULK, &message.encode()).await.unwrap();
        let pages: HashSet<Fetched> =
            [("test_pilot", DOC.to_owned()), ("test_other", key.doc_id())]
                .into_iter()
                .map(|(batch, doc_id)| Fetched {
                    batch: batch.into(),
                    doc_id,
                })
                .collect();
        fx.stores
            .out
            .put(
                &fetched::path("v1", "node3", "20261016T000000Z"),
                fetched::encode("v1", &pages).unwrap(),
                "application/octet-stream",
            )
            .await
            .unwrap();
        key.to_string()
    }

    /// #2387: one export run takes queue-fed pages of two base batches when --page-batches
    /// names each page's, and refuses a page whose claim is for another batch than named.
    #[tokio::test]
    async fn export_takes_claimed_pages_of_two_batches_with_page_batches() {
        let mut f = fed(true).await;
        let other = second_batch_page(&f).await;
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 2);
        let root = f.fx.tmp.path().to_path_buf();
        std::fs::write(&f.fx.options.pages, format!("{PAGE}\n{other}\n")).unwrap();
        let batches = root.join("page-batches.txt");
        f.fx.options.claims = Some(claims);
        f.fx.options.page_batches = Some(batches.clone());
        let export = |f: &Fed| {
            let (options, state) = (f.fx.options.clone(), f.fx.state.clone());
            let (curated, reference) = (f.fx.stores.curated.clone(), f.fx.stores.reference.clone());
            async move {
                usnm_boinc::export(&options, &state, curated.as_ref(), reference.as_ref()).await
            }
        };
        // --batch is not given with --page-batches.
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_other\n")).unwrap();
        let err = export(&f).await.unwrap_err().to_string();
        assert!(err.contains("in place of --batch"), "{err}");
        f.fx.options.batch = String::new();
        // Each page's claim must be for the batch named for it.
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_pilot\n")).unwrap();
        let err = export(&f).await.unwrap_err().to_string();
        assert!(
            err.contains("is not this page and batch's queue message"),
            "{err}"
        );
        // A batch for every selected page, and for no other.
        for listed in [
            format!("{PAGE} test_pilot\n"),
            format!(
                "{PAGE} test_pilot\n{other} test_other\nsn00000001/1900-01-03/ed-1/seq-1 test_other\n"
            ),
        ] {
            std::fs::write(&batches, listed).unwrap();
            let err = export(&f).await.unwrap_err().to_string();
            assert!(err.contains("one base batch for each page"), "{err}");
        }
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{PAGE} test_pilot\n")).unwrap();
        let err = export(&f).await.unwrap_err().to_string();
        assert!(err.contains("twice"), "{err}");
        assert!(!f.fx.options.root.join("jobs").exists());

        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_other\n")).unwrap();
        let ids = export(&f).await.unwrap();
        assert_eq!(ids.len(), 2);
        let mut exported: Vec<(String, String)> = ids
            .iter()
            .map(|id| {
                let record = usnm_boinc::load(&f.fx.options.root, id).unwrap();
                assert_eq!(record.stage, Stage::Reserved);
                (record.job.message.page, record.job.message.batch)
            })
            .collect();
        exported.sort();
        assert_eq!(
            exported,
            [
                (PAGE.to_owned(), "test_pilot".to_owned()),
                (other.clone(), "test_other".to_owned())
            ]
        );
        // A replay builds the same jobs.
        assert_eq!(export(&f).await.unwrap(), ids);
        // One page alone, by --batch, is the same job as in the run for both.
        std::fs::write(&f.fx.options.pages, &other).unwrap();
        f.fx.options.page_batches = None;
        f.fx.options.batch = "test_other".into();
        let alone = export(&f).await.unwrap();
        assert_eq!(alone.len(), 1);
        assert!(ids.contains(&alone[0]));
    }

    /// `ocr-sync` answers page `DOC` with an import, after its message was claimed.
    async fn answer_first_page(f: &Fed) {
        let at = f.queued.queued_at + chrono::Duration::minutes(1);
        write_answer(f.fx.stores.curated.as_ref(), at).await;
    }

    async fn write_answer(curated: &dyn ObjectStore, at: chrono::DateTime<Utc>) {
        let imported = ledger::Outcome {
            doc_id: DOC.into(),
            outcome: ledger::IMPORTED.into(),
            cause: None,
            kind: None,
            source: "part".into(),
            at,
            run: "pass".into(),
            message_sha256: None,
        };
        ledger::write_outcomes(curated, &[imported], at, "pass")
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn export_skips_a_claimed_page_answered_meanwhile_and_exports_the_rest() {
        let mut f = fed(true).await;
        let other = second_batch_page(&f).await;
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 2);
        let batches = f.fx.tmp.path().join("page-batches.txt");
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_other\n")).unwrap();
        std::fs::write(&f.fx.options.pages, format!("{PAGE}\n{other}\n")).unwrap();
        f.fx.options.claims = Some(claims);
        f.fx.options.page_batches = Some(batches);
        f.fx.options.batch = String::new();
        answer_first_page(&f).await;
        let export = || {
            usnm_boinc::export(
                &f.fx.options,
                &f.fx.state,
                f.fx.stores.curated.as_ref(),
                f.fx.stores.reference.as_ref(),
            )
        };
        let ids = export().await.unwrap();
        assert_eq!(ids.len(), 1);
        let record = usnm_boinc::load(&f.fx.options.root, &ids[0]).unwrap();
        assert_eq!(record.job.message.page, other);
        assert_eq!(record.stage, Stage::Reserved);
        // Nothing is left behind for the answered page.
        let jobs = std::fs::read_dir(f.fx.options.root.join("jobs")).unwrap();
        assert_eq!(jobs.count(), 1);
        assert_eq!(export().await.unwrap(), ids);
    }

    #[tokio::test]
    async fn export_of_only_an_answered_page_makes_no_job_and_a_reserved_one_replays() {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        f.fx.options.claims = Some(claims);
        let reserved = {
            let mut options = f.fx.options.clone();
            options.root = f.fx.tmp.path().join("reserved");
            options
        };
        let export = |options: ExportOptions| {
            let (state, stores) = (&f.fx.state, &f.fx.stores);
            async move {
                usnm_boinc::export(
                    &options,
                    state,
                    stores.curated.as_ref(),
                    stores.reference.as_ref(),
                )
                .await
            }
        };
        let ids = export(reserved.clone()).await.unwrap();
        assert_eq!(ids.len(), 1);
        answer_first_page(&f).await;
        assert!(export(f.fx.options.clone()).await.unwrap().is_empty());
        assert!(!f.fx.options.root.join("jobs").exists());
        // A page with a reserved job was checked then: exporting it again names the same job.
        assert_eq!(export(reserved).await.unwrap(), ids);
    }

    /// The curated store, with page `DOC` answered between an export's first look at the ledger
    /// and its second: when the ledger's outcomes are listed a second time.
    #[derive(Debug)]
    struct AnsweredBetween {
        inner: Arc<dyn ObjectStore>,
        listed: std::sync::atomic::AtomicUsize,
        at: chrono::DateTime<Utc>,
    }

    #[async_trait::async_trait]
    impl ObjectStore for AnsweredBetween {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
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
            if prefix.contains("outcome")
                && self
                    .listed
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
                    == 1
            {
                write_answer(self.inner.as_ref(), self.at).await;
            }
            self.inner.list(prefix).await
        }
    }

    #[tokio::test]
    async fn export_drops_a_job_whose_page_is_answered_while_the_jobs_are_built() {
        let mut f = fed(true).await;
        let other = second_batch_page(&f).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        let batches = f.fx.tmp.path().join("page-batches.txt");
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_other\n")).unwrap();
        std::fs::write(&f.fx.options.pages, format!("{PAGE}\n{other}\n")).unwrap();
        f.fx.options.claims = Some(claims);
        f.fx.options.page_batches = Some(batches);
        f.fx.options.batch = String::new();
        let curated = AnsweredBetween {
            inner: f.fx.stores.curated.clone(),
            listed: Default::default(),
            at: f.queued.queued_at + chrono::Duration::minutes(1),
        };
        let ids = usnm_boinc::export(
            &f.fx.options,
            &f.fx.state,
            &curated,
            f.fx.stores.reference.as_ref(),
        )
        .await
        .unwrap();
        assert!(curated.listed.load(std::sync::atomic::Ordering::SeqCst) >= 2);
        assert_eq!(ids.len(), 1);
        let record = usnm_boinc::load(&f.fx.options.root, &ids[0]).unwrap();
        assert_eq!(record.job.message.page, other);
        assert_eq!(record.stage, Stage::Reserved);
        // The answered page's job was built, and is gone again.
        let jobs = std::fs::read_dir(f.fx.options.root.join("jobs")).unwrap();
        assert_eq!(jobs.count(), 1);
    }

    /// A job prepared for the page's earlier queued row is not covered by the check of the row
    /// its new claim carries: the export passes it over, and it stays prepared.
    #[tokio::test]
    async fn export_leaves_a_job_prepared_for_an_earlier_queued_row_prepared() {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        f.fx.options.claims = Some(claims);
        let ids = usnm_boinc::export(
            &f.fx.options,
            &f.fx.state,
            f.fx.stores.curated.as_ref(),
            f.fx.stores.reference.as_ref(),
        )
        .await
        .unwrap();
        let mut record = usnm_boinc::load(&f.fx.options.root, &ids[0]).unwrap();
        record.stage = Stage::Prepared;
        let path = f.fx.options.root.join("jobs").join(&ids[0]);
        std::fs::write(
            path.join("record.json"),
            serde_json::to_vec(&record).unwrap(),
        )
        .unwrap();
        // Queued again, and claimed with the new message.
        let at = f.queued.queued_at + chrono::Duration::seconds(1);
        f.queued.queued_at = at;
        f.queued.retry_message_at = Some(at);
        f.queued.attempt += 1;
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            &[f.queued.clone()],
            at,
            "requeue",
        )
        .await
        .unwrap();
        f.message.queued_at = at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        f.fx.stores
            .queue
            .send(BULK, &f.message.encode())
            .await
            .unwrap();
        let claims = f.fx.tmp.path().join("claims-again");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 1);
        f.fx.options.claims = Some(claims);
        let exported = usnm_boinc::export(
            &f.fx.options,
            &f.fx.state,
            f.fx.stores.curated.as_ref(),
            f.fx.stores.reference.as_ref(),
        )
        .await
        .unwrap();
        assert!(exported.is_empty());
        let record = usnm_boinc::load(&f.fx.options.root, &ids[0]).unwrap();
        assert_eq!(record.stage, Stage::Prepared);
    }

    #[tokio::test]
    async fn ordinary_requeue_discards_old_delivery_but_claims_exact_new_message() {
        let mut f = fed(true).await;
        let at = f.queued.queued_at + chrono::Duration::seconds(1);
        f.queued.queued_at = at;
        f.queued.retry_message_at = Some(at);
        f.queued.attempt += 1;
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            &[f.queued.clone()],
            at,
            "ordinary-requeue",
        )
        .await
        .unwrap();
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert!(report.claims.is_empty());
        assert_eq!(report.stale, 1);
        f.message.queued_at = at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        f.fx.stores
            .queue
            .send(BULK, &f.message.encode())
            .await
            .unwrap();
        assert_eq!(
            pull(&f, &claims, Duration::from_secs(3600))
                .await
                .claims
                .len(),
            1
        );
    }

    #[tokio::test]
    async fn legacy_ordinary_rows_keep_their_unfenced_timestamp_contract() {
        let mut f = fed(true).await;
        f.queued.retry_message_at = None;
        f.queued.queued_at += chrono::Duration::seconds(1);
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            &[f.queued.clone()],
            f.queued.queued_at,
            "legacy-ordinary",
        )
        .await
        .unwrap();
        let claims = f.fx.tmp.path().join("claims");
        assert_eq!(
            pull(&f, &claims, Duration::from_secs(3600))
                .await
                .claims
                .len(),
            1
        );
    }

    #[tokio::test]
    async fn stale_parent_queue_delivery_cannot_be_adopted_as_deliberate_retry() {
        let f = fed(true).await;
        let next = usnm_ocr_local::boinc::next_attempt(&f.queued, Utc::now(), "boinc-0123456789ab")
            .unwrap();
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            &[next],
            Utc::now(),
            "explicit",
        )
        .await
        .unwrap();
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert!(report.claims.is_empty());
        assert!(!claims.join(format!("{DOC}.json")).exists());
    }

    #[tokio::test]
    async fn a_queued_page_goes_through_boinc_and_its_message_is_deleted() {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!(
            (report.claims.len(), report.released, report.stale),
            (1, 0, 0)
        );
        assert_eq!(
            report.claims[0].ledger,
            usnm_boinc::LedgerRow::from_queued(&f.queued)
        );
        // Hidden, not gone, so a node does not read the page too.
        assert!(f
            .fx
            .stores
            .queue
            .receive(BULK, Duration::from_secs(1))
            .await
            .unwrap()
            .is_none());
        assert_eq!(f.fx.stores.queue.approximate_count(BULK).await.unwrap(), 1);
        publish_claim(&f, &claims).await;

        f.fx.options.claims = Some(claims);
        let id = f.fx.export().await;
        let record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        assert_eq!(record.job.message, f.message);
        assert_eq!(record.plan, "pilot-test");
        assert_eq!(record.queued().unwrap(), f.queued);
        // The ledger already had the row: export wrote no second one.
        let after = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        assert_eq!(after.outstanding(DOC), Some(&f.queued));
        assert_eq!(
            f.fx.stores
                .curated
                .list("ocr-local/queued")
                .await
                .unwrap()
                .len(),
            1
        );
        // A replay is the same job.
        assert_eq!(f.fx.export().await, id);

        // Not published yet: the message must stay hidden.
        assert!(
            claim::finish(f.handoff.as_ref(), f.fx.stores.queue.as_ref(), &record)
                .await
                .is_err()
        );
        // Kept by a held trust scope (#835): settled, and the message still stays hidden.
        let mut kept = record.clone();
        kept.held = Some("scope eng/eng is held from publication: test".into());
        assert_eq!(
            claim::finish(f.handoff.as_ref(), f.fx.stores.queue.as_ref(), &kept)
                .await
                .unwrap(),
            claim::Ended::Held
        );
        assert_eq!(f.fx.stores.queue.approximate_count(BULK).await.unwrap(), 1);

        let files = f.fx.result(&id);
        f.fx.import(&id, &files).await.unwrap();
        let status = sync::run(
            &f.fx.state,
            "test-boinc",
            &f.fx.stores,
            &sync::Options::default(),
        )
        .await
        .unwrap();
        assert_eq!(status.last_run.imported, 1);
        assert!(status.last_run.rejected.is_empty());

        let record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        assert_eq!(record.stage, Stage::Published);
        let q = f.fx.stores.queue.as_ref();
        assert_eq!(
            claim::finish(f.handoff.as_ref(), q, &record).await.unwrap(),
            claim::Ended::Deleted
        );
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        // Again: nothing more to delete.
        assert_eq!(
            claim::finish(f.handoff.as_ref(), q, &record).await.unwrap(),
            claim::Ended::Already
        );
    }

    #[tokio::test]
    async fn a_page_without_a_cached_scan_is_left_hidden() {
        let f = fed(false).await;
        let report = pull(
            &f,
            &f.fx.tmp.path().join("claims"),
            Duration::from_secs(3600),
        )
        .await;
        // Nobody else reads the bulk queue: the unusable message stays hidden for the
        // lease rather than standing at the front, and is neither claimed nor sent back.
        assert_eq!(
            (
                report.claims.len(),
                report.received,
                report.released,
                report.hidden
            ),
            (0, 1, 0, 1)
        );
        assert_eq!(report.skipped.get("no_cached_scan"), Some(&1));
        assert!(f
            .fx
            .stores
            .queue
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .is_none());
        assert_eq!(f.fx.stores.queue.approximate_count(BULK).await.unwrap(), 1);
    }

    #[tokio::test]
    async fn an_unusable_bulk_front_does_not_block_the_pages_behind_it() {
        // 11 Nov 2026: ~14,000 unusable messages at the front of ocr-bulk kept the claim
        // from ever reaching the local English and German pages behind them.
        let f = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        let queue = f.fx.stores.queue.as_ref();
        // The fixture's own page was sent first; take it out of the line.
        let first = queue
            .receive(BULK, Duration::from_secs(3600))
            .await
            .unwrap()
            .unwrap();
        queue.delete(&first).await.unwrap();
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 1000..=1039, false).await;
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 2..=11, true).await;
        let opts = claim::Options {
            queues: vec![BULK.into()],
            max: 5,
            max_receives: 50,
            lease: Duration::from_secs(3600),
        };
        let report = pull_options(&f, &f.fx.tmp.path().join("claims"), None, &opts).await;
        assert_eq!(
            (
                report.claims.len(),
                report.received,
                report.hidden,
                report.released
            ),
            (5, 45, 40, 0)
        );
        assert_eq!(report.skipped.get("no_cached_scan"), Some(&40));
        assert!(!report.budget_spent);
        // A budget too small to get past the front says so, for the controller to go on.
        let g = fed(false).await;
        let report = pull_options(
            &g,
            &g.fx.tmp.path().join("claims"),
            None,
            &claim::Options {
                max: 1,
                max_receives: 1,
                ..opts.clone()
            },
        )
        .await;
        assert_eq!((report.claims.len(), report.received), (0, 1));
        assert!(report.budget_spent);
    }

    #[tokio::test]
    async fn a_settled_held_page_is_deleted_not_claimed() {
        let f = fed(true).await;
        let other = "0".repeat(64);
        let opts = claim::Options {
            queues: vec![BULK.into()],
            max: 5,
            max_receives: 10,
            lease: Duration::from_secs(3600),
        };
        // Another message for the page is not the settled one: it is claimed as before.
        let held: claim::HeldPages = [(DOC.to_string(), [other].into())].into();
        let report = pull_held(&f, &f.fx.tmp.path().join("a"), None, &opts, Some(&held)).await;
        assert_eq!((report.claims.len(), report.held), (1, 0));

        let g = fed(true).await;
        let digest = usnm_ocr_contract::boinc::sha256(g.message.encode().as_bytes());
        let held: claim::HeldPages = [(DOC.to_string(), [digest].into())].into();
        let report = pull_held(&g, &g.fx.tmp.path().join("b"), None, &opts, Some(&held)).await;
        assert_eq!(
            (report.claims.len(), report.held, report.received),
            (0, 1, 1)
        );
        assert_eq!(report.queues[0].held, 1);
        assert_eq!(g.fx.stores.queue.approximate_count(BULK).await.unwrap(), 0);

        // Settled whether or not this claim could use it: an English-only claim reading a
        // German page's settled message deletes it too, rather than hiding it again.
        let h = fed(true).await;
        let digest = usnm_ocr_contract::boinc::sha256(h.message.encode().as_bytes());
        let held: claim::HeldPages = [(DOC.to_string(), [digest].into())].into();
        let eng: BTreeSet<String> = ["eng".to_string()].into();
        let report = pull_held(
            &h,
            &h.fx.tmp.path().join("c"),
            Some(&eng),
            &opts,
            Some(&held),
        )
        .await;
        assert_eq!((report.claims.len(), report.held, report.hidden), (0, 1, 0));
        assert!(report.skipped.is_empty());
        assert_eq!(h.fx.stores.queue.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn every_plans_held_pages_list_is_read() {
        let f = fed(true).await;
        let (a, b, c) = ("a".repeat(64), "b".repeat(64), "c".repeat(64));
        assert!(claim::load_held_pages(f.handoff.as_ref())
            .await
            .unwrap()
            .is_none());
        for (plan, body) in [
            (
                "queue-feed-13",
                format!(r#"{{"schema_version":1,"pages":{{"{DOC}":["{a}"]}}}}"#),
            ),
            (
                "queue-feed-10",
                format!(r#"{{"schema_version":1,"pages":{{"{DOC}":["{b}"],"other":["{c}"]}}}}"#),
            ),
        ] {
            f.handoff
                .put(
                    &format!("{}{plan}.json", claim::HELD_PAGES_PREFIX),
                    body.into_bytes(),
                    "application/json",
                )
                .await
                .unwrap();
        }
        let held = claim::load_held_pages(f.handoff.as_ref())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(held[DOC], [a, b].into());
        assert_eq!(held["other"], [c].into());
    }

    #[test]
    fn held_pages_list_is_checked() {
        let digest = "a".repeat(64);
        let ok = format!(r#"{{"schema_version":1,"pages":{{"{DOC}":["{digest}"]}}}}"#);
        let held = claim::parse_held_pages(ok.as_bytes()).unwrap();
        assert!(held[DOC].contains(&digest));
        for bad in [
            r#"{"schema_version":2,"pages":{}}"#.to_string(),
            format!(r#"{{"schema_version":1,"pages":{{"{DOC}":["xyz"]}}}}"#),
            format!(r#"{{"schema_version":1,"pages":{{"{DOC}":[]}}}}"#),
            format!(r#"{{"schema_version":1,"pages":{{"../x":["{digest}"]}}}}"#),
            r#"{"schema_version":1,"pages":{},"extra":1}"#.to_string(),
        ] {
            assert!(claim::parse_held_pages(bad.as_bytes()).is_err(), "{bad}");
        }
    }

    #[tokio::test]
    async fn priority_scans_past_an_unusable_front_across_bounded_ticks() {
        let f = fed(true).await;
        let queue = f.fx.stores.queue.as_ref();
        for number in 2..=34 {
            let mut missing = f.message.clone();
            missing.page = format!("sn00000001/1900-01-01/ed-1/seq-{number}");
            queue.send(PRIORITY, &missing.encode()).await.unwrap();
        }
        queue.send(PRIORITY, &f.message.encode()).await.unwrap();
        let opts = claim::Options {
            queues: vec![PRIORITY.into()],
            max: 1,
            max_receives: 30,
            lease: Duration::from_secs(3600),
        };
        let dir = f.fx.tmp.path().join("claims");
        // Pages with no ledger row: unusable for a reason that can't only wait, so sent back.
        let first = pull_options(&f, &dir, None, &opts).await;
        assert_eq!(
            (first.claims.len(), first.received, first.released),
            (0, 30, 30)
        );
        let second = pull_options(&f, &dir, None, &opts).await;
        assert_eq!(
            (second.claims.len(), second.received, second.released),
            (1, 4, 3)
        );
        assert_eq!(second.claims[0].message().unwrap(), f.message);
        assert_eq!(queue.peek(PRIORITY, 32).await.unwrap().len(), 32);
    }

    #[tokio::test]
    async fn priority_hides_untrusted_pages_for_a_while_instead_of_sending_them_back() {
        let f = fed(true).await;
        let queue = f.fx.stores.queue.as_ref();
        queue.send(PRIORITY, &f.message.encode()).await.unwrap();
        let eng: BTreeSet<String> = ["eng".to_string()].into();
        let report = pull_options(
            &f,
            &f.fx.tmp.path().join("claims"),
            Some(&eng),
            &claim::Options {
                queues: vec![PRIORITY.into()],
                max: 1,
                max_receives: 30,
                lease: Duration::from_secs(3600),
            },
        )
        .await;
        // Hidden for PRIORITY_UNTRUSTED_HIDE (29 Nov): read once, not again on every step.
        assert_eq!(
            (
                report.claims.len(),
                report.received,
                report.released,
                report.hidden
            ),
            (0, 1, 0, 1)
        );
        assert!(queue.peek(PRIORITY, 32).await.unwrap().is_empty());
    }

    /// How [`RecordingQueue`]'s `extend` ends.
    #[derive(Debug, Default, Clone, Copy, PartialEq)]
    enum ExtendEnds {
        #[default]
        Forwarded,
        /// The queue says it can't move the lease, and changes nothing.
        Refused,
        /// The update is made, then the response is lost.
        ResponseLost,
    }

    /// Forwards to a queue and records each lease [`claim::pull`] asks `extend` for.
    #[derive(Debug)]
    struct RecordingQueue {
        inner: Arc<dyn usnm_store::queue::Queue>,
        extends: std::sync::Mutex<Vec<Duration>>,
        /// How many messages each `receive_many` asked for.
        reads: std::sync::Mutex<Vec<u32>>,
        ends: ExtendEnds,
    }
    #[async_trait::async_trait]
    impl usnm_store::queue::Queue for RecordingQueue {
        async fn receive(
            &self,
            queue: &str,
            visibility: Duration,
        ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
            self.inner.receive(queue, visibility).await
        }
        async fn receive_many(
            &self,
            queue: &str,
            visibility: Duration,
            n: u32,
        ) -> anyhow::Result<Vec<usnm_store::queue::Received>> {
            self.reads.lock().unwrap().push(n);
            let mut read = Vec::new();
            while read.len() < n as usize {
                match self.inner.receive(queue, visibility).await? {
                    Some(msg) => read.push(msg),
                    None => break,
                }
            }
            Ok(read)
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
        async fn peek(&self, queue: &str, n: u32) -> anyhow::Result<Vec<String>> {
            self.inner.peek(queue, n).await
        }
        async fn release(&self, msg: &usnm_store::queue::Received) -> anyhow::Result<()> {
            self.inner.release(msg).await
        }
        async fn extend(
            &self,
            msg: &usnm_store::queue::Received,
            visibility: Duration,
        ) -> anyhow::Result<usnm_store::queue::Received> {
            self.extends.lock().unwrap().push(visibility);
            match self.ends {
                ExtendEnds::Forwarded => self.inner.extend(msg, visibility).await,
                ExtendEnds::Refused => Err(usnm_store::queue::ExtendRefused(msg.id.clone()).into()),
                ExtendEnds::ResponseLost => {
                    self.inner.extend(msg, visibility).await?;
                    anyhow::bail!("update message: connection reset")
                }
            }
        }
    }

    /// Swap the fixture's queue for one that records what is asked of it.
    fn record(f: &mut Fed, ends: ExtendEnds) -> Arc<RecordingQueue> {
        let recording = Arc::new(RecordingQueue {
            inner: f.fx.stores.queue.clone(),
            extends: Default::default(),
            reads: Default::default(),
            ends,
        });
        f.fx.stores.queue = recording.clone() as Arc<dyn usnm_store::queue::Queue>;
        recording
    }

    #[tokio::test]
    async fn a_bulk_queue_is_read_many_at_a_time_never_past_the_claims_room() {
        let mut f = fed(false).await;
        let mut listed = HashSet::new();
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 1000..=1259, false).await;
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 2..=11, true).await;
        let recording = record(&mut f, ExtendEnds::Refused);
        let mut opts = claim::Options {
            queues: vec![BULK.into()],
            max: 150,
            max_receives: 265,
            lease: Duration::from_secs(3600),
        };
        // 261 unusable messages first (the fixture's own page has no scan here either).
        let report = pull_options(&f, &f.fx.tmp.path().join("claims"), None, &opts).await;
        assert_eq!((report.claims.len(), report.received), (4, 265));
        assert!(report.budget_spent);
        assert_eq!(*recording.reads.lock().unwrap(), [100, 100, 65]);
        recording.reads.lock().unwrap().clear();
        // Room for two claims: two messages are read, and the four behind them stay in line.
        opts.max = 2;
        let report = pull_options(&f, &f.fx.tmp.path().join("claims"), None, &opts).await;
        assert_eq!((report.claims.len(), report.received), (2, 2));
        assert_eq!(*recording.reads.lock().unwrap(), [2]);
        let queue = f.fx.stores.queue.as_ref();
        assert_eq!(queue.peek(BULK, 32).await.unwrap().len(), 4);
    }

    /// A claim that reads six messages at once and fails on the first. Returns the queue's
    /// texts before it and the queue after it.
    async fn fails_on_the_first_of_six(f: &mut Fed, ends: ExtendEnds) -> Vec<String> {
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        queue_many(f, &mut listed, BULK, Reason::Bulk, 2..=6, true).await;
        let before = f.fx.stores.queue.peek(BULK, 32).await.unwrap();
        assert_eq!(before.len(), 6);
        record(f, ends);
        let out = f.fx.tmp.path().join("claims");
        // The first page's claim file can't be written: a directory has its name.
        std::fs::create_dir_all(out.join(format!("{DOC}.json")).join("in-the-way")).unwrap();
        let snapshot = Snapshot::load(&f.fx.state, f.fx.stores.reference.as_ref())
            .await
            .unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let (_, list) = newest_fetched(f.fx.stores.out.as_ref(), "v1")
            .await
            .unwrap();
        let mut report = claim::Report::default();
        let failed = claim::pull(
            &claim::Sources {
                queue: f.fx.stores.queue.as_ref(),
                snapshot: &snapshot,
                ledger: &ledger,
                fetched: &list,
                installed: &usnm_boinc::installed_models(),
                languages: None,
                held: None,
            },
            &claim::Options {
                queues: vec![BULK.into()],
                max: 50,
                max_receives: 50,
                lease: Duration::from_secs(3600),
            },
            &out,
            &mut report,
        )
        .await;
        assert!(failed.is_err());
        // Six were read in one go, and one was judged.
        assert_eq!((report.claims.len(), report.received), (0, 1));
        before
    }

    #[tokio::test]
    async fn a_claim_that_fails_part_way_through_a_read_sends_the_rest_back() {
        let mut f = fed(true).await;
        let before = fails_on_the_first_of_six(&mut f, ExtendEnds::Refused).await;
        // The five the claim never reached can be read again now.
        let after = f.fx.stores.queue.peek(BULK, 32).await.unwrap();
        assert_eq!(after, before[1..]);
    }

    #[tokio::test]
    async fn a_claim_that_fails_part_way_through_a_read_shortens_the_rests_leases() {
        let mut f = fed(true).await;
        let before = fails_on_the_first_of_six(&mut f, ExtendEnds::Forwarded).await;
        // Hidden for one more second, not the hour, and then where they were.
        tokio::time::sleep(Duration::from_millis(1200)).await;
        let after = f.fx.stores.queue.peek(BULK, 32).await.unwrap();
        assert_eq!(after, before[1..]);
    }

    #[tokio::test]
    async fn a_message_whose_lease_ran_out_before_it_was_judged_is_not_claimed() {
        let f = fed(true).await;
        let opts = claim::Options {
            queues: vec![BULK.into()],
            max: 3,
            max_receives: 3,
            lease: Duration::ZERO,
        };
        let report = pull_options(&f, &f.fx.tmp.path().join("claims"), None, &opts).await;
        assert!(report.claims.is_empty());
        // Every message read counts against the limit, also those dropped with the first.
        assert_eq!(report.received, 3);
    }

    #[tokio::test]
    async fn priority_hides_ask_for_five_minutes_or_an_hour() {
        // The lease each wait asks for, not only that the message is hidden: it was received
        // with an hour's lease, so a missing extend would look the same from the queue.
        assert_eq!(claim::PRIORITY_NO_SCAN_HIDE, Duration::from_secs(300));
        assert_eq!(claim::PRIORITY_UNTRUSTED_HIDE, Duration::from_secs(3600));
        let eng: BTreeSet<String> = ["eng".to_string()].into();
        for (cached, languages, why, secs) in [
            (false, None, "no_cached_scan", 300),
            (true, Some(&eng), "untrusted_language", 3600),
        ] {
            let mut f = fed(cached).await;
            let recording = Arc::new(RecordingQueue {
                inner: f.fx.stores.queue.clone(),
                extends: Default::default(),
                reads: Default::default(),
                ends: ExtendEnds::Forwarded,
            });
            f.fx.stores.queue = recording.clone() as Arc<dyn usnm_store::queue::Queue>;
            f.fx.stores
                .queue
                .send(PRIORITY, &f.message.encode())
                .await
                .unwrap();
            let report = pull_options(
                &f,
                &f.fx.tmp.path().join("claims"),
                languages,
                &claim::Options {
                    queues: vec![PRIORITY.into()],
                    max: 1,
                    max_receives: 1,
                    lease: Duration::from_secs(3600),
                },
            )
            .await;
            assert_eq!((report.hidden, report.released), (1, 0), "{why}");
            assert_eq!(report.skipped.get(why), Some(&1), "{why}");
            assert_eq!(
                *recording.extends.lock().unwrap(),
                vec![Duration::from_secs(secs)],
                "{why}"
            );
        }
    }

    #[tokio::test]
    async fn a_priority_hide_with_an_unknown_outcome_is_not_sent_back() {
        // An update that may have been made (its response lost) must not be followed by a
        // send-back, which would leave a second copy: it counts as hidden, and the message
        // comes back when its lease runs out. Only a queue that refused to move the lease
        // sends the message back.
        for (ends, released, hidden) in [
            (ExtendEnds::ResponseLost, 0, 1),
            (ExtendEnds::Refused, 1, 0),
        ] {
            let mut f = fed(false).await;
            let inner = f.fx.stores.queue.clone();
            f.fx.stores.queue = Arc::new(RecordingQueue {
                inner: inner.clone(),
                extends: Default::default(),
                reads: Default::default(),
                ends,
            }) as Arc<dyn usnm_store::queue::Queue>;
            inner.send(PRIORITY, &f.message.encode()).await.unwrap();
            let report = pull_options(
                &f,
                &f.fx.tmp.path().join("claims"),
                None,
                &claim::Options {
                    queues: vec![PRIORITY.into()],
                    max: 1,
                    max_receives: 1,
                    lease: Duration::from_secs(3600),
                },
            )
            .await;
            assert_eq!(
                (report.released, report.hidden),
                (released, hidden),
                "{ends:?}"
            );
            // One copy either way.
            assert_eq!(
                inner.approximate_count(PRIORITY).await.unwrap(),
                1,
                "{ends:?}"
            );
        }
    }

    #[tokio::test]
    async fn priority_does_not_claim_pages_without_cached_scans() {
        let f = fed(false).await;
        let queue = f.fx.stores.queue.as_ref();
        queue.send(PRIORITY, &f.message.encode()).await.unwrap();
        let report = pull_options(
            &f,
            &f.fx.tmp.path().join("claims"),
            None,
            &claim::Options {
                queues: vec![PRIORITY.into()],
                max: 1,
                max_receives: 1,
                lease: Duration::from_secs(3600),
            },
        )
        .await;
        // Hidden for a few minutes (PRIORITY_NO_SCAN_HIDE), not claimed and not sent back.
        assert_eq!(
            (
                report.claims.len(),
                report.received,
                report.released,
                report.hidden
            ),
            (0, 1, 0, 1)
        );
        assert!(queue
            .receive(PRIORITY, Duration::from_secs(60))
            .await
            .unwrap()
            .is_none());
        assert_eq!(
            claim::priority_hide("no_cached_scan"),
            Some(claim::PRIORITY_NO_SCAN_HIDE)
        );
        assert_eq!(
            claim::priority_hide("untrusted_language"),
            Some(claim::PRIORITY_UNTRUSTED_HIDE)
        );
        // Anything else unusable still goes back for the next reader.
        assert_eq!(claim::priority_hide("ledger_mismatch"), None);
    }

    /// Queue pages `seqs` of the fixture's title on `queue`, each with a ledger row,
    /// and list the fetched ones on the fetched-scans list (with the fixture's page).
    async fn queue_many(
        f: &Fed,
        listed: &mut HashSet<Fetched>,
        queue: &str,
        reason: Reason,
        seqs: std::ops::RangeInclusive<u32>,
        fetched_scan: bool,
    ) {
        let mut rows = Vec::new();
        let mut texts = Vec::new();
        for seq in seqs {
            let mut message = f.message.clone();
            message.page = format!("sn00000001/1900-01-01/ed-1/seq-{seq}");
            message.reason = reason;
            let doc_id = format!("sn00000001_1900-01-01_ed-1_seq-{seq}");
            rows.push(ledger::Queued {
                doc_id: doc_id.clone(),
                reason: reason.as_str().into(),
                ..f.queued.clone()
            });
            if fetched_scan {
                listed.insert(Fetched {
                    batch: "test_pilot".into(),
                    doc_id,
                });
            }
            texts.push(message.encode());
        }
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            &rows,
            f.queued.queued_at,
            &format!("seed-test-{queue}-{}", rows.len()),
        )
        .await
        .unwrap();
        for text in texts {
            f.fx.stores.queue.send(queue, &text).await.unwrap();
        }
        f.fx.stores
            .out
            .put(
                &fetched::path("v1", "node3", "20261016T000000Z"),
                fetched::encode("v1", listed).unwrap(),
                "application/octet-stream",
            )
            .await
            .unwrap();
    }

    fn claimed_from(report: &claim::Report, queue: &str) -> usize {
        report.claims.iter().filter(|c| c.queue == queue).count()
    }

    fn priority_first(max: usize) -> claim::Options {
        claim::Options {
            queues: vec![PRIORITY.into(), BULK.into()],
            max,
            max_receives: max * 3,
            lease: Duration::from_secs(3600),
        }
    }

    #[tokio::test]
    async fn unclaimable_priority_does_not_starve_bulk() {
        // #1057: 500 user requests whose scans aren't fetched yet, read first, used to
        // spend the whole receive budget, so bulk was never read.
        let f = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1000..=1499, false).await;
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 2..=200, true).await;
        let report = pull_options(
            &f,
            &f.fx.tmp.path().join("claims"),
            None,
            &priority_first(100),
        )
        .await;
        assert_eq!(report.claims.len(), 100);
        assert_eq!(claimed_from(&report, BULK), 100);
        assert_eq!(
            report.queues,
            vec![
                claim::QueueReport {
                    queue: PRIORITY.into(),
                    claimed: 0,
                    received: 300,
                    released: 0,
                    stale: 0,
                    held: 0,
                    hidden: 300,
                },
                claim::QueueReport {
                    queue: BULK.into(),
                    claimed: 100,
                    received: 100,
                    released: 0,
                    stale: 0,
                    held: 0,
                    hidden: 0,
                },
            ]
        );
        assert_eq!(
            (report.received, report.released, report.stale),
            (400, 0, 0)
        );
        // Every unclaimable request is still on the queue: the 300 read are hidden for
        // PRIORITY_NO_SCAN_HIDE (29 Nov), so the next step reads the others, not these again.
        let queue = f.fx.stores.queue.as_ref();
        assert_eq!(queue.approximate_count(PRIORITY).await.unwrap(), 500);
        assert_eq!(queue.peek(PRIORITY, 32).await.unwrap().len(), 32);
    }

    #[tokio::test]
    async fn claimable_priority_goes_first_and_bulk_fills_the_rest() {
        let f = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        // Unfetched requests ahead of fetched ones, as on the live queue.
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1000..=1019, false).await;
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1100..=1129, true).await;
        queue_many(&f, &mut listed, BULK, Reason::Bulk, 2..=200, true).await;
        let report = pull_options(
            &f,
            &f.fx.tmp.path().join("claims"),
            None,
            &priority_first(100),
        )
        .await;
        assert_eq!(report.claims.len(), 100);
        assert_eq!(claimed_from(&report, PRIORITY), 30);
        // The fixture's own bulk page was sent first, so it is among the 70.
        assert_eq!(claimed_from(&report, BULK), 70);
        assert!(report.claims[..30].iter().all(|c| c.queue == PRIORITY));
        // The 20 unfetched ones are hidden for a few minutes, none sent back (29 Nov).
        assert_eq!(
            (
                report.queues[0].received,
                report.queues[0].released,
                report.queues[0].hidden
            ),
            (50, 0, 20)
        );
        assert_eq!(report.queues[1].received, 70);

        // Bulk first: priority is read only for what bulk leaves, as in plan queue-feed-7.
        let g = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        queue_many(&g, &mut listed, PRIORITY, Reason::User, 1100..=1129, true).await;
        queue_many(&g, &mut listed, BULK, Reason::Bulk, 2..=200, true).await;
        let opts = claim::Options {
            queues: vec![BULK.into(), PRIORITY.into()],
            ..priority_first(100)
        };
        let report = pull_options(&g, &g.fx.tmp.path().join("claims"), None, &opts).await;
        assert_eq!(claimed_from(&report, BULK), 100);
        assert_eq!(claimed_from(&report, PRIORITY), 0);
    }

    #[tokio::test]
    async fn each_queue_stops_at_its_own_budget() {
        let f = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1000..=1049, false).await;
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1100..=1109, true).await;
        let report = pull_options(
            &f,
            &f.fx.tmp.path().join("claims"),
            None,
            &priority_first(5),
        )
        .await;
        // 15 receives on priority, all unfetched; bulk (one usable page) still gets its own 15.
        assert_eq!(
            (
                report.queues[0].received,
                report.queues[0].hidden,
                report.queues[0].claimed
            ),
            (15, 15, 0)
        );
        // Hidden for a few minutes, so the next step reads past them to the fetched ones.
        let next = pull_options(
            &f,
            &f.fx.tmp.path().join("claims2"),
            None,
            &priority_first(5),
        )
        .await;
        assert_eq!(claimed_from(&next, PRIORITY), 0);
        assert_eq!(next.queues[0].hidden, 15);
        assert_eq!(
            (report.queues[1].received, report.queues[1].claimed),
            (1, 1)
        );
        assert_eq!(report.claims.len(), 1);
    }

    #[tokio::test]
    async fn a_user_request_outside_the_damage_manifest_is_exported_from_its_claim() {
        // #1055: a queued user request is in no prefetch manifest; its job comes from the
        // claim, and its scan (in the fetcher's buffer set) is checked against its sidecar.
        let mut f = fed(true).await;
        let mut listed: HashSet<Fetched> = [Fetched {
            batch: "test_pilot".into(),
            doc_id: DOC.into(),
        }]
        .into();
        queue_many(&f, &mut listed, PRIORITY, Reason::User, 1000..=1000, true).await;
        let page = "sn00000001/1900-01-01/ed-1/seq-1000";
        let doc = "sn00000001_1900-01-01_ed-1_seq-1000";
        let scans = f.fx.options.scans.clone();
        let fixture = ["keep", "buffer"]
            .iter()
            .map(|set| {
                scans
                    .join(set)
                    .join("test_pilot/sn00000001/1900-01-01/1/1.jpg")
            })
            .find(|p| p.exists())
            .expect("the fixture's scan");
        let to = scans.join("buffer/test_pilot/sn00000001/1900-01-01/1/1000.jpg");
        std::fs::create_dir_all(to.parent().unwrap()).unwrap();
        std::fs::copy(&fixture, &to).unwrap();
        let mut side: serde_json::Value =
            serde_json::from_slice(&std::fs::read(format!("{}.json", fixture.display())).unwrap())
                .unwrap();
        side["doc_id"] = doc.into();
        std::fs::write(
            format!("{}.json", to.display()),
            serde_json::to_vec(&side).unwrap(),
        )
        .unwrap();

        let claims = f.fx.tmp.path().join("claims");
        let opts = claim::Options {
            queues: vec![PRIORITY.into()],
            max: 1,
            max_receives: 3,
            lease: Duration::from_secs(3600),
        };
        let report = pull_options(&f, &claims, None, &opts).await;
        assert_eq!(report.claims.len(), 1);
        assert_eq!(report.claims[0].message().unwrap().page, page);

        // The damage manifest has only the fixture's page.
        let manifest = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&f.fx.options.manifest).unwrap(),
        ))
        .unwrap();
        assert!(manifest.iter().all(|r| r.doc_id != doc));

        std::fs::write(&f.fx.options.pages, page).unwrap();
        f.fx.options.claims = Some(claims.clone());
        let id = f.fx.export().await;
        let record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        assert_eq!(record.job.message.page, page);
        assert_eq!(record.job.message.reason, Reason::User);
        assert_eq!(record.job.batch_version, 1);
        assert_eq!(record.stage, Stage::Reserved);
        assert!(record.ledger.is_some());

        // A claim whose message names another batch is refused.
        f.fx.options.batch = "test_other".into();
        assert!(usnm_boinc::export(
            &f.fx.options,
            &f.fx.state,
            f.fx.stores.curated.as_ref(),
            f.fx.stores.reference.as_ref(),
        )
        .await
        .is_err());
    }

    #[tokio::test]
    async fn a_page_outside_the_trusted_languages_is_not_claimed() {
        // The fixture page is German; trust calibrated for English only must not claim it,
        // or collect would hold it back. On the bulk queue it stays hidden for the lease.
        let f = fed(true).await;
        let eng: BTreeSet<String> = ["eng".to_string()].into();
        let report = pull_languages(
            &f,
            &f.fx.tmp.path().join("claims"),
            Duration::from_secs(3600),
            Some(&eng),
        )
        .await;
        assert_eq!(
            (
                report.claims.len(),
                report.received,
                report.released,
                report.hidden
            ),
            (0, 1, 0, 1)
        );
        assert_eq!(report.skipped.get("untrusted_language"), Some(&1));
        assert_eq!(f.fx.stores.queue.approximate_count(BULK).await.unwrap(), 1);
    }

    #[tokio::test]
    async fn a_page_in_a_trusted_language_is_claimed() {
        let f = fed(true).await;
        let deu: BTreeSet<String> = ["deu".to_string(), "eng".to_string()].into();
        let report = pull_languages(
            &f,
            &f.fx.tmp.path().join("claims"),
            Duration::from_secs(3600),
            Some(&deu),
        )
        .await;
        assert_eq!(
            (report.claims.len(), report.released, report.stale),
            (1, 0, 0)
        );
    }

    #[tokio::test]
    async fn a_page_that_failed_for_good_is_dead_lettered() {
        // #1154: the dead letter goes to ocr-deadletter and the message is deleted, so the page
        // (which would come back as the same job and workunit) isn't taken again.
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        assert_eq!(
            claim::dead_letter(
                f.handoff.as_ref(),
                q,
                DOC,
                "BOINC workunit failed for good",
                Some(&f.message)
            )
            .await
            .unwrap(),
            claim::DeadLettered::Done
        );
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        let letter = usnm_ocr_contract::message::decode_dead_letter(&letters[0]).unwrap();
        assert_eq!(
            letter.cause,
            Some(usnm_ocr_contract::message::Cause::Permanent)
        );
        assert_eq!(letter.from, BULK);
        assert_eq!(letter.message.as_ref(), Some(&f.message));
        // Again: the claim is ended, nothing more goes.
        assert_eq!(
            claim::dead_letter(f.handoff.as_ref(), q, DOC, "again", None)
                .await
                .unwrap(),
            claim::DeadLettered::Already
        );
        assert_eq!(
            q.peek(usnm_store::queue::DEADLETTER, 32)
                .await
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            claim::release(f.handoff.as_ref(), q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Already
        );
    }

    /// Forwards to a queue, but its first `failures` deletes end with the connection gone.
    #[derive(Debug)]
    struct DeleteFails {
        inner: Arc<dyn usnm_store::queue::Queue>,
        failures: std::sync::Mutex<usize>,
    }
    #[async_trait::async_trait]
    impl usnm_store::queue::Queue for DeleteFails {
        async fn receive(
            &self,
            queue: &str,
            visibility: Duration,
        ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
            self.inner.receive(queue, visibility).await
        }
        async fn delete(&self, msg: &usnm_store::queue::Received) -> anyhow::Result<()> {
            {
                let mut left = self.failures.lock().unwrap();
                if *left > 0 {
                    *left -= 1;
                    anyhow::bail!("delete message: connection reset");
                }
            }
            self.inner.delete(msg).await
        }
        async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
            self.inner.send(queue, text).await
        }
        async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
            self.inner.approximate_count(queue).await
        }
    }

    #[tokio::test]
    async fn a_dead_letter_whose_delete_failed_is_not_sent_again() {
        // #1698: the controller tries a failed step again, in smaller groups at first.
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        let failing = DeleteFails {
            inner: f.fx.stores.queue.clone(),
            failures: 2.into(),
        };
        let send = || {
            claim::dead_letter(
                f.handoff.as_ref(),
                &failing,
                DOC,
                "failed for good",
                Some(&f.message),
            )
        };
        for _ in 0..2 {
            let error = send().await.unwrap_err();
            assert!(error.to_string().contains("connection reset"), "{error}");
            assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        }
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Done);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        let letter = usnm_ocr_contract::message::decode_dead_letter(&letters[0]).unwrap();
        assert_eq!(letter.message.as_ref(), Some(&f.message));
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Already);
    }

    /// While `broken`, a queue refuses sends and a store refuses to overwrite a dead letter's receipt.
    #[derive(Debug)]
    struct Unreliable<T> {
        inner: T,
        broken: AtomicBool,
    }
    #[async_trait::async_trait]
    impl usnm_store::queue::Queue for Unreliable<Arc<dyn usnm_store::queue::Queue>> {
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
            anyhow::ensure!(!self.broken.load(Ordering::SeqCst), "send: queue is full");
            self.inner.send(queue, text).await
        }
        async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
            self.inner.approximate_count(queue).await
        }
    }
    #[async_trait::async_trait]
    impl ObjectStore for Unreliable<Arc<dyn ObjectStore>> {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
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
            if path.starts_with("claims/dead-letter-sent/") && self.broken.load(Ordering::SeqCst) {
                return Err(usnm_store::StoreError::Io("receipt not written".into()));
            }
            self.inner.put(path, body, content_type).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
            self.inner.list(prefix).await
        }
    }

    #[tokio::test]
    async fn a_dead_letter_the_queue_refused_is_sent_by_the_next_try() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        let queue = Unreliable {
            inner: f.fx.stores.queue.clone(),
            broken: true.into(),
        };
        let send =
            || claim::dead_letter(f.handoff.as_ref(), &queue, DOC, "failed", Some(&f.message));
        for _ in 0..2 {
            let error = send().await.unwrap_err();
            assert!(error.to_string().contains("queue is full"), "{error}");
        }
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        queue.broken.store(false, Ordering::SeqCst);
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Done);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn a_dead_letter_that_may_have_gone_is_not_sent_again() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        let store = Unreliable {
            inner: f.handoff.clone(),
            broken: true.into(),
        };
        let queue = DeleteFails {
            inner: f.fx.stores.queue.clone(),
            failures: 1.into(),
        };
        let send = || claim::dead_letter(&store, &queue, DOC, "failed", Some(&f.message));
        // The letter went. Neither that nor the end of its message was recorded.
        let error = send().await.unwrap_err().to_string();
        assert!(error.contains("connection reset"), "{error}");
        assert!(error.contains("receipt not written"), "{error}");
        store.broken.store(false, Ordering::SeqCst);
        for _ in 0..2 {
            let error = send().await.unwrap_err();
            assert!(error.to_string().contains("may have been sent"), "{error}");
        }
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        // An operator finds the letter and says so. The next try only deletes the message.
        let receipts = f.handoff.list("claims/dead-letter-sent").await.unwrap();
        let [path] = &receipts[..] else {
            panic!("{receipts:?}");
        };
        let receipt = String::from_utf8(f.handoff.get(path).await.unwrap().unwrap()).unwrap();
        let settled = receipt.replace(r#""state": "sending""#, r#""state": "sent""#);
        assert_ne!(settled, receipt);
        f.handoff
            .put(path, settled.into_bytes(), "application/json")
            .await
            .unwrap();
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Done);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn a_dead_letter_whose_message_is_gone_needs_no_receipt() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let store = Unreliable {
            inner: f.handoff.clone(),
            broken: true.into(),
        };
        let q = f.fx.stores.queue.as_ref();
        let send = || claim::dead_letter(&store, q, DOC, "failed", Some(&f.message));
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Done);
        assert_eq!(send().await.unwrap(), claim::DeadLettered::Already);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
    }

    #[tokio::test]
    async fn a_claimed_page_whose_jp2_loc_holds_cut_short_is_dead_lettered_by_doc_id() {
        // #1457: never exported, so there is no job to name; the dead letter says why.
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let sha = usnm_ocr_contract::boinc::sha256(report.claims[0].text.as_bytes());
        let root = f.fx.tmp.path();
        let step = |entry: String| {
            claim::cli::run(claim::cli::ClaimCommands::DeadLetter {
                handoff_url: root.join("handoff").to_str().unwrap().into(),
                queue_url: root.join("queue").to_str().unwrap().into(),
                jobs: vec![],
                source_truncated: vec![entry],
                supersedes_failed_job: None,
                curated_url: None,
                confirm_message_sha256: None,
            })
        };
        let q = f.fx.stores.queue.as_ref();
        // Not the message claimed (the page was claimed again since), or no message named:
        // nothing goes.
        for entry in [format!("{DOC}:{}", "0".repeat(64)), DOC.into()] {
            assert!(step(entry).await.is_err());
        }
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        step(format!("{DOC}:{sha}")).await.unwrap();
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        let letters = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(letters.len(), 1);
        let letter = usnm_ocr_contract::message::decode_dead_letter(&letters[0]).unwrap();
        assert_eq!(
            letter.cause,
            Some(usnm_ocr_contract::message::Cause::Permanent)
        );
        assert_eq!(letter.error, claim::SOURCE_TRUNCATED);
        assert_eq!(letter.message.as_ref(), Some(&f.message));
        // The controller retries a step that failed: nothing more goes.
        step(format!("{DOC}:{sha}")).await.unwrap();
        assert_eq!(
            q.peek(usnm_store::queue::DEADLETTER, 32)
                .await
                .unwrap()
                .len(),
            1
        );
    }

    #[tokio::test]
    async fn a_newer_claim_of_the_page_is_not_dead_lettered() {
        // The failed job's message differs from the claim's (the page was claimed again).
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let mut older = f.message.clone();
        older.queued_at = "2026-01-01T00:00:00.000000Z".into();
        let q = f.fx.stores.queue.as_ref();
        assert!(
            claim::dead_letter(f.handoff.as_ref(), q, DOC, "x", Some(&older))
                .await
                .is_err()
        );
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
    }

    #[tokio::test]
    async fn a_released_claim_is_not_dead_lettered() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        assert_eq!(
            claim::release(f.handoff.as_ref(), q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Released
        );
        assert!(claim::dead_letter(f.handoff.as_ref(), q, DOC, "x", None)
            .await
            .is_err());
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
    }

    #[tokio::test]
    async fn a_dead_letter_whose_lease_ran_out_stays_unsettled() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(1)).await;
        publish_claim(&f, &claims).await;
        tokio::time::sleep(Duration::from_millis(1500)).await;
        let q = f.fx.stores.queue.as_ref();
        // The lease ran out: the message is back on its queue.
        assert_eq!(q.peek(BULK, 32).await.unwrap().len(), 1);
        for _ in 0..2 {
            assert_eq!(
                claim::dead_letter(f.handoff.as_ref(), q, DOC, "failed for good", None)
                    .await
                    .unwrap(),
                claim::DeadLettered::LeaseLost
            );
        }
        // One dead letter only, and the copy is still there for the operator.
        assert_eq!(
            q.peek(usnm_store::queue::DEADLETTER, 32)
                .await
                .unwrap()
                .len(),
            1
        );
        assert_eq!(q.peek(BULK, 32).await.unwrap().len(), 1);
    }

    /// The page's `permanent` dead letter of `message`, as `ocr-sync` drains it into the ledger.
    async fn settle(f: &Fed, message: &OcrMessage, source: String, at: chrono::DateTime<Utc>) {
        ledger::write_outcomes(
            f.fx.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: DOC.into(),
                outcome: ledger::DEAD_LETTERED.into(),
                cause: Some("permanent".into()),
                kind: None,
                source,
                at,
                run: "sync".into(),
                message_sha256: Some(usnm_ocr_contract::boinc::sha256(
                    &serde_json::to_vec(message).unwrap(),
                )),
            }],
            at,
            &format!("sync-{}", at.timestamp_micros()),
        )
        .await
        .unwrap();
    }

    /// The page's next attempt, queued at `at`, then claimed into `dir` for `lease`; its claim
    /// replaces the page's last one in the hand-off container.
    async fn requeue(
        f: &mut Fed,
        at: chrono::DateTime<Utc>,
        dir: &str,
        lease: Duration,
    ) -> OcrMessage {
        f.queued.queued_at = at;
        f.queued.retry_message_at = Some(at);
        f.queued.attempt += 1;
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            std::slice::from_ref(&f.queued),
            at,
            &format!("requeue-{}", at.timestamp_micros()),
        )
        .await
        .unwrap();
        let newer = OcrMessage {
            queued_at: at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
            ..f.message.clone()
        };
        f.fx.stores.queue.send(BULK, &newer.encode()).await.unwrap();
        let dir = f.fx.tmp.path().join(dir);
        assert_eq!(pull(f, &dir, lease).await.claims.len(), 1);
        publish_claim(f, &dir).await;
        newer
    }

    /// #1417: the page's job failed for good and, with `dead_lettered`, its claim was
    /// dead-lettered and drained into the ledger. Then the next attempt was queued, claimed
    /// for `lease`, and its claim replaced the old one. Returns the failed job and the newer
    /// message.
    async fn superseded(
        dead_lettered: bool,
        lease: Duration,
    ) -> (Fed, usnm_boinc::Record, OcrMessage) {
        superseded_cut(dead_lettered, lease, false, None).await
    }

    /// [`superseded`], with the failed job read with the column cut or not, and the next
    /// attempt queued as a column-cut re-read of list `reread` (#2122) or not.
    async fn superseded_cut(
        dead_lettered: bool,
        lease: Duration,
        column_cut: bool,
        reread: Option<String>,
    ) -> (Fed, usnm_boinc::Record, OcrMessage) {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        f.fx.options.claims = Some(claims);
        f.fx.options.column_cut = column_cut;
        let id = f.fx.export().await;
        f.fx.options.column_cut = false;
        let mut failed = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        failed.stage = Stage::Failed;
        failed.error = Some("BOINC workunit failed for good: page deadline 600 s".into());
        let first = f.queued.queued_at;
        if dead_lettered {
            let q = f.fx.stores.queue.as_ref();
            claim::dead_letter(
                f.handoff.as_ref(),
                q,
                DOC,
                failed.error.as_deref().unwrap(),
                Some(&f.message),
            )
            .await
            .unwrap();
            let letter = q
                .receive(usnm_store::queue::DEADLETTER, Duration::from_secs(60))
                .await
                .unwrap()
                .unwrap();
            q.delete(&letter).await.unwrap();
            settle(
                &f,
                &f.message,
                letter.id,
                first + chrono::Duration::seconds(1),
            )
            .await;
        }
        f.queued.column_cut_reread = reread;
        let newer = requeue(
            &mut f,
            first + chrono::Duration::seconds(2),
            "claims2",
            lease,
        )
        .await;
        (f, failed, newer)
    }

    /// The stale-claim case (13 Dec 2026): the page's job was published and the ledger shows
    /// the page imported at `imported`, after its first message; with `requeued`, the page was
    /// queued again at that time and claimed into the hand-off container. Returns the published
    /// journal, which is in the hand-off container, and the old message's sha256.
    async fn settled(imported: i64, requeued: Option<i64>) -> (Fed, usnm_boinc::Record, String) {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let old = handoff_claim(&f).await;
        let sha = usnm_ocr_contract::boinc::sha256(old.text.as_bytes());
        f.fx.options.claims = Some(claims);
        let id = f.fx.export().await;
        let mut record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        record.stage = Stage::Published;
        f.handoff
            .put(
                &format!("dispatch/jobs/{id}/record.json"),
                serde_json::to_vec(&record).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let first = f.queued.queued_at;
        let at = first + chrono::Duration::seconds(imported);
        ledger::write_outcomes(
            f.fx.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: DOC.into(),
                outcome: ledger::IMPORTED.into(),
                cause: None,
                kind: None,
                source: "boinc-part".into(),
                at,
                run: "sync".into(),
                message_sha256: None,
            }],
            at,
            &format!("sync-{}", at.timestamp_micros()),
        )
        .await
        .unwrap();
        if let Some(requeued) = requeued {
            requeue(
                &mut f,
                first + chrono::Duration::seconds(requeued),
                "claims2",
                Duration::from_secs(3600),
            )
            .await;
        }
        (f, record, sha)
    }

    #[tokio::test]
    async fn a_published_claim_imported_before_its_page_was_queued_again_is_retired_once_confirmed()
    {
        let (f, record, sha) = settled(1, Some(2)).await;
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let id = record.job.id.as_str();
        let path = claim::retired_path(id, &sha);
        let newer = handoff_claim(&f).await;
        let queued = f.fx.stores.queue.approximate_count(BULK).await.unwrap();
        // A dry run says so and writes nothing.
        let dry = claim::retire_settled(f.handoff.as_ref(), &ledger, DOC, &sha, id, false)
            .await
            .unwrap();
        assert_eq!(dry, claim::RetiredDone::Retirable);
        assert!(f.handoff.get(&path).await.unwrap().is_none());
        let done = claim::retire_settled(f.handoff.as_ref(), &ledger, DOC, &sha, id, true)
            .await
            .unwrap();
        assert_eq!(done, claim::RetiredDone::Retired);
        let receipt: claim::Retired =
            serde_json::from_slice(&f.handoff.get(&path).await.unwrap().unwrap()).unwrap();
        assert_eq!(
            (
                receipt.doc_id.as_str(),
                receipt.job.as_str(),
                receipt.message_sha256.as_str()
            ),
            (DOC, id, sha.as_str())
        );
        assert_eq!(receipt.import_source, "boinc-part");
        // Again, confirmed or not: already done. The newer claim and its message are untouched.
        for confirm in [true, false] {
            assert_eq!(
                claim::retire_settled(f.handoff.as_ref(), &ledger, DOC, &sha, id, confirm)
                    .await
                    .unwrap(),
                claim::RetiredDone::Already
            );
        }
        assert_eq!(handoff_claim(&f).await, newer);
        assert_eq!(
            f.fx.stores.queue.approximate_count(BULK).await.unwrap(),
            queued
        );
        // The summary lists each claim with what was done or why not.
        let other = "0".repeat(64);
        let body = claim::retire_all(
            f.handoff.as_ref(),
            &ledger,
            &[(DOC, sha.as_str(), id), (DOC, other.as_str(), id)],
            true,
            "n1",
            None,
            None,
            &[],
            &[],
            None,
        )
        .await;
        assert_eq!(body["nonce"], "n1");
        assert_eq!(body["settled"][0]["done"], "already_retired");
        assert_eq!(body["settled"][1]["done"], "retired");
        assert_eq!(body["counts"]["refused"], 0);
        // The re-read: settled only as this very claim (sha256 and claimed_at), then its
        // already_imported outcome is in the ledger and its message deleted.
        let newer_sha = usnm_ocr_contract::boinc::sha256(newer.text.as_bytes());
        let q = f.fx.stores.queue.as_ref();
        let curated = f.fx.stores.curated.as_ref();
        let handoff = f.handoff.clone();
        let (ledger_ref, sha_ref, newer_ref) = (&ledger, &sha, &newer_sha);
        let settle = |at: String| {
            let handoff = handoff.clone();
            async move {
                claim::retire_all(
                    handoff.as_ref(),
                    ledger_ref,
                    &[(DOC, sha_ref.as_str(), id)],
                    true,
                    "n3",
                    Some(q),
                    Some(curated),
                    &[(DOC, newer_ref.as_str(), at.as_str(), id)],
                    &[],
                    None,
                )
                .await
            }
        };
        // A ledger whose latest reservation for the page isn't this message's: refused.
        let mut stale = ledger.clone();
        stale.queued.remove(DOC);
        let body = claim::retire_all(
            f.handoff.as_ref(),
            &stale,
            &[(DOC, sha.as_str(), id)],
            true,
            "n4",
            Some(q),
            Some(curated),
            &[(DOC, newer_sha.as_str(), newer.claimed_at.as_str(), id)],
            &[],
            None,
        )
        .await;
        assert!(body["rereads"][0]["why"]
            .as_str()
            .unwrap()
            .contains("latest reservation"));
        assert_eq!(handoff_claim(&f).await, newer);
        let wrong = settle("2020-01-01T00:00:00.000000Z".into()).await;
        assert!(wrong["rereads"][0]["why"]
            .as_str()
            .unwrap()
            .contains("another claim"));
        assert_eq!(handoff_claim(&f).await, newer);
        // #2122: the newer message reserves a column-cut re-read. The page's import came before
        // it, so retiring the old claim does not settle it: refused, and nothing is written.
        let mut marked = ledger.clone();
        marked.queued.get_mut(DOC).unwrap().column_cut_reread = Some("a".repeat(64));
        assert!(!marked.imported_for(marked.queued.get(DOC).unwrap()));
        let body = claim::retire_all(
            f.handoff.as_ref(),
            &marked,
            &[(DOC, sha.as_str(), id)],
            true,
            "n5",
            Some(q),
            Some(curated),
            &[(DOC, newer_sha.as_str(), newer.claimed_at.as_str(), id)],
            &[],
            None,
        )
        .await;
        assert!(
            body["rereads"][0]["why"]
                .as_str()
                .unwrap()
                .contains("column-cut re-read"),
            "{body}"
        );
        assert_eq!(handoff_claim(&f).await, newer);
        assert_eq!(
            ledger::load(curated)
                .await
                .unwrap()
                .outcomes
                .get(DOC)
                .unwrap()
                .outcome,
            ledger::IMPORTED
        );
        // Another re-read settled by the same run today already wrote its outcome: this one
        // goes in its own file, not a clash.
        let today = Utc::now();
        ledger::write_outcomes(
            curated,
            &[ledger::Outcome {
                doc_id: "sn99999999_1900-01-01_ed-1_seq-9".into(),
                outcome: ledger::ALREADY_IMPORTED.into(),
                cause: None,
                kind: None,
                source: "retired:x".into(),
                at: today,
                run: "n3".into(),
                message_sha256: None,
            }],
            today,
            "n3",
        )
        .await
        .unwrap();
        let body = settle(newer.claimed_at.clone()).await;
        assert_eq!(body["rereads"][0]["done"], "deleted", "{body}");
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("reread_settled")
        );
        let after = ledger::load(curated).await.unwrap();
        let outcome = after.outcomes.get(DOC).unwrap();
        assert_eq!(outcome.outcome, ledger::ALREADY_IMPORTED);
        assert_eq!(outcome.message_sha256.as_deref(), Some(newer_sha.as_str()));
        // Stamped after the message's own row, so the row is no longer outstanding.
        assert!(after.outstanding(DOC).is_none());
        let left = f.fx.stores.queue.approximate_count(BULK).await.unwrap();
        assert!(left < queued, "{left} {queued}");
        // Ended now: settling it again is refused, and nothing else is written.
        let again = settle(newer.claimed_at.clone()).await;
        assert!(again["rereads"][0]["why"]
            .as_str()
            .unwrap()
            .contains("ended"));
    }

    #[tokio::test]
    async fn a_claim_settled_by_an_archived_run_is_settled_and_its_message_deleted() {
        // The page was imported at 1 s and queued again at 2 s; the job's journal here is the
        // reserved one of its export again (the archive took the published one away).
        let (f, mut record, _) = settled(1, Some(2)).await;
        let id = record.job.id.clone();
        let put = |record: &usnm_boinc::Record| {
            let (handoff, bytes) = (f.handoff.clone(), serde_json::to_vec(record).unwrap());
            let path = format!("dispatch/jobs/{id}/record.json");
            async move { handoff.put(&path, bytes, "application/json").await.unwrap() }
        };
        let newer = handoff_claim(&f).await;
        let newer_sha = usnm_ocr_contract::boinc::sha256(newer.text.as_bytes());
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let q = f.fx.stores.queue.as_ref();
        let curated = f.fx.stores.curated.as_ref();
        let settle = |confirm: bool, ledger: ledger::Ledger| {
            let (handoff, sha, at, id) = (
                f.handoff.clone(),
                newer_sha.clone(),
                newer.claimed_at.clone(),
                id.clone(),
            );
            async move {
                claim::retire_all(
                    handoff.as_ref(),
                    &ledger,
                    &[],
                    confirm,
                    "s1",
                    Some(q),
                    Some(curated),
                    &[],
                    &[(DOC, sha.as_str(), at.as_str(), id.as_str())],
                    None,
                )
                .await
            }
        };
        // Refused: not confirmed, a failed journal, or no import in the ledger.
        let dry = settle(false, ledger.clone()).await;
        assert!(dry["settled_claims"][0]["why"]
            .as_str()
            .unwrap()
            .contains("confirmed"));
        record.stage = Stage::Failed;
        put(&record).await;
        let failed = settle(true, ledger.clone()).await;
        assert!(
            failed["settled_claims"][0]["why"]
                .as_str()
                .unwrap()
                .contains("neither"),
            "{failed}"
        );
        record.stage = Stage::Reserved;
        put(&record).await;
        let none = settle(true, ledger::Ledger::default()).await;
        assert!(
            none["settled_claims"][0]["why"]
                .as_str()
                .unwrap()
                .contains("no outcome"),
            "{none}"
        );
        assert_eq!(handoff_claim(&f).await, newer);
        let queued = q.approximate_count(BULK).await.unwrap();
        // A reserved first attempt of an imported page: settled, its message deleted.
        let body = settle(true, ledger.clone()).await;
        assert_eq!(body["settled_claims"][0]["done"], "deleted", "{body}");
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("settled_claim")
        );
        let after = ledger::load(curated).await.unwrap();
        let outcome = after.outcomes.get(DOC).unwrap();
        assert_eq!(outcome.outcome, ledger::ALREADY_IMPORTED);
        assert_eq!(outcome.source, format!("settled:{id}"));
        assert!(q.approximate_count(BULK).await.unwrap() < queued);
        // Ended now: settling it again is refused.
        let again = settle(true, after).await;
        assert!(
            again["settled_claims"][0]["why"]
                .as_str()
                .unwrap()
                .contains("ended"),
            "{again}"
        );
    }

    #[tokio::test]
    async fn a_claim_queued_again_before_its_import_is_not_retired() {
        // Queued again at 1 s, imported at 2 s: the newer message may be a second attempt.
        let (mut f, record, sha) = settled(2, None).await;
        let at = f.queued.queued_at + chrono::Duration::seconds(1);
        f.queued.queued_at = at;
        f.queued.attempt += 1;
        ledger::write_queued(
            f.fx.stores.curated.as_ref(),
            std::slice::from_ref(&f.queued),
            at,
            "requeue-early",
        )
        .await
        .unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let id = record.job.id.as_str();
        for confirm in [false, true] {
            let e = claim::retire_settled(f.handoff.as_ref(), &ledger, DOC, &sha, id, confirm)
                .await
                .unwrap_err();
            assert!(e.to_string().contains("queued again before"), "{e}");
        }
        assert!(f
            .handoff
            .get(&claim::retired_path(id, &sha))
            .await
            .unwrap()
            .is_none());
    }

    #[tokio::test]
    async fn an_unpublished_or_unimported_claim_is_not_retired() {
        let (f, mut record, sha) = settled(1, None).await;
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        // Published and imported, never queued again: retirable.
        assert!(claim::retirable(&record, &ledger, DOC, &sha).is_ok());
        let e = claim::retirable(&record, &ledger::Ledger::default(), DOC, &sha).unwrap_err();
        assert!(e.to_string().contains("no outcome"), "{e}");
        for stage in [Stage::Submitted, Stage::Failed, Stage::Reserved] {
            record.stage = stage;
            let e = claim::retirable(&record, &ledger, DOC, &sha).unwrap_err();
            assert!(e.to_string().contains("not published"), "{e}");
        }
        record.stage = Stage::Published;
        let e = claim::retirable(&record, &ledger, "sn00000000_1900-01-01_ed-1_seq-1", &sha)
            .unwrap_err();
        assert!(e.to_string().contains("is not"), "{e}");
        // No journal: refused, and the summary says why.
        let body = claim::retire_all(
            f.handoff.as_ref(),
            &ledger,
            &[(DOC, sha.as_str(), &"c".repeat(64))],
            true,
            "n2",
            None,
            None,
            &[],
            &[],
            None,
        )
        .await;
        assert_eq!(body["counts"]["refused"], 1);
        let why = body["refused"][0]["why"].as_str().unwrap();
        assert!(why.contains("no journal"), "{why}");
    }

    async fn handoff_claim(f: &Fed) -> claim::Claim {
        claim::Claim::load(&f.handoff.get(&claim::path(DOC)).await.unwrap().unwrap()).unwrap()
    }

    #[tokio::test]
    async fn a_claim_superseding_a_dead_lettered_job_is_dead_lettered_once_confirmed() {
        let (f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let q = f.fx.stores.queue.as_ref();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let letters = || q.peek(usnm_store::queue::DEADLETTER, 32);
        // The ordinary path refuses it: the claim isn't the failed job's message.
        assert!(
            claim::dead_letter(f.handoff.as_ref(), q, DOC, "x", Some(&failed.job.message))
                .await
                .is_err()
        );
        // A dry run names the message and changes nothing.
        let dry = claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, None)
            .await
            .unwrap();
        assert_eq!(
            (dry.done, dry.message_sha256.as_str(), dry.attempt),
            (None, sha.as_str(), f.queued.attempt)
        );
        assert_eq!(dry.queued_at, newer.queued_at);
        assert!(letters().await.unwrap().is_empty());
        assert_eq!(handoff_claim(&f).await.ended, None);
        // A confirmation of another message changes nothing either.
        let other = "0".repeat(64);
        assert!(claim::dead_letter_superseding(
            f.handoff.as_ref(),
            q,
            &failed,
            &ledger,
            Some(&other)
        )
        .await
        .is_err());
        assert!(letters().await.unwrap().is_empty());
        let done =
            claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
                .await
                .unwrap();
        assert_eq!(done.done, Some(claim::DeadLettered::Done));
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        let sent = letters().await.unwrap();
        assert_eq!(sent.len(), 1);
        let letter = usnm_ocr_contract::message::decode_dead_letter(&sent[0]).unwrap();
        assert_eq!(letter.message.as_ref(), Some(&newer));
        assert_eq!(
            letter.cause,
            Some(usnm_ocr_contract::message::Cause::Permanent)
        );
        assert!(letter.error.starts_with(&format!(
            "superseded failed BOINC job {}",
            &failed.job.id[..12]
        )));
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("dead_lettered")
        );
        let receipt = format!(
            "dispatch/jobs/{}/superseding/{}.json",
            failed.job.id,
            usnm_ocr_contract::boinc::sha256(&serde_json::to_vec(&newer).unwrap())
        );
        assert!(f.handoff.get(&receipt).await.unwrap().is_some());
        // Again, confirmed or not: already done, and no second dead letter.
        for confirm in [Some(sha.as_str()), None] {
            assert_eq!(
                claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, confirm)
                    .await
                    .unwrap()
                    .done,
                Some(claim::DeadLettered::Already)
            );
        }
        assert_eq!(letters().await.unwrap().len(), 1);
    }

    #[tokio::test]
    async fn a_claim_for_another_batch_does_not_supersede_the_job() {
        let (f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let q = f.fx.stores.queue.as_ref();
        let mut other = handoff_claim(&f).await;
        other.text = OcrMessage {
            batch: "test_other".into(),
            ..newer
        }
        .encode();
        f.handoff
            .put(
                &claim::path(DOC),
                serde_json::to_vec(&other).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(other.text.as_bytes());
        let e = claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("is not job"), "{e}");
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
        assert_eq!(handoff_claim(&f).await.ended, None);
    }

    #[tokio::test]
    async fn a_job_that_was_not_dead_lettered_is_not_superseded() {
        let (f, failed, newer) = superseded(false, Duration::from_secs(3600)).await;
        let q = f.fx.stores.queue.as_ref();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        for confirm in [None, Some(sha.as_str())] {
            let e =
                claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, confirm)
                    .await
                    .unwrap_err();
            assert!(e.to_string().contains("is not dead-lettered"), "{e}");
        }
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
        assert_eq!(handoff_claim(&f).await.ended, None);
    }

    #[tokio::test]
    async fn a_superseding_dead_letter_whose_lease_ran_out_is_finished_on_a_fresh_claim() {
        let (f, failed, newer) = superseded(true, Duration::from_secs(1)).await;
        tokio::time::sleep(Duration::from_millis(1500)).await;
        let q = f.fx.stores.queue.as_ref();
        // The lease ran out: the message is back on its queue.
        assert_eq!(q.peek(BULK, 32).await.unwrap().len(), 1);
        let curated = f.fx.stores.curated.as_ref();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let letters = || q.peek(usnm_store::queue::DEADLETTER, 32);
        let ledger = ledger::load(curated).await.unwrap();
        for _ in 0..2 {
            assert_eq!(
                claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
                    .await
                    .unwrap()
                    .done,
                Some(claim::DeadLettered::LeaseLost)
            );
        }
        assert_eq!(letters().await.unwrap().len(), 1);
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("dead_letter_lease_lost")
        );
        // The next pull claims the message afresh, then ocr-sync drains the dead letter, so the
        // page has no outstanding row. The rerun only deletes the message.
        let back = f.fx.tmp.path().join("claims3");
        assert_eq!(
            pull(&f, &back, Duration::from_secs(3600))
                .await
                .claims
                .len(),
            1
        );
        publish_claim(&f, &back).await;
        settle(
            &f,
            &newer,
            "drained".into(),
            f.queued.queued_at + chrono::Duration::seconds(1),
        )
        .await;
        let ledger = ledger::load(curated).await.unwrap();
        assert!(ledger.outstanding(DOC).is_none());
        assert_eq!(
            claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
                .await
                .unwrap()
                .done,
            Some(claim::DeadLettered::Done)
        );
        assert_eq!(letters().await.unwrap().len(), 1);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("dead_lettered")
        );
    }

    #[tokio::test]
    async fn a_dead_letter_whose_marker_was_not_written_is_settled_once_drained() {
        let (f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let q = f.fx.stores.queue.as_ref();
        let curated = f.fx.stores.curated.as_ref();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let handoff = ObservedStore::new(f.handoff.clone());
        handoff.refuse_sent.store(true, Ordering::SeqCst);
        let ledger = ledger::load(curated).await.unwrap();
        assert!(
            claim::dead_letter_superseding(&handoff, q, &failed, &ledger, Some(&sha))
                .await
                .is_err()
        );
        // The dead letter went, and ocr-sync drains it before the rerun.
        let letter = q
            .receive(usnm_store::queue::DEADLETTER, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        q.delete(&letter).await.unwrap();
        settle(
            &f,
            &newer,
            letter.id,
            f.queued.queued_at + chrono::Duration::seconds(1),
        )
        .await;
        handoff.refuse_sent.store(false, Ordering::SeqCst);
        let ledger = ledger::load(curated).await.unwrap();
        assert_eq!(
            claim::dead_letter_superseding(&handoff, q, &failed, &ledger, Some(&sha))
                .await
                .unwrap()
                .done,
            Some(claim::DeadLettered::Done)
        );
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
        assert_eq!(
            handoff_claim(&f).await.ended.as_deref(),
            Some("dead_lettered")
        );
    }

    #[tokio::test]
    async fn a_later_attempt_supersedes_the_job_once_the_last_one_is_drained() {
        let (mut f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let sha = |m: &OcrMessage| usnm_ocr_contract::boinc::sha256(m.encode().as_bytes());
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let q = f.fx.stores.queue.as_ref();
        claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha(&newer)))
            .await
            .unwrap();
        let letter = q
            .receive(usnm_store::queue::DEADLETTER, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        q.delete(&letter).await.unwrap();
        let at = f.queued.queued_at;
        settle(&f, &newer, letter.id, at + chrono::Duration::seconds(1)).await;
        let third = requeue(
            &mut f,
            at + chrono::Duration::seconds(2),
            "claims3",
            Duration::from_secs(3600),
        )
        .await;
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let q = f.fx.stores.queue.as_ref();
        let done = claim::dead_letter_superseding(
            f.handoff.as_ref(),
            q,
            &failed,
            &ledger,
            Some(&sha(&third)),
        )
        .await
        .unwrap();
        assert_eq!(
            (done.done, done.attempt),
            (Some(claim::DeadLettered::Done), f.queued.attempt)
        );
        let sent = q.peek(usnm_store::queue::DEADLETTER, 32).await.unwrap();
        assert_eq!(sent.len(), 1);
        assert_eq!(
            usnm_ocr_contract::message::decode_dead_letter(&sent[0])
                .unwrap()
                .message
                .as_ref(),
            Some(&third)
        );
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn a_later_attempt_after_another_dead_letter_is_not_superseded() {
        let (mut f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        // The newer attempt was dead-lettered some other way, not by this job's step.
        let at = f.queued.queued_at;
        settle(
            &f,
            &newer,
            "elsewhere".into(),
            at + chrono::Duration::seconds(1),
        )
        .await;
        let third = requeue(
            &mut f,
            at + chrono::Duration::seconds(2),
            "claims3",
            Duration::from_secs(3600),
        )
        .await;
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let q = f.fx.stores.queue.as_ref();
        let sha = usnm_ocr_contract::boinc::sha256(third.encode().as_bytes());
        let e = claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("is not dead-lettered"), "{e}");
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());
        assert_eq!(handoff_claim(&f).await.ended, None);
    }

    /// Copies the deadline retry of `failed` the hand-off container holds into the export's
    /// journal root, as the hand-off job's export does.
    async fn stage_deadline_retry(f: &Fed, failed: &str, sha: &str) {
        let record = f
            .handoff
            .get(&claim::deadline_retry_path(failed, sha))
            .await
            .unwrap()
            .unwrap();
        let dir =
            f.fx.options
                .root
                .join("jobs")
                .join(failed)
                .join("deadline-retry");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(format!("{sha}.json")), record).unwrap();
    }

    /// How many job directories the journal root holds.
    fn job_dirs(root: &std::path::Path) -> usize {
        std::fs::read_dir(root.join("jobs")).map_or(0, |d| d.count())
    }

    async fn try_export(f: &Fed) -> anyhow::Result<Vec<String>> {
        usnm_boinc::export(
            &f.fx.options,
            &f.fx.state,
            f.fx.stores.curated.as_ref(),
            f.fx.stores.reference.as_ref(),
        )
        .await
    }

    #[tokio::test]
    async fn a_page_that_ran_out_of_time_is_retried_with_a_longer_deadline_once_confirmed() {
        let (mut f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        let q = f.fx.stores.queue.as_ref();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let id = &failed.job.id;
        let path = claim::deadline_retry_path(id, &sha);
        // A dry run names the message and the failed deadline, and writes nothing.
        let dry = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, None)
            .await
            .unwrap();
        assert_eq!(
            (
                dry.recorded,
                dry.message_sha256.as_str(),
                dry.attempt,
                dry.failed_timeout_secs,
                dry.timeout_secs
            ),
            (None, sha.as_str(), f.queued.attempt, 600, 3600)
        );
        assert_eq!(dry.queued_at, newer.queued_at);
        assert_eq!(dry.failed_error, failed.error);
        assert!(f.handoff.get(&path).await.unwrap().is_none());
        // Another message, the same deadline, or one no job may have: nothing written.
        let other = "0".repeat(64);
        for (secs, confirm) in [
            (3600, other.as_str()),
            (600, sha.as_str()),
            (0, sha.as_str()),
            (3601, sha.as_str()),
        ] {
            assert!(claim::deadline_retry(
                f.handoff.as_ref(),
                &failed,
                &ledger,
                secs,
                Some(confirm)
            )
            .await
            .is_err());
        }
        assert!(f.handoff.get(&path).await.unwrap().is_none());
        let done = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap();
        assert_eq!(done.recorded, Some(true));
        let record: claim::DeadlineRetry =
            serde_json::from_slice(&f.handoff.get(&path).await.unwrap().unwrap()).unwrap();
        assert_eq!(
            record,
            claim::DeadlineRetry {
                v: claim::DEADLINE_RETRY_VERSION,
                failed_job: id.clone(),
                doc_id: DOC.into(),
                message_sha256: sha.clone(),
                queued_at: newer.queued_at.clone(),
                timeout_secs: 3600,
            }
        );
        // Again, confirmed or not: recorded already. Another deadline is refused.
        for confirm in [Some(sha.as_str()), None] {
            assert_eq!(
                claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, confirm)
                    .await
                    .unwrap()
                    .recorded,
                Some(false)
            );
        }
        let e = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 1800, Some(&sha))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("3600 s deadline already"), "{e}");
        // Nothing else changed: the claim holds the message, and it can't be dead-lettered
        // as superseding the job now.
        assert_eq!(handoff_claim(&f).await.ended, None);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        let e = claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("another deadline"), "{e}");
        assert!(q
            .peek(usnm_store::queue::DEADLETTER, 32)
            .await
            .unwrap()
            .is_empty());

        // The export takes the recorded deadline for the newer claim: a new job, with the
        // claim's message and ledger row.
        let queued_files = || f.fx.stores.curated.list("ocr-local/queued");
        let queued_before = queued_files().await.unwrap().len();
        f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
        f.fx.options.deadline_retries = vec![id.clone()];
        assert!(try_export(&f).await.is_err(), "no record staged yet");
        stage_deadline_retry(&f, id, &sha).await;
        let retried = f.fx.export().await;
        assert_ne!(&retried, id);
        let record = usnm_boinc::load(&f.fx.options.root, &retried).unwrap();
        assert_eq!(record.job.engine.timeout_secs, 3600);
        assert_eq!(record.job.message, newer);
        assert_eq!(record.job.attempt, 0);
        assert_eq!(record.job.retry_of, None);
        assert_eq!(record.stage, Stage::Reserved);
        assert_eq!(record.queued().unwrap(), f.queued);
        assert_eq!(queued_files().await.unwrap().len(), queued_before);
        // A replay is the same job; the failed one's journal is left as it was.
        assert_eq!(f.fx.export().await, retried);
        assert_eq!(
            serde_json::to_value(usnm_boinc::load(&f.fx.options.root, id).unwrap()).unwrap(),
            serde_json::to_value(&failed).unwrap()
        );

        // It runs and is published like any queue-fed job, and its message is deleted.
        let files = f.fx.result(&retried);
        f.fx.import(&retried, &files).await.unwrap();
        let status = sync::run(
            &f.fx.state,
            "test-boinc",
            &f.fx.stores,
            &sync::Options::default(),
        )
        .await
        .unwrap();
        assert_eq!(status.last_run.imported, 1);
        let record = usnm_boinc::load(&f.fx.options.root, &retried).unwrap();
        assert_eq!(record.stage, Stage::Published);
        let q = f.fx.stores.queue.as_ref();
        assert_eq!(
            claim::finish(f.handoff.as_ref(), q, &record).await.unwrap(),
            claim::Ended::Deleted
        );
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn a_deadline_retry_keeps_the_failed_jobs_column_cut() {
        // The failed job was a re-read (#2122), and its requeue kept the mark on the ledger
        // row (`ocr-requeue` copies it): its retry is one too, with no list given.
        let list = "a".repeat(64);
        let (mut f, mut failed, newer) =
            superseded_cut(true, Duration::from_secs(3600), true, Some(list.clone())).await;
        assert!(failed.job.engine.column_cut);
        failed.reread = Some(list.clone());
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let id = failed.job.id.clone();
        claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap();
        stage_deadline_retry(&f, &id, &sha).await;
        f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
        f.fx.options.deadline_retries = vec![id.clone()];
        // This export has no --column-cut: the retry still reads the page with the cut.
        assert!(!f.fx.options.column_cut);
        let retried = f.fx.export().await;
        assert_ne!(retried, id);
        let record = usnm_boinc::load(&f.fx.options.root, &retried).unwrap();
        assert!(record.job.engine.column_cut);
        assert_eq!(record.job.engine.timeout_secs, 3600);
        assert_eq!(record.reread.as_deref(), Some(list.as_str()));
        assert_eq!(record.queued().unwrap().column_cut_reread, Some(list));
    }

    #[tokio::test]
    async fn a_deadline_retry_whose_mark_differs_from_its_reservation_is_refused() {
        // #2122: the reservation is authoritative. A failed re-read whose requeue lost the
        // mark (or a failed whole read whose requeue gained one) exports nothing.
        for (failed_mark, reserved) in [(Some("a".repeat(64)), None), (None, Some("a".repeat(64)))]
        {
            let (mut f, mut failed, newer) =
                superseded_cut(true, Duration::from_secs(3600), true, reserved).await;
            failed.reread = failed_mark;
            usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
            let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
            let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
            let id = failed.job.id.clone();
            claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
                .await
                .unwrap();
            stage_deadline_retry(&f, &id, &sha).await;
            f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
            f.fx.options.deadline_retries = vec![id.clone()];
            let e = try_export(&f).await.unwrap_err();
            assert!(e.to_string().contains("column-cut re-read mark"), "{e}");
        }
    }

    #[tokio::test]
    async fn a_queue_fed_page_reserved_as_a_re_read_is_marked_from_its_reservation() {
        // #2122: a claim's ledger row says the page is a re-read; the export marks it from the
        // row, and passes it over without --column-cut or without its list.
        let list = "d".repeat(64);
        let mut f = fed_marked(true, Some(list.clone())).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        f.fx.options.claims = Some(claims);
        assert!(try_export(&f).await.unwrap().is_empty());
        // It is passed over before the first write: no job directory is left without its record.
        assert_eq!(job_dirs(&f.fx.options.root), 0);
        f.fx.options.column_cut = true;
        // No re-read list at all: the plan has none, so the reservation is not its to read.
        assert!(try_export(&f).await.unwrap().is_empty());
        assert_eq!(job_dirs(&f.fx.options.root), 0);
        // Another list with none of the group's pages on it (an empty file).
        let empty = f.fx.tmp.path().join("empty.txt");
        std::fs::write(&empty, "").unwrap();
        f.fx.options.reread_pages = Some((empty, "e".repeat(64)));
        assert!(try_export(&f).await.unwrap().is_empty());
        assert_eq!(job_dirs(&f.fx.options.root), 0);
        // With --reread-pages the reservation must match the export's list: another list's
        // sha256 is not this plan's to read, again before any write.
        let other = f.fx.tmp.path().join("other.txt");
        std::fs::write(&other, format!("{}\n", f.message.page)).unwrap();
        let other_sha = usnm_ocr_contract::boinc::sha256(&std::fs::read(&other).unwrap());
        assert_ne!(other_sha, list);
        f.fx.options.reread_pages = Some((other, other_sha));
        assert!(try_export(&f).await.unwrap().is_empty());
        assert_eq!(job_dirs(&f.fx.options.root), 0);
        // Its own list (the export takes the sha256 as given; the scheduler checks the file).
        let own = f.fx.tmp.path().join("own.txt");
        std::fs::write(&own, format!("{}\n", f.message.page)).unwrap();
        f.fx.options.reread_pages = Some((own, list.clone()));
        let id = f.fx.export().await;
        let record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        assert_eq!(record.reread.as_deref(), Some(list.as_str()));
        assert_eq!(record.queued().unwrap(), f.queued);
        // Imported with its mark, the part passes ocr-sync's check against the reservation.
        let files = f.fx.result(&id);
        f.fx.import(&id, &files).await.unwrap();
        let status = sync::run(
            &f.fx.state,
            "test-boinc",
            &f.fx.stores,
            &sync::Options::default(),
        )
        .await
        .unwrap();
        assert_eq!(status.last_run.imported, 1, "{:?}", status.last_run);
    }

    #[tokio::test]
    async fn a_listed_page_whose_reservation_is_unmarked_is_passed_over() {
        // #2122: the export's list names the page, but its reservation was queued without
        // --column-cut-reread. Exporting it marked would not match the ledger, and unmarked
        // it would lose the re-read's priority: it is passed over before any write.
        let mut f = fed_marked(true, None).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        f.fx.options.claims = Some(claims);
        f.fx.options.column_cut = true;
        let list = f.fx.tmp.path().join("reread.txt");
        std::fs::write(&list, format!("{}\n", f.message.page)).unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(&std::fs::read(&list).unwrap());
        f.fx.options.reread_pages = Some((list, sha));
        assert!(try_export(&f).await.unwrap().is_empty());
        assert_eq!(job_dirs(&f.fx.options.root), 0);
    }

    #[tokio::test]
    async fn a_re_read_that_is_not_the_plans_goes_back_and_the_others_are_exported() {
        // #1698: a plan without the cut claimed a page reserved as a column-cut re-read, beside
        // a page of its own. The one it may not read fails no other page's export.
        let list = "d".repeat(64);
        let mut f = fed_marked(true, Some(list)).await;
        // The second page's reservation is a plain one.
        f.queued.column_cut_reread = None;
        let other = second_batch_page(&f).await;
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 2);
        publish_claim(&f, &claims).await;
        let batches = f.fx.tmp.path().join("page-batches.txt");
        std::fs::write(&batches, format!("{PAGE} test_pilot\n{other} test_other\n")).unwrap();
        std::fs::write(&f.fx.options.pages, format!("{PAGE}\n{other}\n")).unwrap();
        f.fx.options.claims = Some(claims);
        f.fx.options.page_batches = Some(batches);
        f.fx.options.batch = String::new();
        let ids = try_export(&f).await.unwrap();
        assert_eq!(ids.len(), 1);
        let record = usnm_boinc::load(&f.fx.options.root, &ids[0]).unwrap();
        assert_eq!(record.job.message.page, other);
        assert_eq!(record.stage, Stage::Reserved);
        assert_eq!(record.reread, None);
        assert_eq!(job_dirs(&f.fx.options.root), 1);
        // A replay names the same job.
        assert_eq!(try_export(&f).await.unwrap(), ids);
        // The claim of the page without a job is released: its message is back for a plan that
        // may read it, with the reservation as it was.
        let q = f.fx.stores.queue.as_ref();
        assert_eq!(
            claim::release(f.handoff.as_ref(), q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Released
        );
        let again = pull(
            &f,
            &f.fx.tmp.path().join("claims2"),
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(again.claims.len(), 1);
        assert_eq!(again.claims[0].text, f.message.encode());
    }

    #[tokio::test]
    async fn a_deadline_retry_takes_no_mark_from_the_list() {
        let (mut f, failed, newer) =
            superseded_cut(true, Duration::from_secs(3600), true, None).await;
        assert_eq!(failed.reread, None);
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let id = failed.job.id.clone();
        claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap();
        stage_deadline_retry(&f, &id, &sha).await;
        f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
        f.fx.options.deadline_retries = vec![id.clone()];
        // The page is on this export's re-read list, but the failed job wasn't a re-read: its
        // retry reads the page as that job did, unmarked.
        let list = f.fx.tmp.path().join("reread.txt");
        std::fs::write(&list, format!("{}\n", failed.job.message.page)).unwrap();
        let list_sha = usnm_ocr_contract::boinc::sha256(&std::fs::read(&list).unwrap());
        f.fx.options.column_cut = true;
        f.fx.options.reread_pages = Some((list, list_sha));
        let retried = f.fx.export().await;
        assert_ne!(retried, id);
        let record = usnm_boinc::load(&f.fx.options.root, &retried).unwrap();
        assert!(record.job.engine.column_cut);
        assert_eq!(record.reread, None);
    }

    #[tokio::test]
    async fn an_export_takes_another_deadline_only_from_its_record() {
        let (mut f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let id = failed.job.id.clone();
        claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap();
        stage_deadline_retry(&f, &id, &sha).await;
        f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
        let staged =
            f.fx.options
                .root
                .join("jobs")
                .join(&id)
                .join("deadline-retry")
                .join(format!("{sha}.json"));
        let good = std::fs::read(&staged).unwrap();
        f.fx.options.deadline_retries = vec![id.clone()];
        // A record that names the failed job's own deadline, another message, or another
        // job, is refused.
        for (field, value) in [
            ("timeout_secs", serde_json::json!(600)),
            ("queued_at", serde_json::json!(failed.job.message.queued_at)),
            ("failed_job", serde_json::json!("1".repeat(64))),
        ] {
            let mut bad: serde_json::Value = serde_json::from_slice(&good).unwrap();
            bad[field] = value;
            std::fs::write(&staged, serde_json::to_vec(&bad).unwrap()).unwrap();
            assert!(try_export(&f).await.is_err(), "{field}");
        }
        std::fs::write(&staged, &good).unwrap();
        // A failed job that isn't journaled failed is no retry's.
        let mut submitted = failed.clone();
        submitted.stage = Stage::Submitted;
        usnm_boinc::save(&f.fx.options.root, &submitted).unwrap();
        assert!(try_export(&f).await.is_err());
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        assert!(usnm_boinc::records(&f.fx.options.root)
            .unwrap()
            .iter()
            .all(|r| r.job.id == id));
        // Without it, the newer claim takes the deadline the plan journaled for the page, which
        // is the failed job again, as it was: the retry is only ever the operator's.
        f.fx.options.deadline_retries.clear();
        let ordinary = f.fx.export().await;
        assert_eq!(ordinary, id);
        let record = usnm_boinc::load(&f.fx.options.root, &ordinary).unwrap();
        assert_eq!(record.stage, Stage::Failed);
        assert_eq!(record.job.message, failed.job.message);
        assert_eq!(record.job.engine.timeout_secs, 600);
    }

    #[tokio::test]
    async fn a_deadline_an_earlier_job_of_the_page_ran_with_is_not_retried() {
        // 1800 → 600 → 1800: a job's identity holds its deadline but not its message's
        // queued_at, so an earlier job's deadline would build that job again.
        let (mut f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        usnm_boinc::save(&f.fx.options.root, &failed).unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let id = failed.job.id.clone();
        let earlier = |timeout_secs| {
            let mut earlier = failed.clone();
            earlier.job.engine.timeout_secs = timeout_secs;
            earlier.job.id = earlier.job.identity().unwrap();
            earlier
        };
        let ran = earlier(1800);
        f.handoff
            .put(
                &format!("dispatch/jobs/{}/record.json", ran.job.id),
                serde_json::to_vec(&ran).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        for confirm in [None, Some(sha.as_str())] {
            let e = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 1800, confirm)
                .await
                .unwrap_err();
            assert!(e.to_string().contains("for an earlier message"), "{e}");
        }
        assert!(f
            .handoff
            .get(&claim::deadline_retry_path(&id, &sha))
            .await
            .unwrap()
            .is_none());
        // Another deadline is recorded. An export that would still build an earlier job (one
        // the hand-off container didn't hold) is refused too, and leaves that job as it was.
        claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap();
        stage_deadline_retry(&f, &id, &sha).await;
        let stale = earlier(3600);
        usnm_boinc::save(&f.fx.options.root, &stale).unwrap();
        f.fx.options.claims = Some(f.fx.tmp.path().join("claims2"));
        f.fx.options.deadline_retries = vec![id.clone()];
        let e = try_export(&f).await.unwrap_err();
        assert!(e.to_string().contains("for an earlier message"), "{e}");
        assert_eq!(
            serde_json::to_value(usnm_boinc::load(&f.fx.options.root, &stale.job.id).unwrap())
                .unwrap(),
            serde_json::to_value(&stale).unwrap()
        );
    }

    #[tokio::test]
    async fn a_page_is_not_retried_with_another_deadline_unless_its_job_was_dead_lettered() {
        let (f, failed, newer) = superseded(false, Duration::from_secs(3600)).await;
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        for confirm in [None, Some(sha.as_str())] {
            let e = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, confirm)
                .await
                .unwrap_err();
            assert!(e.to_string().contains("is not dead-lettered"), "{e}");
        }
        assert!(f
            .handoff
            .get(&claim::deadline_retry_path(&failed.job.id, &sha))
            .await
            .unwrap()
            .is_none());
    }

    #[tokio::test]
    async fn a_page_dead_lettered_as_superseding_its_job_is_not_retried_too() {
        let (f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let q = f.fx.stores.queue.as_ref();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        claim::dead_letter_superseding(f.handoff.as_ref(), q, &failed, &ledger, Some(&sha))
            .await
            .unwrap();
        for confirm in [None, Some(sha.as_str())] {
            assert!(
                claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, confirm)
                    .await
                    .is_err()
            );
        }
        // Nor is a claim whose lease was given up.
        let (f, failed, newer) = superseded(true, Duration::from_secs(3600)).await;
        let sha = usnm_ocr_contract::boinc::sha256(newer.encode().as_bytes());
        let mut released = handoff_claim(&f).await;
        released.ended = Some("released".into());
        f.handoff
            .put(
                &claim::path(DOC),
                serde_json::to_vec(&released).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let ledger = ledger::load(f.fx.stores.curated.as_ref()).await.unwrap();
        let e = claim::deadline_retry(f.handoff.as_ref(), &failed, &ledger, 3600, Some(&sha))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("ended released"), "{e}");
    }

    #[tokio::test]
    async fn an_answered_page_is_deleted_and_a_released_claim_goes_back() {
        let f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        publish_claim(&f, &claims).await;
        let q = f.fx.stores.queue.as_ref();
        // Giving the claim back leaves one message to read, at count zero.
        assert_eq!(
            claim::release(f.handoff.as_ref(), q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Released
        );
        assert_eq!(
            claim::release(f.handoff.as_ref(), q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Already
        );
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
        let again = q
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(
            (again.dequeue_count, again.text.as_str()),
            (1, f.message.encode().as_str())
        );
        q.delete(&again).await.unwrap();

        // The page is answered while its message is still queued: it is deleted.
        q.send(BULK, &f.message.encode()).await.unwrap();
        ledger::write_outcomes(
            f.fx.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: DOC.into(),
                outcome: ledger::IMPORTED.into(),
                cause: None,
                kind: None,
                source: "pages/x.parquet".into(),
                at: f.queued.queued_at + chrono::Duration::minutes(5),
                run: "sync".into(),
                message_sha256: None,
            }],
            f.queued.queued_at + chrono::Duration::minutes(5),
            "sync-run",
        )
        .await
        .unwrap();
        let report = pull(
            &f,
            &f.fx.tmp.path().join("claims2"),
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!((report.claims.len(), report.stale), (0, 1));
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 0);
    }

    #[tokio::test]
    async fn a_short_queue_is_not_cycled_and_nothing_is_stranded() {
        let f = fed(true).await;
        // A page the ledger has never heard of sits ahead of the usable one.
        let stray = OcrMessage {
            page: "sn00000001/1900-01-01/ed-1/seq-2".into(),
            ..f.message.clone()
        };
        let q = f.fx.stores.queue.as_ref();
        let first = q
            .receive(BULK, Duration::from_secs(1))
            .await
            .unwrap()
            .unwrap();
        q.delete(&first).await.unwrap();
        q.send(BULK, &stray.encode()).await.unwrap();
        q.send(BULK, &f.message.encode()).await.unwrap();
        let report = pull(
            &f,
            &f.fx.tmp.path().join("claims"),
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(report.claims.len(), 1);
        assert_eq!(report.claims[0].message().unwrap(), f.message);
        // No node reads the bulk queue: the stray is left hidden for the lease, read once and
        // not cycled, and is still there to come back.
        assert_eq!((report.received, report.hidden, report.released), (2, 1, 0));
        assert_eq!(report.skipped.get("no_ledger_row"), Some(&1));
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 2);
        assert!(q
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .is_none());
    }

    #[tokio::test]
    async fn a_second_delivery_of_a_claimed_page_keeps_the_first_receipt() {
        let f = fed(true).await;
        let q = f.fx.stores.queue.as_ref();
        q.send(BULK, &f.message.encode()).await.unwrap(); // the same page twice
        let claims = f.fx.tmp.path().join("claims");
        let report = pull(&f, &claims, Duration::from_secs(3600)).await;
        assert_eq!((report.claims.len(), report.stale), (1, 1));
        // The file on disk is the one claim the summary reports, and nothing is left queued.
        let on_disk = claim::read_local(&claims, DOC).unwrap();
        assert_eq!(on_disk, report.claims[0]);
        assert_eq!(q.approximate_count(BULK).await.unwrap(), 1);
    }

    #[tokio::test]
    async fn a_page_a_node_imported_first_supersedes_the_boinc_job() {
        let mut f = fed(true).await;
        let claims = f.fx.tmp.path().join("claims");
        pull(&f, &claims, Duration::from_secs(3600)).await;
        f.fx.options.claims = Some(claims);
        let id = f.fx.export().await;
        // The claim lapsed and a node answered the page: its import is in the ledger.
        let at = f.queued.queued_at + chrono::Duration::minutes(5);
        ledger::write_outcomes(
            f.fx.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: DOC.into(),
                outcome: ledger::IMPORTED.into(),
                cause: None,
                kind: None,
                source: "pages/by-a-node.parquet".into(),
                at,
                run: "sync".into(),
                message_sha256: None,
            }],
            at,
            "node-run",
        )
        .await
        .unwrap();
        let files = f.fx.result(&id);
        f.fx.import(&id, &files).await.unwrap();
        let record = usnm_boinc::load(&f.fx.options.root, &id).unwrap();
        assert_eq!(record.stage, Stage::Published);
        assert!(record.error.unwrap().starts_with("superseded"));
        // Nothing was published for it.
        assert!(f.fx.stores.out.list("pages").await.unwrap().is_empty());
        assert!(f.fx.stores.out.list("alto").await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn an_explicit_cohort_job_is_never_superseded() {
        let f = Fixture::new("ger").await;
        let id = f.export().await;
        let key = usnm_boinc::load(&f.options.root, &id)
            .unwrap()
            .job
            .message
            .key()
            .unwrap();
        let at = Utc::now() + chrono::Duration::minutes(5);
        ledger::write_outcomes(
            f.stores.curated.as_ref(),
            &[ledger::Outcome {
                doc_id: key.doc_id(),
                outcome: ledger::IMPORTED.into(),
                cause: None,
                kind: None,
                source: "pages/elsewhere.parquet".into(),
                at,
                run: "sync".into(),
                message_sha256: None,
            }],
            at,
            "other-run",
        )
        .await
        .unwrap();
        let files = f.result(&id);
        assert!(f.import(&id, &files).await.is_err());
    }

    #[tokio::test]
    async fn a_cohort_job_is_not_queue_fed() {
        let f = Fixture::new("ger").await;
        let id = f.export().await;
        let record = usnm_boinc::load(&f.options.root, &id).unwrap();
        assert!(record.ledger.is_none());
        let handoff = store(f.tmp.path(), "handoff");
        assert_eq!(
            claim::finish(handoff.as_ref(), f.stores.queue.as_ref(), &record)
                .await
                .unwrap(),
            claim::Ended::NotQueueFed
        );
    }

    fn held(c: &claim::Claim) -> usnm_store::queue::Received {
        usnm_store::queue::Received {
            queue: c.queue.clone(),
            id: c.message_id.clone(),
            pop_receipt: c.pop_receipt.clone(),
            dequeue_count: c.dequeue_count,
            text: c.text.clone(),
        }
    }

    /// #2667: a release tried again after its lease ran out leaves alone the claim another plan
    /// has made of the page since, and that plan still holds it.
    #[tokio::test]
    async fn a_late_release_leaves_another_plans_claim_alone() {
        let f = fed(true).await;
        let q = f.fx.stores.queue.as_ref();
        let first_dir = f.fx.tmp.path().join("first");
        let report = pull(&f, &first_dir, Duration::from_secs(1)).await;
        assert_eq!(report.claims.len(), 1);
        let first = report.claims[0].clone();
        publish_claim(&f, &first_dir).await;
        tokio::time::sleep(Duration::from_millis(1500)).await;

        let second_dir = f.fx.tmp.path().join("second");
        let report = pull(&f, &second_dir, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 1, "{:?}", report.skipped);
        let second = report.claims[0].clone();
        // The same message, so only `claimed_at` tells the two claims apart.
        assert_eq!(second.text, first.text);
        assert_ne!(second.claimed_at, first.claimed_at);

        // Before the second plan's claim file is written, the first one's still matches: its
        // receipt is what shows the message is held by another.
        let sha = usnm_ocr_contract::boinc::sha256(first.text.as_bytes());
        let stale = handoff_claim(&f).await;
        for held in [Some((sha.as_str(), Some(first.claimed_at.as_str()))), None] {
            assert_eq!(
                claim::release(f.handoff.as_ref(), q, DOC, held)
                    .await
                    .unwrap(),
                claim::Released::LeaseLost
            );
            assert_eq!(handoff_claim(&f).await, stale);
            assert!(q
                .receive(BULK, Duration::from_secs(60))
                .await
                .unwrap()
                .is_none());
        }
        publish_claim(&f, &second_dir).await;

        let other = "0".repeat(64);
        let before = serde_json::to_value(handoff_claim(&f).await).unwrap();
        for held in [
            (sha.as_str(), Some(first.claimed_at.as_str())),
            (other.as_str(), Some(second.claimed_at.as_str())),
            (other.as_str(), None),
        ] {
            assert_eq!(
                claim::release(f.handoff.as_ref(), q, DOC, Some(held))
                    .await
                    .unwrap(),
                claim::Released::ClaimedAgain
            );
            assert_eq!(
                serde_json::to_value(handoff_claim(&f).await).unwrap(),
                before
            );
            assert!(q
                .receive(BULK, Duration::from_secs(60))
                .await
                .unwrap()
                .is_none());
        }

        // The second plan can give its own claim back, once.
        let own = Some((sha.as_str(), Some(second.claimed_at.as_str())));
        for expected in [claim::Released::Released, claim::Released::Already] {
            assert_eq!(
                claim::release(f.handoff.as_ref(), q, DOC, own)
                    .await
                    .unwrap(),
                expected
            );
        }
        assert!(q
            .receive(BULK, Duration::from_secs(60))
            .await
            .unwrap()
            .is_some());
    }

    /// #2667: a queue that can't extend a lease checks the receipt only when it deletes. A late
    /// release there sends a copy, but doesn't mark the claim released.
    #[tokio::test]
    async fn a_late_release_on_a_queue_that_cannot_extend_marks_nothing() {
        let f = fed(true).await;
        let q = RecordingQueue {
            inner: f.fx.stores.queue.clone(),
            extends: Default::default(),
            reads: Default::default(),
            ends: ExtendEnds::Refused,
        };
        let first_dir = f.fx.tmp.path().join("first");
        pull(&f, &first_dir, Duration::from_secs(1)).await;
        publish_claim(&f, &first_dir).await;
        tokio::time::sleep(Duration::from_millis(1500)).await;
        let second_dir = f.fx.tmp.path().join("second");
        let report = pull(&f, &second_dir, Duration::from_secs(3600)).await;
        assert_eq!(report.claims.len(), 1, "{:?}", report.skipped);

        let stale = handoff_claim(&f).await;
        assert_eq!(
            claim::release(f.handoff.as_ref(), &q, DOC, None)
                .await
                .unwrap(),
            claim::Released::LeaseLost
        );
        assert_eq!(handoff_claim(&f).await, stale);

        // The claim that holds the message is released as before.
        publish_claim(&f, &second_dir).await;
        assert_eq!(
            claim::release(f.handoff.as_ref(), &q, DOC, None)
                .await
                .unwrap(),
            claim::Released::Released
        );
        assert_eq!(handoff_claim(&f).await.ended.as_deref(), Some("released"));
    }

    /// A queue whose `extend` of message "0" ends only once every other one has, and that of
    /// message "5" fails.
    #[derive(Debug, Default)]
    struct SlowFirstQueue {
        now: std::sync::atomic::AtomicUsize,
        most: std::sync::atomic::AtomicUsize,
        ended: std::sync::Mutex<Vec<String>>,
        others: usize,
        rest_ended: tokio::sync::Notify,
    }
    #[async_trait::async_trait]
    impl usnm_store::queue::Queue for SlowFirstQueue {
        async fn receive(
            &self,
            _: &str,
            _: Duration,
        ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
            anyhow::bail!("only extends")
        }
        async fn delete(&self, _: &usnm_store::queue::Received) -> anyhow::Result<()> {
            anyhow::bail!("only extends")
        }
        async fn send(&self, _: &str, _: &str) -> anyhow::Result<()> {
            anyhow::bail!("only extends")
        }
        async fn approximate_count(&self, _: &str) -> anyhow::Result<u64> {
            anyhow::bail!("only extends")
        }
        async fn extend(
            &self,
            msg: &usnm_store::queue::Received,
            _: Duration,
        ) -> anyhow::Result<usnm_store::queue::Received> {
            use std::sync::atomic::Ordering::SeqCst;
            let now = self.now.fetch_add(1, SeqCst) + 1;
            self.most.fetch_max(now, SeqCst);
            if msg.id == "0" {
                self.rest_ended.notified().await;
            } else {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            self.now.fetch_sub(1, SeqCst);
            let ended = {
                let mut ended = self.ended.lock().unwrap();
                ended.push(msg.id.clone());
                ended.len()
            };
            if ended == self.others {
                self.rest_ended.notify_one();
            }
            anyhow::ensure!(msg.id != "5", "connection reset");
            let mut held = msg.clone();
            held.pop_receipt = format!("renewed-{}", msg.id);
            Ok(held)
        }
    }

    /// Renewals of different pages run eight at a time. A slow one doesn't keep the later ones
    /// from starting, a failed one doesn't stop them, and the report keeps the order asked.
    #[tokio::test]
    async fn claim_renew_runs_a_few_at_a_time_and_reports_in_order() {
        let f = fed(true).await;
        let report = pull(&f, &f.fx.tmp.path().join("many"), Duration::from_secs(60)).await;
        let first = report.claims[0].clone();
        let sha = usnm_ocr_contract::boinc::sha256(first.text.as_bytes());
        let docs: Vec<String> = (0..20)
            .map(|n| format!("sn00000001_1900-01-01_ed-1_seq-{}", n + 1))
            .collect();
        let load = async |doc: &str| {
            let bytes = f.handoff.get(&claim::path(doc)).await.unwrap().unwrap();
            claim::Claim::load(&bytes).unwrap()
        };
        for (n, doc) in docs.iter().enumerate() {
            let mut one = first.clone();
            one.message_id = n.to_string();
            one.pop_receipt = format!("old-{n}");
            f.handoff
                .put(
                    &claim::path(doc),
                    serde_json::to_vec(&one).unwrap(),
                    "application/json",
                )
                .await
                .unwrap();
        }
        let queue = SlowFirstQueue {
            others: docs.len() - 1,
            ..Default::default()
        };
        let asked: Vec<_> = docs
            .iter()
            .map(|doc| (doc.as_str(), sha.as_str(), None))
            .collect();
        let renewed = tokio::time::timeout(
            Duration::from_secs(20),
            claim::renew_all(
                f.handoff.as_ref(),
                &queue,
                &asked,
                Duration::from_secs(3600),
            ),
        )
        .await
        .expect("the slow first renewal kept the others from starting");
        assert_eq!(queue.ended.lock().unwrap().last().unwrap(), "0");
        let most = queue.most.load(std::sync::atomic::Ordering::SeqCst);
        assert!((2..=8).contains(&most), "{most} at once");
        let names = |of: &[serde_json::Value]| -> Vec<String> {
            of.iter()
                .map(|r| r["doc_id"].as_str().unwrap().to_string())
                .collect()
        };
        let mut kept = docs.clone();
        let failed = kept.remove(5);
        assert_eq!(names(&renewed.renewed), kept);
        assert_eq!(names(&renewed.failed), [failed]);
        assert!(renewed.lost.is_empty());
        for (n, doc) in docs.iter().enumerate() {
            let receipt = if n == 5 { "old" } else { "renewed" };
            assert_eq!(load(doc).await.pop_receipt, format!("{receipt}-{n}"));
        }
    }

    /// #2146: a plan that holds a claim past its lease renews it, so the message stays hidden
    /// and no other plan claims the page; a claim no longer held is reported and left alone.
    #[tokio::test]
    async fn claim_renew_keeps_a_held_message_hidden_and_reports_lost_claims() {
        let f = fed(true).await;
        let dir = f.fx.tmp.path().join("renew");
        // A one-second lease, as a plan would hold one past its half while its scan comes.
        let report = pull(&f, &dir, Duration::from_secs(1)).await;
        assert_eq!(report.claims.len(), 1);
        publish_claim(&f, &dir).await;
        let first = report.claims[0].clone();
        let sha = usnm_ocr_contract::boinc::sha256(first.text.as_bytes());
        let q = f.fx.stores.queue.as_ref();
        let renewed = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[(DOC, sha.as_str(), Some(first.claimed_at.as_str()))],
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(renewed.renewed.len(), 1);
        assert!(renewed.lost.is_empty() && renewed.failed.is_empty());
        let saved = handoff_claim(&f).await;
        assert_ne!(saved.pop_receipt, first.pop_receipt);
        assert_eq!(saved.claimed_at, first.claimed_at);
        assert_eq!(saved.message_id, first.message_id);
        assert_eq!(saved.ended, None);
        assert!(saved.lease_until > first.lease_until);
        assert_eq!(renewed.renewed[0]["lease_until"], *saved.lease_until);
        // Past the first lease the message is still hidden: nobody else can take it.
        tokio::time::sleep(Duration::from_millis(1200)).await;
        assert_eq!(
            q.receive(BULK, Duration::from_secs(60)).await.unwrap(),
            None
        );
        // The old receipt holds nothing; the saved one does.
        assert!(q
            .extend(&held(&first), Duration::from_secs(60))
            .await
            .unwrap_err()
            .downcast_ref::<usnm_store::queue::LeaseLost>()
            .is_some());
        // A renewal with no claimed_at, as for a claim recorded before the summary gave it.
        let again = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[(DOC, sha.as_str(), None)],
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(again.renewed.len(), 1);
        // The same claim twice in one run: the second takes the first's receipt, not the old one.
        let named = (DOC, sha.as_str(), Some(first.claimed_at.as_str()));
        let twice = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[named, named],
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!((twice.renewed.len(), twice.lost.len()), (2, 0));
        let saved = handoff_claim(&f).await;

        // Another claim of the page, another message, no claim at all: each left as it is.
        let other_at = "2026-01-01T00:00:00.000000Z";
        let other_sha = "0".repeat(64);
        let other_doc = "sn00000001_1900-01-01_ed-1_seq-2";
        let lost = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[
                (DOC, sha.as_str(), Some(other_at)),
                (DOC, other_sha.as_str(), None),
                (other_doc, sha.as_str(), None),
            ],
            Duration::from_secs(3600),
        )
        .await;
        let whys: Vec<_> = lost.lost.iter().map(|l| l["why"].clone()).collect();
        assert_eq!(whys, ["claimed_again", "claimed_again", "no_claim"]);
        assert!(lost.renewed.is_empty() && lost.failed.is_empty());
        assert_eq!(handoff_claim(&f).await, saved);

        // The message deleted under the claim's receipt (as after a lapse and another plan's
        // finish): the lease is lost, and the claim file stays as it was.
        q.delete(&held(&saved)).await.unwrap();
        let gone = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[(DOC, sha.as_str(), Some(saved.claimed_at.as_str()))],
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(gone.lost[0]["why"], "lease_lost");
        assert_eq!(handoff_claim(&f).await, saved);
        let summary = gone.json("n0nce", 1);
        assert_eq!(summary["nonce"], "n0nce");
        assert_eq!(summary["counts"]["lost"], 1);

        // An ended claim isn't renewed.
        let mut ended = saved.clone();
        ended.ended = Some("released".into());
        f.handoff
            .put(
                &claim::path(DOC),
                serde_json::to_vec(&ended).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let done = claim::renew_all(
            f.handoff.as_ref(),
            q,
            &[(DOC, sha.as_str(), None)],
            Duration::from_secs(3600),
        )
        .await;
        assert_eq!(done.lost[0]["why"], "ended");
        assert_eq!(done.lost[0]["ended"], "released");
    }
}

/// LoC's ALTO for the fixture page (inch1200 at 300 dpi), an early NDNP namespace: a heading in
/// English, a block marked Cherokee, and an English line.
const LOC_CHEROKEE_ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://schema.ccs-gmbh.com/ALTO">
<Description><MeasurementUnit>inch1200</MeasurementUnit></Description>
<Layout><Page ID="P1" HEIGHT="4000" WIDTH="4000" PHYSICAL_IMG_NR="1"><PrintSpace>
<TextBlock ID="TB1" HPOS="400" VPOS="400" WIDTH="3200" HEIGHT="400" LANGUAGE="eng">
<TextLine ID="TL1" HPOS="400" VPOS="400" WIDTH="3200" HEIGHT="160"><String CONTENT="CHEROKEE" HPOS="400" VPOS="400" WIDTH="1200" HEIGHT="160"/><SP/><String CONTENT="PHOENIX." HPOS="1700" VPOS="400" WIDTH="1200" HEIGHT="160"/></TextLine>
</TextBlock>
<TextBlock ID="TB2" HPOS="400" VPOS="1200" WIDTH="3200" HEIGHT="800" LANGUAGE="chr">
<TextLine ID="TL2" HPOS="400" VPOS="1200" WIDTH="3200" HEIGHT="160"><String CONTENT="ᎦᎪᎯ" HPOS="400" VPOS="1200" WIDTH="800" HEIGHT="160"/><SP/><String CONTENT="ᎠᎴ" HPOS="1300" VPOS="1200" WIDTH="600" HEIGHT="160"/></TextLine>
<TextLine ID="TL3" HPOS="400" VPOS="1600" WIDTH="3200" HEIGHT="160"><String CONTENT="ᎦᏙᎯ" HPOS="400" VPOS="1600" WIDTH="800" HEIGHT="160"/></TextLine>
</TextBlock>
<TextBlock ID="TB3" HPOS="400" VPOS="2400" WIDTH="3200" HEIGHT="800">
<TextLine ID="TL4" HPOS="400" VPOS="2400" WIDTH="3200" HEIGHT="160"><String CONTENT="The" HPOS="400" VPOS="2400" WIDTH="800" HEIGHT="160"/><SP/><String CONTENT="end." HPOS="1300" VPOS="2400" WIDTH="800" HEIGHT="160"/></TextLine>
</TextBlock>
</PrintSpace></Page></Layout></alto>"#;

impl Fixture {
    /// Line-read export (#1621) of the fixture page, with `alto` as its LoC ALTO.
    fn line_read(&mut self, alto: &str) {
        let key: PageKey = "sn00000001/1900-01-01/ed-1/seq-1".parse().unwrap();
        let dir = self.tmp.path().join("loc-alto");
        let path = usnm_boinc::lines::loc_alto_path(&dir, &key).unwrap();
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, alto).unwrap();
        self.options.line_read = Some("chr".into());
        self.options.loc_alto = Some(dir);
    }
    /// A line job's returned files: `text` as its readings, its own ALTO.
    fn line_result(&self, id: &str, text: &str) -> (PathBuf, PathBuf, PathBuf) {
        let (manifest, txt, alto) = self.result_with_text(&self.options.root, id, text.as_bytes());
        let mut result: ResultManifest =
            serde_json::from_slice(&std::fs::read(&manifest).unwrap()).unwrap();
        result.v = boinc::LINES_VERSION;
        std::fs::write(&manifest, serde_json::to_vec(&result).unwrap()).unwrap();
        (manifest, txt, alto)
    }
}

#[tokio::test]
async fn line_read_exports_cherokee_lines_and_imports_the_merged_page() {
    let mut fx = Fixture::new("eng").await;
    fx.line_read(LOC_CHEROKEE_ALTO);
    let id = fx.export().await;
    assert_eq!(fx.export().await, id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let job = &record.job;
    assert_eq!(job.v, boinc::LINES_VERSION);
    assert_eq!(job.message.language, "eng");
    assert_eq!(
        (job.engine.profile.as_str(), job.engine.psm),
        ("chr_phoenix", 13)
    );
    let lines = job.lines.as_ref().unwrap();
    assert_eq!(
        lines
            .lines
            .iter()
            .map(|l| l.id.as_str())
            .collect::<Vec<_>>(),
        ["b1l0", "b1l1"]
    );
    // The boxes are in the scan's pixels.
    let job_dir = fx.options.root.join("jobs").join(&id);
    let scan = std::fs::read(job_dir.join("page")).unwrap();
    let (w, _) = usnm_boinc::lines::scan_size(&scan).unwrap();
    assert_eq!(lines.lines[0].rect[0], (f64::from(w) * 0.1).round() as u32);
    // The model's first line replaces LoC's; its second loses a New Testament word.
    let files = fx.line_result(&id, "ᎦᏙᎯ ᎠᎴ\nᎦᎪᎯ\n");
    fx.import(&id, &files).await.unwrap();
    assert_eq!(
        imported_text(&fx).await,
        "CHEROKEE PHOENIX.\nᎦᏙᎯ ᎠᎴ\nᎦᏙᎯ\nThe end."
    );
    let stats: serde_json::Value = serde_json::from_slice(
        &std::fs::read(job_dir.join(usnm_boinc::lines::MERGE_FILE)).unwrap(),
    )
    .unwrap();
    assert_eq!(
        stats,
        serde_json::json!({"lines": 2, "model": 1, "fallback": {"fewer_known": 1},
            "fallback_lines": {"b1l1": "fewer_known"},
            "admission": {"rule": "line-merge-v1", "verdict": "admit", "cherokee": 2, "model": 1}})
    );
    let report = usnm_boinc::lines::report(&fx.options.root, None).unwrap();
    assert_eq!(report.len(), 1);
    assert_eq!(report[0].stats.model, 1);
    assert_eq!(report[0].line_merge.verdict, "admit");
    let status = sync::run(
        &fx.state,
        "test-boinc",
        &fx.stores,
        &sync::Options::default(),
    )
    .await
    .unwrap();
    assert_eq!(status.last_run.imported, 1);
    assert!(status.last_run.rejected.is_empty());
}

#[tokio::test]
async fn line_read_skips_pages_without_cherokee_lines_or_alto() {
    let mut fx = Fixture::new("eng").await;
    let english = LOC_CHEROKEE_ALTO
        .replace("LANGUAGE=\"chr\"", "LANGUAGE=\"eng\"")
        .replace("ᎦᎪᎯ", "Tbe")
        .replace("ᎠᎴ", "cify")
        .replace("ᎦᏙᎯ", "met");
    fx.line_read(&english);
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert!(ids.is_empty());
    fx.options.loc_alto = Some(fx.tmp.path().join("nowhere"));
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert!(ids.is_empty());
    // A line read is for cohort pages only, and needs LoC's ALTO.
    fx.options.loc_alto = None;
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .is_err());
}

#[tokio::test]
async fn line_merge_v1_holds_a_page_with_under_half_model_lines() {
    let mut fx = Fixture::new("eng").await;
    fx.line_read(LOC_CHEROKEE_ALTO);
    let id = fx.export().await;
    // Both readings fail, so both lines keep LoC's text.
    let files = fx.line_result(&id, "\nᎦᎪᎯ\n");
    fx.import(&id, &files).await.unwrap();
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(record.held.as_deref(), Some("line-merge-v1: model_share"));
    assert_ne!(record.stage, Stage::Published);
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    // Its checked result is kept, so the report still has the page once the spool is gone.
    let accepted = fx.options.root.join("jobs").join(&id).join("accepted");
    for name in ["result.json", "text.txt", "layout.xml"] {
        assert!(accepted.join(name).exists(), "{name}");
    }
    assert_eq!(
        std::fs::read(accepted.join("text.txt")).unwrap(),
        "\nᎦᎪᎯ\n".as_bytes()
    );
    std::fs::remove_dir_all(files.0.parent().unwrap()).unwrap();
    let report = usnm_boinc::lines::report(&fx.options.root, None).unwrap();
    assert_eq!(report.len(), 1);
    assert_eq!(report[0].line_merge.verdict, "model_share");
    // Collecting it again keeps it held, from the kept result.
    fx.import(&id, &files).await.unwrap();
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id)
            .unwrap()
            .held
            .as_deref(),
        Some("line-merge-v1: model_share")
    );
}

/// A trust list with an English page scope trusting host 7 on `image`, and the line-job scope
/// for chr_phoenix (#1621) trusting `host`, from gold in the English page configuration.
fn line_trust(image: &str, host: u64) -> usnm_boinc::trust::Trust {
    use usnm_boinc::trust::{LineBasis, Scope, ScopedPolicy, Trust};
    let eng = ScopedPolicy {
        hosts: [(image.to_owned(), [7].into())].into(),
        manifest_sha256: "b".repeat(64),
        scope: Scope {
            language: "eng".into(),
            profile: "eng".into(),
            psm: 3,
            dpi: 300,
        },
        max_cer: 0.1,
        hold: None,
        line_basis: None,
    };
    let lines = ScopedPolicy {
        hosts: [(image.to_owned(), [host].into())].into(),
        manifest_sha256: "b".repeat(64),
        scope: Scope {
            language: "chr".into(),
            profile: "chr_phoenix".into(),
            psm: 13,
            dpi: 300,
        },
        max_cer: 0.1,
        hold: None,
        line_basis: Some(LineBasis {
            page_scope: eng.scope.clone(),
            evidence: "#1621 e2e: 3 Phoenix pages, model CER 26.19% vs 26.04% on hand-cut crops"
                .into(),
        }),
    };
    Trust {
        hosts: eng.hosts.clone(),
        manifest_sha256: Some(eng.manifest_sha256.clone()),
        scope: Some(eng.scope.clone()),
        max_cer: eng.max_cer,
        policies: vec![eng, lines],
        holds: Default::default(),
        v: usnm_boinc::trust::TRUST_VERSION,
    }
}

#[tokio::test]
async fn a_line_job_is_collected_through_the_trust_gate() {
    let mut fx = Fixture::new("eng").await;
    fx.line_read(LOC_CHEROKEE_ALTO);
    let id = fx.export().await;
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    let files = fx.line_result(&id, "ᎦᏙᎯ ᎠᎴ\nᎦᎪᎯ\n");
    let spool = fx.tmp.path().join("line-spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (source, logical) in [
        (&files.0, "result.json"),
        (&files.1, "text.txt"),
        (&files.2, "layout.xml"),
    ] {
        std::fs::copy(
            source,
            spool.join(format!("{}__file_{logical}", record.job.workunit())),
        )
        .unwrap();
    }
    let image = record.job.engine.image.clone();
    let run = |t: usnm_boinc::trust::Trust, host: u64| {
        let (root, spool, id) = (fx.options.root.clone(), spool.clone(), id.clone());
        let stores = &fx.stores;
        async move {
            usnm_boinc::trust::collect(
                &root,
                &spool,
                &id,
                &t,
                Some(host),
                stores.curated.as_ref(),
                stores.out.as_ref(),
            )
            .await
        }
    };
    // A page policy alone, at PSM 3, trusts no line job.
    let mut page_only = line_trust(&image, 42);
    page_only.policies.clear();
    assert!(run(page_only, 7).await.is_err());
    // A host the line scope doesn't list is refused, even one the English scope trusts.
    for (listed, host) in [(41, 42), (42, 7)] {
        assert!(matches!(
            run(line_trust(&image, listed), host).await.unwrap(),
            usnm_boinc::trust::Collected::Held(_)
        ));
    }
    assert_ne!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Published
    );
    // From a host the line scope lists, the line job is published.
    let trust = line_trust(&image, 42);
    let path = fx.tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec(&trust).unwrap()).unwrap();
    let loaded = usnm_boinc::trust::Trust::load(&path).unwrap();
    assert_eq!(
        run(loaded, 42).await.unwrap(),
        usnm_boinc::trust::Collected::Published
    );
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Published
    );
    assert_eq!(fx.stores.out.list("pages").await.unwrap().len(), 1);
}

/// The hand-off collect brings a line job's two sidecars down exactly (#1621), and nothing for
/// a page job.
#[tokio::test]
async fn the_handoff_brings_a_line_jobs_sidecars_exactly() {
    let mut fx = Fixture::new("eng").await;
    fx.line_read(LOC_CHEROKEE_ALTO);
    let id = fx.export().await;
    let handoff = store(fx.tmp.path(), "handoff");
    usnm_boinc::handoff::put(handoff.as_ref(), &fx.options.root, "dispatch")
        .await
        .unwrap();
    let collect_root = fx.tmp.path().join("collect");
    usnm_boinc::handoff::get_file(
        handoff.as_ref(),
        &format!("dispatch/jobs/{id}/record.json"),
        &collect_root.join("jobs").join(&id).join("record.json"),
    )
    .await
    .unwrap();
    assert_eq!(
        usnm_boinc::handoff::get_line_read(handoff.as_ref(), &collect_root, &id)
            .await
            .unwrap(),
        2
    );
    usnm_boinc::lines::sidecars(&collect_root.join("jobs").join(&id)).unwrap();
    // A page job has none to bring.
    let page = Fixture::new("eng").await;
    let page_id = page.export().await;
    usnm_boinc::handoff::put(handoff.as_ref(), &page.options.root, "dispatch")
        .await
        .unwrap();
    usnm_boinc::handoff::get_file(
        handoff.as_ref(),
        &format!("dispatch/jobs/{page_id}/record.json"),
        &collect_root.join("jobs").join(&page_id).join("record.json"),
    )
    .await
    .unwrap();
    assert_eq!(
        usnm_boinc::handoff::get_line_read(handoff.as_ref(), &collect_root, &page_id)
            .await
            .unwrap(),
        0
    );
}

/// The fixture page as a GHN page (#1622): its wire key, a scan on GHN's IIIF service, and the
/// line finder's boxes in place of LoC's ALTO. `held` is the merged-lines check's verdict.
const GHN_WIRE: &str = "ghnsn00000001/1900-01-01/ed-1/seq-1";
const GHN_DOC: &str = "ghn:sn00000001_1900-01-01_ed-1_seq-1";

impl Fixture {
    fn ghn(&mut self, held: bool) {
        let key: PageKey = GHN_WIRE.parse().unwrap();
        let base = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&self.options.manifest).unwrap(),
        ))
        .unwrap()
        .remove(0);
        let old = scan_path(
            &self.options.scans,
            &base,
            ImageSize::Full,
            ScanFormat::Jpeg,
        );
        let scan = std::fs::read(&old).unwrap();
        let row = ManifestRow::new(&key, &base.batch, base.batch_version, None, "mixed", 0.0);
        let path = scan_path(&self.options.scans, &row, ImageSize::Full, ScanFormat::Jpeg);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, &scan).unwrap();
        let mut side: Sidecar =
            serde_json::from_slice(&std::fs::read(sidecar_path(&old)).unwrap()).unwrap();
        side.doc_id = key.doc_id();
        side.iiif_base = format!("{}batch_x%2F0001.jp2", boinc::GHN_SCAN_ROOT);
        side.loc_url = format!("{}/full/full/0/default.jpg", side.iiif_base);
        std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
        std::fs::write(&self.options.manifest, prefetch::encode(&[row]).unwrap()).unwrap();
        std::fs::write(&self.options.pages, GHN_WIRE).unwrap();
        let (w, h) = usnm_boinc::lines::scan_size(&scan).unwrap();
        let page = serde_json::json!({"classifier": "test-classifier", "doc_id": GHN_DOC,
            "finder": "test-finder", "height": h, "held": held, "kind": "page",
            "scan_sha256": boinc::sha256(&scan), "tall_share": 0.02, "width": w});
        let line = |id: &str, y: u32, p: f64| {
            serde_json::json!({"box": [2, y, w - 2, y + 4], "chr": p >= 0.5, "id": id,
                "kind": "line", "p_chr": p})
        };
        let rows = [
            page,
            line("r0b1p1l1", 2, 0.9),
            line("r0b1p1l2", 8, 0.1),
            line("r1b1p1l1", 14, 0.7),
        ];
        let text: String = rows.iter().map(|r| format!("{r}\n")).collect();
        let dir = self.tmp.path().join("line-boxes");
        let id: usnm_core::page_id::PageId = GHN_DOC.parse().unwrap();
        let file = usnm_boinc::lines::boxes::path(&dir, &id);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(&file, text).unwrap();
        self.options.line_read = Some("chr".into());
        self.options.line_boxes = Some(dir);
    }
}

#[tokio::test]
async fn a_ghn_page_is_read_from_the_finders_boxes_and_held_under_its_ghn_id() {
    let mut fx = Fixture::new("eng").await;
    fx.ghn(false);
    let ledger_before = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    let id = fx.export().await;
    assert_eq!(fx.export().await, id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(record.stage, Stage::Reserved);
    assert_eq!(record.job.message.page, GHN_WIRE);
    assert!(record.job.scan.url.starts_with(boinc::GHN_SCAN_ROOT));
    let lines = record.job.lines.as_ref().unwrap();
    assert_eq!(
        lines
            .lines
            .iter()
            .map(|l| l.id.as_str())
            .collect::<Vec<_>>(),
        ["r0b1p1l1", "r1b1p1l1"]
    );
    // No native ledger row: nothing in the search pipeline names the page.
    let ledger_after = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(ledger_after
        .outstanding(&record.job.message.key().unwrap().doc_id())
        .is_none());
    assert_eq!(ledger_before.outcomes.len(), ledger_after.outcomes.len());
    let job_dir = fx.options.root.join("jobs").join(&id);
    let (basis, line_read) = usnm_boinc::lines::sidecars(&job_dir).unwrap();
    assert!(matches!(basis, usnm_boinc::lines::Basis::Boxes(_)));
    assert!(line_read.loc_alto_sha256.is_none());
    // The page is assembled from the readings, judged with line-assemble-v1, and held.
    let files = fx.line_result(&id, "ᎦᏙᎯ ᎠᎴ\n\n");
    fx.import(&id, &files).await.unwrap();
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(
        record.held.as_deref(),
        Some(format!("line-assemble-v1: admit; {GHN_DOC} is not ingested yet (#1622)").as_str())
    );
    let stats: serde_json::Value = serde_json::from_slice(
        &std::fs::read(job_dir.join(usnm_boinc::lines::MERGE_FILE)).unwrap(),
    )
    .unwrap();
    assert_eq!(stats["doc_id"], GHN_DOC);
    assert_eq!(
        stats["admission"],
        serde_json::json!({"rule": "line-assemble-v1", "verdict": "admit", "cherokee": 2, "model": 1})
    );
    assert_eq!(
        std::fs::read_to_string(job_dir.join(usnm_boinc::lines::ASSEMBLED_TEXT_FILE)).unwrap(),
        "ᎦᏙᎯ ᎠᎴ"
    );
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    assert!(fx.stores.out.list("alto").await.unwrap().is_empty());
    // A second import of the held page changes nothing.
    fx.import(&id, &files).await.unwrap();
    let report = usnm_boinc::lines::report(&fx.options.root, None).unwrap();
    assert_eq!(report.len(), 1);
    assert_eq!(report[0].doc_id.as_deref(), Some(GHN_DOC));
    assert_eq!(report[0].verdict, "no_loc_text");
    assert_eq!(report[0].line_merge.rule, "line-assemble-v1");
}

const PSU_BATCH: &str = "psu_pst_test";

impl Fixture {
    /// The fixture page as a Penn State page (#1592): a `psu_` batch, a scan on Penn State's
    /// site, and a title that isn't published, so its manifest row names the language.
    fn psu(&mut self) {
        let key: PageKey = "sn99999999/1900-01-01/ed-1/seq-1".parse().unwrap();
        let base = prefetch::decode(bytes::Bytes::from(
            std::fs::read(&self.options.manifest).unwrap(),
        ))
        .unwrap()
        .remove(0);
        let old = scan_path(
            &self.options.scans,
            &base,
            ImageSize::Full,
            ScanFormat::Jpeg,
        );
        let scan = std::fs::read(&old).unwrap();
        let row = ManifestRow::new(&key, PSU_BATCH, 2, Some("eng".into()), "mixed", 0.0);
        let path = scan_path(&self.options.scans, &row, ImageSize::Full, ScanFormat::Jpeg);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, &scan).unwrap();
        let mut side: Sidecar =
            serde_json::from_slice(&std::fs::read(sidecar_path(&old)).unwrap()).unwrap();
        side.doc_id = key.doc_id();
        side.batch = PSU_BATCH.into();
        side.batch_version = 2;
        side.loc_url = format!(
            "{}batch_pst_test_ver02/data/sn99999999/1900010101/0001.jp2",
            boinc::PSU_SCAN_ROOT
        );
        side.iiif_base = side.loc_url.clone();
        std::fs::write(sidecar_path(&path), serde_json::to_vec(&side).unwrap()).unwrap();
        std::fs::write(&self.options.manifest, prefetch::encode(&[row]).unwrap()).unwrap();
        std::fs::write(&self.options.pages, key.to_string()).unwrap();
        self.options.batch = PSU_BATCH.into();
    }
    async fn try_export(&self) -> anyhow::Result<Vec<String>> {
        usnm_boinc::export(
            &self.options,
            &self.state,
            self.stores.curated.as_ref(),
            self.stores.reference.as_ref(),
        )
        .await
    }
}

#[tokio::test]
async fn a_penn_state_page_is_exported_without_a_ledger_row_and_held() {
    let mut fx = Fixture::new("eng").await;
    fx.psu();
    let id = fx.export().await;
    assert_eq!(fx.export().await, id);
    let record = usnm_boinc::load(&fx.options.root, &id).unwrap();
    assert_eq!(record.stage, Stage::Reserved);
    assert_eq!(record.job.message.batch, PSU_BATCH);
    assert_eq!(record.job.message.language, "eng");
    assert!(record.job.scan.url.starts_with(boinc::PSU_SCAN_ROOT));
    assert_eq!(
        usnm_boinc::gate::kind(&record.job, false).unwrap(),
        "page-psu"
    );
    // Nothing in the search pipeline names the page.
    let doc = record.job.message.key().unwrap().doc_id();
    let ledger = ledger::load(fx.stores.curated.as_ref()).await.unwrap();
    assert!(ledger.outstanding(&doc).is_none());
    // Its checked result is kept beside the job and goes nowhere else.
    let files = fx.result(&id);
    fx.import(&id, &files).await.unwrap();
    let held = Some(format!(
        "Penn State page {doc} of {PSU_BATCH} is not ingested yet (#1592)"
    ));
    assert_eq!(usnm_boinc::load(&fx.options.root, &id).unwrap().held, held);
    let accepted = fx.options.root.join("jobs").join(&id).join("accepted");
    assert_eq!(
        std::fs::read(accepted.join("text.txt")).unwrap(),
        b"HELLO WORLD"
    );
    assert!(accepted.join("layout.xml").exists() && accepted.join("result.json").exists());
    assert!(fx.stores.out.list("pages").await.unwrap().is_empty());
    assert!(fx.stores.out.list("alto").await.unwrap().is_empty());
    // A second import of the held page changes nothing.
    fx.import(&id, &files).await.unwrap();
    assert_eq!(usnm_boinc::load(&fx.options.root, &id).unwrap().held, held);
}

#[tokio::test]
async fn a_penn_state_page_is_only_a_pinned_whole_page_job() {
    // Submission needs the version whose worker takes the scan, and leaves the job as it was.
    let mut fx = Fixture::new("eng").await;
    fx.psu();
    let id = fx.export().await;
    let project = fx.tmp.path().join("project");
    std::fs::create_dir_all(&project).unwrap();
    let err = usnm_boinc::submit::submit(&fx.options.root, &project, &id)
        .await
        .unwrap_err();
    assert!(err.to_string().contains("--app-version-num"), "{err:#}");
    assert_eq!(
        usnm_boinc::load(&fx.options.root, &id).unwrap().stage,
        Stage::Reserved
    );
    // Only whole pages of an explicit cohort are exported.
    let mut fx = Fixture::new("eng").await;
    fx.psu();
    fx.options.column_cut = true;
    let err = fx.try_export().await.unwrap_err();
    assert!(err.to_string().contains("whole pages"), "{err:#}");
    // Its jobs name no kept scan to read instead of the copy.
    let mut fx = Fixture::new("eng").await;
    fx.psu();
    fx.options.no_page_copy = true;
    let err = fx.try_export().await.unwrap_err();
    assert!(err.to_string().contains("page copies"), "{err:#}");
    // A LoC batch still needs its title published.
    let mut fx = Fixture::new("eng").await;
    fx.psu();
    let psu_row = prefetch::decode(bytes::Bytes::from(
        std::fs::read(&fx.options.manifest).unwrap(),
    ))
    .unwrap()
    .remove(0);
    let psu_scan = scan_path(
        &fx.options.scans,
        &psu_row,
        ImageSize::Full,
        ScanFormat::Jpeg,
    );
    let mut row = prefetch::decode(bytes::Bytes::from(
        std::fs::read(&fx.options.manifest).unwrap(),
    ))
    .unwrap()
    .remove(0);
    row.batch = "test_pilot".into();
    let scan = scan_path(&fx.options.scans, &row, ImageSize::Full, ScanFormat::Jpeg);
    std::fs::write(&fx.options.manifest, prefetch::encode(&[row]).unwrap()).unwrap();
    std::fs::create_dir_all(scan.parent().unwrap()).unwrap();
    std::fs::copy(&psu_scan, &scan).unwrap();
    let mut side: Sidecar =
        serde_json::from_slice(&std::fs::read(sidecar_path(&psu_scan)).unwrap()).unwrap();
    side.batch = "test_pilot".into();
    std::fs::write(sidecar_path(&scan), serde_json::to_vec(&side).unwrap()).unwrap();
    fx.options.batch = "test_pilot".into();
    let err = fx.try_export().await.unwrap_err();
    assert!(
        err.to_string().contains("title is not published"),
        "{err:#}"
    );
}

#[tokio::test]
async fn a_ghn_export_refuses_loc_pages_pages_loc_holds_and_skips_held_pages() {
    // A page held by the merged-lines check is passed over.
    let mut fx = Fixture::new("eng").await;
    fx.ghn(true);
    let ids = usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap();
    assert!(ids.is_empty());
    // A page LoC holds is refused.
    let mut fx = Fixture::new("eng").await;
    fx.ghn(false);
    let loc: PageKey = "sn00000001/1900-01-01/ed-1/seq-1".parse().unwrap();
    let dir = fx.tmp.path().join("loc-alto");
    let path = usnm_boinc::lines::loc_alto_path(&dir, &loc).unwrap();
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, LOC_CHEROKEE_ALTO).unwrap();
    fx.options.loc_alto = Some(dir);
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .is_err());
    // A GHN page needs the boxes, and the boxes are for GHN pages only.
    let mut fx = Fixture::new("eng").await;
    fx.ghn(false);
    fx.options.line_boxes = None;
    fx.options.loc_alto = Some(fx.tmp.path().join("nowhere"));
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .is_err());
    let mut fx = Fixture::new("eng").await;
    fx.line_read(LOC_CHEROKEE_ALTO);
    fx.options.line_boxes = Some(fx.tmp.path().join("line-boxes"));
    assert!(usnm_boinc::export(
        &fx.options,
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .is_err());
}
