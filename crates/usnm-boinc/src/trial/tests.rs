//! A campaign from stage to collect against stand-ins for BOINC's own tools, and the wall between
//! a trial and production.
use super::limits::{FreeBytes, Limits, GB, MAX_TRIAL_BYTES, MAX_UNFINISHED, MIN_FREE_BYTES};
use super::{campaign::Campaign, collect, stage, submit, JOB_FILE};
use std::os::unix::fs::PermissionsExt as _;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, SystemTime};
use usnm_ocr_contract::boinc::sha256;
use usnm_ocr_contract::trial::{
    FailureClass, Outcome, Reading, Result as TrialResult, Span, LAYOUTS_FILE, RESULT_FILE,
    TEXTS_FILE, VERSION,
};

const ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><MeasurementUnit>pixel</MeasurementUnit><sourceImageInformation><fileName>page</fileName></sourceImageInformation></Description><Layout><Page ID="P1" WIDTH="100" HEIGHT="100" PHYSICAL_IMG_NR="1"><PrintSpace HPOS="0" VPOS="0" WIDTH="100" HEIGHT="100"></PrintSpace></Page></Layout></alto>"#;

fn doc(n: usize) -> String {
    format!("sn00000001_1900-01-0{n}_ed-1_seq-1")
}

/// A scan of the two markers that the stage looks for, and `text` between them.
fn jpeg(text: &str) -> Vec<u8> {
    [b"\xff\xd8\xff", text.as_bytes(), b"\xff\xd9"].concat()
}

/// The scans, a BOINC project with stand-ins for its tools, and the campaigns beside them.
struct Site {
    dir: tempfile::TempDir,
}

impl Site {
    /// `scans` pages. The text production has is known of the first only: `eng`.
    fn new(scans: usize) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let site = Self { dir };
        for sub in [
            "scans/a",
            "project/bin",
            "project/download",
            "project/templates",
            "project/results/7301",
        ] {
            std::fs::create_dir_all(site.path(sub)).unwrap();
        }
        let mut list = String::new();
        for n in 1..=scans {
            std::fs::write(
                site.path(&format!("scans/a/{n}.jpg")),
                jpeg(&format!("scan {n}")),
            )
            .unwrap();
            let mut row = serde_json::json!({"doc_id": doc(n), "scan": format!("a/{n}.jpg")});
            if n == 1 {
                row["production_text_sha256"] = sha256(b"eng").into();
            }
            list.push_str(&format!("{row}\n"));
        }
        std::fs::write(site.path("pages.jsonl"), list).unwrap();
        for name in ["first", "second"] {
            std::fs::write(site.path(&format!("{name}.traineddata")), name).unwrap();
        }
        let lock = usnm_ocr_worker::engine::MODELS_LOCK;
        std::fs::write(site.path("models.lock"), lock).unwrap();
        site.tool("dir_hier_path", "echo \"download/$1\"");
        site.tool("create_work", "[ ! -e fail ] && echo \"$*\" >> created");
        site.install("1.16", "x86_64-pc-linux-gnu", &"a".repeat(64));
        site
    }

    /// A stand-in for one of BOINC's tools.
    fn tool(&self, name: &str, body: &str) {
        let text = format!("#!/bin/sh\n{body}\n");
        usnm_test_support::write_executable(self.path("project/bin").join(name), text).unwrap();
    }

    /// Installs a Docker build of `usnm_ocr` that runs the worker image `digest`, signed as
    /// `update_versions` wants it.
    fn install(&self, version: &str, platform: &str, digest: &str) {
        let dir = self.path(&format!(
            "project/apps/usnm_ocr/{version}/{platform}__docker"
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let name = format!("Dockerfile_usnm_ocr_{version}_{platform}_docker");
        let text = format!("FROM registry.example/worker@sha256:{digest}\n");
        std::fs::write(dir.join(&name), text).unwrap();
        std::fs::write(dir.join(format!("{name}.sig")), "signature").unwrap();
    }

    fn path(&self, name: &str) -> PathBuf {
        self.dir.path().join(name)
    }

    fn stage(&self, campaign: &str) -> stage::Options {
        stage::Options {
            root: self.path(campaign),
            scans: vec![self.path("scans")],
            pages: self.path("pages.jsonl"),
            models: ["first", "second"]
                .map(|n| (n.to_owned(), self.path(&format!("{n}.traineddata"))))
                .to_vec(),
            campaign: campaign.to_owned(),
            engine_image: format!("sha256:{}", "a".repeat(64)),
            engine_models_lock: self.path("models.lock"),
            engine_bases: ["b", "c"]
                .map(|d| format!("registry.example/tesseract@sha256:{}", d.repeat(64)))
                .into(),
            engine_version: "5.5.0".into(),
            timeout_secs: 1200,
            max_pages: 5,
        }
    }

    fn submit(&self, campaign: &str) -> submit::Options {
        submit::Options {
            root: self.path(campaign),
            scans: vec![self.path("scans")],
            project: self.path("project"),
            app_version_num: 116,
            max_units: 10,
            target_host: None,
            priority: 0,
            limits: Limits::default(),
        }
    }

    /// Every file of the project and of a campaign.
    fn files(&self, campaign: &str) -> Vec<PathBuf> {
        let mut dirs = vec![self.path("project"), self.path(campaign)];
        let mut files = vec![];
        while let Some(dir) = dirs.pop() {
            for entry in std::fs::read_dir(dir).unwrap() {
                let path = entry.unwrap().path();
                if path.is_dir() {
                    dirs.push(path);
                } else {
                    files.push(path);
                }
            }
        }
        files.sort();
        files
    }

    /// The bytes that the first submit of page `n` puts in the download tree.
    fn new_bytes(&self, campaign: &str, n: usize) -> u64 {
        let c = Campaign::load(&self.path(campaign)).unwrap();
        let job = self
            .path(campaign)
            .join("units")
            .join(doc(n))
            .join(JOB_FILE);
        let models: u64 = c.models.iter().map(|m| m.bytes).sum();
        models + c.pages[n - 1].scan.bytes + std::fs::metadata(job).unwrap().len()
    }

    /// The arguments of each create_work so far.
    fn created(&self) -> Vec<String> {
        std::fs::read_to_string(self.path("project/created"))
            .unwrap_or_default()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    fn downloads(&self) -> Vec<String> {
        let mut names: Vec<_> = std::fs::read_dir(self.path("project/download"))
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }

    fn collect(&self, campaign: &str) -> (collect::Summary, Vec<serde_json::Value>) {
        self.collect_at(campaign, SystemTime::now())
    }

    fn collect_at(
        &self,
        campaign: &str,
        now: SystemTime,
    ) -> (collect::Summary, Vec<serde_json::Value>) {
        let out = self.path("out");
        let opts = collect::Options {
            root: self.path(campaign),
            project: self.path("project"),
            out: out.clone(),
        };
        let summary = collect::run_at(&opts, now).unwrap();
        let index = std::fs::read_to_string(out.join("index.jsonl")).unwrap();
        let rows: Vec<serde_json::Value> = index
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert!(rows.iter().all(|r| r["use"] == "study"));
        (summary, rows)
    }

    /// Puts what the worker returns for page `n` into the spool. The second model failed.
    fn return_page(&self, campaign: &Campaign, n: usize, control: &str) {
        let page = &campaign.pages[n - 1];
        let job = campaign.job(&page.doc_id, &page.scan).unwrap();
        let (mut texts, mut layouts) = (vec![], vec![]);
        let readings = job
            .readings()
            .map(|(name, sum)| Reading {
                name: name.into(),
                model_sha256: sum.into(),
                outcome: match name {
                    "second" => Outcome::Failed {
                        class: FailureClass::Exit,
                        code: Some(1),
                        signal: None,
                        detail: None,
                    },
                    _ => Outcome::Ok {
                        text: Span::push(
                            &mut texts,
                            if name == "eng" { control } else { name }.as_bytes(),
                        ),
                        layout: Span::push(&mut layouts, ALTO.as_bytes()),
                    },
                },
                seconds: Some(70.0),
                cpu_seconds: (name != "second").then_some(65.5),
                peak_rss_kib: None,
            })
            .collect();
        let result = TrialResult {
            v: VERSION,
            job_sha256: job.identity().unwrap(),
            engine_version: "5.5.0".into(),
            engine_base: job.engine.bases[1].clone(),
            host_id: Some(4217),
            readings,
            completed_at: "2026-12-31T00:00:00Z".into(),
        };
        let wu = &page.workunit;
        for (name, bytes) in [
            (RESULT_FILE, serde_json::to_vec(&result).unwrap()),
            (TEXTS_FILE, texts),
            (LAYOUTS_FILE, layouts),
        ] {
            std::fs::write(
                self.path(&format!("project/results/7301/{wu}__file_{name}")),
                bytes,
            )
            .unwrap();
        }
    }
}

/// Submits to a disk with room for anything.
async fn send(opts: &submit::Options) -> anyhow::Result<submit::Summary> {
    send_to(opts, &|_| Ok(u64::MAX)).await
}

async fn send_to(opts: &submit::Options, free: FreeBytes<'_>) -> anyhow::Result<submit::Summary> {
    let mut summary = submit::Summary::default();
    submit::run(opts, free, &mut summary).await?;
    Ok(summary)
}

fn has(args: &str, pair: &str) -> bool {
    format!(" {args} ").contains(&format!(" {pair} "))
}

#[test]
fn a_campaign_records_every_input_and_makes_the_same_units_again() {
    let site = Site::new(2);
    let s = stage::run(&site.stage("one")).unwrap();
    assert_eq!((s.staged, s.refused), (2, 0));
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.r#use, "study");
    assert_eq!(c.control.name, "eng");
    assert_eq!(c.models[1].sha256, sha256(b"second"));
    assert_eq!(c.pages[0].path, Path::new("a/1.jpg"));
    assert_eq!(c.pages[0].production_text_sha256, Some(sha256(b"eng")));
    assert_eq!(c.pages[1].production_text_sha256, None);
    for p in &c.pages {
        let written = std::fs::read(site.path("one/units").join(&p.doc_id).join(JOB_FILE)).unwrap();
        let job: usnm_ocr_contract::trial::Job = serde_json::from_slice(&written).unwrap();
        assert_eq!(job, c.job(&p.doc_id, &p.scan).unwrap());
        assert_eq!(job.workunit().unwrap(), p.workunit);
    }
    // The campaign can't be written over, and a manifest that was changed is refused.
    let error = stage::run(&site.stage("one")).unwrap_err().to_string();
    assert!(error.contains("already holds a campaign"), "{error}");
    let mut changed = c.clone();
    changed.models[0].bytes += 1;
    changed.save(&site.path("one")).unwrap();
    assert!(Campaign::load(&site.path("one")).is_err());
}

/// The worker takes its own image's control only. The build that stages can have another lock.
#[test]
fn the_controls_sum_comes_from_the_lock_of_the_image_that_will_read() {
    let site = Site::new(1);
    let stage = |lock: &[u8]| {
        std::fs::write(site.path("models.lock"), lock).unwrap();
        stage::run(&site.stage("one"))
    };
    let line = |name: &str, sum: &str| {
        format!("# a comment\ntessdata/{name}.traineddata https://models.example/{name} {sum}\n")
    };
    let sum = "d".repeat(64);
    for lock in ["", &line("deu", &sum), &line("eng", "d")] {
        let error = format!("{:#}", stage(lock.as_bytes()).unwrap_err());
        assert!(error.contains("has no checksum of eng"), "{error}");
    }
    let error = format!("{:#}", stage(b"\xff").unwrap_err());
    assert!(error.contains("is not a models.lock"), "{error}");
    assert!(!site.path("one/campaign.json").exists());

    let lock = line("eng", &sum);
    stage(lock.as_bytes()).unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.control.sha256, sum);
    assert!(!usnm_ocr_worker::engine::MODELS_LOCK.contains(&sum));
    assert_eq!(c.models_lock_sha256, sha256(lock.as_bytes()));
}

#[test]
fn a_page_list_that_cannot_be_sent_is_refused() {
    let site = Site::new(1);
    let list = |rows: &[serde_json::Value]| {
        let text: String = rows.iter().map(|r| format!("{r}\n")).collect();
        std::fs::write(site.path("pages.jsonl"), text).unwrap();
        stage::run(&site.stage("one"))
    };
    let row = |n: usize, scan: &str| serde_json::json!({"doc_id": doc(n), "scan": scan});
    for (says, rows) in [
        ("lists no page", vec![]),
        ("a page twice", vec![row(1, "a/1.jpg"), row(1, "a/1.jpg")]),
        ("relative to --scans", vec![row(1, "../pages.jsonl")]),
        ("relative to --scans", vec![row(1, "/a/1.jpg")]),
        (
            "over --max-pages",
            (1..=6).map(|n| row(n, "a/1.jpg")).collect(),
        ),
        // A wrong --scans, not a campaign of no pages.
        (
            "no page can be sent; sn00000001_1900-01-01_ed-1_seq-1: no directory of --scans holds a/8.jpg",
            vec![row(1, "a/8.jpg"), row(2, "a/9.jpg")],
        ),
    ] {
        let error = format!("{:#}", list(&rows).unwrap_err());
        assert!(error.contains(says), "{says}: {error}");
        assert!(!site.path("one/campaign.json").exists());
    }
    // A JP2 cut short: a 'jp2c' box that declares 256 bytes and holds 4.
    let cut = b"\x00\x00\x00\x0cjP  \r\n\x87\n\x00\x00\x01\x00jp2c\xff\x4f\xff\x51";
    std::fs::write(site.path("scans/a/2.jp2"), cut).unwrap();
    std::fs::write(site.path("scans/a/3.jpg"), "").unwrap();
    let over = std::fs::File::create(site.path("scans/a/4.jpg")).unwrap();
    over.set_len(usnm_ocr_contract::boinc::MAX_SCAN as u64 + 1)
        .unwrap();
    let s = list(&[
        row(2, "a/2.jp2"),
        row(3, "a/3.jpg"),
        row(4, "a/4.jpg"),
        row(5, "a/5.jpg"),
        row(1, "a/1.jpg"),
    ])
    .unwrap();
    assert_eq!((s.staged, s.refused), (1, 4));
    let (_, rows) = site.collect("one");
    for (row, (n, says)) in rows[1..].iter().zip([
        (2, "cut short"),
        (3, "empty"),
        (4, "over size limit"),
        (5, "no directory of --scans holds a/5.jpg"),
    ]) {
        assert_eq!(row["status"], "not_staged");
        assert_eq!(row["doc_id"], doc(n));
        assert!(row["reason"].as_str().unwrap().contains(says), "{row}");
    }
    assert_eq!(rows.len(), 5);
}

/// A decoder reads a cut-short JPEG with the rest made grey, so no reading of it would say so.
#[test]
fn a_scan_that_is_not_a_whole_jp2_or_jpeg_is_refused() {
    let site = Site::new(4);
    let whole = jpeg("scan 2");
    let write = |n: usize, bytes: &[u8]| {
        std::fs::write(site.path(&format!("scans/a/{n}.jpg")), bytes).unwrap();
    };
    write(1, &whole[..whole.len() - 1]);
    // Padding after the marker is not part of the image.
    write(2, &[&whole[..], &[0; 3]].concat());
    write(3, b"\x89PNG\r\n\x1a\n");
    write(4, b"<html>Not found</html>");
    let s = stage::run(&site.stage("one")).unwrap();
    assert_eq!((s.staged, s.refused), (1, 3));
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.pages[0].doc_id, doc(2));
    let refused: Vec<_> = c.refused.iter().map(|r| r.reason.as_str()).collect();
    assert_eq!(
        refused,
        [
            "the scan is cut short: the JPEG has no end-of-image marker",
            "the scan is neither a JP2 nor a JPEG",
            "the scan is neither a JP2 nor a JPEG",
        ]
    );
}

/// A store may hold links into an older one. Only a directory that the command names is read.
#[tokio::test]
async fn a_link_is_followed_only_into_a_directory_that_was_named() {
    use std::os::unix::fs::symlink;
    let site = Site::new(2);
    // A link to a file, and a directory link on the way to one.
    std::fs::create_dir_all(site.path("older/b")).unwrap();
    std::fs::rename(site.path("scans/a/1.jpg"), site.path("older/b/1.jpg")).unwrap();
    std::fs::rename(site.path("scans/a/2.jpg"), site.path("older/b/2.jpg")).unwrap();
    symlink(site.path("older/b/1.jpg"), site.path("scans/a/1.jpg")).unwrap();
    symlink(site.path("older/b"), site.path("scans/b")).unwrap();
    let page = |n: usize, scan: &str| {
        let row = serde_json::json!({"doc_id": doc(n), "scan": scan});
        std::fs::write(site.path("pages.jsonl"), format!("{row}\n")).unwrap();
    };
    let mut both = site.stage("none");
    both.scans.push(site.path("older"));
    for (n, scan) in [(1, "a/1.jpg"), (2, "b/2.jpg")] {
        page(n, scan);
        let error = format!("{:#}", stage::run(&site.stage("none")).unwrap_err());
        let says = format!("no directory of --scans holds {scan}");
        assert!(error.contains(&says), "{error}");

        let name = format!("linked-{n}");
        both.root = site.path(&name);
        both.campaign.clone_from(&name);
        stage::run(&both).unwrap();
        let mut opts = site.submit(&name);
        let s = send(&opts).await.unwrap();
        assert_eq!((s.submitted, s.skipped.len()), (0, 1), "{scan}");
        opts.scans.push(site.path("older"));
        assert_eq!(send(&opts).await.unwrap().submitted, 1, "{scan}");
    }
}

#[tokio::test]
async fn units_are_pinned_and_none_is_submitted_twice() {
    let site = Site::new(3);
    stage::run(&site.stage("one")).unwrap();
    let mut opts = site.submit("one");
    opts.max_units = 2;
    assert_eq!(send(&opts).await.unwrap().submitted, 2);
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.already), (1, 2));
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.already), (0, 3));

    let c = Campaign::load(&site.path("one")).unwrap();
    let created = site.created();
    assert_eq!(created.len(), 3);
    for (args, page) in created.iter().zip(&c.pages) {
        for pair in [
            "--appname usnm_ocr",
            "--batch 7301",
            "--app_version_num 116",
            "--min_quorum 1",
            "--target_nresults 1",
            "--max_success_results 1",
            "--max_error_results 3",
            "--max_total_results 4",
            "--rsc_memory_bound 1610612736",
            "--rsc_disk_bound 2147483648",
            "--delay_bound 259200",
            "--rsc_fpops_est 3e12",
            "--rsc_fpops_bound 3e14",
            "--priority 0",
            "--wu_template templates/usnm_trial_v2_2_in",
            "--result_template templates/usnm_trial_v2_2_out",
        ] {
            assert!(has(args, pair), "{pair}: {args}");
        }
        assert!(has(args, &format!("--wu_name {}", page.workunit)));
        assert!(!args.contains("--target_host"));
        assert!(
            args.ends_with(&format!(
                " {}_json usnm_trial_scan_{} usnm_trial_model_{} usnm_trial_model_{}",
                page.workunit, page.scan.sha256, c.models[0].sha256, c.models[1].sha256
            )),
            "{args}"
        );
    }
    // One entry for each submit that made units, with its settings.
    assert_eq!(c.submits.len(), 2);
    assert_eq!(c.submits[0].app_version_num, 116);
    let unit = site.path("one/units").join(doc(1));
    let marker = std::fs::read_to_string(unit.join("submitted")).unwrap();
    let marker: serde_json::Value = serde_json::from_str(&marker).unwrap();
    assert_eq!(marker["workunit"], c.pages[0].workunit);

    let template = |name: &str| std::fs::read_to_string(site.path("project").join(name)).unwrap();
    let input = template("templates/usnm_trial_v2_2_in");
    // The scan and the models are for other units too; the models also stay on the computer, for
    // 28 days.
    assert_eq!(input.matches("<no_delete/>").count(), 3);
    let kept = "<sticky/><sticky_lifetime>2419200</sticky_lifetime>";
    assert_eq!(input.matches(kept).count(), 2);
    assert_eq!(input.matches("<sticky/>").count(), 2);
    assert_eq!(input.matches("<copy_file/>").count(), 4);
    for (n, name) in [JOB_FILE, "page", "model_0", "model_1"].iter().enumerate() {
        assert!(input.contains(&format!(
            "<file_number>{n}</file_number><open_name>{name}</open_name>"
        )));
    }
    let output = template("templates/usnm_trial_v2_2_out");
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        assert!(output.contains(&format!("<open_name>{name}</open_name>")));
    }
    let max = usnm_ocr_contract::trial::max_layouts(3);
    assert!(output.contains(&format!("<max_nbytes>{max}</max_nbytes>")));
    // BOINC's daemons and the web server, which run as other users, can read all of it.
    for dir in ["project/download", "project/templates"] {
        for file in std::fs::read_dir(site.path(dir)).unwrap() {
            let file = file.unwrap();
            let mode = file.metadata().unwrap().permissions().mode();
            assert_eq!(mode & 0o444, 0o444, "{:?}", file.path());
        }
    }
}

#[tokio::test]
async fn units_go_to_one_computer_only_where_the_project_allows_it() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    let mut opts = site.submit("one");
    opts.target_host = Some(7);
    let config = |on: u8| {
        std::fs::write(
            site.path("project/config.xml"),
            format!("<boinc><config><enable_assignment>{on}</enable_assignment></config></boinc>"),
        )
        .unwrap();
    };
    config(0);
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(error.contains("enable_assignment"), "{error}");
    config(1);
    send(&opts).await.unwrap();
    assert!(has(&site.created()[0], "--target_host 7"));
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.submits[0].target_host, Some(7));
}

#[tokio::test]
async fn two_campaigns_share_one_scan_and_one_copy_of_a_model() {
    let site = Site::new(1);
    for name in ["one", "two"] {
        stage::run(&site.stage(name)).unwrap();
        send(&site.submit(name)).await.unwrap();
    }
    assert_eq!(site.created().len(), 2);
    let names = site.downloads();
    let count = |prefix: &str| names.iter().filter(|n| n.starts_with(prefix)).count();
    assert_eq!(count("usnm_trial_scan_"), 1, "{names:?}");
    assert_eq!(count("usnm_trial_model_"), 2, "{names:?}");
    // The jobs, one for each campaign.
    assert_eq!(names.len(), 5, "{names:?}");
}

#[tokio::test]
async fn a_submit_that_must_not_start_leaves_nothing() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    let mut first = site.submit("one");
    first.priority = 1;
    let mut unpinned = site.submit("one");
    unpinned.app_version_num = 0;
    for (says, opts) in [("--priority", first), ("--app-version-num", unpinned)] {
        let error = send(&opts).await.unwrap_err().to_string();
        assert!(error.contains(says), "{says}: {error}");
        assert!(site.downloads().is_empty() && site.created().is_empty());
        let c = Campaign::load(&site.path("one")).unwrap();
        assert!(c.submits.is_empty());
    }
    // Without a single page to send, there is no submit to record.
    std::fs::write(site.path("scans/a/1.jpg"), jpeg("scan X")).unwrap();
    let s = send(&site.submit("one")).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (0, 1));
    assert!(site.created().is_empty());
    let c = Campaign::load(&site.path("one")).unwrap();
    assert!(c.submits.is_empty());
}

/// The version number only names a build. The image in it decides what reads the pages.
#[tokio::test]
async fn a_version_that_runs_another_image_sends_nothing() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    // One of two platforms of a version, every platform of one, and a version that isn't there.
    site.install("1.17", "x86_64-pc-linux-gnu", &"a".repeat(64));
    site.install("1.17", "aarch64-apple-darwin", &"d".repeat(64));
    site.install("1.18", "x86_64-pc-linux-gnu", &"d".repeat(64));
    for (version, says) in [
        (117, "doesn't run the campaign's worker image"),
        (118, "doesn't run the campaign's worker image"),
        (119, "holds no Docker build of --app-version-num 119"),
    ] {
        let mut opts = site.submit("one");
        opts.app_version_num = version;
        let error = format!("{:#}", send(&opts).await.unwrap_err());
        assert!(error.contains(says), "{version}: {error}");
        assert!(site.downloads().is_empty() && site.created().is_empty());
    }
    // A build that isn't Docker's, such as the native one of the same version, has no image.
    std::fs::create_dir_all(site.path("project/apps/usnm_ocr/1.16/x86_64-pc-linux-gnu")).unwrap();
    assert_eq!(send(&site.submit("one")).await.unwrap().submitted, 1);
}

/// The step says what the trial files would take with this submit, and stops over 20 GB.
#[tokio::test]
async fn a_submit_that_would_put_too_much_in_the_download_tree_copies_nothing() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    let new = site.new_bytes("one", 1);
    // Left by earlier submits, in the two places BOINC puts a file.
    std::fs::create_dir(site.path("project/download/3f")).unwrap();
    let sized = |name: &str, bytes: u64| {
        let file = std::fs::File::create(site.path("project/download").join(name)).unwrap();
        file.set_len(bytes).unwrap();
    };
    let (scan, model) = ("d".repeat(64), "e".repeat(64));
    sized(&format!("usnm_trial_model_{model}"), 5 * GB);
    sized("another_apps_file", 40 * GB);
    let scan = format!("3f/usnm_trial_scan_{scan}");
    sized(&scan, MAX_TRIAL_BYTES - 5 * GB - new + 1);
    let before = site.files("one");
    let mut opts = site.submit("one");
    opts.max_units = 1;
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(error.contains("would be 20000000001 bytes"), "{error}");
    assert_eq!(site.files("one"), before);

    sized(&scan, MAX_TRIAL_BYTES - 5 * GB - new);
    assert_eq!(send(&opts).await.unwrap().submitted, 1);
    // The tree is full now, and the models that are there already count once.
    let job = site.new_bytes("one", 2);
    let models = "firstsecond".len() as u64;
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(error.contains(&format!("{} new", job - models)), "{error}");
    // A stricter limit holds too.
    sized(&scan, 0);
    opts.limits = Limits::new(5, 150, 1200).unwrap();
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(error.contains("over the limit of 5000000000"), "{error}");
    opts.limits = Limits::new(6, 150, 1200).unwrap();
    assert_eq!(send(&opts).await.unwrap().submitted, 1);
}

/// BOINC looks for a file in its own directory of the tree. A copy in another one takes space, and
/// saves none.
#[tokio::test]
async fn a_copy_in_the_wrong_directory_does_not_stand_in_for_a_planned_file() {
    let site = Site::new(1);
    site.tool("dir_hier_path", "echo \"download/3f/$1\"");
    for name in ["one", "two"] {
        stage::run(&site.stage(name)).unwrap();
    }
    let c = Campaign::load(&site.path("one")).unwrap();
    let page = &c.pages[0];
    let (scan, new) = (page.scan.bytes, site.new_bytes("one", 1));
    std::fs::create_dir(site.path("project/download/a0")).unwrap();
    let name = format!("usnm_trial_scan_{}", page.scan.sha256);
    let wrong = site.path("project/download/a0").join(&name);
    std::fs::copy(site.path("scans/a/1.jpg"), &wrong).unwrap();
    let rest = format!("project/download/usnm_trial_model_{}", "e".repeat(64));
    let rest = std::fs::File::create(site.path(&rest)).unwrap();

    // One byte short for the whole of it, in either limit.
    let opts = site.submit("one");
    let free = MIN_FREE_BYTES + new - 1;
    let error = send_to(&opts, &|_| Ok(free)).await.unwrap_err();
    assert!(error.to_string().contains("would leave less"), "{error}");
    rest.set_len(MAX_TRIAL_BYTES - scan - new + 1).unwrap();
    let error = send(&opts).await.unwrap_err().to_string();
    let says = format!("would be 20000000001 bytes ({} there now, {new} new)", {
        MAX_TRIAL_BYTES - new + 1
    });
    assert!(error.contains(&says), "{error}");
    rest.set_len(MAX_TRIAL_BYTES - scan - new).unwrap();
    assert_eq!(send(&opts).await.unwrap().submitted, 1);
    let right = site.path("project/download/3f").join(&name);
    assert_eq!(std::fs::read(right).unwrap(), std::fs::read(wrong).unwrap());

    // What is in its own directory is there, and only the job of another campaign is new.
    let job = site.path("two/units").join(doc(1)).join(JOB_FILE);
    let job = std::fs::metadata(job).unwrap().len();
    let error = send(&site.submit("two")).await.unwrap_err().to_string();
    assert!(error.contains(&format!(" {job} new)")), "{error}");
}

#[tokio::test]
async fn a_submit_that_would_leave_too_little_free_space_copies_nothing() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    let new = site.new_bytes("one", 1);
    let before = site.files("one");
    let opts = site.submit("one");
    for free in [0, MIN_FREE_BYTES, MIN_FREE_BYTES + new - 1] {
        let error = send_to(&opts, &|_| Ok(free)).await.unwrap_err();
        let error = error.to_string();
        assert!(
            error.contains("would leave less than 150000000000"),
            "{error}"
        );
        assert_eq!(site.files("one"), before);
    }
    let mut strict = site.submit("one");
    strict.limits = Limits::new(20, 151, 1200).unwrap();
    let free = MIN_FREE_BYTES + new;
    assert!(send_to(&strict, &|_| Ok(free)).await.is_err());
    // The free space that can't be read isn't taken for enough.
    let unknown = |_: &Path| Err(std::io::Error::other("no answer"));
    assert!(send_to(&opts, &unknown).await.is_err());
    assert_eq!(site.files("one"), before);
    let s = send_to(&opts, &|_| Ok(free)).await.unwrap();
    assert_eq!(s.submitted, 1);
}

/// Something else may fill the disk while the step copies.
#[tokio::test]
async fn a_disk_that_fills_up_meanwhile_stops_the_pages_that_are_left() {
    let site = Site::new(3);
    stage::run(&site.stage("one")).unwrap();
    std::fs::remove_file(site.path("scans/a/1.jpg")).unwrap();
    // The check of the whole, then one for each page.
    let asked = AtomicUsize::new(0);
    let free = |_: &Path| {
        let full = asked.fetch_add(1, Ordering::Relaxed) >= 2;
        Ok(if full { MIN_FREE_BYTES } else { u64::MAX })
    };
    let mut s = submit::Summary::default();
    let error = submit::run(&site.submit("one"), &free, &mut s)
        .await
        .unwrap_err();
    assert!(error.to_string().contains("would leave less"), "{error}");
    assert_eq!(site.created().len(), 1);
    // What it did and why the first page was left out is known all the same.
    assert_eq!((s.submitted, s.skipped.len()), (1, 1));
    assert_eq!(s.skipped[0].doc_id, doc(1));
    let s = send(&site.submit("one")).await.unwrap();
    assert_eq!((s.submitted, s.already, s.uncertain), (1, 1, 0));
}

/// The disk's free space falls as the step copies. A scan or a model that two pages share is copied
/// once, and counts once.
#[tokio::test]
async fn pages_that_share_a_scan_fit_the_room_that_was_approved_for_them() {
    let site = Site::new(2);
    std::fs::copy(site.path("scans/a/1.jpg"), site.path("scans/a/2.jpg")).unwrap();
    stage::run(&site.stage("one")).unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.pages[0].scan, c.pages[1].scan);
    let second = site.path("one/units").join(doc(2)).join(JOB_FILE);
    let needed = site.new_bytes("one", 1) + std::fs::metadata(second).unwrap().len();
    let copied = || -> u64 {
        let files = std::fs::read_dir(site.path("project/download")).unwrap();
        files.map(|e| e.unwrap().metadata().unwrap().len()).sum()
    };
    let opts = site.submit("one");
    let short = |_: &Path| Ok(MIN_FREE_BYTES + needed - 1 - copied());
    assert!(send_to(&opts, &short).await.is_err());
    assert!(site.downloads().is_empty());
    let exact = |_: &Path| Ok(MIN_FREE_BYTES + needed - copied());
    assert_eq!(send_to(&opts, &exact).await.unwrap().submitted, 2);
    assert_eq!(copied(), needed);
}

#[tokio::test]
async fn a_submit_that_would_leave_too_many_units_unfinished_copies_nothing() {
    let site = Site::new(3);
    stage::run(&site.stage("one")).unwrap();
    // The units of other campaigns are seen by their job files: 1,199 without a result, and 40
    // that have one or failed.
    std::fs::create_dir(site.path("project/download/3f")).unwrap();
    for n in 0..MAX_UNFINISHED + 39 {
        let unit = format!("usnm_trial_{n:064x}");
        let dir = if n % 2 == 0 { "" } else { "3f/" };
        std::fs::write(
            site.path(&format!("project/download/{dir}{unit}_json")),
            "{}",
        )
        .unwrap();
        if n < 40 {
            let end = if n % 2 == 0 {
                "__file_trial_result.json"
            } else {
                "_error"
            };
            std::fs::write(site.path(&format!("project/results/7301/{unit}{end}")), "").unwrap();
        }
    }
    let before = site.files("one");
    let mut opts = site.submit("one");
    opts.max_units = 2;
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(
        error.contains("1201 trial units would be unfinished (1199 are now)"),
        "{error}"
    );
    assert_eq!(site.files("one"), before);
    opts.max_units = 1;
    assert_eq!(send(&opts).await.unwrap().submitted, 1);

    // The campaign's own unit counts by its marker, also when its job file is gone.
    let c = Campaign::load(&site.path("one")).unwrap();
    let job = format!("project/download/{}_json", c.pages[0].workunit);
    std::fs::remove_file(site.path(&job)).unwrap();
    let error = send(&opts).await.unwrap_err().to_string();
    assert!(error.contains("(1200 are now)"), "{error}");
    assert_eq!(site.created().len(), 1);
    // Its result makes room for one more.
    site.return_page(&c, 1, "eng");
    assert_eq!(send(&opts).await.unwrap().submitted, 1);
    assert!(send(&opts).await.is_err());
}

#[test]
fn the_limits_can_be_made_stricter_and_never_looser() {
    assert_eq!(Limits::new(20, 150, 1200).unwrap(), Limits::default());
    assert!(Limits::new(0, 10_000, 0).is_ok());
    for (gb, free, units) in [
        (21, 150, 1200),
        (20, 149, 1200),
        (20, 150, 1201),
        (u64::MAX, 150, 1200),
        (20, u64::MAX, 1200),
    ] {
        assert!(Limits::new(gb, free, units).is_err());
    }
    // Nor by a caller that fills in the fields itself.
    let loose = Limits {
        min_free_bytes: MIN_FREE_BYTES - 1,
        ..Limits::default()
    };
    assert!(loose.check().is_err());
}

/// A scan that is gone or changed since the stage is not published, and the other pages are sent.
#[tokio::test]
async fn a_bad_scan_keeps_only_its_own_page_from_being_sent() {
    let site = Site::new(5);
    stage::run(&site.stage("one")).unwrap();
    std::fs::remove_file(site.path("scans/a/1.jpg")).unwrap();
    std::fs::write(site.path("scans/a/3.jpg"), jpeg("scan X")).unwrap();
    let mut opts = site.submit("one");
    opts.max_units = 2;
    let s = send(&opts).await.unwrap();
    assert_eq!(s.submitted, 2);
    let skipped: Vec<_> = s.skipped.iter().map(|r| r.doc_id.clone()).collect();
    assert_eq!(skipped, [doc(1), doc(3)]);
    assert!(s.skipped[0].reason.contains("holds a/1.jpg"), "{s:?}");
    assert!(s.skipped[1].reason.contains("campaign.json"), "{s:?}");
    let c = Campaign::load(&site.path("one")).unwrap();
    let created = site.created();
    assert_eq!(created.len(), 2);
    for (args, n) in created.iter().zip([2, 4]) {
        assert!(args.contains(&c.pages[n - 1].workunit), "{n}: {args}");
    }
    let scans = || {
        let all = site.downloads();
        all.iter()
            .filter(|n| n.starts_with("usnm_trial_scan_"))
            .count()
    };
    assert_eq!(scans(), 2);

    // With the staged scans back, the next run sends the rest.
    for n in [1, 3] {
        std::fs::write(
            site.path(&format!("scans/a/{n}.jpg")),
            jpeg(&format!("scan {n}")),
        )
        .unwrap();
    }
    opts.max_units = 10;
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.already, s.skipped.len()), (3, 2, 0));
    assert_eq!(scans(), 5);
}

/// The copying of a large chunk takes a while, and a scan can go bad after the plan was made.
#[tokio::test]
async fn a_scan_that_goes_bad_during_the_submit_keeps_only_its_own_page_from_being_sent() {
    let site = Site::new(4);
    stage::run(&site.stage("one")).unwrap();
    let scan = |n: usize| site.path(&format!("scans/a/{n}.jpg"));
    // Asked once for the whole, then before each page.
    let asked = AtomicUsize::new(0);
    let free = |_: &Path| {
        match asked.fetch_add(1, Ordering::Relaxed) {
            1 => std::fs::remove_file(scan(1)).unwrap(),
            3 => std::fs::write(scan(3), jpeg("scan X")).unwrap(),
            _ => {}
        }
        Ok(u64::MAX)
    };
    let s = send_to(&site.submit("one"), &free).await.unwrap();
    assert_eq!((s.submitted, s.uncertain), (2, 0));
    let skipped: Vec<_> = s.skipped.iter().map(|r| r.doc_id.clone()).collect();
    assert_eq!(skipped, [doc(1), doc(3)]);
    assert!(s.skipped[0].reason.contains("holds a/1.jpg"), "{s:?}");
    assert!(s.skipped[1].reason.contains("campaign.json"), "{s:?}");
    // Nothing of the two is on the server, nor a marker of theirs.
    let c = Campaign::load(&site.path("one")).unwrap();
    for (n, sent) in [(1, false), (2, true), (3, false), (4, true)] {
        let page = &c.pages[n - 1];
        for name in [
            format!("{}_json", page.workunit),
            format!("usnm_trial_scan_{}", page.scan.sha256),
        ] {
            let path = site.path("project/download").join(name);
            assert_eq!(path.exists(), sent, "{n}: {path:?}");
        }
        let unit = site.path("one/units").join(doc(n));
        assert_eq!(unit.join("submitted").exists(), sent, "{n}");
        assert!(!unit.join("submitting").exists(), "{n}");
    }
    assert_eq!(site.created().len(), 2);

    for n in [1, 3] {
        std::fs::write(scan(n), jpeg(&format!("scan {n}"))).unwrap();
    }
    let s = send(&site.submit("one")).await.unwrap();
    assert_eq!((s.submitted, s.already, s.skipped.len()), (2, 2, 0));
}

/// A scan that is moved to another store meanwhile is as good there.
#[tokio::test]
async fn a_scan_that_moves_during_the_submit_is_sent_from_its_new_place() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    std::fs::create_dir_all(site.path("more/a")).unwrap();
    let mut opts = site.submit("one");
    opts.scans.push(site.path("more"));
    let asked = AtomicUsize::new(0);
    let free = |_: &Path| {
        if asked.fetch_add(1, Ordering::Relaxed) == 1 {
            std::fs::rename(site.path("scans/a/1.jpg"), site.path("more/a/1.jpg")).unwrap();
        }
        Ok(u64::MAX)
    };
    let s = send_to(&opts, &free).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (2, 0), "{s:?}");
    assert!(!site.path("scans/a/1.jpg").exists());
    let scan = format!("usnm_trial_scan_{}", sha256(&jpeg("scan 1")));
    let sent = std::fs::read(site.path("project/download").join(scan)).unwrap();
    assert_eq!(sent, jpeg("scan 1"));
}

/// Bytes that changed in one store don't keep a page back that another store has as it was staged.
#[tokio::test]
async fn a_scan_with_other_bytes_is_sent_from_the_next_directory() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    std::fs::write(site.path("scans/a/1.jpg"), jpeg("another scan")).unwrap();
    let mut opts = site.submit("one");
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (0, 1), "{s:?}");

    std::fs::create_dir_all(site.path("more/a")).unwrap();
    std::fs::write(site.path("more/a/1.jpg"), jpeg("scan 1")).unwrap();
    opts.scans.push(site.path("more"));
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (1, 0), "{s:?}");
    let scan = format!("usnm_trial_scan_{}", sha256(&jpeg("scan 1")));
    let sent = std::fs::read(site.path("project/download").join(scan)).unwrap();
    assert_eq!(sent, jpeg("scan 1"));
}

/// A download tree that takes no scan is no page's own trouble.
#[tokio::test]
async fn a_good_scan_that_cannot_be_copied_stops_the_submit() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    // The scans' directory is a file.
    let dirs = "case $1 in *_scan_*) d=3f/ ;; *) d= ;; esac; echo \"download/$d$1\"";
    site.tool("dir_hier_path", dirs);
    std::fs::write(site.path("project/download/3f"), "").unwrap();
    assert!(send(&site.submit("one")).await.is_err());
    assert!(site.created().is_empty());
    std::fs::remove_file(site.path("project/download/3f")).unwrap();
    assert_eq!(send(&site.submit("one")).await.unwrap().submitted, 2);
}

/// What is wrong in the download tree is for a person. It is left as it is, and no other page
/// waits for it.
#[tokio::test]
async fn another_file_under_a_scans_name_keeps_only_that_page_from_being_sent() {
    let site = Site::new(3);
    stage::run(&site.stage("one")).unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    let name = format!(
        "project/download/usnm_trial_scan_{}",
        c.pages[0].scan.sha256
    );
    std::fs::write(site.path(&name), "half a scan").unwrap();
    let mut opts = site.submit("one");
    opts.max_units = 2;
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (2, 1));
    assert_eq!(s.skipped[0].doc_id, doc(1));
    let reason = &s.skipped[0].reason;
    assert!(
        reason.contains(&name) && reason.contains("check it and remove it"),
        "{reason}"
    );
    assert_eq!(std::fs::read(site.path(&name)).unwrap(), b"half a scan");
    std::fs::remove_file(site.path(&name)).unwrap();
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.already, s.skipped.len()), (1, 2, 0));

    // The models are every page's, so there is nothing to send without one.
    stage::run(&site.stage("two")).unwrap();
    let model = format!("usnm_trial_model_{}", c.models[0].sha256);
    std::fs::write(site.path("project/download").join(model), "half a model").unwrap();
    assert!(send(&site.submit("two")).await.is_err());
    assert_eq!(site.created().len(), 3);
}

/// A unit on the server may be of the file that is there, so a job file is not replaced either.
#[tokio::test]
async fn another_file_under_a_jobs_name_keeps_only_that_page_from_being_sent() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    let name = format!("project/download/{}_json", c.pages[0].workunit);
    std::fs::write(site.path(&name), "another job").unwrap();
    let opts = site.submit("one");
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.skipped.len()), (1, 1), "{s:?}");
    assert_eq!(s.skipped[0].doc_id, doc(1));
    let reason = &s.skipped[0].reason;
    assert!(
        reason.contains(&name) && reason.contains("has the job's name and other bytes"),
        "{reason}"
    );
    assert_eq!(std::fs::read(site.path(&name)).unwrap(), b"another job");
    std::fs::remove_file(site.path(&name)).unwrap();
    let s = send(&opts).await.unwrap();
    assert_eq!((s.submitted, s.already, s.skipped.len()), (1, 1, 0));
}

/// What a killed copy leaves takes space too, and its name says that it is a trial's.
#[tokio::test]
async fn a_copy_that_was_killed_counts_as_a_trial_file() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    let scan = format!("usnm_trial_scan_{}", c.pages[0].scan.sha256);
    let left = crate::gold::submit::partial(&site.path("project/download").join(&scan)).unwrap();
    left.as_file().set_len(MAX_TRIAL_BYTES).unwrap();
    let left = left.into_temp_path().keep().unwrap();
    let name = left.file_name().unwrap().to_str().unwrap();
    assert!(name.starts_with(&scan) && name != scan, "{name}");
    let error = send(&site.submit("one")).await.unwrap_err().to_string();
    assert!(error.contains("(20000000000 there now"), "{error}");
    std::fs::remove_file(left).unwrap();
    assert_eq!(send(&site.submit("one")).await.unwrap().submitted, 1);
}

#[tokio::test]
async fn a_unit_whose_create_work_failed_is_left_for_a_person() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    std::fs::write(site.path("project/fail"), "").unwrap();
    let error = send(&site.submit("one")).await.unwrap_err().to_string();
    assert!(error.contains("uncertain"), "{error}");
    std::fs::remove_file(site.path("project/fail")).unwrap();
    let s = send(&site.submit("one")).await.unwrap();
    assert_eq!((s.submitted, s.already, s.uncertain), (1, 0, 1));
    let (summary, rows) = site.collect("one");
    assert_eq!((summary.not_submitted, summary.pending), (1, 1));
    assert_eq!(rows[0]["status"], "uncertain");
    assert_eq!(rows[1]["status"], "pending");
}

#[tokio::test]
async fn collect_reads_its_own_campaign_and_says_what_became_of_every_page() {
    let site = Site::new(5);
    for name in ["one", "two"] {
        stage::run(&site.stage(name)).unwrap();
        send(&site.submit(name)).await.unwrap();
    }
    let one = Campaign::load(&site.path("one")).unwrap();
    let two = Campaign::load(&site.path("two")).unwrap();
    // A whole result of page 5 in another batch's directory isn't a trial's.
    site.return_page(&one, 5, "eng");
    std::fs::create_dir_all(site.path("project/results/1")).unwrap();
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        let name = format!("{}__file_{name}", one.pages[4].workunit);
        let at = |batch: u32| site.path(&format!("project/results/{batch}/{name}"));
        std::fs::rename(at(7301), at(1)).unwrap();
    }
    // Another campaign's result, and a page of production's.
    site.return_page(&two, 5, "eng");
    let checkout = format!("usnm_{}", "c".repeat(64));
    for name in ["result.json", "text.txt", "layout.xml"] {
        std::fs::write(
            site.path(&format!("project/results/7301/{checkout}__file_{name}")),
            "x",
        )
        .unwrap();
    }
    site.return_page(&one, 1, "eng");
    site.return_page(&one, 2, "eng");
    // Page 3 has the whole result of page 1.
    let spool = |page: usize, name: &str| {
        site.path(&format!(
            "project/results/7301/{}__file_{name}",
            one.pages[page - 1].workunit
        ))
    };
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        std::fs::copy(spool(1, name), spool(3, name)).unwrap();
    }
    std::fs::write(
        site.path(&format!(
            "project/results/7301/{}_error",
            one.pages[3].workunit
        )),
        "",
    )
    .unwrap();

    let (summary, rows) = site.collect("one");
    assert_eq!(
        summary,
        collect::Summary {
            collected: 2,
            failed_readings: 2,
            control_differs: 0,
            refused: 1,
            failed: 1,
            pending: 1,
            not_submitted: 0,
        }
    );
    let status: Vec<_> = rows.iter().map(|r| r["status"].as_str().unwrap()).collect();
    assert_eq!(
        status,
        ["collected", "collected", "refused", "failed", "pending"]
    );
    assert_eq!(rows[0]["control"], "eng");
    assert_eq!(rows[0]["engine_base"], one.engine.bases[1]);
    assert_eq!(rows[0]["host_id"], 4217);
    assert_eq!(rows[0]["control_is_production_text"], true);
    // The page list said nothing of the second page's production text.
    assert!(rows[1]["control_is_production_text"].is_null());
    assert_eq!(rows[0]["readings"][1]["seconds"], 70.0);
    assert_eq!(rows[0]["readings"][1]["cpu_seconds"], 65.5);
    // Not known is there as null, and not left out.
    assert_eq!(
        rows[0]["readings"][2].get("cpu_seconds"),
        Some(&serde_json::Value::Null)
    );
    assert!(rows[0]["readings"][1]["peak_rss_kib"].is_null());
    assert!(rows[2]["reason"]
        .as_str()
        .unwrap()
        .contains("of another job"));
    let out = |name: &str| std::fs::read(site.path("out").join(doc(1)).join(name));
    assert_eq!(out("eng.txt").unwrap(), b"eng");
    assert_eq!(out("first.txt").unwrap(), b"first");
    assert_eq!(out("first.xml").unwrap(), ALTO.as_bytes());
    assert!(out("second.txt").is_err());
    let mut pages: Vec<_> = std::fs::read_dir(site.path("out"))
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    pages.sort();
    let (campaign, index) = ("campaign.sha256".to_owned(), "index.jsonl".to_owned());
    assert_eq!(pages, [campaign, index, doc(1), doc(2)]);
}

/// A model whose reading failed has no files, also where an earlier collect left some.
#[tokio::test]
async fn a_failed_reading_leaves_no_files_of_an_earlier_collect() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    let dir = site.path("out").join(doc(1));
    std::fs::create_dir_all(&dir).unwrap();
    for name in ["second.txt", "second.xml"] {
        std::fs::write(dir.join(name), "old").unwrap();
    }
    site.collect("one");
    let mut names: Vec<_> = std::fs::read_dir(&dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|name| name.starts_with("second"))
        .collect();
    names.sort();
    assert!(names.is_empty(), "{names:?}");
    assert!(dir.join("first.txt").exists());
}

/// Writing thousands of files again would take longer than a step may run.
#[tokio::test]
async fn a_second_collect_writes_only_what_is_not_there() {
    use std::os::unix::fs::MetadataExt as _;
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    let file = |name: &str| site.path("out").join(doc(1)).join(name);
    // A file that is written again is another file under the same name.
    let inode = |name: &str| std::fs::metadata(file(name)).unwrap().ino();
    let first = site.collect("one");
    let names = ["eng.txt", "eng.xml", "first.txt", "first.xml"];
    let before = names.map(inode);
    assert_eq!(site.collect("one"), first);
    assert_eq!(names.map(inode), before);

    // One of the same length with other bytes, one cut short and one that is gone.
    std::fs::write(file("eng.txt"), "gne").unwrap();
    std::fs::write(file("first.txt"), "f").unwrap();
    std::fs::remove_file(file("first.xml")).unwrap();
    assert_eq!(site.collect("one"), first);
    assert_eq!(std::fs::read(file("eng.txt")).unwrap(), b"eng");
    assert_eq!(std::fs::read(file("first.txt")).unwrap(), b"first");
    assert_eq!(std::fs::read(file("first.xml")).unwrap(), ALTO.as_bytes());
}

/// The assimilator that stops between moving the files and marking the unit finds none the second
/// time, and says so beside the result it has already moved.
#[tokio::test]
async fn a_whole_result_counts_beside_the_mark_of_an_interrupted_assimilator() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    for page in &c.pages {
        let mark = format!("project/results/7301/{}_no_output_files", page.workunit);
        std::fs::write(site.path(&mark), "").unwrap();
    }
    let (summary, rows) = site.collect("one");
    assert_eq!((summary.collected, summary.failed), (1, 1));
    assert_eq!(rows[0]["status"], "collected");
    assert_eq!(rows[1]["status"], "failed");
}

/// The mark can outlive the result that it stood beside.
#[tokio::test]
async fn a_finished_page_keeps_its_line_when_only_the_mark_is_left() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    let spool = |end: &str| {
        let unit = &c.pages[0].workunit;
        site.path(&format!("project/results/7301/{unit}{end}"))
    };
    site.return_page(&c, 1, "eng");
    std::fs::write(spool("_no_output_files"), "").unwrap();
    let before = site.collect("one");
    assert_eq!(before.0.collected, 1);
    // One file at a time, as a clean-up that is stopped leaves them.
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        std::fs::remove_file(spool(&format!("__file_{name}"))).unwrap();
        assert_eq!(site.collect("one"), before);
    }
    // BOINC's word on a unit that it gave up still comes first.
    std::fs::write(spool("_error"), "").unwrap();
    assert_eq!(site.collect("one").0.failed, 1);
}

/// The assimilator goes on when it can't move one of a unit's files, and leaves no mark of it.
#[tokio::test]
async fn a_part_of_a_result_is_refused_once_the_rest_can_no_longer_come() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    let unit = &c.pages[0].workunit;
    let spool = site.path("project/results/7301");
    let layouts = spool.join(format!("{unit}__file_{LAYOUTS_FILE}"));
    std::fs::rename(&layouts, site.path("layouts")).unwrap();
    // The time a file was written isn't the time it was moved.
    let texts = std::fs::File::options()
        .write(true)
        .open(spool.join(format!("{unit}__file_{TEXTS_FILE}")))
        .unwrap();
    texts.set_modified(SystemTime::UNIX_EPOCH).unwrap();

    let after = |minutes: u64| {
        let now = SystemTime::now() + Duration::from_secs(minutes * 60);
        site.collect_at("one", now)
    };
    let says = format!("only 2 of 3 output files: {RESULT_FILE}, {TEXTS_FILE}");
    for (minutes, status) in [(0, "pending"), (59, "pending"), (61, "refused")] {
        let (_, rows) = after(minutes);
        assert_eq!(rows[0]["status"], status, "{minutes}");
        assert_eq!(rows[0]["reason"], says.as_str(), "{minutes}");
        // Nothing of the other unit has come, however long that is.
        assert_eq!(rows[1]["status"], "pending", "{minutes}");
        assert!(rows[1].get("reason").is_none(), "{}", rows[1]);
    }
    // The last file may still be put there by hand.
    std::fs::rename(site.path("layouts"), &layouts).unwrap();
    let (summary, _) = after(120);
    assert_eq!((summary.collected, summary.refused), (1, 0));
}

/// The files of a finished campaign are removed from the server in the end, and its index is then
/// the only record of what became of its pages.
#[tokio::test]
async fn a_finished_page_keeps_its_line_when_the_server_is_cleaned_up() {
    let site = Site::new(4);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    let spool = |n: usize, end: &str| {
        let unit = &c.pages[n - 1].workunit;
        site.path(&format!("project/results/7301/{unit}{end}"))
    };
    let status = |rows: &[serde_json::Value]| -> Vec<String> {
        rows.iter()
            .map(|r| r["status"].as_str().unwrap().to_owned())
            .collect()
    };
    site.return_page(&c, 1, "eng, but another way");
    site.return_page(&c, 2, "eng");
    std::fs::write(spool(2, &format!("__file_{RESULT_FILE}")), "{}").unwrap();
    std::fs::write(spool(3, "_error"), "").unwrap();
    let (summary, rows) = site.collect("one");
    assert_eq!(status(&rows), ["collected", "refused", "failed", "pending"]);
    assert_eq!((summary.control_differs, summary.failed_readings), (1, 1));

    for entry in std::fs::read_dir(site.path("project/results/7301")).unwrap() {
        std::fs::remove_file(entry.unwrap().path()).unwrap();
    }
    assert_eq!(site.collect("one"), (summary, rows));

    // A page that wasn't finished is looked for as before, and a result there is now is taken.
    site.return_page(&c, 4, "eng");
    site.return_page(&c, 2, "eng");
    let (_, rows) = site.collect("one");
    assert_eq!(
        status(&rows),
        ["collected", "collected", "failed", "collected"]
    );
}

/// Both campaigns can have the same pages.
#[tokio::test]
async fn a_campaign_is_not_collected_over_another_one() {
    let site = Site::new(1);
    for name in ["one", "two"] {
        stage::run(&site.stage(name)).unwrap();
        send(&site.submit(name)).await.unwrap();
    }
    site.collect("one");
    let index = std::fs::read(site.path("out/index.jsonl")).unwrap();
    let error = collect::run(&collect::Options {
        root: site.path("two"),
        project: site.path("project"),
        out: site.path("out"),
    })
    .unwrap_err()
    .to_string();
    assert!(error.contains("is another campaign's"), "{error}");
    assert_eq!(std::fs::read(site.path("out/index.jsonl")).unwrap(), index);
}

/// A campaign that is staged again under its old name can have other pages. The index would lose
/// what it says of the first ones.
#[tokio::test]
async fn a_campaign_staged_again_under_its_name_takes_no_result_of_the_first() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    let first = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&first, 1, "eng");
    std::fs::rename(site.path("one"), site.path("first")).unwrap();
    stage::run(&site.stage("one")).unwrap();
    let again = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(again.pages[0].scan, first.pages[0].scan);
    assert_ne!(again.instance, first.instance);
    assert_ne!(again.pages[0].workunit, first.pages[0].workunit);
    let (_, lines) = site.collect("one");
    assert_eq!(lines[0]["status"], "not_submitted", "{lines:?}");
    std::fs::rename(site.path("out"), site.path("out-again")).unwrap();
    let (_, lines) = site.collect("first");
    assert_eq!(lines[0]["status"], "collected", "{lines:?}");
}

#[tokio::test]
async fn a_campaign_staged_again_with_other_pages_is_not_collected_over_the_first() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    site.collect("one");
    let index = std::fs::read(site.path("out/index.jsonl")).unwrap();

    let row = serde_json::json!({"doc_id": doc(2), "scan": "a/2.jpg"});
    std::fs::write(site.path("pages.jsonl"), format!("{row}\n")).unwrap();
    let mut again = site.stage("again");
    again.campaign = "one".into();
    stage::run(&again).unwrap();
    let error = |root: &str| {
        let opts = collect::Options {
            root: site.path(root),
            project: site.path("project"),
            out: site.path("out"),
        };
        collect::run(&opts).unwrap_err().to_string()
    };
    let says = error("again");
    assert!(says.contains("is another campaign's"), "{says}");

    // Nor is an index that doesn't say whose it is.
    std::fs::remove_file(site.path("out/campaign.sha256")).unwrap();
    let says = error("one");
    assert!(says.contains("has no campaign.sha256 beside it"), "{says}");
    assert_eq!(std::fs::read(site.path("out/index.jsonl")).unwrap(), index);
}

/// A disk that can't be read says nothing of the pages, so the index stays as it was.
#[tokio::test]
async fn a_result_that_cannot_be_read_stops_the_collecting() {
    let site = Site::new(2);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    site.collect("one");
    let index = std::fs::read(site.path("out/index.jsonl")).unwrap();

    site.return_page(&c, 2, "eng");
    let unit = &c.pages[1].workunit;
    let texts = site.path(&format!("project/results/7301/{unit}__file_{TEXTS_FILE}"));
    let kept = site.path("texts");
    std::fs::rename(&texts, &kept).unwrap();
    let opts = collect::Options {
        root: site.path("one"),
        project: site.path("project"),
        out: site.path("out"),
    };
    // A link to itself can't be looked up, by root either.
    std::os::unix::fs::symlink(&texts, &texts).unwrap();
    assert!(collect::run(&opts).is_err());
    std::fs::remove_file(&texts).unwrap();
    assert_eq!(std::fs::read(site.path("out/index.jsonl")).unwrap(), index);

    std::fs::rename(&kept, &texts).unwrap();
    let (summary, _) = site.collect("one");
    assert_eq!((summary.collected, summary.refused), (2, 0));
}

#[tokio::test]
async fn a_control_that_is_not_productions_text_is_reported_and_kept() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng, but another way");
    let (summary, rows) = site.collect("one");
    assert_eq!((summary.collected, summary.control_differs), (1, 1));
    assert_eq!(rows[0]["control_is_production_text"], false);
    assert!(site.path("out").join(doc(1)).join("eng.txt").exists());
}

/// The command line, with each scan in another of the directories it is given, as the host's kept
/// scans can be.
#[tokio::test]
async fn the_command_line_takes_scans_from_several_directories() {
    #[derive(clap::Parser)]
    struct Cli {
        #[command(subcommand)]
        command: super::cli::TrialCommands,
    }
    let run = |line: String| {
        let cli = <Cli as clap::Parser>::parse_from(line.split_whitespace());
        super::cli::run_with(cli.command, &|_| Ok(u64::MAX))
    };
    let site = Site::new(2);
    std::fs::create_dir_all(site.path("more/a")).unwrap();
    std::fs::rename(site.path("scans/a/2.jpg"), site.path("more/a/2.jpg")).unwrap();
    let (dir, sum, other) = (site.dir.path().display(), "a".repeat(64), "b".repeat(64));
    let stage = |scans: &str| {
        format!(
            "trial stage --root {dir}/one --scans {scans} --pages {dir}/pages.jsonl \
             --model first={dir}/first.traineddata --campaign one \
             --engine-image sha256:{sum} --engine-models-lock {dir}/models.lock \
             --engine-base sha256:{sum} --engine-base sha256:{other}"
        )
    };
    let error = run(stage(&format!("{dir}/none"))).await.unwrap_err();
    let error = format!("{error:#}");
    assert!(
        error.contains("no directory of --scans holds a/1.jpg"),
        "{error}"
    );
    let scans = format!("{dir}/none:{dir}/scans:{dir}/more");
    run(stage(&scans)).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    assert_eq!(c.engine.bases.len(), 2);
    let submit = |scans: &str| {
        format!(
            "trial submit --root {dir}/one --project {dir}/project --scans {scans} \
             --app-version-num 116 --max-units 24 --priority -2"
        )
    };
    // The limits can't be raised.
    for (looser, says) in [
        ("--max-trial-gb 21", "--max-trial-gb can't be above 20"),
        ("--min-free-gb 149", "--min-free-gb can't be below 150"),
        (
            "--max-unfinished 1201",
            "--max-unfinished can't be above 1200",
        ),
    ] {
        let error = run(format!("{} {looser}", submit(&scans)))
            .await
            .unwrap_err();
        assert_eq!(error.to_string(), says);
    }
    let strict = format!(
        "{} --max-trial-gb 1 --min-free-gb 500 --max-unfinished 0",
        submit(&scans)
    );
    let error = run(strict).await.unwrap_err().to_string();
    assert!(error.contains("over the limit of 0"), "{error}");
    assert!(site.created().is_empty());
    // A page without its scan fails the command, but not the other pages.
    let error = run(submit(&format!("{dir}/scans"))).await.unwrap_err();
    assert!(error.to_string().contains("1 page(s) not sent"));
    assert_eq!(site.created().len(), 1);
    run(submit(&scans)).await.unwrap();
    let created = site.created();
    assert_eq!(created.len(), 2);
    assert!(created.iter().all(|args| has(args, "--priority -2")));
    run(format!(
        "trial collect --root {dir}/one --project {dir}/project --out {dir}/out"
    ))
    .await
    .unwrap();
    let index = std::fs::read_to_string(site.path("out/index.jsonl")).unwrap();
    assert_eq!(index.matches("\"pending\"").count(), 2);
}

/// Gives the unit that `create_work` was called for with `args` to the worker in a slot, as the
/// client does, and puts what it returns where the assimilator does. The templates and the
/// arguments alone say which file goes where. Returns the slot.
async fn read_as_a_volunteer(site: &Site, args: &str, engine: &Path) -> tempfile::TempDir {
    let args: Vec<_> = args.split_whitespace().collect();
    let option = |name: &str| args[args.iter().position(|a| *a == name).unwrap() + 1];
    let open_names = |template: &str| -> Vec<String> {
        std::fs::read_to_string(site.path("project").join(template))
            .unwrap()
            .split("<open_name>")
            .skip(1)
            .map(|rest| rest.split_once("</open_name>").unwrap().0.to_owned())
            .collect()
    };
    let slot = tempfile::tempdir().unwrap();
    let inputs = open_names(option("--wu_template"));
    for (physical, name) in args[args.len() - inputs.len()..].iter().zip(&inputs) {
        std::fs::copy(
            site.path("project/download").join(physical),
            slot.path().join(name),
        )
        .unwrap();
    }
    let base = format!("registry.example/tesseract@sha256:{}", "c".repeat(64));
    super::work::run_as(slot.path(), &base, engine.to_owned())
        .await
        .unwrap();
    for name in open_names(option("--result_template")) {
        let spooled = format!(
            "project/results/{}/{}__file_{name}",
            option("--batch"),
            option("--wu_name")
        );
        std::fs::copy(slot.path().join(name), site.path(&spooled)).unwrap();
    }
    slot
}

/// The engine gets a scan of either kind as it is in its file, and the results are the same.
#[tokio::test]
async fn a_jpeg_goes_all_the_way_just_as_a_jp2_does() {
    let site = Site::new(2);
    let mut jpeg = std::io::Cursor::new(vec![]);
    image::GrayImage::from_fn(60, 40, |x, y| image::Luma([((x * y) % 256) as u8]))
        .write_to(&mut jpeg, image::ImageFormat::Jpeg)
        .unwrap();
    let scans = [
        ("a/1.jpg", jpeg.into_inner()),
        (
            "a/2.jp2",
            include_bytes!("../../tests/fixtures/line-60x40.jp2").to_vec(),
        ),
    ];
    assert!(scans[0].1.starts_with(b"\xff\xd8\xff"));
    assert!(scans[1].1.starts_with(b"\x00\x00\x00\x0cjP  "));
    let mut list = String::new();
    for (n, (name, bytes)) in scans.iter().enumerate() {
        std::fs::write(site.path("scans").join(name), bytes).unwrap();
        let row = serde_json::json!({
            "doc_id": doc(n + 1), "scan": name, "production_text_sha256": sha256(b"eng\n"),
        });
        list.push_str(&format!("{row}\n"));
    }
    std::fs::write(site.path("pages.jsonl"), list).unwrap();

    // An engine that keeps a copy of what each model was given to read.
    let engine = site.path("engine/tesseract");
    std::fs::create_dir(site.path("engine")).unwrap();
    std::fs::write(site.path("engine/alto"), ALTO).unwrap();
    usnm_test_support::write_executable(
        &engine,
        format!(
            "#!/bin/sh\n\
             case \"$1\" in\n\
             --version) echo 'tesseract 5.5.0'; exit ;;\n\
             --list-langs) printf 'List of available languages (1):\\neng\\n'; exit ;;\n\
             esac\n\
             cp \"$1\" '{dir}/seen_'\"$4\"\n\
             echo \"$4\" > \"$2.txt\"\n\
             cat '{dir}/alto' > \"$2.xml\"\n",
            dir = site.path("engine").display()
        ),
    )
    .unwrap();

    let s = stage::run(&site.stage("one")).unwrap();
    assert_eq!((s.staged, s.refused), (2, 0));
    assert_eq!(send(&site.submit("one")).await.unwrap().submitted, 2);
    for (args, (name, bytes)) in site.created().iter().zip(&scans) {
        let slot = read_as_a_volunteer(&site, args, &engine).await;
        assert!(slot.path().join(RESULT_FILE).exists());
        for model in ["eng", "first", "second"] {
            let seen = site.path("engine").join(format!("seen_{model}"));
            assert!(std::fs::read(&seen).unwrap() == *bytes, "{name} {model}");
            std::fs::remove_file(seen).unwrap();
        }
    }

    let (summary, rows) = site.collect("one");
    assert_eq!(
        summary,
        collect::Summary {
            collected: 2,
            ..Default::default()
        }
    );
    for (n, (row, (name, _))) in rows.iter().zip(&scans).enumerate() {
        assert_eq!(row["status"], "collected", "{name}: {row}");
        assert_eq!(row["control_is_production_text"], true, "{name}: {row}");
        for (reading, model) in row["readings"]
            .as_array()
            .unwrap()
            .iter()
            .zip(["eng", "first", "second"])
        {
            assert_eq!(reading["name"], model);
            assert!(reading["seconds"].as_f64().unwrap() > 0.0, "{reading}");
            let out = site.path("out").join(doc(n + 1));
            assert_eq!(
                std::fs::read_to_string(out.join(format!("{model}.txt"))).unwrap(),
                format!("{model}\n")
            );
            assert_eq!(
                std::fs::read_to_string(out.join(format!("{model}.xml"))).unwrap(),
                ALTO
            );
        }
    }
    assert_eq!(rows[0]["readings"].as_array().unwrap().len(), 3);
    assert_eq!(rows[1]["readings"].as_array().unwrap().len(), 3);
}

/// Production collects a job by its journal record, and a trial never has one.
#[tokio::test]
async fn production_collect_refuses_a_trial() {
    let site = Site::new(1);
    stage::run(&site.stage("one")).unwrap();
    send(&site.submit("one")).await.unwrap();
    let c = Campaign::load(&site.path("one")).unwrap();
    site.return_page(&c, 1, "eng");
    let trust = crate::trust::Trust {
        hosts: Default::default(),
        manifest_sha256: Some("b".repeat(64)),
        scope: None,
        max_cer: 0.1,
        policies: vec![],
        holds: Default::default(),
        v: crate::trust::TRUST_VERSION,
    };
    let store = usnm_store::local::LocalStore::new(site.path("store"));
    let workunit = c.pages[0].workunit.as_str();
    let identity = workunit.strip_prefix("usnm_trial_").unwrap();
    // The campaign's own directory is no journal either.
    for (root, id, says) in [
        ("journal", identity, "record.json"),
        ("one", identity, "record.json"),
        ("journal", workunit, "invalid job id"),
    ] {
        let refused = crate::trust::collect(
            &site.path(root),
            &site.path("project/results/7301"),
            id,
            &trust,
            Some(7),
            &store,
            &store,
        )
        .await
        .unwrap_err();
        let refused = format!("{refused:#}");
        assert!(refused.contains(says), "{root} {id}: {refused}");
        assert!(!site.path("store").exists() && !site.path(root).join("jobs").exists());
    }
}
