//! The per-crop checkpoint a task resumes from.
use std::{
    path::Path,
    time::{Duration, Instant},
};
use usnm_ocr_contract::qwen::{Engine, Job, Reading, VERSION};
use usnm_ocr_quality::slot::write_atomic;

pub const CHECKPOINT_FILE: &str = "qwen_checkpoint.json";

/// Per-crop checkpoint state persisted atomically in `qwen_checkpoint.json`
/// so interrupted single-page or multi-page `usnm_qwen` workunits resume from
/// the last completed crop without re-running completed crops.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct QwenCheckpoint {
    pub v: u32,
    pub job_id: String,
    pub engine: Engine,
    pub model: String,
    pub device: String,
    pub readings: Vec<Reading>,
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub generation_metadata: std::collections::BTreeMap<String, String>,
    /// How many times this task has asked the BOINC client to restart it after `llama-server`
    /// kept failing on one crop. Kept here so it survives those restarts and can be bounded.
    #[serde(default, skip_serializing_if = "is_zero")]
    pub temporary_exits: u32,
    /// How many of those came at each crop, by its id. The notes in `restart_log` are not a count:
    /// old ones are dropped. A checkpoint of an app version up to 1.23 has only the notes.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub crop_exits: std::collections::BTreeMap<String, u32>,
    /// The crop of a long unit being read when this was written, so that ending the task does not
    /// give that crop its time again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current: Option<CurrentCrop>,
    /// How many of the `crop_errors` are crops of a long unit that the server kept hanging or
    /// crashing at, which a unit may have only so many of. Refused crops are not counted.
    #[serde(default, skip_serializing_if = "is_zero")]
    pub left_out: u32,
    /// How many times this task has restarted `llama-server` to retry a crop.
    #[serde(default, skip_serializing_if = "is_zero")]
    pub llama_restarts: u32,
    /// GPU time (server starts and reads) of the runs of this task before the current one, for
    /// the cost of a page-mode unit that was restarted.
    #[serde(default, skip_serializing_if = "is_zero_u64")]
    pub gpu_ms: u64,
    /// The current run's GPU time as last saved, folded into `gpu_ms` when the next run starts.
    #[serde(default, skip_serializing_if = "is_zero_u64")]
    pub run_ms: u64,
    /// Whether all of `gpu_ms` and `run_ms` leaves out the time BOINC had the task suspended. An
    /// app version before 1.25 counted that time and wrote no such field.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub active_clock: bool,
    /// How long the runs of this task have read crops so far, without the time BOINC had it
    /// suspended: what the job's time limit counts, so a resumed task does not start it again.
    /// An older checkpoint without it counts as no time used.
    #[serde(default, skip_serializing_if = "is_zero_u64")]
    pub elapsed_ms: u64,
    /// Notes on those restarts, newest last, for the diagnostics.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub restart_log: Vec<String>,
    /// Crops the server refused (a 4xx reply, such as a request past the context) or that could
    /// not be cut, in order, and page-mode regions whose reading was over its budget, in the
    /// order they finished: each fails alone and is left out of the readings, so the rest of
    /// the unit is still read. Counted with the readings for where a resumed task goes on.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub crop_errors: Vec<String>,
    /// Completion tokens of the generations whose reading was discarded as over its region's
    /// budget, by crop id. The text is gone but the GPU made it, so the page's share of the
    /// unit's GPU time still counts these.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub discarded_tokens: std::collections::BTreeMap<String, u32>,
}

/// What a crop has used of its own time limit so far.
#[derive(Debug, Clone, Default, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CurrentCrop {
    pub id: String,
    /// The time spent on the current try, over all runs of the task, without suspended time.
    pub spent_ms: u64,
    /// How often the server took the whole limit without answering.
    pub hangs: u32,
}

fn is_zero(n: &u32) -> bool {
    *n == 0
}

fn is_zero_u64(n: &u64) -> bool {
    *n == 0
}

/// The most restart notes the checkpoint keeps, and the longest each may be.
pub const MAX_RESTART_NOTES: usize = 16;
pub const MAX_RESTART_NOTE: usize = 240;

impl QwenCheckpoint {
    /// What this job has saved for `device`, before the model is chosen.
    pub fn load_any_model(work: &Path, job: &Job, device: &str) -> Option<Self> {
        let bytes = std::fs::read(work.join(CHECKPOINT_FILE)).ok()?;
        let cp: Self = serde_json::from_slice(&bytes).ok()?;
        Self::load_valid(work, job, &cp.model, device)
    }

    /// The checkpoint of a task that has read every crop, on whichever device: nothing is left
    /// to read, so readings of two devices cannot mix.
    pub fn load_all_read(work: &Path, job: &Job) -> Option<Self> {
        let bytes = std::fs::read(work.join(CHECKPOINT_FILE)).ok()?;
        let cp: Self = serde_json::from_slice(&bytes).ok()?;
        Self::load_valid(work, job, &cp.model, &cp.device)
            .filter(|cp| cp.readings.len() + cp.crop_errors.len() == job.crops.len())
    }

    /// Whether a unit of `crops` has nothing left to ask a server. A task ended after its last
    /// crop and before its result was written has every crop. One whose earlier runs used all its
    /// time ends as out of time, and must not hold the card for the minutes a server takes to load.
    pub fn needs_no_server(&self, crops: usize, deadline: Duration) -> bool {
        self.readings.len() + self.crop_errors.len() == crops
            || Duration::from_millis(self.elapsed_ms) >= deadline
    }

    pub fn load_valid(work: &Path, job: &Job, model: &str, device: &str) -> Option<Self> {
        let bytes = std::fs::read(work.join(CHECKPOINT_FILE)).ok()?;
        let mut cp: Self = serde_json::from_slice(&bytes).ok()?;
        // Nothing counted yet: all that follows is this version's.
        cp.active_clock |= cp.gpu_ms == 0 && cp.run_ms == 0;
        if cp.v != VERSION
            || cp.job_id != job.id
            || cp.engine != job.engine
            || cp.model != model
            || cp.device != device
            || cp.readings.len() + cp.crop_errors.len() > job.crops.len()
        {
            return None;
        }
        if job.page_mode.is_some() {
            // Regions finish in any order: each reading, and each region that failed alone,
            // must be one of the job's, once.
            let mut seen = std::collections::BTreeSet::new();
            let known: std::collections::BTreeSet<&str> =
                job.crops.iter().map(|c| c.id.as_str()).collect();
            for id in cp
                .readings
                .iter()
                .map(|r| r.id.as_str())
                .chain(cp.crop_errors.iter().map(String::as_str))
            {
                if !known.contains(id) || !seen.insert(id) {
                    return None;
                }
            }
            return Some(cp);
        }
        // Read in order: the readings and the crop errors together are exactly the job's
        // first crops, each once.
        let done = cp.readings.len() + cp.crop_errors.len();
        let want: std::collections::BTreeSet<&str> =
            job.crops[..done].iter().map(|c| c.id.as_str()).collect();
        let mut got = std::collections::BTreeSet::new();
        for id in cp
            .readings
            .iter()
            .map(|r| r.id.as_str())
            .chain(cp.crop_errors.iter().map(String::as_str))
        {
            if !want.contains(id) || !got.insert(id) {
                return None;
            }
        }
        Some(cp)
    }

    /// Adds a note about a `llama-server` restart, dropping the oldest notes past the limit.
    pub fn note_restart(&mut self, note: &str) {
        self.llama_restarts += 1;
        self.log_note(note);
    }

    /// Adds a note that is not a restart, such as a temporary exit.
    pub fn log_note(&mut self, note: &str) {
        let mut end = note.len().min(MAX_RESTART_NOTE);
        while !note.is_char_boundary(end) {
            end -= 1;
        }
        self.restart_log.push(note[..end].to_owned());
        if self.restart_log.len() > MAX_RESTART_NOTES {
            self.restart_log.remove(0);
        }
    }

    /// How many times the task has asked to be restarted at the crop `id`.
    pub fn exits_at(&self, id: &str) -> u32 {
        let counted = self.crop_exits.get(id).copied().unwrap_or(0);
        let note = format!("{id}: temporary exit ");
        let noted = self.restart_log.iter().filter(|n| n.starts_with(&note));
        counted.max(u32::try_from(noted.count()).unwrap_or(u32::MAX))
    }

    pub fn save(&self, work: &Path) -> anyhow::Result<()> {
        write_atomic(
            &work.join(CHECKPOINT_FILE),
            &serde_json::to_vec_pretty(self)?,
        )
    }
}

/// The least time between two writes while crops finish. The file holds every reading so far, so a
/// unit of two thousand crops would otherwise write it two thousand times over.
pub const SAVE_EVERY: Duration = Duration::from_secs(10);
/// How often the time used is written while a request runs and no crop finishes. With 1,900
/// readings of 300 characters the file is about 2.5 MB, and a hung crop has it written 15 times in
/// its 900 seconds. A computer that loses power gives the crop back little more than this.
pub const SAVE_TIME_EVERY: Duration = Duration::from_secs(60);

#[cfg(test)]
thread_local! {
    /// A test's own [`SAVE_EVERY`] and [`SAVE_TIME_EVERY`].
    pub(crate) static TEST_SAVE_EVERY: std::cell::Cell<Option<(Duration, Duration)>> =
        const { std::cell::Cell::new(None) };
}

/// Writes the checkpoint at most once per [`SAVE_EVERY`], and when told to.
#[derive(Debug)]
pub struct Saver {
    last: Option<Instant>,
    unsaved: bool,
    /// The `elapsed_ms` of the last write.
    saved_ms: u64,
    every: Duration,
    time_every: Duration,
}

impl Saver {
    /// For a checkpoint just loaded, or a new one.
    pub fn new(cp: &QwenCheckpoint) -> Self {
        let (every, time_every) = (SAVE_EVERY, SAVE_TIME_EVERY);
        #[cfg(test)]
        let (every, time_every) = TEST_SAVE_EVERY.get().unwrap_or((every, time_every));
        Self {
            last: None,
            unsaved: false,
            saved_ms: cp.elapsed_ms,
            every,
            time_every,
        }
    }

    /// Whether the last write, failed or not, is long enough ago for another.
    fn rested(&self) -> bool {
        self.last.is_none_or(|at| at.elapsed() >= self.every)
    }

    /// Something in the checkpoint changed: writes it if the last write is long enough ago.
    pub fn changed(&mut self, cp: &QwenCheckpoint, work: &Path) {
        self.unsaved = true;
        if self.rested() {
            self.flush(cp, work);
        }
    }

    /// [`Self::changed`], written at once.
    pub fn changed_now(&mut self, cp: &mut QwenCheckpoint, work: &Path, elapsed_ms: u64) {
        self.unsaved = true;
        self.flush_at(cp, work, elapsed_ms);
    }

    /// Whether to call [`Self::flush_at`] while a request runs: for a crop that finished since
    /// the last write, or for the time used since then.
    pub fn due(&self, elapsed_ms: u64) -> bool {
        let used = Duration::from_millis(elapsed_ms.saturating_sub(self.saved_ms));
        (self.unsaved || used >= self.time_every) && self.rested()
    }

    /// Whether to call [`Self::flush_at`] while BOINC has the task suspended. A client that limits
    /// the processor time suspends it every second or two, so this too waits for the last write to
    /// be long enough ago; a suspension that goes on is saved then. A task that BOINC ends is
    /// saved as it ends.
    pub fn due_suspended(&self, elapsed_ms: u64) -> bool {
        (self.unsaved || elapsed_ms != self.saved_ms) && self.rested()
    }

    /// [`Self::flush`] at a point where the task may end: the time spent reading is written too,
    /// even if no crop finished since the last write.
    pub fn flush_at(&mut self, cp: &mut QwenCheckpoint, work: &Path, elapsed_ms: u64) {
        cp.elapsed_ms = elapsed_ms;
        self.unsaved |= self.saved_ms != elapsed_ms;
        self.flush(cp, work);
    }

    /// Writes what has not been written yet. A write that fails is tried again the next time.
    pub fn flush(&mut self, cp: &QwenCheckpoint, work: &Path) {
        if self.unsaved {
            self.unsaved = cp.save(work).is_err();
            self.last = Some(Instant::now());
            if !self.unsaved {
                self.saved_ms = cp.elapsed_ms;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_ocr_contract::qwen::Reading;

    fn reading(id: &str) -> Reading {
        Reading {
            id: id.into(),
            ms: 1,
            text: "t".into(),
            tokens: 1,
        }
    }

    #[test]
    fn a_checkpoint_counts_crops_that_failed_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let job = crate::test_support::write_qwen_unit(tmp.path());
        assert!(job.crops.len() >= 2);
        let ids: Vec<String> = job.crops.iter().map(|c| c.id.clone()).collect();
        let cp = |readings: Vec<Reading>, errors: Vec<String>| QwenCheckpoint {
            v: VERSION,
            job_id: job.id.clone(),
            engine: job.engine.clone(),
            model: "m".into(),
            device: "cpu".into(),
            readings,
            generation_metadata: Default::default(),
            temporary_exits: 0,
            crop_exits: Default::default(),
            current: None,
            left_out: 0,
            llama_restarts: 0,
            gpu_ms: 0,
            run_ms: 0,
            active_clock: true,
            elapsed_ms: 0,
            restart_log: vec![],
            crop_errors: errors,
            discarded_tokens: Default::default(),
        };
        let check = |c: QwenCheckpoint| {
            c.save(tmp.path()).unwrap();
            QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu")
        };
        // The first crop failed alone and the second was read: both are the first two crops.
        let ok = check(cp(vec![reading(&ids[1])], vec![ids[0].clone()])).unwrap();
        assert_eq!(ok.readings.len() + ok.crop_errors.len(), 2);
        // A crop error that isn't among the first crops done, or a crop twice, is refused.
        assert!(check(cp(vec![reading(&ids[0])], vec![ids[0].clone()])).is_none());
        assert!(check(cp(vec![], vec!["nope".into()])).is_none());
        // An old checkpoint without the field still loads.
        let mut v = serde_json::to_value(cp(vec![reading(&ids[0])], vec![])).unwrap();
        v.as_object_mut().unwrap().remove("crop_errors");
        std::fs::write(
            tmp.path().join(CHECKPOINT_FILE),
            serde_json::to_vec(&v).unwrap(),
        )
        .unwrap();
        assert!(QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu").is_some());
    }

    #[test]
    fn crops_finished_in_quick_succession_are_written_together() {
        let tmp = tempfile::tempdir().unwrap();
        let job = crate::test_support::write_qwen_unit(tmp.path());
        let mut cp = QwenCheckpoint {
            v: VERSION,
            job_id: job.id.clone(),
            engine: job.engine.clone(),
            model: "m".into(),
            device: "cpu".into(),
            readings: vec![reading(&job.crops[0].id)],
            generation_metadata: Default::default(),
            temporary_exits: 0,
            crop_exits: Default::default(),
            current: None,
            left_out: 0,
            llama_restarts: 0,
            gpu_ms: 0,
            run_ms: 0,
            active_clock: true,
            elapsed_ms: 1,
            restart_log: vec![],
            crop_errors: vec![],
            discarded_tokens: Default::default(),
        };
        let saved = || {
            QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu").map_or(0, |c| c.readings.len())
        };
        let mut saver = Saver::new(&cp);
        // Nothing changed, nothing written.
        saver.flush(&cp, tmp.path());
        assert_eq!(saved(), 0);
        saver.changed(&cp, tmp.path());
        assert_eq!(saved(), 1);
        cp.readings.push(reading(&job.crops[1].id));
        saver.changed(&cp, tmp.path());
        assert_eq!(saved(), 1, "the last write was just now");
        saver.flush(&cp, tmp.path());
        assert_eq!(saved(), 2);
        // Where the task may end, the time spent is written even if nothing else changed.
        saver.flush_at(&mut cp, tmp.path(), 7_000);
        let load = || QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu").unwrap();
        assert_eq!(load().elapsed_ms, 7_000);
        // Just after a write nothing is due, during a suspension either, but it stays unsaved.
        assert!(!saver.due(900_000) && !saver.due_suspended(7_001));
        cp.readings.pop();
        saver.changed(&cp, tmp.path());
        assert_eq!(saved(), 2);
        assert!(!saver.due(7_000) && !saver.due_suspended(7_000));
        // Once the last write is long enough ago, both write a finished crop.
        saver.every = Duration::ZERO;
        assert!(saver.due(7_000) && saver.due_suspended(7_000));
        saver.flush_at(&mut cp, tmp.path(), 7_000);
        assert_eq!(saved(), 1);
        // The time alone is due once a minute, or when BOINC suspends the task.
        assert!(!saver.due(66_999) && saver.due(67_000));
        assert!(!saver.due_suspended(7_000) && saver.due_suspended(7_001));
        saver.every = SAVE_EVERY;
        cp.readings.push(reading(&job.crops[1].id));
        saver.changed(&cp, tmp.path());
        saver.flush(&cp, tmp.path());
        // Once the interval has passed, a change is written at once.
        cp.readings.pop();
        saver.last = Instant::now().checked_sub(SAVE_EVERY);
        if saver.last.is_some() {
            saver.changed(&cp, tmp.path());
            assert_eq!(saved(), 1);
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_page_mode_checkpoint_keeps_regions_that_failed_alone_in_any_order() {
        let tmp = tempfile::tempdir().unwrap();
        let job = crate::test_support::write_page_unit(tmp.path(), 4, None);
        let cp = |readings: Vec<Reading>, errors: &[&str]| QwenCheckpoint {
            v: VERSION,
            job_id: job.id.clone(),
            engine: job.engine.clone(),
            model: "m".into(),
            device: "cpu".into(),
            readings,
            generation_metadata: Default::default(),
            temporary_exits: 0,
            crop_exits: Default::default(),
            current: None,
            left_out: 0,
            llama_restarts: 0,
            gpu_ms: 0,
            run_ms: 0,
            active_clock: true,
            elapsed_ms: 0,
            restart_log: vec![],
            crop_errors: errors.iter().map(|e| (*e).to_owned()).collect(),
            discarded_tokens: Default::default(),
        };
        let check = |c: QwenCheckpoint| {
            c.save(tmp.path()).unwrap();
            QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu")
        };
        // Regions finish in any order, so the last may have failed before the first was read.
        let ok = check(cp(vec![reading("r001")], &["r003"])).unwrap();
        assert_eq!(ok.crop_errors, ["r003"]);
        // A region both read and failed, one failed twice, or one the job does not have.
        assert!(check(cp(vec![reading("r001")], &["r001"])).is_none());
        assert!(check(cp(vec![], &["r003", "r003"])).is_none());
        assert!(check(cp(vec![], &["nope"])).is_none());
    }
}
