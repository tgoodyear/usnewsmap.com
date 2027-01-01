//! The worker's side of a trial unit of several pages, inside BOINC's job container. No network
//! use.
//!
//! Each finished reading is written to the slot and then noted in a checkpoint, both by rename, so
//! a unit that was stopped goes on with the reading it was at. A page or reading that the computer
//! gave no time or memory for is returned as not read: only the engine or the model can fail one.
use super::prepare::{self, Grey};
use super::stage::unreadable;
use super::work::{self, engine_spec, failed, one_line, read_page, Bench, Call, Measured, SAMPLE};
use super::BUNDLE_FILE;
use crate::gold::work::{host_id, init_field, sha256_file};
use crate::lines::decode_gray;
use crate::memgate::{Room, ASSEMBLY, OWN_LIMIT, SETUP};
use crate::{atomic_in_slot, read, worker};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::{
    future::Future,
    io::Write as _,
    path::{Path, PathBuf},
    time::Duration,
};
use usnm_ocr_contract::{
    boinc::sha256,
    trial::{FailureClass, Model, Span, LAYOUTS_FILE, MAX_MODEL, RESULT_FILE, TEXTS_FILE},
    trial_bundle::{
        Job, Measures, Outcome, Packed, Page, PageResult, PageState, Preparation, Prepared,
        Reading, Reason, Result as BundleResult, Settings, KIND, MAX_JSON, MAX_LAYOUTS, MAX_RESULT,
        MAX_TEXTS, SCANS_FILE, VERSION,
    },
};
use usnm_ocr_worker::engine::{page_clock::PageClock, EngineFailure, KilledForMemory};

const FRACTION_FILE: &str = "fraction_done";
const CHECKPOINT_FILE: &str = "tb_checkpoint.json";
const MAX_CHECKPOINT: usize = 4 << 20;
/// A reading that was cut off in this many starts isn't started again.
const MAX_STARTS: u32 = 3;
/// How much running time a stop during a reading can leave uncounted.
const SAVE_EVERY: Duration = Duration::from_millis(if cfg!(test) { 100 } else { 60_000 });
/// When the client gave no deadline: how long after the unit's first start it starts new work.
const NO_DEADLINE_SECS: f64 = 48.0 * 3600.0;

/// The reading that the engine is at. While its page is measured first, it has no starts yet.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct Now {
    page: usize,
    reading: usize,
    starts: u32,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
struct Entry {
    /// None until the page is finished.
    end: Option<PageState>,
    /// Whether the picture was measured, or that failed: it isn't tried again.
    measured: bool,
    measures: Option<Measures>,
    /// Each output lies in a file of its own, so it starts at 0 until the unit is put together.
    readings: Vec<Option<Reading>>,
}

/// What is finished. In the file, the sha256 of the JSON stands on a line before it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct Checkpoint {
    v: u32,
    job_sha256: String,
    /// In seconds since 1970.
    first_start: f64,
    /// The time used by the engine, and to measure and prepare pages.
    seconds: f64,
    now: Option<Now>,
    pages: Vec<Entry>,
}

impl Checkpoint {
    fn new(job: &Job, job_sha256: &str) -> Self {
        let page = Entry {
            end: None,
            measured: false,
            measures: None,
            readings: vec![None; job.readings.len()],
        };
        Self {
            v: VERSION,
            job_sha256: job_sha256.to_owned(),
            first_start: clock(),
            seconds: 0.0,
            now: None,
            pages: vec![page; job.pages.len()],
        }
    }

    fn save(&self, work: &Path) -> anyhow::Result<()> {
        let json = serde_json::to_string(self)?;
        let file = format!("{}\n{json}", sha256(json.as_bytes()));
        atomic_in_slot(&work.join(CHECKPOINT_FILE), file.as_bytes()).context("saving the progress")
    }

    /// What the last run saved. None when there is none, or it is damaged or another job's.
    fn load(work: &Path, job: &Job, job_sha256: &str) -> Option<Self> {
        let file = read(&work.join(CHECKPOINT_FILE), MAX_CHECKPOINT).ok()?;
        let (sum, json) = std::str::from_utf8(&file).ok()?.split_once('\n')?;
        let saved: Self = (sha256(json.as_bytes()) == sum)
            .then(|| serde_json::from_str(json).ok())
            .flatten()?;
        let whole = saved.v == VERSION
            && saved.job_sha256 == job_sha256
            && saved.pages.len() == job.pages.len()
            && saved
                .pages
                .iter()
                .all(|p| p.readings.len() == job.readings.len());
        whole.then_some(saved)
    }

    fn readings(&self) -> impl Iterator<Item = &Reading> {
        self.pages.iter().flat_map(|p| p.readings.iter().flatten())
    }

    /// The bytes of the texts and of the packed outputs so far.
    fn sizes(&self) -> (u64, u64) {
        self.readings().fold((0, 0), |(texts, layouts), r| {
            let (text, packed) = size(&r.outcome);
            (texts + text, layouts + packed)
        })
    }

    /// Whether an output was left out for the limit on them.
    fn full(&self) -> bool {
        let reason = Reason::OutputCap;
        self.pages.iter().any(|p| {
            p.end == Some(PageState::NotRead { reason })
                || p.readings
                    .iter()
                    .flatten()
                    .any(|r| r.outcome == Outcome::NotRead { reason })
        })
    }
}

fn size(outcome: &Outcome) -> (u64, u64) {
    let text = match outcome {
        Outcome::Ok { text, .. } => text.length,
        _ => 0,
    };
    (text, outcome.packed().map(|p| p.gzip.length).sum())
}

fn clock() -> f64 {
    chrono::Utc::now().timestamp_millis() as f64 / 1000.0
}

/// Keeps the time used in the checkpoint while work is under way.
struct Spent<'a> {
    checkpoint: &'a mut Checkpoint,
    work: &'a Path,
    /// The time of everything that ended before the work under way.
    before: f64,
    /// How long the work under way had run when that was last saved.
    saved: Duration,
}

impl<'a> Spent<'a> {
    fn new(checkpoint: &'a mut Checkpoint, work: &'a Path) -> Self {
        Self {
            before: checkpoint.seconds,
            checkpoint,
            work,
            saved: Duration::ZERO,
        }
    }

    /// The work under way has run this long so far.
    fn running(&mut self, running: Duration) -> anyhow::Result<()> {
        self.checkpoint.seconds = self.before + running.as_secs_f64();
        if running >= self.saved + SAVE_EVERY {
            self.saved = running;
            self.checkpoint.save(self.work)?;
        }
        Ok(())
    }

    /// The work under way ended after this long, well or not. Saved before other work starts.
    fn ended(&mut self, after: Duration) -> anyhow::Result<()> {
        self.before += after.as_secs_f64();
        self.saved = Duration::ZERO;
        self.checkpoint.seconds = self.before;
        self.checkpoint.save(self.work)
    }
}

/// What `work` makes, and how long it ran, where each pause of the computer adds at most a few
/// seconds. Given up at `last`, in seconds since 1970.
async fn timed<T>(
    work: impl Future<Output = T>,
    last: f64,
    spent: &mut Spent<'_>,
) -> anyhow::Result<(T, Duration)> {
    // Only for the running time. The deadline is by the system's clock, which also runs on while
    // the computer sleeps.
    let pauses = PageClock::new(Duration::MAX, Some(Duration::MAX));
    tokio::pin!(work);
    let mut sample = tokio::time::interval(SAMPLE);
    sample.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let made = loop {
        tokio::select! {
            // Work that ended during a pause counts.
            biased;
            made = &mut work => break Some(made),
            _ = sample.tick() => {
                if clock() >= last {
                    break None;
                }
                spent.running(pauses.running())?;
            }
        }
    };
    let ran = pauses.running();
    spent.ended(ran)?;
    Ok((made.ok_or(Unprepared::NoTime)?, ran))
}

/// Runs `make` on a thread of its own, so that it can be given up at `last`. The thread can't be
/// stopped, but past that time the unit only writes its result, and the process ends with it.
async fn aside<T: Send + 'static>(
    make: impl FnOnce() -> anyhow::Result<T> + Send + 'static,
    last: f64,
    spent: &mut Spent<'_>,
) -> anyhow::Result<(T, Duration)> {
    if clock() >= last {
        return Err(Unprepared::NoTime.into());
    }
    let (send, made) = tokio::sync::oneshot::channel();
    std::thread::Builder::new()
        .spawn(move || {
            // Nobody waits for it any more when this fails.
            let _ = send.send(make());
        })
        .context("starting a thread for a page")?;
    let (made, ran) = timed(made, last, spent).await?;
    Ok((made.context("the work on a page panicked")??, ran))
}

/// The file of one finished output.
fn part(work: &Path, page: usize, reading: usize, suffix: &str) -> PathBuf {
    work.join(format!("tb_{page}_{reading}.{suffix}"))
}

/// The suffixes of the packed outputs of a reading with `settings`, in [`Outcome::packed`]'s order.
fn suffixes(settings: &Settings) -> impl Iterator<Item = &'static str> {
    [
        (true, "xml.gz"),
        (settings.tsv, "tsv.gz"),
        (settings.hocr, "hocr.gz"),
    ]
    .into_iter()
    .filter_map(|(there, suffix)| there.then_some(suffix))
}

/// The files of the finished reading `r` of `page`, each with its span.
fn parts<'a>(
    work: &Path,
    job: &Job,
    page: usize,
    r: usize,
    outcome: &'a Outcome,
) -> Vec<(PathBuf, &'a Span)> {
    let Outcome::Ok { text, .. } = outcome else {
        return vec![];
    };
    let mut parts = vec![(part(work, page, r, "txt"), text)];
    if let Some((_, variant)) = job.of(&job.readings[r]) {
        for (suffix, packed) in suffixes(&variant.settings).zip(outcome.packed()) {
            parts.push((part(work, page, r, suffix), &packed.gzip));
        }
    }
    parts
}

pub async fn run(work: &Path) -> anyhow::Result<()> {
    let job = read_job(work)?;
    unit(work, &job, &Bench::of_image(work)?).await
}

fn read_job(work: &Path) -> anyhow::Result<Job> {
    Job::from_file(&read(&work.join(BUNDLE_FILE), MAX_JSON)?)
}

/// A unit under way.
struct Unit<'a> {
    work: &'a Path,
    job: &'a Job,
    bench: &'a Bench,
    /// The sent models, on the container's own disk.
    tessdata: tempfile::TempDir,
    /// BOINC's, in seconds since 1970.
    deadline: Option<f64>,
    checkpoint: Checkpoint,
    /// The last form made, kept while the readings that follow use it.
    form: Option<Form>,
    /// Why the control failed last in this run.
    control_error: Option<anyhow::Error>,
}

/// A page's prepared form, as a file on the container's own disk until this is dropped. That disk
/// is the container's memory, so there is never more than one.
struct Form {
    page: usize,
    preparation: Preparation,
    file: tempfile::NamedTempFile,
    made: Prepared,
}

impl Form {
    /// A form of the page with the number `page`, from its scan. How long it took isn't known yet.
    fn make(
        scan: (&Path, &Page),
        page: usize,
        preparation: Preparation,
        prepare: fn(Grey, Preparation) -> Option<Vec<u8>>,
    ) -> anyhow::Result<Self> {
        let (width, height, pixels) = decoded(scan, |grey| {
            prepare(grey, preparation).context("no preparation was asked for")
        })?;
        let pixels = pixels?;
        let mut file = tempfile::NamedTempFile::new()?;
        write!(file, "P5\n{width} {height}\n255\n")
            .and_then(|()| file.write_all(&pixels))
            .map_err(|e| match e.kind() {
                std::io::ErrorKind::StorageFull => anyhow::Error::new(Unprepared::NoRoom),
                _ => anyhow::Error::new(e).context("writing the prepared page"),
            })?;
        Ok(Self {
            page,
            preparation,
            file,
            made: Prepared {
                sha256: Prepared::sum(width, height, &pixels),
                seconds: 0.0,
            },
        })
    }

    /// Puts the form at `input` without a second copy of it.
    fn place(&self, input: &Path) -> anyhow::Result<()> {
        std::fs::hard_link(self.file.path(), input).context("placing the prepared page")
    }
}

/// Why a page could not be prepared. It says nothing of the engine or the model.
#[derive(Debug, thiserror::Error)]
enum Unprepared {
    #[error("the scan could not be decoded: {0}")]
    Undecoded(String),
    #[error("no room for the prepared page")]
    NoRoom,
    #[error("the deadline came before the page was ready")]
    NoTime,
}

/// What `then` makes of the grey pixels of `page`, whose scan lies in the file `scans`, after the
/// picture's width and height.
fn decoded<T>(
    (scans, page): (&Path, &Page),
    then: impl FnOnce(Grey) -> T,
) -> anyhow::Result<(u32, u32, T)> {
    let scan = crate::read_range(scans, page.offset, page.bytes).context("reading the scan")?;
    // A volunteer's whole unit should not end with a decoder that panics on one scan.
    let image = std::panic::catch_unwind(|| crate::lines::decode_gray(&scan))
        .unwrap_or_else(|_| Err(anyhow::anyhow!("the decoder panicked")))
        .map_err(|e| Unprepared::Undecoded(format!("{e:#}")))?;
    drop(scan);
    let (width, height) = image.dimensions();
    if width == 0 || height == 0 {
        return Err(Unprepared::Undecoded("it has no pixels".into()).into());
    }
    let made = then(Grey {
        width: width as usize,
        height: height as usize,
        pixels: image.as_raw(),
    });
    Ok((width, height, made))
}

fn measured(
    scan: (&Path, &Page),
    measure: fn(Grey) -> prepare::Measures,
) -> anyhow::Result<Measures> {
    let (.., m) = decoded(scan, measure)?;
    Ok(Measures {
        capital: m.capital.height,
        letters: m.capital.parts as u64,
        paper: m.paper,
        unevenness: m.unevenness,
        ink_share: m.ink_share,
        contrast: m.contrast,
        stroke: m.stroke,
    })
}

/// Reads what is left of the unit. It also returns without a result, when the client has been
/// asked to run it again later.
async fn unit(work: &Path, job: &Job, bench: &Bench) -> anyhow::Result<()> {
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE] {
        let path = work.join(name);
        if path.exists() {
            std::fs::remove_file(path)?;
        }
    }
    ensure!(
        job.engine.bases.contains(&bench.base),
        "the unit was staged for another Tesseract image"
    );
    let Some(ready) = bench.memory.read(SETUP, set_up(work, job, bench)).await? else {
        return Ok(());
    };
    let (engine_version, tessdata) = ready?;

    let mut unit = Unit {
        work,
        job,
        bench,
        tessdata,
        deadline: init_field(work, "computation_deadline")
            .filter(|d: &f64| d.is_finite() && *d > 0.0),
        checkpoint: resume(work, job)?,
        form: None,
        control_error: None,
    };
    for page in 0..job.pages.len() {
        unit.show_progress(page, 0)?;
        if !unit.page(page).await? {
            return Ok(());
        }
    }
    unit.refuse_if_the_control_never_read()?;
    let Some(written) = bench
        .memory
        .read(ASSEMBLY, async { unit.assemble(engine_version) })
        .await?
    else {
        return Ok(());
    };
    written?;
    atomic_in_slot(&work.join(FRACTION_FILE), b"1.0\n")
}

/// Checks everything the unit reads with but the scans. Returns the engine's version and a
/// tessdata directory with the job's models.
async fn set_up(
    work: &Path,
    job: &Job,
    bench: &Bench,
) -> anyhow::Result<(String, tempfile::TempDir)> {
    let (e, production) = (&job.engine, Settings::production());
    let spec = engine_spec(
        &e.image,
        &e.version,
        &job.control,
        (production.psm, production.dpi),
        e.timeout_secs,
    )?;
    let version = bench.check_engine(&spec, &job.control).await?;

    let tessdata = tempfile::tempdir()?;
    let configs = tessdata.path().join("configs");
    std::fs::create_dir(&configs)?;
    for (name, text) in worker::CONFIGS {
        std::fs::write(configs.join(name), text)?;
    }
    for (n, m) in job.models.iter().enumerate() {
        let sent = work.join(Model::input(n));
        ensure!(
            sha256_file(&sent, MAX_MODEL as u64)? == (m.bytes, m.sha256.clone()),
            "checksum mismatch of model {}",
            m.name
        );
        let to = tessdata.path().join(format!("{}.traineddata", m.name));
        // The container's own disk is its memory, and eight models can be half a gigabyte.
        #[cfg(unix)]
        std::os::unix::fs::symlink(std::path::absolute(&sent)?, to)?;
        #[cfg(not(unix))]
        std::fs::copy(&sent, to)?;
    }
    Ok((version, tessdata))
}

/// The last run's progress without the readings whose files are damaged, or a new one.
fn resume(work: &Path, job: &Job) -> anyhow::Result<Checkpoint> {
    let job_sha256 = job.identity()?;
    let Some(mut saved) = Checkpoint::load(work, job, &job_sha256) else {
        if work.join(CHECKPOINT_FILE).exists() {
            eprintln!("usnm trial: the saved progress is damaged, starting again");
        }
        let new = Checkpoint::new(job, &job_sha256);
        new.save(work)?;
        return Ok(new);
    };
    for (p, page) in saved.pages.iter_mut().enumerate() {
        for (r, slot) in page.readings.iter_mut().enumerate() {
            let Some(reading) = slot else { continue };
            let whole = parts(work, job, p, r, &reading.outcome)
                .iter()
                .all(|(file, span)| {
                    sha256_file(file, span.length)
                        .is_ok_and(|(bytes, sum)| bytes == span.length && sum == span.sha256)
                });
            if !whole {
                eprintln!("usnm trial: reading {r} of page {p} is damaged, reading it again");
                *slot = None;
                page.end = None;
            }
        }
    }
    saved.save(work)?;
    Ok(saved)
}

impl Unit<'_> {
    fn save(&self) -> anyhow::Result<()> {
        self.checkpoint.save(self.work)
    }

    /// Short of 1 until the results are written.
    fn show_progress(&self, page: usize, reading: usize) -> anyhow::Result<()> {
        let of_page = self.job.readings.len();
        let total = of_page * self.job.pages.len() + 1;
        let done = (page * of_page + reading) as f64 / total as f64;
        atomic_in_slot(
            &self.work.join(FRACTION_FILE),
            format!("{done:.4}\n").as_bytes(),
        )
    }

    /// When it is too late to start work that needs `margin_secs` before the deadline, in seconds
    /// since 1970.
    fn last_start(&self, margin_secs: u32) -> f64 {
        match self.deadline {
            Some(deadline) => deadline - f64::from(margin_secs),
            None => self.checkpoint.first_start + NO_DEADLINE_SECS,
        }
    }

    fn too_late(&self, margin_secs: u32) -> bool {
        clock() >= self.last_start(margin_secs)
    }

    /// Why no new page may be started now.
    fn no_new_page(&self) -> Option<Reason> {
        if self.checkpoint.full() {
            Some(Reason::OutputCap)
        } else if self.too_late(self.job.page_margin_secs) {
            Some(Reason::Deadline)
        } else if self.checkpoint.seconds >= f64::from(self.job.budget_secs) {
            Some(Reason::Budget)
        } else {
            None
        }
    }

    /// Why no new reading may be started now.
    fn no_new_reading(&self) -> Option<Reason> {
        if self.checkpoint.full() {
            Some(Reason::OutputCap)
        } else if self.too_late(self.job.reading_margin_secs) {
            Some(Reason::Deadline)
        } else {
            None
        }
    }

    /// The reading `r` of a page, with what came of it.
    fn record(
        &self,
        r: usize,
        outcome: Outcome,
        measured: &Measured,
        preparation: Option<Prepared>,
    ) -> anyhow::Result<Reading> {
        let of = &self.job.readings[r];
        let (model_sha256, variant) = self.job.of(of).context("no such model or variant")?;
        Ok(Reading {
            name: of.name.clone(),
            model: of.model.clone(),
            model_sha256: model_sha256.to_owned(),
            variant: of.variant.clone(),
            // Of what the engine is given, not what the job says of it.
            variant_sha256: variant.settings.sha256()?,
            outcome,
            seconds: measured.seconds,
            cpu_seconds: measured.cpu_seconds,
            peak_rss_kib: measured.peak_rss_kib,
            preparation,
        })
    }

    /// Ends a page without the readings it still lacks. Those that are finished are returned,
    /// unless the control is not one of them, or failed before anybody could say whose fault it
    /// was.
    fn leave_out(&mut self, page: usize, reason: Reason) -> anyhow::Result<()> {
        let control = self.checkpoint.pages[page].readings[0].as_ref();
        if !control.is_some_and(|r| matches!(r.outcome, Outcome::Ok { .. })) {
            return self.end(page, PageState::NotRead { reason });
        }
        for r in 0..self.job.readings.len() {
            if self.checkpoint.pages[page].readings[r].is_none() {
                let outcome = Outcome::NotRead { reason };
                let left = self.record(r, outcome, &Measured::default(), None)?;
                self.checkpoint.pages[page].readings[r] = Some(left);
            }
        }
        self.end(page, PageState::Read)
    }

    fn end(&mut self, page: usize, state: PageState) -> anyhow::Result<()> {
        let entry = &mut self.checkpoint.pages[page];
        // What the state says is there, in case a reading had to be done again.
        let kept = match state {
            PageState::Read => entry.readings.len(),
            PageState::ControlFailed => 1,
            PageState::BadScan { .. } | PageState::NotRead { .. } => 0,
        };
        entry.readings[kept..].fill(None);
        // The scan can have been damaged since it was measured.
        if matches!(state, PageState::BadScan { .. }) {
            entry.measures = None;
        }
        entry.end = Some(state);
        self.checkpoint.now = None;
        self.form = None;
        self.save()
    }

    /// Reads what is left of one page. False when the unit must be run again later.
    async fn page(&mut self, p: usize) -> anyhow::Result<bool> {
        let entry = &self.checkpoint.pages[p];
        if entry.end.is_some() {
            return Ok(true);
        }
        let under_way = entry.readings.iter().any(Option::is_some)
            || self.checkpoint.now.as_ref().is_some_and(|n| n.page == p);
        let stop = if under_way {
            self.no_new_reading()
        } else {
            self.no_new_page()
        };
        if let Some(reason) = stop {
            self.leave_out(p, reason)?;
            return Ok(true);
        }
        // The check holds the whole scan in memory. No reading has this label: theirs go on with
        // an underscore.
        let label = format!("p{p}");
        match self.bench.memory.gate_page(&label)? {
            Room::Enough => {}
            Room::Later => return Ok(false),
            Room::Short => {
                self.leave_out(p, Reason::Memory)?;
                return Ok(true);
            }
        }
        let check = async { self.bad_scan(p) };
        let Some(checked) = self.bench.memory.read(&label, check).await? else {
            return Ok(false);
        };
        match checked {
            Ok(None) => {}
            Ok(Some(detail)) => {
                self.end(p, PageState::BadScan { detail })?;
                return Ok(true);
            }
            Err(e) => {
                let Some(reason) = computers_fault(&e, &Measured::default()) else {
                    return Err(e);
                };
                eprintln!("usnm trial: page {p}: {e:#}");
                self.leave_out(p, reason)?;
                return Ok(true);
            }
        }
        let unmeasured = self.job.measure_pages && !self.checkpoint.pages[p].measured;
        if unmeasured && !self.measure(p).await? {
            return Ok(false);
        }
        for r in 0..self.job.readings.len() {
            let earlier = self.control_error.take();
            if self.checkpoint.pages[p].readings[r].is_none() {
                let Some(reading) = self.reading(p, r).await? else {
                    return Ok(false);
                };
                // Saved before anything else is done with it: a control that failed isn't run
                // again when its scan can only be checked later.
                self.checkpoint.pages[p].readings[r] = Some(reading);
                self.checkpoint.now = None;
                self.save()?;
            }
            // Without the control there is nothing to compare the others with.
            let control = self.checkpoint.pages[p].readings[0].as_ref();
            let ended = match control.map(|c| &c.outcome) {
                Some(Outcome::NotRead { reason }) => Some(PageState::NotRead { reason: *reason }),
                Some(Outcome::Failed { class, .. }) => {
                    let Some(state) = self.control_failed(p, *class).await? else {
                        return Ok(false);
                    };
                    Some(state)
                }
                _ => None,
            };
            // Only a failure of the control itself may be reported as one.
            if ended != Some(PageState::ControlFailed) {
                self.control_error = earlier;
            }
            if let Some(state) = ended {
                self.end(p, state)?;
                return Ok(true);
            }
            self.show_progress(p, r + 1)?;
        }
        self.end(p, PageState::Read)?;
        Ok(true)
    }

    /// How a page ends whose control failed: by the scan's fault if it is damaged, else by the
    /// control's. None when the unit must be run again later.
    async fn control_failed(
        &self,
        p: usize,
        class: FailureClass,
    ) -> anyhow::Result<Option<PageState>> {
        // The engine was still at work on the page when it ran out of these.
        if matches!(class, FailureClass::Timeout | FailureClass::Memory) {
            return Ok(Some(PageState::ControlFailed));
        }
        // A whole page's pixels are needed here, and without them nobody can say whose fault it is.
        let label = format!("p{p}");
        match self.bench.memory.gate_page(&label)? {
            Room::Enough => {}
            Room::Later => return Ok(None),
            Room::Short => {
                let reason = Reason::Memory;
                return Ok(Some(PageState::NotRead { reason }));
            }
        }
        let decode = async {
            let page = &self.job.pages[p];
            let scan = crate::read_range(&self.work.join(SCANS_FILE), page.offset, page.bytes)
                .context("reading the scan")?;
            Ok(decode_gray(&scan).err())
        };
        let Some(decoded) = self.bench.memory.read(&label, decode).await? else {
            return Ok(None);
        };
        Ok(Some(match decoded {
            Ok(None) => PageState::ControlFailed,
            Ok(Some(e)) if decoders_limit(&e) => {
                eprintln!("usnm trial: page {p}: the scan can't be checked: {e:#}");
                PageState::ControlFailed
            }
            Ok(Some(e)) => PageState::BadScan {
                detail: one_line(&format!("the scan can't be decoded: {e:#}")),
            },
            Err(e) => match computers_fault(&e, &Measured::default()) {
                Some(reason) => PageState::NotRead { reason },
                None => return Err(e),
            },
        }))
    }

    /// Measures a page. One that can't be measured is read all the same. False when the unit must
    /// be run again later.
    async fn measure(&mut self, p: usize) -> anyhow::Result<bool> {
        let last = self.last_start(self.job.reading_margin_secs);
        // From here on the page is under way, also after a stop.
        self.checkpoint.now = Some(Now {
            page: p,
            reading: 0,
            starts: 0,
        });
        self.save()?;
        let (scans, page) = (self.work.join(SCANS_FILE), self.job.pages[p].clone());
        let measure = self.bench.measure;
        let mut spent = Spent::new(&mut self.checkpoint, self.work);
        let measure = aside(move || measured((&scans, &page), measure), last, &mut spent);
        // A label of its own, so that running out of memory here doesn't count against the page.
        let Some(measures) = self.bench.memory.read(&format!("m{p}"), measure).await? else {
            return Ok(false);
        };
        let entry = &mut self.checkpoint.pages[p];
        entry.measured = true;
        entry.measures = measures
            .inspect_err(|e| eprintln!("usnm trial: page {p} was not measured: {e:#}"))
            .ok()
            .map(|(measures, _)| measures);
        self.save()?;
        Ok(true)
    }

    /// What is wrong with the page's scan. A disk that can't be read is an error instead.
    fn bad_scan(&self, p: usize) -> anyhow::Result<Option<String>> {
        let page = &self.job.pages[p];
        let scan = match crate::read_range(&self.work.join(SCANS_FILE), page.offset, page.bytes) {
            Ok(scan) => scan,
            Err(e) => match e.downcast_ref::<std::io::Error>() {
                Some(io) if io.kind() == std::io::ErrorKind::UnexpectedEof => {
                    return Ok(Some("the input ends before the scan does".into()))
                }
                _ => return Err(e.context("reading the scan")),
            },
        };
        if sha256(&scan) != page.sha256 {
            return Ok(Some("input scan checksum mismatch".into()));
        }
        Ok(unreadable(&scan).map(|reason| one_line(&reason)))
    }

    /// Reads one page with one model and variant. None when the unit must be run again later.
    async fn reading(&mut self, p: usize, r: usize) -> anyhow::Result<Option<Reading>> {
        let job = self.job;
        let of = &job.readings[r];
        let (_, variant) = job.of(of).context("no such model or variant")?;
        let not_read = |unit: &Self, reason| {
            unit.record(r, Outcome::NotRead { reason }, &Measured::default(), None)
                .map(Some)
        };
        let preparation = variant.settings.preparation;
        // Gone before the memory is looked at.
        self.form
            .take_if(|f| (f.page, f.preparation) != (p, preparation));

        if let Some(reason) = self.no_new_reading() {
            return not_read(self, reason);
        }
        let starts = match &self.checkpoint.now {
            Some(now) if (now.page, now.reading) == (p, r) => now.starts,
            _ => 0,
        };
        if starts >= MAX_STARTS {
            return not_read(self, Reason::CutOff);
        }
        match self.bench.memory.gate_page(&format!("p{p}"))? {
            Room::Enough => {}
            Room::Later => return Ok(None),
            Room::Short => return not_read(self, Reason::Memory),
        }
        self.checkpoint.now = Some(Now {
            page: p,
            reading: r,
            starts: starts + 1,
        });
        self.save()?;

        let sizes = self.checkpoint.sizes();
        let last = self.last_start(job.reading_margin_secs);
        let (work, bench) = (self.work, self.bench);
        let call = Call {
            program: &bench.program,
            model: &of.model,
            tessdata: (of.model != job.control.name).then_some(self.tessdata.path()),
            psm: variant.settings.psm,
            dpi: variant.settings.dpi,
            parameters: variant.settings.parameters(),
            extra: [
                (variant.settings.tsv, "tsv"),
                (variant.settings.hocr, "hocr"),
            ]
            .into_iter()
            .filter_map(|(asked, suffix)| asked.then_some(suffix))
            .collect(),
            timeout_secs: job.engine.timeout_secs,
        };
        let mut measured = Measured::default();
        let mut spent = Spent::new(&mut self.checkpoint, work);
        let form = &mut self.form;
        let one = async {
            if preparation != Preparation::None && form.is_none() {
                let (scans, page) = (work.join(SCANS_FILE), job.pages[p].clone());
                let prepare = bench.prepare;
                let make = move || Form::make((&scans, &page), p, preparation, prepare);
                let (mut new, ran) = aside(make, last, &mut spent).await?;
                new.made.seconds = ran.as_secs_f64();
                *form = Some(new);
                if clock() >= last {
                    return Err(Unprepared::NoTime.into());
                }
            }
            let place = |input: &Path| match form {
                Some(form) => form.place(input),
                None => place_scan(work, job, p, input),
            };
            let running = |running| spent.running(running);
            let out = read_page(&call, place, &mut measured, running).await?;
            keep(work, job, (p, r), &out, sizes)
        };
        let label = format!("p{p}_{}", of.name);
        let read = bench.memory.read(&label, one).await?;
        if let Some(seconds) = measured.seconds {
            spent.ended(Duration::from_secs_f64(seconds))?;
        }
        let Some(output) = read else {
            self.save()?;
            return Ok(None);
        };
        let outcome = match output {
            Ok(outcome) => outcome,
            Err(e) => {
                let outcome = match computers_fault(&e, &measured) {
                    Some(reason) => Outcome::NotRead { reason },
                    None => match failed(&e) {
                        Some((class, code, signal, detail)) => Outcome::Failed {
                            class,
                            code,
                            signal,
                            detail,
                        },
                        None => return Err(e),
                    },
                };
                eprintln!("usnm trial: page {p}, reading {}: {e:#}", of.name);
                if r == 0 {
                    self.control_error = Some(e);
                }
                outcome
            }
        };
        let made = self.form.as_ref().map(|f| f.made.clone());
        self.record(r, outcome, &measured, made).map(Some)
    }

    /// The control failing wherever it was tried is this computer's or the image's fault, and
    /// another computer may do better. A page with a bad scan, or one that was not read, says
    /// nothing of that.
    fn refuse_if_the_control_never_read(&mut self) -> anyhow::Result<()> {
        let ends = || self.checkpoint.pages.iter().filter_map(|p| p.end.as_ref());
        let failed = ends().any(|e| *e == PageState::ControlFailed);
        let read = ends().any(|e| *e == PageState::Read);
        if !failed || read {
            return Ok(());
        }
        let error = self.control_error.take().unwrap_or_else(|| {
            // It failed before the last stop.
            saved_failure(self.checkpoint.readings().last().map(|r| &r.outcome))
        });
        Err(error.context("the control reading failed on every page it was tried on"))
    }

    /// Writes the results from the finished readings. Their files stay, so a container killed
    /// here only does this again.
    fn assemble(&self, engine_version: String) -> anyhow::Result<()> {
        let (mut texts, mut layouts) = (vec![], vec![]);
        let mut pages = vec![];
        for (p, (page, entry)) in self
            .job
            .pages
            .iter()
            .zip(&self.checkpoint.pages)
            .enumerate()
        {
            let mut readings = vec![];
            for (r, reading) in entry.readings.iter().enumerate() {
                let Some(reading) = reading else { continue };
                let mut reading = reading.clone();
                let mut spans = vec![];
                for (n, (file, span)) in parts(self.work, self.job, p, r, &reading.outcome)
                    .iter()
                    .enumerate()
                {
                    let bytes = read(file, usize::try_from(span.length)?)?;
                    // The text's file is the first.
                    let all = if n == 0 { &mut texts } else { &mut layouts };
                    spans.push(Span::push(all, span.of(&bytes)?));
                }
                let mut spans = spans.into_iter();
                if let Outcome::Ok { text, .. } = &mut reading.outcome {
                    *text = spans.next().context("a reading without its text")?;
                }
                for (packed, span) in reading.outcome.packed_mut().zip(spans) {
                    packed.gzip = span;
                }
                readings.push(reading);
            }
            pages.push(PageResult {
                doc_id: page.doc_id.clone(),
                r#try: page.r#try,
                state: entry.end.clone().context("an unfinished page")?,
                measures: entry.measures.clone(),
                readings,
            });
        }
        let result = BundleResult {
            v: VERSION,
            kind: KIND.into(),
            job_sha256: self.job.identity()?,
            engine_version,
            engine_base: self.bench.base.clone(),
            host_id: host_id(self.work),
            engine_seconds: self.checkpoint.seconds,
            pages,
            completed_at: chrono::Utc::now().to_rfc3339(),
        };
        let sizes = result.check(self.job)?;
        ensure!(
            sizes == (texts.len() as u64, layouts.len() as u64),
            "the files hold more than the readings"
        );
        let json = serde_json::to_vec_pretty(&result)?;
        ensure!(
            json.len() <= MAX_RESULT,
            "the result is over its size limit"
        );
        atomic_in_slot(&self.work.join(TEXTS_FILE), &texts)?;
        atomic_in_slot(&self.work.join(LAYOUTS_FILE), &layouts)?;
        atomic_in_slot(&self.work.join(RESULT_FILE), &json)
    }
}

/// Whether the decoder gave up on a scan for a limit of its own, or for a feature that it lacks.
/// Tesseract has other decoders, so this says nothing of the scan.
fn decoders_limit(error: &anyhow::Error) -> bool {
    use hayro_jpeg2000::error::{DecodeError, FormatError, MarkerError, ValidationError};
    use image::ImageError;
    let jpeg = error.downcast_ref::<ImageError>();
    let jp2 = error.downcast_ref::<DecodeError>();
    matches!(
        jpeg,
        Some(ImageError::Limits(_) | ImageError::Unsupported(_))
    ) || matches!(
        jp2,
        Some(
            DecodeError::Format(FormatError::Unsupported)
                | DecodeError::Marker(MarkerError::Unsupported)
                | DecodeError::Validation(
                    ValidationError::ImageTooLarge | ValidationError::TooManyChannels
                )
        )
    )
}

/// The error of a reading that failed in an earlier run, with the engine's failure as it was then.
fn saved_failure(outcome: Option<&Outcome>) -> anyhow::Error {
    let Some(Outcome::Failed {
        class,
        code,
        signal,
        detail,
    }) = outcome
    else {
        return anyhow::anyhow!("no failure was saved");
    };
    let class = match class {
        FailureClass::Exit => "exit",
        FailureClass::Signal => "signal",
        FailureClass::Timeout => "timeout",
        FailureClass::Memory => "memory",
        // The engine ended well, so this is no failure of its own in the first run either.
        FailureClass::Output => {
            return anyhow::anyhow!(detail.clone().unwrap_or_else(|| "no usable output".into()))
        }
    };
    anyhow::Error::new(EngineFailure {
        class: class.into(),
        exit_status: *code,
        signal: *signal,
        stderr_tail: detail.clone(),
    })
}

/// Copies the scan of page `p` to `input`.
fn place_scan(work: &Path, job: &Job, p: usize, input: &Path) -> anyhow::Result<()> {
    use std::io::{Read as _, Seek as _, SeekFrom};
    let page = &job.pages[p];
    let copy = || {
        let mut scans = crate::open_regular(&work.join(SCANS_FILE))?;
        scans.seek(SeekFrom::Start(page.offset))?;
        let mut to = std::fs::File::create(input)?;
        let copied = std::io::copy(&mut scans.take(page.bytes), &mut to)?;
        ensure!(copied == page.bytes, "the input has become shorter");
        Ok(())
    };
    copy().context("copying the scan into the scratch directory")
}

/// Writes the outputs of reading `at` (the page and the reading) to files of their own, unless
/// the unit's outputs, `sizes` so far, would then be over their limit.
fn keep(
    work: &Path,
    job: &Job,
    at: (usize, usize),
    out: &work::Output,
    sizes: (u64, u64),
) -> anyhow::Result<Outcome> {
    let mut extra = vec![];
    let (layout, gzip) = Packed::pack(&out.layout)?;
    let mut files = vec![gzip];
    for bytes in &out.extra {
        let (packed, gzip) = Packed::pack(bytes)?;
        extra.push(packed);
        files.push(gzip);
    }
    let (_, variant) = job
        .of(&job.readings[at.1])
        .context("no such model or variant")?;
    let mut extra = extra.into_iter();
    let outcome = Outcome::Ok {
        text: Span::push(&mut vec![], &out.text),
        layout,
        tsv: variant.settings.tsv.then(|| extra.next()).flatten(),
        hocr: variant.settings.hocr.then(|| extra.next()).flatten(),
    };
    let (text, packed) = size(&outcome);
    if sizes.0 + text > MAX_TEXTS || sizes.1 + packed > MAX_LAYOUTS {
        return Ok(Outcome::NotRead {
            reason: Reason::OutputCap,
        });
    }
    atomic_in_slot(&part(work, at.0, at.1, "txt"), &out.text)?;
    for (suffix, gzip) in suffixes(&variant.settings).zip(&files) {
        atomic_in_slot(&part(work, at.0, at.1, suffix), gzip)?;
    }
    Ok(outcome)
}

/// Why a reading that ended in `error` says nothing of its model. None when it does.
fn computers_fault(error: &anyhow::Error, measured: &Measured) -> Option<Reason> {
    if measured.paused_too_long {
        return Some(Reason::Deadline);
    }
    match error.downcast_ref::<Unprepared>() {
        Some(Unprepared::Undecoded(_)) => return Some(Reason::Undecoded),
        // The form's disk is the container's memory.
        Some(Unprepared::NoRoom) => return Some(Reason::Memory),
        Some(Unprepared::NoTime) => return Some(Reason::Deadline),
        None => {}
    }
    if let Some(killed) = error.downcast_ref::<KilledForMemory>() {
        // At the container's own limit it was the model that needed too much.
        return (killed.whose != OWN_LIMIT).then_some(Reason::Memory);
    }
    EngineFailure::from_error(error)
        .is_some_and(|f| f.class == "signal" && f.signal == Some(9))
        .then_some(Reason::Killed)
}

#[cfg(all(test, unix))]
mod tests;
