use super::*;
use crate::memgate::{
    tests::vm_with, Memory, KILLS_FILE, MAX_PAGE_WAITS, TEMPORARY_EXIT_FILE, WRAPPER_SUSPENDED_FILE,
};
use crate::trial::work::tests::ALTO;
use std::os::unix::fs::PermissionsExt as _;
use usnm_ocr_contract::{
    trial::{self, Control, FailureClass, Scan, MAX_MODELS},
    trial_bundle::{Binarisation, Engine, JobReading, Page, Variant, PRODUCTION},
};
use usnm_ocr_worker::engine;

const HOUR: f64 = 3600.0;

/// A slot and a `tesseract` that logs what it is asked, then does the first of `arms` (of a
/// shell's `case`) that fits "<page> <model> <all arguments>". Its text is the model's name, the
/// page's number and the mode. While the log is as long as the file `hang` says, it
/// reads forever.
struct Slot {
    dir: tempfile::TempDir,
    bin: tempfile::TempDir,
    job: Job,
    prepare: fn(Grey, Preparation) -> Option<Vec<u8>>,
    measure: fn(Grey) -> prepare::Measures,
}

/// A small JPEG that starts with a comment: the page's number.
fn scan(page: usize) -> Vec<u8> {
    let mut jpeg = std::io::Cursor::new(Vec::new());
    image::GrayImage::from_pixel(8, 8, image::Luma([255]))
        .write_to(&mut jpeg, image::ImageFormat::Jpeg)
        .unwrap();
    let comment = format!("{page} scan");
    let length = (comment.len() as u16 + 2).to_be_bytes();
    let start = [b"\xff\xd8\xff\xfe", &length[..], comment.as_bytes()].concat();
    [&start, &jpeg.into_inner()[2..]].concat()
}

fn reading(name: &str, model: &str, variant: &str) -> JobReading {
    JobReading {
        name: name.into(),
        model: model.into(),
        variant: variant.into(),
    }
}

impl Slot {
    /// Three pages, each read by `eng`, two models and, otherwise set, `eng` again.
    fn new(arms: &str) -> Self {
        let settings = Settings {
            psm: 4,
            dpi: 400,
            binarisation: Binarisation::Sauvola {
                window_size_milli: 330,
                kfactor_milli: 340,
            },
            tsv: true,
            hocr: true,
            ..Settings::production()
        };
        let variants = vec![
            Variant::new(PRODUCTION, Settings::production()).unwrap(),
            Variant::new("sauvola", settings).unwrap(),
        ];
        let readings = vec![
            reading("eng", "eng", PRODUCTION),
            reading("first", "first", PRODUCTION),
            reading("second", "second", PRODUCTION),
            reading("eng_sauvola", "eng", "sauvola"),
        ];
        Self::with(arms, 3, &["first", "second"], variants, readings)
    }

    /// The most readings a page can have.
    fn wide(arms: &str, pages: usize) -> Self {
        let models: Vec<String> = (0..MAX_MODELS).map(|i| format!("m{i}")).collect();
        let models: Vec<&str> = models.iter().map(String::as_str).collect();
        let variants = vec![Variant::new(PRODUCTION, Settings::production()).unwrap()];
        let readings = ["eng"]
            .iter()
            .chain(&models)
            .map(|m| reading(m, m, PRODUCTION))
            .collect();
        Self::with(arms, pages, &models, variants, readings)
    }

    fn with(
        arms: &str,
        pages: usize,
        models: &[&str],
        variants: Vec<Variant>,
        readings: Vec<JobReading>,
    ) -> Self {
        let (dir, bin) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        std::fs::write(bin.path().join("alto"), ALTO).unwrap();
        usnm_test_support::write_executable(
            bin.path().join("tesseract"),
            format!(
                "#!/bin/sh\n\
                 case \"$1\" in\n\
                 --version) echo 'tesseract 5.5.0'; exit ;;\n\
                 --list-langs) printf 'List of available languages (1):\\neng\\n'; exit ;;\n\
                 esac\n\
                 bin='{bin}'\n\
                 page=$(head -c 7 \"$1\" | tail -c 1)\n\
                 echo \"$page $4 $*\" >> \"$bin/log\"\n\
                 [ \"$(wc -l < \"$bin/log\")\" -eq \"$(cat \"$bin/hang\" 2>/dev/null || echo 0)\" ] && exec sleep 60\n\
                 case \"$page $4 $*\" in {arms} esac\n\
                 [ -e \"$2.txt\" ] || echo \"$4 read $page in mode $6\" > \"$2.txt\"\n\
                 [ -e \"$2.xml\" ] || cat \"$bin/alto\" > \"$2.xml\"\n\
                 case \"$*\" in *create_tsv=1*) echo \"tsv $page\" > \"$2.tsv\" ;; esac\n\
                 case \"$*\" in *create_hocr=1*) echo \"hocr $page\" > \"$2.hocr\" ;; esac\n",
                bin = bin.path().display()
            ),
        )
        .unwrap();
        let mut scans = vec![];
        let pages = (0..pages)
            .map(|n| {
                let (offset, scan) = (scans.len() as u64, scan(n));
                scans.extend(&scan);
                Page {
                    doc_id: format!("sn00000001_1900-01-01_ed-1_seq-{}", n + 1),
                    r#try: 1,
                    offset,
                    bytes: scan.len() as u64,
                    sha256: sha256(&scan),
                }
            })
            .collect();
        std::fs::write(dir.path().join(SCANS_FILE), &scans).unwrap();
        let models = models
            .iter()
            .enumerate()
            .map(|(n, name)| {
                let bytes = format!("model {name}");
                std::fs::write(dir.path().join(Model::input(n)), &bytes).unwrap();
                Model {
                    name: (*name).into(),
                    sha256: sha256(bytes.as_bytes()),
                    bytes: bytes.len() as u64,
                }
            })
            .collect();
        let job = Job {
            v: VERSION,
            kind: KIND.into(),
            campaign: "test".into(),
            scans: Scan {
                sha256: sha256(&scans),
                bytes: scans.len() as u64,
            },
            pages,
            engine: Engine {
                image: format!("sha256:{}", "a".repeat(64)),
                bases: vec![format!(
                    "registry.example/tesseract@sha256:{}",
                    "b".repeat(64)
                )],
                version: "5.5.0".into(),
                timeout_secs: 10,
            },
            control: Control {
                name: "eng".into(),
                sha256: work::locked_sum(engine::MODELS_LOCK, "eng").unwrap().into(),
            },
            models,
            variants,
            readings,
            measure_pages: true,
            budget_secs: 21_600,
            page_margin_secs: 43_200,
            reading_margin_secs: 14_400,
        };
        Self {
            dir,
            bin,
            job,
            prepare: prepare::prepare,
            measure: prepare::measure,
        }
    }

    /// Sends `scan` as the page `n`, with the job's sums to match.
    fn send(&mut self, n: usize, scan: &[u8]) {
        let mut scans = self.file(SCANS_FILE);
        let page = &mut self.job.pages[n];
        let (start, old) = (page.offset as usize, page.bytes as usize);
        scans.splice(start..start + old, scan.iter().copied());
        (page.bytes, page.sha256) = (scan.len() as u64, sha256(scan));
        for later in &mut self.job.pages[n + 1..] {
            later.offset = later.offset - old as u64 + scan.len() as u64;
        }
        self.job.scans = Scan {
            sha256: sha256(&scans),
            bytes: scans.len() as u64,
        };
        std::fs::write(self.work().join(SCANS_FILE), scans).unwrap();
    }

    fn work(&self) -> &Path {
        self.dir.path()
    }

    async fn run_in(&self, memory: Memory) -> anyhow::Result<()> {
        let job = self.job.to_file()?;
        std::fs::write(self.work().join(BUNDLE_FILE), job)?;
        let bench = Bench {
            base: self.job.engine.bases[0].clone(),
            program: self.bin.path().join("tesseract"),
            memory,
            check_installed: |_| Ok(()),
            prepare: self.prepare,
            measure: self.measure,
        };
        unit(self.work(), &read_job(self.work())?, &bench).await
    }

    async fn run(&self) -> anyhow::Result<()> {
        self.run_in(Memory::unreadable(self.work())).await
    }

    /// Stops the worker, as BOINC does, while it is at the engine's `nth` start ever.
    async fn stop_at(&self, nth: usize) {
        let hang = self.bin.path().join("hang");
        std::fs::write(&hang, nth.to_string()).unwrap();
        let there = async {
            while self.log().len() < nth {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            // The running time is saved meanwhile.
            tokio::time::sleep(SAVE_EVERY * 3).await;
        };
        tokio::select! {
            ended = self.run() => panic!("start {nth} never came: {ended:?}"),
            () = there => {}
        }
        std::fs::remove_file(hang).unwrap();
        // What the wrapper leaves when it was told to stop.
        std::fs::write(self.work().join(WRAPPER_SUSPENDED_FILE), "").unwrap();
        assert!(!self.has_result());
    }

    fn file(&self, name: &str) -> Vec<u8> {
        std::fs::read(self.work().join(name)).unwrap()
    }

    fn has_result(&self) -> bool {
        [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE]
            .iter()
            .any(|n| self.work().join(n).exists())
    }

    fn result(&self) -> BundleResult {
        let result: BundleResult = serde_json::from_slice(&self.file(RESULT_FILE)).unwrap();
        result.check(&self.job).unwrap();
        result
            .check_bytes(&self.file(TEXTS_FILE), &self.file(LAYOUTS_FILE))
            .unwrap();
        assert_eq!(self.file(FRACTION_FILE), b"1.0\n");
        result
    }

    /// Everything returned but the times.
    fn returned(&self) -> (BundleResult, Vec<u8>, Vec<u8>) {
        let mut result = self.result();
        (result.engine_seconds, result.completed_at) = (0.0, String::new());
        for r in result.pages.iter_mut().flat_map(|p| &mut p.readings) {
            (r.seconds, r.cpu_seconds, r.peak_rss_kib) = (None, None, None);
            if let Some(form) = &mut r.preparation {
                form.seconds = 0.0;
            }
        }
        (result, self.file(TEXTS_FILE), self.file(LAYOUTS_FILE))
    }

    /// "<page> <model> <arguments>" of each start.
    fn log(&self) -> Vec<String> {
        let log = std::fs::read(self.bin.path().join("log")).unwrap_or_default();
        // A real scan has no page number, and not always UTF-8 in its place.
        String::from_utf8_lossy(&log)
            .lines()
            .map(str::to_owned)
            .collect()
    }

    fn checkpoint(&self) -> Checkpoint {
        Checkpoint::load(self.work(), &self.job, &self.job.identity().unwrap()).unwrap()
    }

    fn change(&self, change: impl FnOnce(&mut Checkpoint)) {
        let mut saved = self.checkpoint();
        change(&mut saved);
        saved.save(self.work()).unwrap();
    }

    /// Has the client say that the unit is due in `secs`.
    fn due_in(&self, secs: f64) {
        // The other time belongs to the client alone.
        let text = format!(
            "<app_init_data>\n<hostid>4217</hostid>\n<rsc_time>1</rsc_time>\n<computation_deadline>{:.6}</computation_deadline>\n</app_init_data>\n",
            clock() + secs
        );
        std::fs::write(self.work().join("init_data.xml"), text).unwrap();
    }
}

/// How each page ended, and each of its readings: "ok", "failed" or why it was not read.
fn summary(result: &BundleResult) -> Vec<String> {
    let why = |reason: &Reason| {
        let said = serde_json::to_value(reason).unwrap();
        said.as_str().unwrap().to_owned()
    };
    let page = |p: &PageResult| {
        let state = match &p.state {
            PageState::Read => "read".into(),
            PageState::ControlFailed => "control_failed".into(),
            PageState::BadScan { .. } => "bad_scan".into(),
            PageState::NotRead { reason } => why(reason),
        };
        let readings = p.readings.iter().map(|r| match &r.outcome {
            Outcome::Ok { .. } => "ok".into(),
            Outcome::Failed { .. } => "failed".into(),
            Outcome::NotRead { reason } => why(reason),
        });
        let readings: Vec<String> = readings.collect();
        format!("{state}: {}", readings.join(" "))
    };
    result.pages.iter().map(page).collect()
}

const ALL_READ: &str = "read: ok ok ok ok";

#[tokio::test]
async fn every_page_gets_every_reading_with_its_own_settings() {
    let slot = Slot::new("");
    slot.due_in(96.0 * HOUR);
    slot.run().await.unwrap();
    let usual = "--psm 3 --dpi 300 -c tessedit_pageseg_mode=3 -c thresholding_method=0 \
                 -c invert_threshold=0.700 -c tessedit_create_tsv=0 \
                 -c tessedit_create_hocr=0 -c hocr_char_boxes=0 txt alto";
    let sauvola = "--psm 4 --dpi 400 -c tessedit_pageseg_mode=4 -c thresholding_method=2 \
                   -c thresholding_window_size=0.330 -c thresholding_kfactor=0.340 \
                   -c invert_threshold=0.700 -c tessedit_create_tsv=1 \
                   -c tessedit_create_hocr=1 -c hocr_char_boxes=0 txt alto";
    let expected: Vec<String> = (0..3)
        .flat_map(|page| {
            [
                ("eng", usual),
                ("first", usual),
                ("second", usual),
                ("eng", sauvola),
            ]
            .map(|(m, with)| format!("{page} {m} input.img page -l {m} {with}"))
        })
        .collect();
    assert_eq!(slot.log(), expected);

    let result = slot.result();
    assert_eq!(summary(&result), [ALL_READ; 3]);
    assert_eq!(result.host_id, Some(4217));
    assert!(result.engine_seconds > 0.0);
    let (texts, layouts) = (slot.file(TEXTS_FILE), slot.file(LAYOUTS_FILE));
    for (n, page) in result.pages.iter().enumerate() {
        assert_eq!(page.doc_id, slot.job.pages[n].doc_id);
        for (r, of) in page.readings.iter().zip(&slot.job.readings) {
            assert_eq!((&r.name, &r.variant), (&of.name, &of.variant));
            assert!(r.seconds.is_some_and(|s| s > 0.0));
            let Outcome::Ok {
                text,
                layout,
                tsv,
                hocr,
            } = &r.outcome
            else {
                panic!("{r:?}");
            };
            let mode = if of.variant == PRODUCTION { 3 } else { 4 };
            let wrote = format!("{} read {n} in mode {mode}\n", of.model);
            assert_eq!(text.of(&texts).unwrap(), wrote.as_bytes());
            assert_eq!(layout.unpack(&layouts).unwrap(), ALTO.as_bytes());
            for (extra, name) in [(tsv, "tsv"), (hocr, "hocr")] {
                let wrote = extra.as_ref().map(|e| e.unpack(&layouts).unwrap());
                let expected = (of.variant != PRODUCTION).then(|| format!("{name} {n}\n"));
                assert_eq!(wrote, expected.map(String::into_bytes));
            }
        }
    }
    // The client, another user, must be able to read and empty the slot.
    for file in std::fs::read_dir(slot.work()).unwrap() {
        let file = file.unwrap();
        assert!(file.file_type().unwrap().is_file(), "{file:?}");
    }
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE, CHECKPOINT_FILE] {
        let mode = std::fs::metadata(slot.work().join(name)).unwrap();
        assert_eq!(mode.permissions().mode() & 0o777, 0o644, "{name}");
    }
}

#[tokio::test]
async fn a_unit_stopped_at_every_reading_returns_the_same_bytes() {
    let whole = Slot::new("");
    whole.run().await.unwrap();

    let slot = Slot::new("");
    // Each run finishes the reading that the last one was stopped at, and is stopped at the next.
    for finished in 0..12 {
        slot.stop_at(2 * finished + 1).await;
        let saved = slot.checkpoint();
        assert_eq!(saved.readings().count(), finished);
        // Also that of the reading that was stopped.
        let noted: f64 = saved.readings().filter_map(|r| r.seconds).sum();
        assert!(saved.seconds > noted);
    }
    slot.run().await.unwrap();
    assert_eq!(slot.returned(), whole.returned());

    // Killed while the results were written: nothing is read again.
    let starts = slot.log().len();
    std::fs::remove_file(slot.work().join(RESULT_FILE)).unwrap();
    std::fs::write(slot.work().join(TEXTS_FILE), "half").unwrap();
    slot.run().await.unwrap();
    assert_eq!(slot.log().len(), starts);
    assert_eq!(slot.returned(), whole.returned());
}

#[tokio::test]
async fn only_what_is_damaged_is_read_again() {
    let slot = Slot::new("");
    slot.run().await.unwrap();
    let whole = slot.returned();

    std::fs::write(part(slot.work(), 0, 1, "xml.gz"), "damaged").unwrap();
    std::fs::remove_file(part(slot.work(), 2, 3, "hocr.gz")).unwrap();
    slot.run().await.unwrap();
    let again = &slot.log()[12..];
    assert_eq!(again.len(), 2, "{again:?}");
    assert!(again[0].starts_with("0 first ") && again[1].starts_with("2 eng "));
    assert_eq!(slot.returned(), whole);

    // A checkpoint that can't be trusted means the whole unit.
    let file = slot.file(CHECKPOINT_FILE);
    let other =
        String::from_utf8(file.clone())
            .unwrap()
            .replacen("\"seconds\":", "\"seconds\": ", 1);
    for (n, damaged) in [&file[..file.len() / 2], other.as_bytes(), b""]
        .into_iter()
        .enumerate()
    {
        std::fs::write(slot.work().join(CHECKPOINT_FILE), damaged).unwrap();
        slot.run().await.unwrap();
        assert_eq!(slot.log().len(), 14 + 12 * (n + 1));
        assert_eq!(slot.returned(), whole);
    }
    // So does another job's.
    let mut other = slot;
    other.job.campaign = "other".into();
    other.run().await.unwrap();
    assert_eq!(other.log().len(), 14 + 12 * 4);
}

#[tokio::test]
async fn a_reading_cut_off_three_times_is_left_out() {
    let slot = Slot::new("");
    for start in [2, 3, 4] {
        slot.stop_at(start).await;
    }
    slot.run().await.unwrap();
    let expected = ["read: ok cut_off ok ok", ALL_READ, ALL_READ];
    assert_eq!(summary(&slot.result()), expected);
    assert_eq!(slot.log().len(), 4 + 10);

    // Without its control, a page has nothing to compare.
    let slot = Slot::new("");
    for start in [1, 2, 3] {
        slot.stop_at(start).await;
    }
    slot.run().await.unwrap();
    assert_eq!(summary(&slot.result()), ["cut_off: ", ALL_READ, ALL_READ]);
}

#[tokio::test]
async fn no_work_is_started_too_near_the_deadline() {
    // No new page, but the one under way is finished.
    let slot = Slot::new("");
    slot.due_in(96.0 * HOUR);
    slot.stop_at(2).await;
    slot.due_in(11.0 * HOUR);
    slot.run().await.unwrap();
    let expected = [ALL_READ, "deadline: ", "deadline: "];
    assert_eq!(summary(&slot.result()), expected);

    // No new reading either, near the deadline and after it. What was read is returned.
    for due in [3.0, -1.0] {
        let slot = Slot::new("");
        slot.stop_at(2).await;
        slot.due_in(due * HOUR);
        slot.run().await.unwrap();
        let expected = [
            "read: ok deadline deadline deadline",
            "deadline: ",
            "deadline: ",
        ];
        assert_eq!(summary(&slot.result()), expected, "{due}");
        assert_eq!(slot.log().len(), 2);
    }
}

#[tokio::test]
async fn without_a_deadline_no_work_is_started_two_days_after_the_first() {
    for said in ["", "<computation_deadline>0</computation_deadline>"] {
        for (hours, pages) in [(47.0, [ALL_READ; 3]), (49.0, ["deadline: "; 3])] {
            let slot = Slot::new("");
            std::fs::write(slot.work().join("init_data.xml"), said).unwrap();
            let mut first = Checkpoint::new(&slot.job, &slot.job.identity().unwrap());
            first.first_start -= hours * HOUR;
            first.save(slot.work()).unwrap();
            slot.run().await.unwrap();
            assert_eq!(summary(&slot.result()), pages, "{hours}");
        }
    }
}

#[tokio::test]
async fn a_page_under_way_is_finished_when_the_budget_is_used_up() {
    let slot = Slot::new("");
    slot.stop_at(6).await;
    slot.change(|c| c.seconds = f64::from(slot.job.budget_secs));
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result), [ALL_READ, ALL_READ, "budget: "]);
    assert!(result.engine_seconds > f64::from(slot.job.budget_secs));
}

#[tokio::test]
async fn a_page_without_its_control_does_not_end_the_unit() {
    let slot = Slot::new("\"1 eng \"*) echo broken >&2; exit 3 ;;");
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(
        summary(&result),
        [ALL_READ, "control_failed: failed", ALL_READ]
    );
    assert_eq!(slot.log().len(), 9);
}

#[tokio::test]
async fn a_control_that_fails_on_every_page_fails_the_unit() {
    let slot = Slot::new("*\" eng \"*) echo broken >&2; exit 3 ;;");
    // One that has no scan to read says nothing of the computer.
    let mut scans = slot.file(SCANS_FILE);
    *scans.last_mut().unwrap() = b'x';
    std::fs::write(slot.work().join(SCANS_FILE), scans).unwrap();
    let error = slot.run().await.unwrap_err();
    let says = format!("{error:#}");
    assert!(says.contains("the control reading failed on every page"));
    assert!(says.contains("broken"), "{says}");
    // The worker's last stderr line still says how the engine ended.
    let failure = EngineFailure::from_error(&error).unwrap();
    assert_eq!(failure.exit_status, Some(3));
    assert_eq!(slot.log().len(), 2);
    assert!(!slot.has_result());
    // Also when that is only known from before a stop.
    let again = slot.run().await.unwrap_err();
    let says = format!("{again:#}");
    assert!(says.contains("on every page") && says.contains("broken"));
    assert_eq!(EngineFailure::from_error(&again), Some(failure));
    assert_eq!(slot.log().len(), 2);
    assert!(!slot.has_result());
}

/// A page that was not read doesn't show that this computer can read one.
#[tokio::test]
async fn a_control_that_fails_wherever_it_was_tried_fails_the_unit() {
    let slot = Slot::new("*\" eng \"*) echo broken >&2; exit 3 ;;");
    slot.due_in(96.0 * HOUR);
    // The first page fails, and the second is under way.
    slot.stop_at(2).await;
    slot.due_in(-1.0);
    let error = slot.run().await.unwrap_err();
    let ends: Vec<_> = slot.checkpoint().pages.into_iter().map(|p| p.end).collect();
    let skipped = Some(PageState::NotRead {
        reason: Reason::Deadline,
    });
    let failed = Some(PageState::ControlFailed);
    assert_eq!(ends, [failed, skipped.clone(), skipped]);
    let failure = EngineFailure::from_error(&error).unwrap();
    assert_eq!(failure.exit_status, Some(3));
    assert!(!slot.has_result());

    // With none tried there is no failure to report.
    let slot = Slot::new("");
    slot.due_in(-1.0);
    slot.run().await.unwrap();
    assert_eq!(summary(&slot.result()), ["deadline: "; 3]);
}

#[test]
fn a_saved_failure_keeps_its_class_status_and_signal() {
    for (class, name, code, signal) in [
        (FailureClass::Exit, "exit", Some(3), None),
        (FailureClass::Signal, "signal", Some(139), Some(11)),
        (FailureClass::Timeout, "timeout", None, None),
        (FailureClass::Memory, "memory", None, Some(9)),
    ] {
        let outcome = Outcome::Failed {
            class,
            code,
            signal,
            detail: Some("said".into()),
        };
        let error = saved_failure(Some(&outcome)).context("on every page");
        let failure = EngineFailure::from_error(&error).unwrap();
        assert_eq!(failure.class, name);
        assert_eq!((failure.exit_status, failure.signal), (code, signal));
        assert_eq!(failure.stderr_tail.as_deref(), Some("said"));
        assert_eq!(EngineFailure::last_in(&failure.line()), Some(failure));
    }
    // The engine ended well, so there is no failure of its own to report.
    let outcome = Outcome::Failed {
        class: FailureClass::Output,
        code: None,
        signal: None,
        detail: Some("page.xml: missing".into()),
    };
    let error = saved_failure(Some(&outcome));
    assert!(error.to_string().contains("page.xml: missing"));
    assert_eq!(EngineFailure::from_error(&error), None);
}

#[tokio::test]
async fn a_model_that_fails_is_recorded_and_the_next_one_still_reads() {
    for (does, class, code, signal) in [
        ("echo bad >&2; exit 3", FailureClass::Exit, Some(3), None),
        ("kill -11 $$", FailureClass::Signal, None, Some(11)),
        ("exit 0", FailureClass::Output, None, None),
    ] {
        let slot = Slot::new(&format!("\"1 first \"*) {does} ;;"));
        slot.run().await.unwrap();
        let result = slot.result();
        let expected = [ALL_READ, "read: ok failed ok ok", ALL_READ];
        assert_eq!(summary(&result), expected);
        let Outcome::Failed {
            class: got,
            code: got_code,
            signal: got_signal,
            ..
        } = &result.pages[1].readings[1].outcome
        else {
            panic!("{result:?}");
        };
        assert_eq!((*got, *got_code, *got_signal), (class, code, signal));
    }
}

#[tokio::test]
async fn a_scan_that_is_not_the_jobs_is_left_out() {
    // One changed byte in the second page, and the third cut short.
    let slot = Slot::new("");
    let mut scans = slot.file(SCANS_FILE);
    scans[slot.job.pages[1].offset as usize] ^= 1;
    scans.pop();
    std::fs::write(slot.work().join(SCANS_FILE), &scans).unwrap();
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result), [ALL_READ, "bad_scan: ", "bad_scan: "]);
    let PageState::BadScan { detail } = &result.pages[1].state else {
        panic!("{result:?}");
    };
    assert_eq!(detail, "input scan checksum mismatch");
    assert_eq!(slot.log().len(), 4);

    // No page can be read anywhere, so another computer can't do better.
    let slot = Slot::new("");
    std::fs::write(slot.work().join(SCANS_FILE), "").unwrap();
    slot.run().await.unwrap();
    assert_eq!(summary(&slot.result()), ["bad_scan: "; 3]);
}

/// The marks of a JPEG, with no image between them.
#[tokio::test]
async fn a_scan_that_nothing_can_decode_is_not_the_controls_fault() {
    for does in ["echo 'Error during processing.' >&2; exit 1", "exit 0"] {
        let mut slot = Slot::wide(&format!("*\" eng \"*) {does} ;;"), 1);
        slot.send(0, b"\xff\xd8\xff\xd9");
        slot.run().await.unwrap();
        let result = slot.result();
        assert_eq!(summary(&result), ["bad_scan: "]);
        let PageState::BadScan { detail } = &result.pages[0].state else {
            panic!("{result:?}");
        };
        assert!(
            detail.starts_with("the scan can't be decoded: "),
            "{detail}"
        );
    }
}

/// A later page that was cut off, or that has a bad scan, doesn't hide why the control failed.
#[tokio::test]
async fn the_units_error_is_the_controls_own_failure() {
    let mut slot = Slot::new(
        "\"0 eng \"*) echo broken >&2; exit 3 ;; \
         \"1 eng \"*) kill -9 $$ ;; \
         *\" eng \"*) echo undecodable >&2; exit 1 ;;",
    );
    slot.send(2, b"\xff\xd8\xff\xd9");
    // A killed reading defers the unit before it is given up.
    let error = loop {
        match slot.run().await {
            Ok(()) => std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap(),
            Err(e) => break e,
        }
    };
    let ends: Vec<_> = slot.checkpoint().pages.into_iter().map(|p| p.end).collect();
    assert_eq!(ends[0], Some(PageState::ControlFailed));
    let reason = Reason::Killed;
    assert_eq!(ends[1], Some(PageState::NotRead { reason }));
    assert!(matches!(ends[2], Some(PageState::BadScan { .. })));
    let says = format!("{error:#}");
    assert!(says.contains("broken"), "{says}");
    let failure = EngineFailure::from_error(&error).unwrap();
    assert_eq!(failure.exit_status, Some(3));
}

/// Nobody can say whether the scan or the control was at fault.
#[tokio::test]
async fn a_failed_control_without_memory_to_check_its_scan_is_not_read() {
    let slot =
        Slot::new("\"1 eng \"*) echo 'MemAvailable:   1000 kB' > \"$bin/meminfo\"; exit 3 ;;");
    let memory = vm_with(slot.work(), slot.bin.path(), 8000);
    for _ in 0..2 * MAX_PAGE_WAITS {
        slot.run_in(memory.clone()).await.unwrap();
        assert!(!slot.has_result());
        std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
    }
    slot.run_in(memory).await.unwrap();
    assert_eq!(summary(&slot.result()), [ALL_READ, "memory: ", "memory: "]);
    assert_eq!(slot.log().len(), 5);
}

/// The failed control is kept while its scan waits for memory, and is not run again.
#[tokio::test]
async fn a_failed_control_is_not_read_again_to_check_its_scan() {
    let good = scan(1);
    // The same start, with no image after it.
    let bad = [&good[..12], b"\xff\xd9"].concat();
    for (sent, ended) in [(good, "control_failed: failed"), (bad, "bad_scan: ")] {
        let mut slot =
            Slot::new("\"1 eng \"*) echo 'MemAvailable:   1000 kB' > \"$bin/meminfo\"; exit 3 ;;");
        slot.send(1, &sent);
        let memory = vm_with(slot.work(), slot.bin.path(), 8000);
        slot.run_in(memory).await.unwrap();
        assert!(!slot.has_result());
        let kept = slot.checkpoint();
        assert!(kept.now.is_none() && kept.pages[1].end.is_none());
        let control = kept.pages[1].readings[0].as_ref().unwrap();
        assert!(matches!(control.outcome, Outcome::Failed { .. }));
        assert_eq!(slot.log().len(), 5);

        std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
        let memory = vm_with(slot.work(), slot.bin.path(), 8000);
        slot.run_in(memory).await.unwrap();
        assert_eq!(summary(&slot.result()), [ALL_READ, ended, ALL_READ]);
        assert_eq!(slot.log().len(), 9);
    }
}

/// Our decoder refuses so large an image, which says nothing of the scan.
#[tokio::test]
async fn a_scan_over_our_decoders_limit_is_not_called_damaged() {
    let mut slot = Slot::new("\"1 eng \"*) exit 3 ;;");
    let mut large = scan(1);
    let frame = large.windows(2).position(|w| w == b"\xff\xc0").unwrap();
    // The height and the width follow the marker, the length and the depth.
    large[frame + 5..frame + 9].copy_from_slice(&[0xff; 4]);
    assert!(decoders_limit(&decode_gray(&large).unwrap_err()));
    slot.send(1, &large);
    slot.run().await.unwrap();
    let expected = [ALL_READ, "control_failed: failed", ALL_READ];
    assert_eq!(summary(&slot.result()), expected);
}

/// A decoder pads the rest of a cut-short JPEG, so its readings would look whole.
#[tokio::test]
async fn a_scan_cut_short_before_it_was_sent_is_left_out() {
    let mut slot = Slot::new("");
    let whole = scan(1);
    slot.send(1, &whole[..whole.len() - 1]);
    // Padding after the marker is not part of the image.
    slot.send(2, &[&scan(2)[..], &[0; 3]].concat());
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result), [ALL_READ, "bad_scan: ", ALL_READ]);
    let PageState::BadScan { detail } = &result.pages[1].state else {
        panic!("{result:?}");
    };
    assert_eq!(
        detail,
        "the scan is cut short: the JPEG has no end-of-image marker"
    );
    assert_eq!(slot.log().len(), 8);
}

#[tokio::test]
async fn outputs_over_the_limit_are_left_out() {
    // 33 texts of this size fit, and a unit may hold more readings than that.
    let slot = Slot::wide(
        "*) head -c 500000 /dev/zero | tr '\\0' a > \"$2.txt\" ;;",
        5,
    );
    slot.run().await.unwrap();
    let all = format!("read:{}", " ok".repeat(9));
    let cut = format!("read:{}{}", " ok".repeat(6), " output_cap".repeat(3));
    assert_eq!(
        summary(&slot.result()),
        [&all, &all, &all, &cut, "output_cap: "]
    );
    assert_eq!(slot.log().len(), 34);
}

#[tokio::test]
async fn a_full_unit_of_the_longest_failures_is_returned() {
    let long = "yes '\"\\' | head -c 9000 >&2; exit 3";
    let slot = Slot::wide(&format!("*\" eng \"*) ;; *) {long} ;;"), 10);
    slot.run().await.unwrap();
    let result = slot.result();
    let page = format!("read: ok{}", " failed".repeat(8));
    assert_eq!(summary(&result), vec![page; 10]);
    let Outcome::Failed {
        detail: Some(detail),
        ..
    } = &result.pages[9].readings[8].outcome
    else {
        panic!("{result:?}");
    };
    // The end of what it wrote, without the last line break.
    assert!(detail.chars().count() > engine::FAILURE_TAIL_CHARS - 10);
}

/// The engine is killed. Only at the container's own limit is that the model's fault.
#[tokio::test]
async fn a_killed_reading_is_the_models_only_at_the_containers_own_limit() {
    for (events, starts, ended) in [
        ("oom 1\\noom_kill 1\\n", 1, "failed"),
        ("oom 0\\noom_kill %s\\n", 3, "memory"),
        ("oom 0\\noom_kill 0\\n", 3, "killed"),
    ] {
        let slot = Slot::new(&format!(
            "\"1 first \"*) n=$(grep -c '^1 first' \"$bin/log\"); \
             printf '{events}' $n > \"$bin/v2/memory.events\"; kill -9 $$ ;;"
        ));
        let memory = vm_with(slot.work(), slot.bin.path(), 8000);
        for _ in 1..starts {
            slot.run_in(memory.clone()).await.unwrap();
            assert!(!slot.has_result());
            assert!(slot.work().join(TEMPORARY_EXIT_FILE).exists());
            std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
        }
        slot.run_in(memory).await.unwrap();
        assert!(!slot.work().join(TEMPORARY_EXIT_FILE).exists());
        let second = format!("read: ok {ended} ok ok");
        assert_eq!(summary(&slot.result()), [ALL_READ, &second, ALL_READ]);
        assert_eq!(slot.log().len(), 11 + starts);
    }
}

#[tokio::test]
async fn a_long_unit_keeps_what_it_read_when_memory_runs_short() {
    let slot =
        Slot::new("\"1 eng \"*create_tsv=1*) echo 'MemAvailable:   1000 kB' > \"$bin/meminfo\" ;;");
    let memory = vm_with(slot.work(), slot.bin.path(), 8000);
    // The third page waits, and is left out in the end.
    for _ in 0..MAX_PAGE_WAITS {
        slot.run_in(memory.clone()).await.unwrap();
        assert!(!slot.has_result());
        assert_eq!(slot.log().len(), 8);
        std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
    }
    slot.run_in(memory).await.unwrap();
    assert_eq!(slot.log().len(), 8);
    assert_eq!(summary(&slot.result()), [ALL_READ, ALL_READ, "memory: "]);
}

/// Memory runs short, or the worker is killed, while the scan of a page under way is checked.
#[tokio::test]
async fn a_scan_check_without_memory_keeps_the_pages_finished_readings() {
    let slot = Slot::new("\"1 first \"*) echo 'MemAvailable:   1000 kB' > \"$bin/meminfo\" ;;");
    let memory = vm_with(slot.work(), slot.bin.path(), 8000);
    for _ in 0..MAX_PAGE_WAITS {
        slot.run_in(memory.clone()).await.unwrap();
        assert!(!slot.has_result());
        std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
    }
    // The last page may wait too, until it also is left out.
    for _ in 0..MAX_PAGE_WAITS {
        slot.run_in(memory.clone()).await.unwrap();
        assert!(!slot.has_result());
        std::fs::remove_file(slot.work().join(TEMPORARY_EXIT_FILE)).unwrap();
    }
    slot.run_in(memory).await.unwrap();
    let expected = [ALL_READ, "read: ok ok memory memory", "memory: "];
    assert_eq!(summary(&slot.result()), expected);
    assert_eq!(slot.log().len(), 6);

    let slot = Slot::new("");
    slot.stop_at(7).await;
    // As many kills during the check as a page may have.
    std::fs::write(
        slot.work().join(KILLS_FILE),
        r#"{"pages":{"p1":3,"p2":2},"reading":"p2"}"#,
    )
    .unwrap();
    std::fs::remove_file(slot.work().join(WRAPPER_SUSPENDED_FILE)).unwrap();
    slot.run().await.unwrap();
    let expected = [ALL_READ, "read: ok ok killed killed", "killed: "];
    assert_eq!(summary(&slot.result()), expected);
    assert_eq!(slot.log().len(), 7);
}

/// The page's text and layout of each reading.
type Outputs = Vec<(Vec<u8>, Vec<u8>)>;

#[tokio::test]
async fn a_page_reads_the_same_alone_in_a_bundle_and_as_a_trial_of_its_own() {
    fn outputs(slot: &Slot, page: usize) -> Outputs {
        let (texts, layouts) = (slot.file(TEXTS_FILE), slot.file(LAYOUTS_FILE));
        let of = |r: &Reading| match &r.outcome {
            Outcome::Ok { text, layout, .. } => (
                text.of(&texts).unwrap().to_vec(),
                layout.unpack(&layouts).unwrap(),
            ),
            other => panic!("{other:?}"),
        };
        slot.result().pages[page].readings.iter().map(of).collect()
    }
    let bundle = Slot::new("");
    bundle.run().await.unwrap();

    let mut alone = Slot::new("");
    let mut page = alone.job.pages.remove(1);
    let scan = scan(1);
    page.offset = 0;
    alone.job.pages = vec![page.clone()];
    alone.job.scans = Scan {
        sha256: sha256(&scan),
        bytes: scan.len() as u64,
    };
    std::fs::write(alone.work().join(SCANS_FILE), &scan).unwrap();
    alone.run().await.unwrap();
    assert_eq!(outputs(&alone, 0), outputs(&bundle, 1));

    let v1 = trial::Job {
        v: trial::VERSION,
        kind: trial::KIND.into(),
        campaign: "test".into(),
        instance: "0".repeat(64),
        doc_id: page.doc_id,
        scan: alone.job.scans.clone(),
        engine: trial::Engine {
            image: alone.job.engine.image.clone(),
            bases: [alone.job.engine.bases[0].clone()].into(),
            version: "5.5.0".into(),
            psm: 3,
            dpi: 300,
            timeout_secs: 10,
        },
        control: alone.job.control.clone(),
        models: alone.job.models.clone(),
    };
    std::fs::write(alone.work().join("page"), &scan).unwrap();
    let job = serde_json::to_vec(&v1).unwrap();
    std::fs::write(alone.work().join(trial::JOB_FILE), job).unwrap();
    let program = alone.bin.path().join("tesseract");
    work::run_as(alone.work(), &v1.engine.bases[0], program)
        .await
        .unwrap();
    let result: trial::Result = serde_json::from_slice(&alone.file(RESULT_FILE)).unwrap();
    let (texts, layouts) = (alone.file(TEXTS_FILE), alone.file(LAYOUTS_FILE));
    let single: Outputs = result
        .readings
        .iter()
        .map(|r| match &r.outcome {
            trial::Outcome::Ok { text, layout } => (
                text.of(&texts).unwrap().to_vec(),
                layout.of(&layouts).unwrap().to_vec(),
            ),
            other => panic!("{other:?}"),
        })
        .collect();
    assert_eq!(single, outputs(&bundle, 1)[..3]);
}

#[tokio::test]
async fn an_input_or_engine_that_is_not_the_jobs_fails_the_unit() {
    type Change = fn(&mut Slot);
    let cases: [(&str, Change); 4] = [
        ("checksum mismatch of model second", |s| {
            std::fs::write(s.work().join("model_1"), "model sekond").unwrap();
        }),
        ("engine version differs", |s| {
            s.job.engine.version = "5.4.0".into();
        }),
        ("the control is not this image's eng", |s| {
            s.job.control.sha256 = "0".repeat(64);
        }),
        ("unknown field", |s| {
            // Settings of a later format must not be read without what they ask for.
            let job = String::from_utf8(s.job.to_file().unwrap()).unwrap();
            let job = job.replacen("\"psm\":", "\"scale\":2,\"psm\":", 1);
            std::fs::write(s.work().join("later.json"), job).unwrap();
        }),
    ];
    for (says, change) in cases {
        let mut slot = Slot::new("");
        change(&mut slot);
        let later = slot.work().join("later.json");
        let error = if later.exists() {
            std::fs::rename(later, slot.work().join(BUNDLE_FILE)).unwrap();
            read_job(slot.work()).unwrap_err()
        } else {
            slot.run().await.unwrap_err()
        };
        let error = format!("{error:#}");
        assert!(error.contains(says), "{says}: {error}");
        assert!(slot.log().is_empty() && !slot.has_result(), "{says}");
    }
}

/// Production collects a job by its journal record, which a trial never has, and can't read a
/// trial's result as its own.
#[tokio::test]
async fn production_collect_refuses_a_bundle_of_trials() {
    let slot = Slot::new("");
    slot.run().await.unwrap();
    let site = tempfile::tempdir().unwrap();
    let path = |name: &str| site.path().join(name);
    let (workunit, identity) = (slot.job.workunit().unwrap(), slot.job.identity().unwrap());
    let results = path("results");
    std::fs::create_dir_all(&results).unwrap();
    std::fs::create_dir_all(path("journal")).unwrap();
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        let to = results.join(format!("{workunit}__file_{name}"));
        std::fs::copy(slot.work().join(name), to).unwrap();
    }
    let trust = crate::trust::Trust {
        hosts: Default::default(),
        manifest_sha256: Some("b".repeat(64)),
        scope: None,
        max_cer: 0.1,
        policies: vec![],
        holds: Default::default(),
        v: crate::trust::TRUST_VERSION,
    };
    let store = usnm_store::local::LocalStore::new(path("store"));
    for (id, says) in [(&identity, "record.json"), (&workunit, "invalid job id")] {
        let refused = crate::trust::collect(
            &path("journal"),
            &results,
            id,
            &trust,
            Some(7),
            &store,
            &store,
        )
        .await
        .unwrap_err();
        let refused = format!("{refused:#}");
        assert!(refused.contains(says), "{id}: {refused}");
        assert!(!path("store").exists() && !path("journal/jobs").exists());
    }
    let result = slot.file(RESULT_FILE);
    use usnm_ocr_contract::boinc;
    assert!(serde_json::from_slice::<boinc::ResultManifest>(&result).is_err());
    assert!(serde_json::from_slice::<boinc::bundle::Results>(&result).is_err());
    assert!(serde_json::from_slice::<trial::Result>(&result).is_err());
}

/// A real JPEG of a dark bar on paper that gets darker to the right.
fn jpeg() -> Vec<u8> {
    let page = image::GrayImage::from_fn(90, 70, |x, y| {
        let bar = (20..26).contains(&x) && (10..50).contains(&y);
        image::Luma([if bar { 40 } else { 220 - x as u8 }])
    });
    let mut file = std::io::Cursor::new(vec![]);
    page.write_to(&mut file, image::ImageFormat::Jpeg).unwrap();
    file.into_inner()
}

/// Two pages, each read plainly, from two forms and from the second form in another way. The text
/// of a reading is the sum of what the engine was given, which is also kept beside the log.
fn prepared_slot() -> Slot {
    let variant = |name, preparation, psm| {
        let settings = Settings {
            preparation,
            psm,
            ..Settings::production()
        };
        Variant::new(name, settings).unwrap()
    };
    let variants = vec![
        Variant::new(PRODUCTION, Settings::production()).unwrap(),
        variant("flat80", Preparation::Flat80, 3),
        variant("wolf", Preparation::Wolf, 3),
        variant("wolf_psm4", Preparation::Wolf, 4),
    ];
    let readings = variants
        .iter()
        .map(|v| match v.name.as_str() {
            PRODUCTION => reading("eng", "eng", PRODUCTION),
            name => reading(name, "eng", name),
        })
        .collect();
    let arms = r#"*) cksum < "$1" > "$2.txt"; cp "$1" "$bin/seen$(($(wc -l < "$bin/log")))" ;;"#;
    let mut slot = Slot::with(arms, 2, &[], variants, readings);
    slot.send(0, &jpeg());
    slot
}

#[tokio::test]
async fn a_form_is_read_in_place_of_the_scan_and_its_sum_returned() {
    let mut slot = prepared_slot();
    // The engine reads this one, and our decoder does not.
    slot.send(1, b"\xff\xd8\xff\xd9");
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(
        summary(&result),
        [ALL_READ, "read: ok undecoded undecoded undecoded"]
    );
    let seen = |n: usize| std::fs::read(slot.bin.path().join(format!("seen{n}"))).unwrap();
    assert_eq!(seen(1), jpeg());

    let grey = crate::lines::decode_gray(&jpeg()).unwrap();
    let grey = Grey {
        width: 90,
        height: 70,
        pixels: grey.as_raw(),
    };
    let readings = &result.pages[0].readings;
    assert_eq!(readings[0].preparation, None);
    for (r, form) in [
        (1, Preparation::Flat80),
        (2, Preparation::Wolf),
        (3, Preparation::Wolf),
    ] {
        let pixels = prepare::prepare(grey, form).unwrap();
        assert_eq!(seen(r + 1), [b"P5\n90 70\n255\n", &pixels[..]].concat());
        let sum = Prepared::sum(90, 70, &pixels);
        assert_eq!(readings[r].preparation.as_ref().unwrap().sha256, sum);
    }
    // Made once for both.
    assert_eq!(readings[2].preparation, readings[3].preparation);

    let texts = slot.file(TEXTS_FILE);
    let text = |r: usize| match &readings[r].outcome {
        Outcome::Ok { text, .. } => text.of(&texts).unwrap().to_vec(),
        other => panic!("{other:?}"),
    };
    assert_ne!(text(0), text(1));
    assert_ne!(text(1), text(2));
    assert_eq!(text(2), text(3));

    let measures = result.pages[0].measures.as_ref().unwrap();
    assert!(measures.paper > 100.0 && measures.ink_share > 0.0);
    assert_eq!(result.pages[1].measures, None);
    assert!(result.pages[1].readings[1].preparation.is_none());
}

#[tokio::test]
async fn pages_are_measured_only_when_the_job_asks() {
    let mut slot = prepared_slot();
    slot.job.measure_pages = false;
    slot.run().await.unwrap();
    let result = slot.result();
    assert!(result.pages.iter().all(|p| p.measures.is_none()));
    assert_eq!(result.pages[0].state, PageState::Read);
}

#[tokio::test]
async fn a_unit_stopped_while_it_reads_forms_returns_the_same_bytes() {
    let whole = prepared_slot();
    whole.run().await.unwrap();
    let stopped = prepared_slot();
    // At each of the four readings of the first page. A start that was stopped counts too.
    for nth in [1, 3, 5, 7] {
        stopped.stop_at(nth).await;
    }
    stopped.run().await.unwrap();
    assert_eq!(stopped.returned(), whole.returned());
}

/// Too little memory to measure or to prepare a page is the computer's matter.
#[tokio::test]
async fn work_that_was_killed_too_often_is_left_out() {
    let slot = prepared_slot();
    // As the worker leaves it when it was killed whole that many times.
    std::fs::write(
        slot.work().join(KILLS_FILE),
        r#"{"pages":{"m0":3,"p0_wolf":3}}"#,
    )
    .unwrap();
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result)[0], "read: ok ok killed ok");
    assert_eq!(result.pages[0].measures, None);
    assert!(result.pages[0].readings[2].preparation.is_none());
    assert!(result.pages[0].readings[3].preparation.is_some());
}

#[test]
fn a_page_that_could_not_be_prepared_is_not_the_models_fault() {
    for (error, reason) in [
        (Unprepared::Undecoded("cut".into()), Reason::Undecoded),
        (Unprepared::NoRoom, Reason::Memory),
        (Unprepared::NoTime, Reason::Deadline),
    ] {
        let error = anyhow::Error::new(error);
        let found = computers_fault(&error, &Measured::default());
        assert_eq!(found, Some(reason));
    }
}

#[tokio::test]
async fn a_scan_damaged_after_it_was_measured_keeps_no_measures() {
    let slot = prepared_slot();
    slot.stop_at(1).await;
    assert!(slot.checkpoint().pages[0].measures.is_some());
    let mut scans = slot.file(SCANS_FILE);
    scans[40] ^= 1;
    std::fs::write(slot.work().join(SCANS_FILE), scans).unwrap();
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result), ["bad_scan: ", ALL_READ]);
    assert_eq!(result.pages[0].measures, None);
}

/// A checkpoint in a slot of its own.
fn saved_in(dir: &tempfile::TempDir) -> Checkpoint {
    let checkpoint = Checkpoint::new(&prepared_slot().job, "");
    checkpoint.save(dir.path()).unwrap();
    checkpoint
}

#[tokio::test(start_paused = true)]
async fn a_pause_adds_little_to_the_time_of_a_preparation() {
    let dir = tempfile::tempdir().unwrap();
    let mut checkpoint = saved_in(&dir);
    checkpoint.seconds = 100.0;
    let second = Duration::from_secs(1);
    let work = async {
        tokio::time::sleep(3 * second).await;
        tokio::time::advance(27 * 60 * second).await;
        tokio::time::sleep(3 * second).await;
    };
    let mut spent = Spent::new(&mut checkpoint, dir.path());
    let ((), ran) = timed(work, clock() + HOUR, &mut spent).await.unwrap();
    assert!((6 * second..12 * second).contains(&ran), "{ran:?}");
    assert_eq!(checkpoint.seconds, 100.0 + ran.as_secs_f64());
}

fn slow(page: Grey, preparation: Preparation) -> Option<Vec<u8>> {
    std::thread::sleep(Duration::from_secs(3));
    prepare::prepare(page, preparation)
}

fn slow_and_useless(_: Grey, _: Preparation) -> Option<Vec<u8>> {
    std::thread::sleep(Duration::from_secs(1));
    None
}

#[tokio::test]
async fn a_preparation_is_given_up_at_the_deadline() {
    let mut slot = prepared_slot();
    slot.prepare = |page, preparation| {
        std::thread::sleep(Duration::from_secs(60));
        prepare::prepare(page, preparation)
    };
    // Under way already, so only the margin of a reading counts.
    slot.stop_at(1).await;
    slot.due_in(f64::from(slot.job.reading_margin_secs) + 6.0);
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(
        summary(&result),
        ["read: ok deadline deadline deadline", "deadline: "]
    );
    // Nothing but the control was started, and it twice.
    assert_eq!(slot.log().len(), 2);
    assert!(result.engine_seconds > 1.0);
    assert!(result.engine_seconds < 20.0);
}

#[tokio::test]
async fn the_time_of_a_preparation_is_saved_while_it_runs_and_when_it_fails() {
    let mut slot = prepared_slot();
    slot.prepare = slow;
    let preparing = async {
        while slot.log().is_empty()
            || slot.checkpoint().now.map(|n| (n.page, n.reading)) != Some((0, 1))
        {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let before = slot.checkpoint().seconds;
        tokio::time::sleep(Duration::from_secs(1)).await;
        (before, slot.checkpoint().seconds, slot.log().len())
    };
    let (before, after, starts) = tokio::select! {
        ended = slot.run() => panic!("the forms were made too soon: {ended:?}"),
        seen = preparing => seen,
    };
    assert_eq!(starts, 1);
    assert!(after > before + 0.3, "{before} {after}");

    // A form that can't be made ends the unit. Its time is kept.
    let mut slot = prepared_slot();
    slot.prepare = slow_and_useless;
    let error = slot.run().await.unwrap_err();
    assert!(format!("{error:#}").contains("no preparation"), "{error:#}");
    assert!(slot.checkpoint().seconds >= 1.0);
}

#[tokio::test]
async fn a_page_stopped_while_it_is_measured_is_under_way() {
    let mut slot = prepared_slot();
    slot.measure = |page| {
        std::thread::sleep(Duration::from_secs(2));
        prepare::measure(page)
    };
    let measuring = async {
        while !slot.work().join(CHECKPOINT_FILE).exists() || slot.checkpoint().now.is_none() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    };
    tokio::select! {
        ended = slot.run() => panic!("the page was measured too soon: {ended:?}"),
        () = measuring => {}
    }
    assert!(slot.log().is_empty());
    assert!(!slot.checkpoint().pages[0].measured);

    // Too late and too much time used for a new page, but not for the next reading.
    slot.change(|c| c.seconds = f64::from(slot.job.budget_secs));
    slot.due_in(11.0 * HOUR);
    slot.run().await.unwrap();
    let result = slot.result();
    assert_eq!(summary(&result), [ALL_READ, "deadline: "]);
    assert!(result.pages[0].measures.is_some());
}
