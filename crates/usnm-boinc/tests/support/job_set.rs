//! One new job of each kind volunteers' `usnm_ocr` workers are sent, built by the real exporter.
//!
//! In #2600 the exporter began to make job ids that the released worker refused, and no test
//! read new jobs with an old worker. With `USNM_JOB_SET_DIR` set, this test leaves the jobs in
//! that directory, one `<app version>/<kind>/` each, and CI runs the released images on them
//! (`scripts/ci/released-workers.py`). Without it, the test only checks that they build.
use super::*;
use std::collections::{BTreeMap, BTreeSet};
use usnm_boinc::{gate, retry};
use usnm_ocr_contract::boinc::bundle::{Bundle, JOB_FILE, PAGES_FILE};

/// The released workers, by app version, that CI runs the jobs on.
const WORKERS: &str = include_str!("../../../../boinc/project/served-ocr-workers.json");
/// A damage score whose exact value and legacy float reading differ, as in #2600.
const ODD_SCORE: f64 = 0.235_294_117_647_058_82;

#[derive(serde::Deserialize)]
struct Worker {
    app_version_num: u32,
    image: String,
    kinds: Vec<String>,
    refuses: BTreeMap<String, String>,
}
#[derive(serde::Deserialize)]
struct Workers {
    workers: Vec<Worker>,
}

type Files = Vec<(&'static str, Vec<u8>)>;

/// The files the BOINC client gives the worker for a job of one page.
fn single(root: &Path, id: &str) -> (Job, Files) {
    let dir = root.join("jobs").join(id);
    let request = std::fs::read(dir.join("request.json")).unwrap();
    let page = std::fs::read(dir.join("page")).unwrap();
    let job: Job = serde_json::from_slice(&request).unwrap();
    job.validate().unwrap();
    // The rule of #2600: a job only its exact score's id fits is never made.
    assert!(!job.exact_only().unwrap(), "{id} is an exact-only job");
    (job, vec![("page", page), ("request.json", request)])
}

/// The files the BOINC client gives the worker for a bundle of these jobs, and its first job.
fn bundled(root: &Path, ids: [&String; 2]) -> (Job, Files) {
    let (mut jobs, mut scans) = (Vec::new(), Vec::new());
    for id in ids {
        let (job, files) = single(root, id);
        jobs.push(job);
        scans.extend(&files[0].1);
    }
    let first = jobs[0].clone();
    let bundle = Bundle::new(jobs).unwrap();
    bundle.validate().unwrap();
    let files = vec![
        (PAGES_FILE, scans),
        (JOB_FILE, serde_json::to_vec_pretty(&bundle).unwrap()),
    ];
    (first, files)
}

/// A retry of job `id`, after every copy of its workunit failed.
async fn retried(fx: &Fixture, id: &str, version: u32, image: &str) -> String {
    let root = &fx.options.root;
    let spool = fx.tmp.path().join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    std::fs::write(spool.join(format!("usnm_{id}_error")), "0x2").unwrap();
    // It journals the failure, then reports it.
    let failed = usnm_boinc::collect(
        root,
        &spool,
        id,
        fx.stores.curated.as_ref(),
        fx.stores.out.as_ref(),
    )
    .await;
    assert!(failed.is_err());
    let record = usnm_boinc::load(root, id).unwrap();
    assert_eq!(record.stage, Stage::Failed);
    // A retry needs the page's failure settled in the ledger first.
    retry::dead_letter(&record, fx.stores.out.as_ref(), fx.stores.queue.as_ref())
        .await
        .unwrap();
    sync::run(
        &fx.state,
        "test-boinc",
        &fx.stores,
        &sync::Options::default(),
    )
    .await
    .unwrap();
    retry::prepare(
        &retry::Options {
            root,
            spool: &spool,
            previous_job: id,
            expected: retry::ExpectedTerminal::Mask(2),
            app_version_num: version,
            image,
            reviewed_reason: "job set",
            timeout_secs: None,
            native_host: None,
            note: None,
            parent_platform: None,
            now: None,
            handoff: fx.stores.out.as_ref(),
        },
        &fx.state,
        fx.stores.curated.as_ref(),
        fx.stores.reference.as_ref(),
    )
    .await
    .unwrap()
}

/// Every kind of job, for a worker of this version and image digest.
async fn kinds(version: u32, image: &str) -> BTreeMap<&'static str, Files> {
    let mut set = BTreeMap::new();
    let mut fx = Fixture::new("eng").await;
    fx.options.image = image.into();
    fx.cohort(5, 0);
    let mut rows = prefetch::decode(bytes::Bytes::from(
        std::fs::read(&fx.options.manifest).unwrap(),
    ))
    .unwrap();
    for row in &mut rows {
        if matches!(row.seq, 2 | 3 | 5) {
            row.damage_rate = ODD_SCORE;
        }
    }
    std::fs::write(&fx.options.manifest, prefetch::encode(&rows).unwrap()).unwrap();
    let ids: BTreeMap<u16, String> = export_with(&fx, &fx.options)
        .await
        .unwrap()
        .into_iter()
        .map(|id| {
            let job = usnm_boinc::load(&fx.options.root, &id).unwrap().job;
            (job.message.key().unwrap().seq, id)
        })
        .collect();
    let root = &fx.options.root;

    // Each job is of the kind the server's own check takes it for (`usnm_boinc::gate`).
    let (page, files) = single(root, &ids[&1]);
    assert_eq!(gate::kind(&page, false).unwrap(), "page");
    set.insert("page", files);

    let (odd, files) = single(root, &ids[&2]);
    assert_ne!(odd.identity().unwrap(), odd.exact_identity().unwrap());
    // What the exporter made in #2600, which a worker built before it must refuse: it shows
    // that the check can fail.
    let mut exact = odd.clone();
    exact.id = odd.exact_identity().unwrap();
    assert!(exact.exact_only().unwrap());
    set.insert(
        "exact-identity",
        vec![
            files[0].clone(),
            ("request.json", serde_json::to_vec(&exact).unwrap()),
        ],
    );
    assert_eq!(gate::kind(&odd, false).unwrap(), "page-score");
    set.insert("page-score", files);

    let child = retried(&fx, &ids[&3], version, image).await;
    let (job, files) = single(root, &child);
    assert_eq!((job.v, job.attempt), (Job::version_for(true, false), 1));
    assert_eq!(gate::kind(&job, false).unwrap(), "retry");
    set.insert("retry", files);

    let (job, files) = bundled(root, [&ids[&4], &ids[&5]]);
    assert_eq!(gate::kind(&job, true).unwrap(), "bundle");
    set.insert("bundle", files);

    // The same three kinds from a column-cut plan (#2122).
    let mut fx = Fixture::new("eng").await;
    fx.options.image = image.into();
    fx.options.column_cut = true;
    fx.cohort(4, 0);
    let ids = export_with(&fx, &fx.options).await.unwrap();
    let root = &fx.options.root;

    let (job, files) = single(root, &ids[0]);
    assert_eq!(gate::kind(&job, false).unwrap(), "page-column-cut");
    set.insert("page-column-cut", files);

    let child = retried(&fx, &ids[1], version, image).await;
    let (job, files) = single(root, &child);
    assert_eq!(gate::kind(&job, false).unwrap(), "retry-column-cut");
    set.insert("retry-column-cut", files);

    let (job, files) = bundled(root, [&ids[2], &ids[3]]);
    assert_eq!(gate::kind(&job, true).unwrap(), "bundle-column-cut");
    set.insert("bundle-column-cut", files);

    let mut fx = Fixture::new("eng").await;
    fx.options.image = image.into();
    fx.line_read(LOC_CHEROKEE_ALTO);
    let id = fx.export().await;
    let (job, files) = single(&fx.options.root, &id);
    assert_eq!(job.v, boinc::LINES_VERSION);
    assert_eq!(gate::kind(&job, false).unwrap(), "lines");
    set.insert("lines", files);

    let mut fx = Fixture::new("eng").await;
    fx.options.image = image.into();
    fx.psu();
    let id = fx.export().await;
    let (job, files) = single(&fx.options.root, &id);
    assert_eq!(gate::kind(&job, false).unwrap(), "page-psu");
    set.insert("page-psu", files);
    set
}

#[tokio::test]
async fn every_kind_of_job_is_built_for_each_released_worker() {
    let workers: Workers = serde_json::from_str(WORKERS).unwrap();
    let out = std::env::var_os("USNM_JOB_SET_DIR").map(PathBuf::from);
    let (mut run, mut made) = (BTreeSet::new(), BTreeSet::new());
    for worker in &workers.workers {
        let digest = worker.image.split_once('@').unwrap().1;
        let set = kinds(worker.app_version_num, digest).await;
        for kind in worker.kinds.iter().chain(worker.refuses.keys()) {
            let files = set
                .get(kind.as_str())
                .unwrap_or_else(|| panic!("no job of kind {kind}"));
            run.insert(kind.clone());
            if let Some(out) = &out {
                let dir = out.join(worker.app_version_num.to_string()).join(kind);
                std::fs::create_dir_all(&dir).unwrap();
                for (name, bytes) in files {
                    std::fs::write(dir.join(name), bytes).unwrap();
                }
            }
        }
        made = set.keys().map(|kind| (*kind).to_owned()).collect();
    }
    assert_eq!(run, made, "every kind goes to a released worker");
}
