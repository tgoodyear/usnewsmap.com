//! A bundle unit inside BOINC's job container. No network. The engine is set up once; the pages
//! are read in order, and after each one its outputs and `ocr_checkpoint.json` are saved and
//! `fraction_done` is written, so a restarted task resumes at the next page. A page that fails
//! is returned as an error, and the rest still run.
use crate::memgate::{Memory, ASSEMBLY, SETUP};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use usnm_ocr_contract::boinc::{
    bundle::{
        Bundle, Outcome, PageResult, Results, Slice, CHECKPOINT_FILE, JOB_FILE, LAYOUTS_FILE,
        MAX_ERROR, MAX_JSON, MAX_LAYOUTS, MAX_TEXTS, PAGES_FILE, RESULTS_FILE, TEXTS_FILE, VERSION,
    },
    sha256, Job, MAX_ALTO, MAX_TEXT,
};
use usnm_ocr_worker::engine::{Engine, EngineFailure};

const FRACTION_FILE: &str = "fraction_done";
/// Finished pages' outputs, until the unit is assembled.
const DONE_DIR: &str = "ocr_done";
const OUTPUTS: [&str; 4] = [RESULTS_FILE, TEXTS_FILE, LAYOUTS_FILE, FRACTION_FILE];

/// Writes `fraction_done` readable by the BOINC wrapper (0644) from the moment it appears: the
/// container's user need not be the host's BOINC user.
fn progress(work: &Path, fraction: &str) -> anyhow::Result<()> {
    #[cfg(unix)]
    let mode = {
        use std::os::unix::fs::PermissionsExt;
        Some(std::fs::Permissions::from_mode(0o644))
    };
    #[cfg(not(unix))]
    let mode = None;
    crate::atomic_with_permissions(&work.join(FRACTION_FILE), fraction.as_bytes(), mode)
}

pub fn load(work: &Path) -> anyhow::Result<Bundle> {
    let bundle: Bundle = serde_json::from_slice(&read(&work.join(JOB_FILE), MAX_JSON)?)?;
    bundle.validate()?;
    Ok(bundle)
}

pub async fn run(work: &Path) -> anyhow::Result<()> {
    let bundle = load(work)?;
    // Before the engine and the pages are loaded; a deferral writes nothing else, so a restart
    // resumes from the checkpoint (#1934).
    let memory = Memory::system(work, bundle.pages[0].job.engine.kind);
    if !memory.gate()? {
        return Ok(());
    }
    let engine = crate::worker::tesseract(&bundle.pages[0].job.engine);
    let Some(engine) = memory.read(SETUP, engine).await? else {
        return Ok(());
    };
    let engine = engine?;
    let check = |job: &Job| -> anyhow::Result<()> {
        crate::worker::check_models(&job.engine)?;
        crate::worker::check_route(&engine, job)
    };
    run_in(work, &bundle, &engine, &check, &memory).await
}

/// The pages done so far.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Checkpoint {
    v: u32,
    bundle_id: String,
    pages: Vec<PageResult>,
    texts: u64,
    layouts: u64,
}

fn done(work: &Path, index: usize, ext: &str) -> PathBuf {
    work.join(DONE_DIR).join(format!("{index}.{ext}"))
}

impl Checkpoint {
    fn new(bundle: &Bundle) -> Self {
        Self {
            v: VERSION,
            bundle_id: bundle.id.clone(),
            pages: vec![],
            texts: 0,
            layouts: 0,
        }
    }
    /// The saved checkpoint, if it belongs to this bundle and every finished page's outputs
    /// are still there with the bytes it recorded; otherwise none, and the unit starts over.
    fn load_valid(work: &Path, bundle: &Bundle) -> Option<Self> {
        let cp: Self =
            serde_json::from_slice(&read(&work.join(CHECKPOINT_FILE), MAX_JSON).ok()?).ok()?;
        if cp.v != VERSION || cp.bundle_id != bundle.id || cp.pages.len() > bundle.pages.len() {
            return None;
        }
        let (mut texts, mut layouts) = (0u64, 0u64);
        for (index, (entry, page)) in cp.pages.iter().zip(&bundle.pages).enumerate() {
            if entry.job_id != page.job.id {
                return None;
            }
            if entry.outcome != Outcome::Ok {
                continue;
            }
            let (result, text, alto) = (entry.result.as_ref()?, entry.text?, entry.alto?);
            let t = read(&done(work, index, "txt"), MAX_TEXT).ok()?;
            let a = read(&done(work, index, "xml"), MAX_ALTO).ok()?;
            if text
                != (Slice {
                    offset: texts,
                    bytes: t.len() as u64,
                })
                || alto
                    != (Slice {
                        offset: layouts,
                        bytes: a.len() as u64,
                    })
                || sha256(&t) != result.text_sha256
                || sha256(&a) != result.alto_sha256
            {
                return None;
            }
            texts += text.bytes;
            layouts += alto.bytes;
        }
        (texts == cp.texts && layouts == cp.layouts).then_some(cp)
    }
    fn save(&self, work: &Path) -> anyhow::Result<()> {
        atomic(&work.join(CHECKPOINT_FILE), &serde_json::to_vec(self)?)
    }
}

/// A page's failure. When the engine caused it, the text ends with the same
/// `usnm_engine_failure` line a unit's stderr does, so the class survives with the page: the
/// text is cut before it. The engine's stderr is in the text already and not in the line.
fn failed(job: &Job, error: &anyhow::Error) -> PageResult {
    let line = EngineFailure::from_error(error)
        .map(|failure| {
            let failure = EngineFailure {
                stderr_tail: None,
                ..failure
            };
            format!(" {}", failure.line())
        })
        .unwrap_or_default();
    let mut why = format!("{error:#}");
    let mut end = why.len().min(MAX_ERROR.saturating_sub(line.len()));
    while !why.is_char_boundary(end) {
        end -= 1;
    }
    why.truncate(end);
    why.push_str(&line);
    PageResult {
        job_id: job.id.clone(),
        outcome: Outcome::Error,
        error: Some(why),
        result: None,
        text: None,
        alto: None,
    }
}

/// [`run`] with the engine and the per-page model and route check given, for tests: on a system
/// whose memory can't be read, so nothing is deferred.
#[cfg(test)]
pub(crate) async fn run_with(
    work: &Path,
    bundle: &Bundle,
    engine: &dyn Engine,
    check: &(dyn Fn(&Job) -> anyhow::Result<()> + Sync),
) -> anyhow::Result<()> {
    let memory = Memory::unreadable(work);
    run_in(work, bundle, engine, check, &memory).await
}

/// Reads the bundle's pages. Returns early, with the finished pages checkpointed and no
/// outputs, when memory is short before a page or the engine was killed for it: the client
/// then restarts the task later, at that page (#2732).
async fn run_in(
    work: &Path,
    bundle: &Bundle,
    engine: &dyn Engine,
    check: &(dyn Fn(&Job) -> anyhow::Result<()> + Sync),
    memory: &Memory,
) -> anyhow::Result<()> {
    for name in OUTPUTS {
        let p = work.join(name);
        if p.exists() {
            std::fs::remove_file(p)?;
        }
    }
    ensure!(
        crate::open_regular(&work.join(PAGES_FILE))?
            .metadata()?
            .len()
            == bundle.bytes(),
        "input pages size differs from the bundle"
    );
    let mut cp = match Checkpoint::load_valid(work, bundle) {
        Some(cp) => {
            eprintln!(
                "resumed from checkpoint: {} of {} pages already done",
                cp.pages.len(),
                bundle.pages.len()
            );
            cp
        }
        None => {
            let d = work.join(DONE_DIR);
            if d.exists() {
                std::fs::remove_dir_all(&d)?;
            }
            Checkpoint::new(bundle)
        }
    };
    let total = bundle.pages.len();
    let first = cp.pages.len();
    for index in first..total {
        // `run` checked before the first one.
        if index > first && !memory.gate_next()? {
            return Ok(());
        }
        let job = &bundle.pages[index].job;
        let read_page = async {
            let scan = scan_of(work, bundle, index)?;
            crate::worker::check_complete(&scan)?;
            check(job)?;
            let scratch = tempfile::tempdir()?;
            let image = scratch.path().join("page");
            std::fs::write(&image, &scan)?;
            drop(scan);
            crate::worker::ocr_page(engine, job, &image).await
        };
        let Some(read) = memory.read(&job.id, read_page).await? else {
            return Ok(());
        };
        let entry = match read {
            Ok((result, text, alto)) => {
                let (t, a) = (text.len() as u64, alto.len() as u64);
                if cp.texts + t > MAX_TEXTS as u64 || cp.layouts + a > MAX_LAYOUTS as u64 {
                    failed(job, &anyhow::anyhow!("bundle output limit reached"))
                } else {
                    atomic(&done(work, index, "txt"), text.as_bytes())?;
                    atomic(&done(work, index, "xml"), &alto)?;
                    let entry = PageResult {
                        job_id: job.id.clone(),
                        outcome: Outcome::Ok,
                        error: None,
                        result: Some(result),
                        text: Some(Slice {
                            offset: cp.texts,
                            bytes: t,
                        }),
                        alto: Some(Slice {
                            offset: cp.layouts,
                            bytes: a,
                        }),
                    };
                    cp.texts += t;
                    cp.layouts += a;
                    entry
                }
            }
            Err(e) => failed(job, &e),
        };
        if entry.outcome == Outcome::Error {
            eprintln!(
                "page {} failed: {}",
                job.id,
                entry.error.as_deref().unwrap_or("")
            );
        }
        cp.pages.push(entry);
        cp.save(work)?;
        let fraction = cp.pages.len() as f64 / total as f64;
        progress(work, &format!("{fraction:.6}\n"))?;
    }
    let assembled = async { assemble(work, bundle, cp) };
    let Some(assembled) = memory.read(ASSEMBLY, assembled).await? else {
        return Ok(());
    };
    assembled?;
    let _ = std::fs::remove_file(work.join(CHECKPOINT_FILE));
    let _ = std::fs::remove_dir_all(work.join(DONE_DIR));
    Ok(())
}

/// Page `index`'s scan, checked against its job. Only this page's: a bundle's scans together
/// are up to 512 MiB, which a VM short of memory needs for its engines.
fn scan_of(work: &Path, bundle: &Bundle, index: usize) -> anyhow::Result<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};
    let page = &bundle.pages[index];
    let mut file = crate::open_regular(&work.join(PAGES_FILE))?;
    file.seek(SeekFrom::Start(page.offset))?;
    let mut scan = vec![0; usize::try_from(page.job.scan.bytes)?];
    file.read_exact(&mut scan).context("reading the scan")?;
    ensure!(
        sha256(&scan) == page.job.scan.sha256,
        "input scan checksum mismatch"
    );
    Ok(scan)
}

/// Writes the unit's outputs from the finished pages, in order. The checkpoint stays, so a
/// container killed here only does this again.
fn assemble(work: &Path, bundle: &Bundle, cp: Checkpoint) -> anyhow::Result<()> {
    let (mut texts, mut layouts) = (Vec::new(), Vec::new());
    for (index, entry) in cp.pages.iter().enumerate() {
        if entry.outcome == Outcome::Ok {
            texts.extend(read(&done(work, index, "txt"), MAX_TEXT)?);
            layouts.extend(read(&done(work, index, "xml"), MAX_ALTO)?);
        }
    }
    ensure!(
        texts.len() as u64 == cp.texts && layouts.len() as u64 == cp.layouts,
        "finished page outputs changed"
    );
    let results = Results {
        v: VERSION,
        bundle_id: bundle.id.clone(),
        pages: cp.pages,
    };
    atomic(&work.join(TEXTS_FILE), &texts)?;
    atomic(&work.join(LAYOUTS_FILE), &layouts)?;
    atomic(
        &work.join(RESULTS_FILE),
        &serde_json::to_vec_pretty(&results).context("results.json")?,
    )?;
    progress(work, "1.0\n")?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        for name in OUTPUTS {
            std::fs::set_permissions(work.join(name), std::fs::Permissions::from_mode(0o644))?;
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use usnm_ocr_contract::boinc::{self, bundle::PageOutput, Job};
    use usnm_ocr_worker::engine::{EngineError, EngineOutput};

    /// A job for page `n` with scan bytes `scan(n)`.
    pub(crate) fn scan(n: u8) -> Vec<u8> {
        vec![n; 100 + n as usize]
    }
    pub(crate) fn job(n: u8) -> Job {
        let mut job: Job = serde_json::from_value(serde_json::json!({
            "v": 1, "id": "",
            "message": {"v": 1, "page": format!("sn00000001/1900-01-01/ed-1/seq-{n}"),
                "batch": "test_batch", "language": "eng", "reason": "bulk",
                "queued_at": "2026-10-24T12:00:00Z"},
            "batch_version": 1,
            "scan": {"url": "https://tile.loc.gov/x.jp2", "iiif_base": "https://tile.loc.gov/x",
                "sha256": boinc::sha256(&scan(n)), "bytes": scan(n).len(), "md5": null},
            "engine": {"image": format!("sha256:{}", "a".repeat(64)), "version": "5.5.0",
                "profile": "eng", "models": "sha256:0123456789ab", "psm": 3, "dpi": 300,
                "timeout_secs": 600}
        }))
        .unwrap();
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        job
    }

    pub(crate) fn alto(text: &str) -> Vec<u8> {
        crate::quality::alto_xml(1000, 1000, &[vec![vec![(10, 10, 200, 40, text, 0.9)]]])
            .into_bytes()
    }

    /// Reads the page's first byte back as its text; a page whose byte is in `fail` fails.
    #[derive(Debug, Default)]
    pub(crate) struct Fake {
        pub fail: Vec<u8>,
        /// Pages whose engine is killed (SIGKILL).
        #[cfg(unix)]
        pub killed: Vec<u8>,
        /// A directory made at each call, where an output should go.
        pub blocks: Option<PathBuf>,
        /// Pages that run past the engine's time limit, with the worker's own message.
        pub slow: Vec<u8>,
        pub calls: AtomicUsize,
    }
    #[async_trait::async_trait]
    impl Engine for Fake {
        fn source(&self) -> &str {
            "fake"
        }
        fn can_read(&self, _: &str) -> bool {
            true
        }
        async fn ocr(&self, image: &Path, _: &str, _: &Path) -> Result<EngineOutput, EngineError> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let n = std::fs::read(image).map_err(anyhow::Error::from)?[0];
            if self.slow.contains(&n) {
                return Err(anyhow::anyhow!("tesseract took over 1800s").into());
            }
            #[cfg(unix)]
            if self.killed.contains(&n) {
                return Err(crate::memgate::tests::sigkilled().into());
            }
            if let Some(dir) = &self.blocks {
                std::fs::create_dir_all(dir).map_err(anyhow::Error::from)?;
            }
            if self.fail.contains(&n) {
                return Err(anyhow::anyhow!("tesseract exited 1 on page {n}").into());
            }
            let text = format!("page{n}");
            Ok(EngineOutput {
                alto: alto(&text),
                text,
                page: None,
                layout_from: "ALTO",
                engine: "tesseract/5.5.0".into(),
                read: usnm_ocr_worker::engine::ReadInfo::local("fake"),
            })
        }
    }

    /// A bundle of pages `ns` staged in `work` as the BOINC client would.
    pub(crate) fn stage(work: &Path, ns: &[u8]) -> Bundle {
        let bundle = Bundle::new(ns.iter().map(|n| job(*n)).collect()).unwrap();
        let pages: Vec<u8> = ns.iter().flat_map(|n| scan(*n)).collect();
        std::fs::write(work.join(PAGES_FILE), pages).unwrap();
        std::fs::write(work.join(JOB_FILE), serde_json::to_vec(&bundle).unwrap()).unwrap();
        bundle
    }

    pub(crate) fn outputs(work: &Path) -> (Results, Vec<u8>, Vec<u8>) {
        (
            serde_json::from_slice(&std::fs::read(work.join(RESULTS_FILE)).unwrap()).unwrap(),
            std::fs::read(work.join(TEXTS_FILE)).unwrap(),
            std::fs::read(work.join(LAYOUTS_FILE)).unwrap(),
        )
    }

    fn ok(_: &Job) -> anyhow::Result<()> {
        Ok(())
    }

    #[tokio::test]
    async fn every_page_gets_its_own_result_and_a_failed_page_fails_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let engine = Fake {
            fail: vec![2],
            ..Default::default()
        };
        run_with(tmp.path(), &bundle, &engine, &ok).await.unwrap();
        let (results, texts, layouts) = outputs(tmp.path());
        assert_eq!(results.pages.len(), 3);
        assert_eq!(texts, b"page1page3");
        let out = |i: usize| results.page(&bundle, &bundle.pages[i].job, &texts, &layouts);
        let PageOutput::Ok { text, alto: a, .. } = out(0).unwrap() else {
            panic!("page 1 should be ok")
        };
        assert_eq!((text, a), (b"page1".to_vec(), alto("page1")));
        assert!(
            matches!(out(1).unwrap(), PageOutput::Failed(e) if e.contains("tesseract exited 1"))
        );
        assert!(matches!(out(2).unwrap(), PageOutput::Ok { .. }));
        assert_eq!(
            std::fs::read(tmp.path().join(FRACTION_FILE)).unwrap(),
            b"1.0\n"
        );
        assert!(!tmp.path().join(CHECKPOINT_FILE).exists());
        assert!(!tmp.path().join(DONE_DIR).exists());
    }

    #[tokio::test]
    async fn a_jp2_cut_short_at_loc_fails_unread_and_the_rest_still_run() {
        // A 'jp2c' box that declares 256 bytes and holds 4 (#1457).
        const CUT: &[u8] = b"\x00\x00\x00\x0cjP  \r\n\x87\n\x00\x00\x01\x00jp2c\xff\x4f\xff\x51";
        let tmp = tempfile::tempdir().unwrap();
        let mut cut = job(2);
        cut.scan.sha256 = boinc::sha256(CUT);
        cut.scan.bytes = CUT.len() as u64;
        cut.id = cut.identity().unwrap();
        let bundle = Bundle::new(vec![job(1), cut, job(3)]).unwrap();
        let pages: Vec<u8> = [scan(1), CUT.to_vec(), scan(3)].concat();
        std::fs::write(tmp.path().join(PAGES_FILE), pages).unwrap();
        let engine = Fake::default();
        run_with(tmp.path(), &bundle, &engine, &ok).await.unwrap();
        assert_eq!(engine.calls.load(Ordering::SeqCst), 2);
        let (results, texts, layouts) = outputs(tmp.path());
        assert_eq!(texts, b"page1page3");
        let out = |i: usize| results.page(&bundle, &bundle.pages[i].job, &texts, &layouts);
        assert!(matches!(
            out(1).unwrap(),
            PageOutput::Failed(e) if e == "source_truncated: LoC's JP2 is cut short: \
                the 'jp2c' box declares 244 bytes past the end of the file"
        ));
        assert!(matches!(out(2).unwrap(), PageOutput::Ok { .. }));
    }

    /// The checkpoint a task stopped after `pages` pages leaves, from a full run's results.
    fn stopped_after(work: &Path, bundle: &Bundle, results: &Results, pages: usize) -> Checkpoint {
        let mut cp = Checkpoint::new(bundle);
        for (i, page) in results.pages.iter().take(pages).enumerate() {
            let t = format!("page{}", i + 1);
            atomic(&done(work, i, "txt"), t.as_bytes()).unwrap();
            atomic(&done(work, i, "xml"), &alto(&t)).unwrap();
            cp.texts += t.len() as u64;
            cp.layouts += alto(&t).len() as u64;
            cp.pages.push(page.clone());
        }
        cp.save(work).unwrap();
        cp
    }

    #[cfg(unix)]
    #[test]
    fn progress_is_readable_by_the_wrapper_from_the_first_page() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        progress(tmp.path(), "0.5\n").unwrap();
        let mode = std::fs::metadata(tmp.path().join(FRACTION_FILE))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o644);
    }

    #[tokio::test]
    async fn a_restarted_task_resumes_at_the_next_page() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        run_with(tmp.path(), &bundle, &Fake::default(), &ok)
            .await
            .unwrap();
        let (full, _, _) = outputs(tmp.path());
        stopped_after(tmp.path(), &bundle, &full, 2);
        let again = Fake::default();
        run_with(tmp.path(), &bundle, &again, &ok).await.unwrap();
        // Only the third page is read again, and the result is the same.
        assert_eq!(again.calls.load(Ordering::SeqCst), 1);
        let (resumed, texts, _) = outputs(tmp.path());
        assert_eq!(texts, b"page1page2page3");
        assert_eq!(resumed.pages[..2], full.pages[..2]);
        // A checkpoint whose saved outputs changed is ignored: the unit starts over.
        stopped_after(tmp.path(), &bundle, &full, 1);
        atomic(&done(tmp.path(), 0, "txt"), b"PAGE1").unwrap();
        let fresh = Fake::default();
        run_with(tmp.path(), &bundle, &fresh, &ok).await.unwrap();
        assert_eq!(fresh.calls.load(Ordering::SeqCst), 3);
        // Another bundle's checkpoint is ignored too.
        let other = Bundle::new(vec![job(1), job(2), job(4)]).unwrap();
        let mut cp = stopped_after(tmp.path(), &bundle, &full, 2);
        cp.bundle_id = other.id;
        cp.save(tmp.path()).unwrap();
        let fresh = Fake::default();
        run_with(tmp.path(), &bundle, &fresh, &ok).await.unwrap();
        assert_eq!(fresh.calls.load(Ordering::SeqCst), 3);
    }

    /// #2732: the VM's kernel kills the engine on page 2. The page isn't recorded as failed;
    /// the client restarts the task, which reads on from page 2 and returns every page.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_page_killed_for_memory_is_read_again_after_a_restart() {
        use crate::memgate::{MAX_PAGE_KILLS, TEMPORARY_EXIT_FILE};
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let memory = Memory::unreadable(tmp.path());
        let short = Fake {
            killed: vec![2],
            ..Default::default()
        };
        let exit = tmp.path().join(TEMPORARY_EXIT_FILE);
        run_in(tmp.path(), &bundle, &short, &ok, &memory)
            .await
            .unwrap();
        assert!(exit.exists());
        assert!(!tmp.path().join(RESULTS_FILE).exists());
        std::fs::remove_file(&exit).unwrap(); // as the client does when it restarts the task
        let enough = Fake::default();
        run_in(tmp.path(), &bundle, &enough, &ok, &memory)
            .await
            .unwrap();
        assert_eq!(enough.calls.load(Ordering::SeqCst), 2);
        assert!(!exit.exists());
        let (results, texts, _) = outputs(tmp.path());
        assert_eq!(texts, b"page1page2page3");
        assert!(results.pages.iter().all(|p| p.outcome == Outcome::Ok));

        // A page that is killed every time fails alone in the end.
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let memory = Memory::unreadable(tmp.path());
        let exit = tmp.path().join(TEMPORARY_EXIT_FILE);
        for run in 1..=MAX_PAGE_KILLS {
            run_in(tmp.path(), &bundle, &short, &ok, &memory)
                .await
                .unwrap();
            assert_eq!(exit.exists(), run < MAX_PAGE_KILLS, "run {run}");
            let _ = std::fs::remove_file(&exit);
        }
        let (results, texts, _) = outputs(tmp.path());
        assert_eq!(texts, b"page1page3");
        assert_eq!(results.pages[1].outcome, Outcome::Error);
    }

    /// Memory that runs short between two pages stops the unit there, with page 1 kept.
    #[tokio::test]
    async fn a_bundle_checks_memory_again_before_each_page() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let figures = tempfile::tempdir().unwrap();
        let memory = crate::memgate::tests::vm_with(tmp.path(), figures.path(), 200);
        let engine = Fake::default();
        run_in(tmp.path(), &bundle, &engine, &ok, &memory)
            .await
            .unwrap();
        assert_eq!(engine.calls.load(Ordering::SeqCst), 1);
        assert!(tmp
            .path()
            .join(crate::memgate::TEMPORARY_EXIT_FILE)
            .exists());
        assert_eq!(
            Checkpoint::load_valid(tmp.path(), &bundle)
                .unwrap()
                .pages
                .len(),
            1
        );
        assert!(!tmp.path().join(RESULTS_FILE).exists());
    }

    #[test]
    fn each_scan_is_read_from_its_own_place_and_checked() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let path = tmp.path().join(PAGES_FILE);
        let mut pages = std::fs::read(&path).unwrap();
        let at = bundle.pages[1].offset as usize;
        let end = at + bundle.pages[1].job.scan.bytes as usize;
        assert_eq!(scan_of(tmp.path(), &bundle, 1).unwrap(), pages[at..end]);
        pages[at] ^= 1;
        std::fs::write(&path, pages).unwrap();
        assert!(scan_of(tmp.path(), &bundle, 1).is_err());
        assert!(scan_of(tmp.path(), &bundle, 2).is_ok());
        #[cfg(unix)]
        {
            let moved = tmp.path().join("moved");
            std::fs::rename(&path, &moved).unwrap();
            std::os::unix::fs::symlink(&moved, &path).unwrap();
            assert!(scan_of(tmp.path(), &bundle, 2).is_err());
        }
    }

    /// A container killed while the outputs are written does only that again.
    #[tokio::test]
    async fn assembly_asks_for_a_retry_and_starts_from_the_finished_pages() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2]);
        let memory = Memory::unreadable(tmp.path());
        // Outputs can't be written over a directory, so the first run stops in the assembly.
        let engine = Fake {
            blocks: Some(tmp.path().join(TEXTS_FILE)),
            ..Default::default()
        };
        run_in(tmp.path(), &bundle, &engine, &ok, &memory)
            .await
            .unwrap_err();
        assert_eq!(engine.calls.load(Ordering::SeqCst), 2);
        assert!(tmp.path().join(CHECKPOINT_FILE).exists());
        std::fs::remove_dir(tmp.path().join(TEXTS_FILE)).unwrap();
        let again = Fake::default();
        run_in(tmp.path(), &bundle, &again, &ok, &memory)
            .await
            .unwrap();
        assert_eq!(again.calls.load(Ordering::SeqCst), 0);
        assert_eq!(outputs(tmp.path()).1, b"page1page2");
        assert!(!tmp.path().join(CHECKPOINT_FILE).exists());
    }

    /// What the container itself holds is no reason to wait: only the VM's memory is checked
    /// between pages.
    #[tokio::test]
    async fn the_containers_own_use_does_not_postpone_the_next_page() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2, 3]);
        let figures = tempfile::tempdir().unwrap();
        let memory = crate::memgate::tests::vm_with(tmp.path(), figures.path(), 4000);
        // 512 MiB of the container's 1536.
        std::fs::write(figures.path().join("v2/memory.current"), "536870912\n").unwrap();
        run_in(tmp.path(), &bundle, &Fake::default(), &ok, &memory)
            .await
            .unwrap();
        assert!(tmp.path().join(RESULTS_FILE).exists());
    }

    /// The class of a page's failure is in its result, also when the text is cut.
    #[test]
    fn a_failed_pages_error_ends_with_the_engines_failure() {
        let job = job(1);
        for text in ["no memory".to_owned(), "é".repeat(MAX_ERROR)] {
            let error = usnm_ocr_worker::engine::ReadFailed::error("failed", "engine_oom", text);
            let why = failed(&job, &error).error.unwrap();
            assert!(why.len() <= MAX_ERROR);
            assert_eq!(EngineFailure::last_in(&why).unwrap().class, "memory");
        }
        let other = failed(&job, &anyhow::anyhow!("input scan checksum mismatch"));
        assert_eq!(other.error.as_deref(), Some("input scan checksum mismatch"));
    }

    #[tokio::test]
    async fn a_wrong_scan_or_refused_model_fails_that_page_and_a_short_input_fails_the_task() {
        let tmp = tempfile::tempdir().unwrap();
        let bundle = stage(tmp.path(), &[1, 2]);
        let mut pages = std::fs::read(tmp.path().join(PAGES_FILE)).unwrap();
        pages[0] ^= 0xff;
        std::fs::write(tmp.path().join(PAGES_FILE), &pages).unwrap();
        let refuse_two = |job: &Job| -> anyhow::Result<()> {
            anyhow::ensure!(
                !job.message.page.ends_with("seq-2"),
                "installed model checksum mismatch"
            );
            Ok(())
        };
        run_with(tmp.path(), &bundle, &Fake::default(), &refuse_two)
            .await
            .unwrap();
        let (results, _, _) = outputs(tmp.path());
        assert!(results.pages[0]
            .error
            .as_deref()
            .unwrap()
            .contains("checksum"));
        assert!(results.pages[1].error.as_deref().unwrap().contains("model"));
        pages.pop();
        std::fs::write(tmp.path().join(PAGES_FILE), &pages).unwrap();
        assert!(run_with(tmp.path(), &bundle, &Fake::default(), &ok)
            .await
            .is_err());
    }
}
