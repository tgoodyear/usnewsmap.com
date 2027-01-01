//! Memory check before an OCR job starts its engine (#1934).
//!
//! BOINC starts one task per usable CPU, and the container runtime's VM (a Podman machine on a
//! Mac) can hold fewer tasks than that. The container's own `--memory` limit doesn't help: every
//! task is inside its limit while the VM's kernel kills one for memory, and Tesseract dies with
//! SIGKILL. The stock `docker_wrapper` has no pre-start hook, so the worker looks itself: if the
//! headroom is short it asks the client to retry the task later and exits without starting.
//!
//! The ask is BOINC's temporary exit: a `boinc_temporary_exit` file in the slot (the first line
//! the delay in seconds, the second the reason). The client reads it from the slot directory
//! when the task's process exits, on Unix before it looks at the exit status, and deletes it when
//! it restarts the task. The slot is mounted at `/work` in the container.
//!
//! The process that ends the task must not leave a finish file (`boinc_finish_called`) beside the
//! request. The client never deletes that one, and aborts a task that still runs five minutes
//! after it was seen, so a postponed task would be lost soon after its restart. The stock
//! `docker_wrapper` writes it whenever the container ends, so both wrapper builds apply
//! `boinc/scripts/patch-wrapper-temporary-exit.py`; `native::finish` does the same for native
//! tasks.
//!
//! The check can't see tasks that start at the same moment, or other containers that grow later,
//! so an engine can still be killed (#2732). [`Memory::read`] handles that:
//!
//! - The engine is killed and the worker lives (it marks the engine as the kernel's first choice):
//!   the worker asks for the same temporary exit instead of failing the page. The cgroup's
//!   `memory.events` says whether it was a kill for memory (`oom_kill` rose) and whose memory:
//!   the container's own limit (`oom` rose too), which a retry would only hit again, or the VM's.
//! - The whole container is killed, so nothing in it can ask for anything: the request was already
//!   in the slot, put there before the read and taken away after it. A client that quits and
//!   starts again deletes it and goes on with the same container, so the worker puts it back.
use anyhow::Context;
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs,
    future::Future,
    path::{Path, PathBuf},
    sync::mpsc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use usnm_ocr_worker::engine::{EngineFailure, KilledForMemory};

/// The file the client reads for a temporary exit (`api/boinc_api.cpp`, `client/app_control.cpp`).
pub const TEMPORARY_EXIT_FILE: &str = "boinc_temporary_exit";
/// How many times this task has deferred; kept in the slot across restarts.
pub const DEFER_COUNT_FILE: &str = "usnm_memory_defers";
/// After this many deferrals the task starts anyway, as it did before the check: a VM that never
/// frees memory shouldn't keep a task from ever running. The client aborts a task at 100
/// temporary exits, so this stays well under that.
pub const MAX_DEFERS: u32 = 20;
/// The retry delay: this, plus up to [`BACKOFF_JITTER_SECS`] so tasks that deferred together
/// don't all start together.
pub const BACKOFF_SECS: u32 = 180;
pub const BACKOFF_JITTER_SECS: u32 = 120;

/// Kills while reading, per page, and the page being read; kept in the slot across restarts.
pub const KILLS_FILE: &str = "usnm_memory_kills.json";
/// A page killed this many times is returned as failed.
pub const MAX_PAGE_KILLS: u32 = 3;
/// After this many kills in one task none is retried. With [`MAX_DEFERS`] that is at most 50
/// temporary exits, half of what the client allows.
pub const MAX_KILLS: u32 = 30;
/// A page of a unit whose waits are counted by page waits this many times, and the whole task
/// [`MAX_WAITS`] times. With [`MAX_KILLS`] that is at most 80 temporary exits.
pub const MAX_PAGE_WAITS: u32 = 10;
pub const MAX_WAITS: u32 = 50;
/// Whose memory ran out, when it was the container's alone: trying again would end the same way.
pub(crate) const OWN_LIMIT: &str = "over the container's own limit";
/// [`Memory::read`]'s names for finding a bundle's engine and for writing its outputs. Neither
/// is a page's fault: killed too often, it is tried once more without a request.
pub const SETUP: &str = "setup";
pub const ASSEMBLY: &str = "assembly";
/// Left by our `docker_wrapper` when it killed the container itself, because it couldn't get the
/// container's status (`boinc/scripts/patch-wrapper-temporary-exit.py`).
const WRAPPER_STOPPED_FILE: &str = "usnm_wrapper_stopped";
/// Left by our `docker_wrapper` when it killed the container because BOINC suspended or quit and
/// nothing else stopped the work (`boinc/scripts/patch-wrapper-suspend.py`). It counts nowhere: a
/// volunteer may suspend as often as they like.
pub(crate) const WRAPPER_SUSPENDED_FILE: &str = "usnm_wrapper_suspended";
/// What a [`WRAPPER_STOPPED_FILE`] stop is counted under: towards [`MAX_KILLS`], and not against a page.
const WRAPPER: &str = "wrapper";
/// How often a read looks whether its request is still in the slot.
const REQUEST_CHECK: Duration = Duration::from_millis(if cfg!(test) { 5 } else { 5000 });

const MIB: u64 = 1 << 20;
/// What one Tesseract page read needs: the decoded scan, the engine's working set and the worker
/// itself. An estimate under the 1.5 GiB container limit, which a page may approach but which
/// the docs size VMs by.
pub const TESSERACT_NEED_MIB: u64 = 1024;
/// Kept free beyond the need, for the VM's other tasks and its own overhead.
pub const MARGIN_MIB: u64 = 256;

/// What a job needs free to start, in bytes: the engine's estimate plus the margin.
pub fn required_bytes(kind: usnm_ocr_worker::engine::EngineKind) -> u64 {
    let need = match kind {
        usnm_ocr_worker::engine::EngineKind::Tesseract => TESSERACT_NEED_MIB,
        // Only Tesseract jobs reach this check; anything else is as heavy as the limit allows.
        _ => 1536,
    };
    (need + MARGIN_MIB) * MIB
}

/// Where the memory figures are read from; a test points these at files it wrote.
#[derive(Debug, Clone)]
pub struct Sources {
    pub cgroup_v2: PathBuf,
    pub cgroup_v1: PathBuf,
    pub meminfo: PathBuf,
    /// Another id after the machine (a Mac's VM) has restarted.
    pub boot_id: PathBuf,
}

impl Sources {
    pub fn system() -> Self {
        Self {
            cgroup_v2: "/sys/fs/cgroup".into(),
            cgroup_v1: "/sys/fs/cgroup/memory".into(),
            meminfo: "/proc/meminfo".into(),
            boot_id: "/proc/sys/kernel/random/boot_id".into(),
        }
    }
}

/// The smaller of the headroom figures that could be read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Headroom {
    pub bytes: u64,
    /// Which figure was the smaller: `cgroup`, or `meminfo` (the VM as a whole).
    pub limited_by: &'static str,
    pub cgroup: Option<u64>,
    pub meminfo: Option<u64>,
}

fn read_u64(path: &Path) -> Option<u64> {
    fs::read_to_string(path).ok()?.trim().parse().ok()
}

/// One `key value` line of a cgroup `memory.stat`.
fn stat_field(path: &Path, key: &str) -> Option<u64> {
    fs::read_to_string(path).ok()?.lines().find_map(|l| {
        let (k, v) = l.split_once(' ')?;
        (k == key).then(|| v.trim().parse().ok())?
    })
}

/// The container's cgroup headroom: limit minus use, where the use leaves out inactive file
/// cache the kernel gives back before it kills anything. `None` with no limit or no cgroup.
fn cgroup_headroom(s: &Sources) -> Option<u64> {
    let v2 = (|| {
        // `max` isn't a number: no limit at this level.
        let limit = read_u64(&s.cgroup_v2.join("memory.max"))?;
        let used = read_u64(&s.cgroup_v2.join("memory.current"))?;
        let cache = stat_field(&s.cgroup_v2.join("memory.stat"), "inactive_file").unwrap_or(0);
        Some(limit.saturating_sub(used.saturating_sub(cache)))
    })();
    if v2.is_some() {
        return v2;
    }
    let limit = read_u64(&s.cgroup_v1.join("memory.limit_in_bytes"))?;
    // v1 spells "no limit" as a number near 2^63.
    if limit >= 1 << 60 {
        return None;
    }
    let used = read_u64(&s.cgroup_v1.join("memory.usage_in_bytes"))?;
    let cache = stat_field(&s.cgroup_v1.join("memory.stat"), "total_inactive_file").unwrap_or(0);
    Some(limit.saturating_sub(used.saturating_sub(cache)))
}

/// `MemAvailable` of `/proc/meminfo`, in bytes. In a container this is the VM's, not the limit's.
fn meminfo_available(s: &Sources) -> Option<u64> {
    fs::read_to_string(&s.meminfo).ok()?.lines().find_map(|l| {
        let rest = l.strip_prefix("MemAvailable:")?;
        let kb: u64 = rest.trim().strip_suffix("kB")?.trim().parse().ok()?;
        kb.checked_mul(1024)
    })
}

fn boot_id(s: &Sources) -> Option<String> {
    let id = fs::read_to_string(&s.boot_id).ok()?.trim().to_owned();
    (!id.is_empty()).then_some(id)
}

/// The headroom now, or `None` if neither source could be read.
pub fn headroom(s: &Sources) -> Option<Headroom> {
    let cgroup = cgroup_headroom(s);
    let meminfo = meminfo_available(s);
    let (bytes, limited_by) = match (cgroup, meminfo) {
        (Some(c), Some(m)) if c <= m => (c, "cgroup"),
        (Some(_), Some(m)) => (m, "meminfo"),
        (Some(c), None) => (c, "cgroup"),
        (None, Some(m)) => (m, "meminfo"),
        (None, None) => return None,
    };
    Some(Headroom {
        bytes,
        limited_by,
        cgroup,
        meminfo,
    })
}

/// What [`Memory::gate_page`] found.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Room {
    Enough,
    /// The client has been asked to run the task again later: the worker must return at once.
    Later,
    /// Too little, and the page has waited often enough.
    Short,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Decision {
    /// Start. The line is what to log.
    Start(String),
    /// Ask the client to retry in this many seconds.
    Defer { secs: u32, line: String },
}

fn mib(bytes: u64) -> u64 {
    bytes / MIB
}

fn fmt_opt(v: Option<u64>) -> String {
    v.map_or("n/a".into(), |b| format!("{}MiB", mib(b)))
}

/// Decides from `headroom`, the job's `required` bytes and how many times the task has deferred.
pub fn decide(
    headroom: Option<&Headroom>,
    required: u64,
    deferred: u32,
    jitter_secs: u32,
) -> Decision {
    let Some(h) = headroom else {
        return Decision::Start(
            "usnm memory check: no cgroup or meminfo figures readable, starting".into(),
        );
    };
    let figures = format!(
        "headroom {}MiB (cgroup {}, vm {}), needs {}MiB",
        mib(h.bytes),
        fmt_opt(h.cgroup),
        fmt_opt(h.meminfo),
        mib(required)
    );
    if h.bytes >= required {
        return Decision::Start(format!("usnm memory check: {figures}, starting"));
    }
    if deferred >= MAX_DEFERS {
        return Decision::Start(format!(
            "usnm memory check: {figures}, short but already deferred {deferred} times, starting"
        ));
    }
    let secs = BACKOFF_SECS + jitter_secs % (BACKOFF_JITTER_SECS + 1);
    Decision::Defer {
        secs,
        line: format!(
            "usnm memory check: {figures}, short (limited by {}); deferring {secs}s via boinc_temporary_exit ({}/{MAX_DEFERS})",
            h.limited_by,
            deferred + 1
        ),
    }
}

fn deferred_count(work: &Path) -> u32 {
    fs::read_to_string(work.join(DEFER_COUNT_FILE))
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(0)
}

/// Whether the job may start. On a deferral this has written the temporary-exit file, and the
/// caller must return without starting anything.
pub fn check(
    work: &Path,
    sources: &Sources,
    required: u64,
    jitter_secs: u32,
) -> anyhow::Result<bool> {
    check_headroom(work, headroom(sources).as_ref(), required, jitter_secs)
}

fn check_headroom(
    work: &Path,
    headroom: Option<&Headroom>,
    required: u64,
    jitter_secs: u32,
) -> anyhow::Result<bool> {
    let deferred = deferred_count(work);
    match decide(headroom, required, deferred, jitter_secs) {
        Decision::Start(line) => {
            eprintln!("{line}");
            Ok(true)
        }
        Decision::Defer { secs, line } => {
            eprintln!("{line}");
            crate::atomic(
                &work.join(DEFER_COUNT_FILE),
                format!("{}\n", deferred + 1).as_bytes(),
            )
            .context("recording the deferral")?;
            temporary_exit(work, secs, "not enough free memory to start Tesseract")?;
            Ok(false)
        }
    }
}

/// Asks the client to end this run of the task and start it again in `secs` seconds.
fn temporary_exit(work: &Path, secs: u32, reason: &str) -> anyhow::Result<()> {
    // Readable by the host client, which may run as another user than the container.
    crate::atomic_in_slot(
        &work.join(TEMPORARY_EXIT_FILE),
        format!("{secs}\n{reason}\n").as_bytes(),
    )
    .context("writing the temporary exit")
}

/// The cgroup's counts of kills for memory.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct KillCounts {
    /// Processes of this container killed for memory, whoever ran out.
    killed: u64,
    /// Times the container itself ran out at its own limit; `None` on cgroup v1.
    at_limit: Option<u64>,
}

fn kill_counts(s: &Sources) -> Option<KillCounts> {
    let events = s.cgroup_v2.join("memory.events");
    if let Some(killed) = stat_field(&events, "oom_kill") {
        return Some(KillCounts {
            killed,
            at_limit: stat_field(&events, "oom"),
        });
    }
    let killed = stat_field(&s.cgroup_v1.join("memory.oom_control"), "oom_kill")?;
    Some(KillCounts {
        killed,
        at_limit: None,
    })
}

/// What killed the engine.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum KilledBy {
    /// The container went over its own limit.
    ContainerLimit,
    /// The machine the containers share (a Mac's VM) ran out.
    Machine,
    /// Memory, but the cgroup (v1) doesn't count kills at its own limit apart.
    Memory,
    /// SIGKILL, with nothing to say why.
    Unknown,
}

fn killed_by(before: Option<KillCounts>, after: Option<KillCounts>) -> KilledBy {
    match (before, after) {
        (Some(b), Some(a)) if a.killed > b.killed => match (b.at_limit, a.at_limit) {
            (Some(b), Some(a)) if a > b => KilledBy::ContainerLimit,
            (Some(_), Some(_)) => KilledBy::Machine,
            _ => KilledBy::Memory,
        },
        _ => KilledBy::Unknown,
    }
}

/// [`KILLS_FILE`].
#[derive(Debug, Default, PartialEq, Serialize, Deserialize)]
struct Kills {
    /// The page being read, while it is: still set at a start, the last run was killed whole,
    /// unless the machine has restarted since. (A client that only quits pauses the container,
    /// and the same run goes on after it.)
    #[serde(default, skip_serializing_if = "Option::is_none")]
    reading: Option<String>,
    /// The machine's boot while it was read ([`Sources::boot_id`]).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    boot: Option<String>,
    #[serde(default)]
    pages: BTreeMap<String, u32>,
    /// How often each page has waited for memory ([`Memory::gate_page`]).
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    waits: BTreeMap<String, u32>,
}

impl Kills {
    /// None saved, or one cut short, counts from zero.
    fn load(work: &Path) -> Self {
        crate::read(&work.join(KILLS_FILE), 1 << 20)
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default()
    }
    fn save(&self, work: &Path) -> anyhow::Result<()> {
        crate::atomic(&work.join(KILLS_FILE), &serde_json::to_vec(self)?)
            .context("recording the kills")
    }
    fn of(&self, page: &str) -> u32 {
        self.pages.get(page).copied().unwrap_or(0)
    }
    fn add(&mut self, page: &str) {
        *self.pages.entry(page.to_owned()).or_default() += 1;
    }
    fn total(&self) -> u32 {
        self.pages.values().sum()
    }
}

/// The memory a job's reads run in: what a worker checks before each one, and what it does when
/// one is killed.
#[derive(Debug, Clone)]
pub struct Memory {
    work: PathBuf,
    sources: Sources,
    required: u64,
    /// Whether to leave a request to retry in the slot during each read. Only in a container:
    /// a native task's parent outlives its unit and restarts or fails it itself.
    ask_first: bool,
}

impl Memory {
    /// This system's, for a job of `kind` in the slot `work`.
    pub fn system(work: &Path, kind: usnm_ocr_worker::engine::EngineKind) -> Self {
        Self {
            work: work.to_owned(),
            sources: Sources::system(),
            required: required_bytes(kind),
            ask_first: cfg!(unix) && std::env::var_os(crate::worker::CPU_DEADLINE_ENV).is_none(),
        }
    }

    /// One whose figures can't be read.
    #[cfg(test)]
    pub(crate) fn unreadable(work: &Path) -> Self {
        let none = work.join("no-such-figures");
        Self {
            work: work.to_owned(),
            sources: Sources {
                cgroup_v2: none.clone(),
                cgroup_v1: none.clone(),
                meminfo: none.clone(),
                boot_id: none,
            },
            required: 0,
            ask_first: true,
        }
    }

    /// [`check`]: `false` means it has deferred and the worker must return at once.
    pub fn gate(&self) -> anyhow::Result<bool> {
        check(
            &self.work,
            &self.sources,
            self.required,
            jitter_from_clock(),
        )
    }

    /// [`Memory::gate`] between two pages: only the machine's memory counts. What the container
    /// uses by then is this worker's own, and waiting frees none.
    pub fn gate_next(&self) -> anyhow::Result<bool> {
        let machine = meminfo_available(&self.sources).map(|bytes| Headroom {
            bytes,
            limited_by: "meminfo",
            cgroup: None,
            meminfo: Some(bytes),
        });
        check_headroom(
            &self.work,
            machine.as_ref(),
            self.required,
            jitter_from_clock(),
        )
    }

    /// [`Memory::gate_next`] with the waits counted by page, for a unit that can return without
    /// some of its readings. So a page that waited in vain is left out instead of started into a
    /// full machine, and a long unit's early waits don't use up its later pages'.
    pub fn gate_page(&self, page: &str) -> anyhow::Result<Room> {
        let mut kills = Kills::load(&self.work);
        // From here on a kill would end the unit, and its finished readings with it.
        if kills.total() >= MAX_KILLS {
            eprintln!("usnm memory check: killed {MAX_KILLS} times, page {page} is left out");
            return Ok(Room::Short);
        }
        let free = match meminfo_available(&self.sources) {
            Some(bytes) if bytes < self.required => mib(bytes),
            _ => return Ok(Room::Enough),
        };
        let (waits, all) = (
            kills.waits.get(page).copied().unwrap_or(0),
            kills.waits.values().sum::<u32>(),
        );
        let figures = format!("{free}MiB free, needs {}MiB", mib(self.required));
        if waits >= MAX_PAGE_WAITS || all >= MAX_WAITS {
            eprintln!("usnm memory check: {figures}, page {page} is left out");
            return Ok(Room::Short);
        }
        kills.waits.insert(page.to_owned(), waits + 1);
        kills.save(&self.work)?;
        let secs = retry_secs();
        eprintln!(
            "usnm memory check: {figures}; page {page} waits {secs}s ({}/{MAX_PAGE_WAITS})",
            waits + 1
        );
        temporary_exit(&self.work, secs, "not enough free memory to read a page")?;
        Ok(Room::Later)
    }

    /// Runs `read`, the reading of the page `page`, [`SETUP`] or [`ASSEMBLY`]. `None` means the
    /// engine was killed, the client has been asked to retry the task later, and the worker must
    /// return at once without recording the page. Otherwise the read's own result, where a kill
    /// for memory has the class `memory` ([`usnm_ocr_worker::engine::EngineFailure`]).
    pub async fn read<T>(
        &self,
        page: &str,
        read: impl Future<Output = anyhow::Result<T>>,
    ) -> anyhow::Result<Option<anyhow::Result<T>>> {
        let mut kills = Kills::load(&self.work);
        let boot = boot_id(&self.sources);
        let stopped = fs::remove_file(self.work.join(WRAPPER_STOPPED_FILE)).is_ok();
        let suspended = fs::remove_file(self.work.join(WRAPPER_SUSPENDED_FILE)).is_ok();
        if let Some(last) = kills.reading.take() {
            let then = kills.boot.take();
            if then.is_some() && boot.is_some() && then != boot {
                eprintln!("usnm memory check: the machine restarted while reading page {last}");
            } else if suspended {
                eprintln!("usnm memory check: the last run was stopped for BOINC, at page {last}");
            } else if stopped {
                kills.add(WRAPPER);
                eprintln!("usnm memory check: the wrapper stopped the last run, at page {last}");
            } else {
                kills.add(&last);
                eprintln!(
                    "usnm memory check: the last run was killed whole while reading page {last} ({}/{MAX_PAGE_KILLS})",
                    kills.of(&last)
                );
            }
            kills.save(&self.work)?;
        }
        let often = kills.of(page) >= MAX_PAGE_KILLS;
        if often && ![SETUP, ASSEMBLY].contains(&page) {
            return Ok(Some(Err(killed_whole(kills.of(page)))));
        }
        let asked = self.ask_first && !often && kills.total() < MAX_KILLS;
        let before = kill_counts(&self.sources);
        let result = if asked {
            kills.reading = Some(page.to_owned());
            kills.boot = boot;
            kills.save(&self.work)?;
            temporary_exit(&self.work, retry_secs(), KILLED_WHOLE)?;
            let _asking = Asking::start(&self.work)?;
            read.await
        } else {
            read.await
        };
        if asked {
            // Gone already if the client has just restarted the task around a paused container.
            match fs::remove_file(self.work.join(TEMPORARY_EXIT_FILE)) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                    return Err(e).context("removing the temporary exit")
                }
                _ => {}
            }
            kills.reading = None;
            kills.boot = None;
            kills.save(&self.work)?;
        }
        let error = match result {
            Err(e) if sigkilled(&e) => e,
            other => return Ok(Some(other)),
        };
        let by = killed_by(before, kill_counts(&self.sources));
        let error = match by {
            KilledBy::ContainerLimit => out_of_memory(OWN_LIMIT, error),
            KilledBy::Machine => out_of_memory("the machine or VM ran out", error),
            KilledBy::Memory => out_of_memory("the container's or the machine's", error),
            KilledBy::Unknown => error,
        };
        kills.add(page);
        kills.save(&self.work)?;
        let (n, total) = (kills.of(page), kills.total());
        if by == KilledBy::ContainerLimit || n >= MAX_PAGE_KILLS || total >= MAX_KILLS {
            return Ok(Some(Err(error)));
        }
        let secs = retry_secs();
        eprintln!(
            "usnm memory check: page {page}: {error:#}; deferring {secs}s via boinc_temporary_exit ({n}/{MAX_PAGE_KILLS})"
        );
        temporary_exit(
            &self.work,
            secs,
            "Tesseract was killed, probably for memory",
        )?;
        Ok(None)
    }
}

/// Puts the request back whenever it is gone, until dropped: the client deletes it when it
/// starts the task again, also around a container that was only paused. A thread of its own,
/// because a read also does long work without yielding.
struct Asking {
    request: PathBuf,
    stop: Option<mpsc::Sender<()>>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl Asking {
    fn start(work: &Path) -> anyhow::Result<Self> {
        let (stop, stopped) = mpsc::channel::<()>();
        let work = work.to_owned();
        let request = work.join(TEMPORARY_EXIT_FILE);
        let thread = std::thread::Builder::new()
            .name("usnm-retry-request".into())
            .spawn(move || {
                while stopped.recv_timeout(REQUEST_CHECK) == Err(mpsc::RecvTimeoutError::Timeout) {
                    if !work.join(TEMPORARY_EXIT_FILE).exists() {
                        if let Err(e) = temporary_exit(&work, retry_secs(), KILLED_WHOLE) {
                            eprintln!("usnm memory check: {e:#}");
                        }
                    }
                }
            })
            .context("starting the retry request's thread")?;
        Ok(Self {
            request,
            stop: Some(stop),
            thread: Some(thread),
        })
    }
}

impl Drop for Asking {
    /// Returns once the thread has ended, so it can't write the request after this. A read that
    /// panics takes its request with it: that is this program's fault, not a kill to retry.
    fn drop(&mut self) {
        drop(self.stop.take());
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
        if std::thread::panicking() {
            let _ = fs::remove_file(&self.request);
        }
    }
}

fn sigkilled(error: &anyhow::Error) -> bool {
    EngineFailure::from_error(error).is_some_and(|f| f.class == "signal" && f.signal == Some(9))
}

/// `error`, a SIGKILL, as the class `memory`.
fn out_of_memory(whose: &'static str, source: anyhow::Error) -> anyhow::Error {
    anyhow::Error::new(KilledForMemory { whose, source })
}

/// The reason in a request made before a read: the client logs it when the container is killed.
const KILLED_WHOLE: &str = "killed while reading a page";

/// The error of a page whose reads ended with the whole container `times` times. SIGKILL is how
/// it ended; that it was for memory is only likely, so it isn't given the class `memory`.
fn killed_whole(times: u32) -> anyhow::Error {
    let what = format!("the container was killed while reading this page, {times} times");
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        anyhow::Error::new(usnm_ocr_worker::engine::Exited {
            status: std::process::ExitStatus::from_raw(9),
            stderr: what,
        })
    }
    #[cfg(not(unix))]
    anyhow::anyhow!(what)
}

fn retry_secs() -> u32 {
    BACKOFF_SECS + jitter_from_clock() % (BACKOFF_JITTER_SECS + 1)
}

/// Spreads the retries of tasks that deferred together.
pub fn jitter_from_clock() -> u32 {
    let n = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos());
    n ^ std::process::id()
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    fn write(dir: &Path, rel: &str, body: &str) {
        let p = dir.join(rel);
        fs::create_dir_all(p.parent().unwrap()).unwrap();
        fs::write(p, body).unwrap();
    }

    fn sources(root: &Path) -> Sources {
        Sources {
            cgroup_v2: root.join("v2"),
            cgroup_v1: root.join("v1"),
            meminfo: root.join("meminfo"),
            boot_id: root.join("boot_id"),
        }
    }

    fn meminfo(root: &Path, kb: u64) {
        write(
            root,
            "meminfo",
            &format!("MemTotal:       4000000 kB\nMemFree: 1 kB\nMemAvailable:   {kb} kB\n"),
        );
    }

    #[test]
    fn cgroup_v2_headroom_is_limit_minus_use_less_inactive_cache() {
        let t = tempfile::tempdir().unwrap();
        write(t.path(), "v2/memory.max", "1610612736\n");
        write(t.path(), "v2/memory.current", "524288000\n");
        write(
            t.path(),
            "v2/memory.stat",
            "anon 1\ninactive_file 104857600\n",
        );
        let h = headroom(&sources(t.path())).unwrap();
        assert_eq!(h.bytes, 1_610_612_736 - (524_288_000 - 104_857_600));
        assert_eq!(h.limited_by, "cgroup");
        assert_eq!(h.meminfo, None);
    }

    #[test]
    fn an_unlimited_v2_cgroup_leaves_meminfo() {
        let t = tempfile::tempdir().unwrap();
        write(t.path(), "v2/memory.max", "max\n");
        write(t.path(), "v2/memory.current", "1\n");
        meminfo(t.path(), 2048);
        let h = headroom(&sources(t.path())).unwrap();
        assert_eq!((h.bytes, h.limited_by), (2048 * 1024, "meminfo"));
    }

    #[test]
    fn cgroup_v1_is_the_fallback() {
        let t = tempfile::tempdir().unwrap();
        write(t.path(), "v1/memory.limit_in_bytes", "1610612736\n");
        write(t.path(), "v1/memory.usage_in_bytes", "1073741824\n");
        write(t.path(), "v1/memory.stat", "total_inactive_file 0\n");
        let h = headroom(&sources(t.path())).unwrap();
        assert_eq!(h.bytes, 536_870_912);
    }

    #[test]
    fn a_v1_cgroup_without_a_limit_is_ignored() {
        let t = tempfile::tempdir().unwrap();
        write(
            t.path(),
            "v1/memory.limit_in_bytes",
            "9223372036854771712\n",
        );
        write(t.path(), "v1/memory.usage_in_bytes", "1\n");
        assert_eq!(headroom(&sources(t.path())), None);
    }

    #[test]
    fn the_smaller_of_cgroup_and_vm_wins() {
        let t = tempfile::tempdir().unwrap();
        write(t.path(), "v2/memory.max", "1610612736\n");
        write(t.path(), "v2/memory.current", "0\n");
        meminfo(t.path(), 300 * 1024);
        let h = headroom(&sources(t.path())).unwrap();
        assert_eq!((h.bytes, h.limited_by), (300 * MIB, "meminfo"));
        meminfo(t.path(), 4000 * 1024);
        let h = headroom(&sources(t.path())).unwrap();
        assert_eq!((h.bytes, h.limited_by), (1_610_612_736, "cgroup"));
    }

    #[test]
    fn enough_memory_starts_without_touching_the_slot() {
        let t = tempfile::tempdir().unwrap();
        let work = tempfile::tempdir().unwrap();
        write(t.path(), "v2/memory.max", "1610612736\n");
        write(t.path(), "v2/memory.current", "0\n");
        meminfo(t.path(), 4000 * 1024);
        let need = required_bytes(usnm_ocr_worker::engine::EngineKind::Tesseract);
        assert!(check(work.path(), &sources(t.path()), need, 7).unwrap());
        assert_eq!(fs::read_dir(work.path()).unwrap().count(), 0);
    }

    #[test]
    fn nothing_readable_starts() {
        let t = tempfile::tempdir().unwrap();
        let work = tempfile::tempdir().unwrap();
        assert!(check(work.path(), &sources(t.path()), 1 << 30, 0).unwrap());
        assert_eq!(fs::read_dir(work.path()).unwrap().count(), 0);
    }

    #[test]
    fn a_short_vm_defers_with_the_temporary_exit_file_and_counts_it() {
        let t = tempfile::tempdir().unwrap();
        let work = tempfile::tempdir().unwrap();
        write(t.path(), "v2/memory.max", "1610612736\n");
        write(t.path(), "v2/memory.current", "0\n");
        meminfo(t.path(), 200 * 1024);
        let need = required_bytes(usnm_ocr_worker::engine::EngineKind::Tesseract);
        assert!(!check(work.path(), &sources(t.path()), need, 50).unwrap());
        let file = fs::read_to_string(work.path().join(TEMPORARY_EXIT_FILE)).unwrap();
        let mut lines = file.lines();
        assert_eq!(lines.next(), Some("230"));
        assert!(lines.next().is_some_and(|r| !r.is_empty()));
        assert_eq!(deferred_count(work.path()), 1);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(work.path().join(TEMPORARY_EXIT_FILE))
                .unwrap()
                .permissions()
                .mode();
            assert_eq!(mode & 0o777, 0o644);
        }
        // Again: the count rises.
        assert!(!check(work.path(), &sources(t.path()), need, 0).unwrap());
        assert_eq!(deferred_count(work.path()), 2);
    }

    #[test]
    fn after_the_deferral_cap_the_task_starts_anyway() {
        let h = Headroom {
            bytes: MIB,
            limited_by: "meminfo",
            cgroup: None,
            meminfo: Some(MIB),
        };
        assert!(matches!(
            decide(Some(&h), 100 * MIB, MAX_DEFERS - 1, 0),
            Decision::Defer { .. }
        ));
        assert!(matches!(
            decide(Some(&h), 100 * MIB, MAX_DEFERS, 0),
            Decision::Start(_)
        ));
    }

    #[test]
    fn the_backoff_stays_within_its_window_and_the_log_is_one_line() {
        let h = Headroom {
            bytes: MIB,
            limited_by: "cgroup",
            cgroup: Some(MIB),
            meminfo: None,
        };
        for jitter in [0, 1, 119, 120, 121, u32::MAX] {
            let Decision::Defer { secs, line } = decide(Some(&h), 100 * MIB, 0, jitter) else {
                panic!("expected a deferral");
            };
            assert!((BACKOFF_SECS..=BACKOFF_SECS + BACKOFF_JITTER_SECS).contains(&secs));
            assert!(!line.contains('\n'));
        }
    }

    #[test]
    fn the_need_is_the_engine_estimate_plus_the_margin() {
        assert_eq!(
            required_bytes(usnm_ocr_worker::engine::EngineKind::Tesseract),
            (TESSERACT_NEED_MIB + MARGIN_MIB) * MIB
        );
    }

    /// A VM with `mib` MiB available, for a Tesseract job in the slot `work`.
    pub(crate) fn vm_with(work: &Path, figures: &Path, mib: u64) -> Memory {
        write(figures, "v2/memory.max", "1610612736\n");
        write(figures, "v2/memory.current", "0\n");
        events(figures, 0, 0);
        meminfo(figures, mib * 1024);
        Memory {
            work: work.to_owned(),
            sources: sources(figures),
            required: required_bytes(usnm_ocr_worker::engine::EngineKind::Tesseract),
            ask_first: true,
        }
    }

    /// Waits and kills are counted apart, and a page's don't use up another's.
    #[test]
    fn a_page_that_waited_too_often_is_left_out_and_the_next_one_may_wait() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 100);
        for page in 0..MAX_WAITS / MAX_PAGE_WAITS {
            for _ in 0..MAX_PAGE_WAITS {
                let room = memory.gate_page(&format!("p{page}")).unwrap();
                assert_eq!(room, Room::Later);
                fs::remove_file(work.path().join(TEMPORARY_EXIT_FILE)).unwrap();
            }
            let room = memory.gate_page(&format!("p{page}")).unwrap();
            assert_eq!(room, Room::Short);
        }
        // The task's own limit.
        assert_eq!(memory.gate_page("new").unwrap(), Room::Short);
        assert!(!work.path().join(TEMPORARY_EXIT_FILE).exists());
        // Short only while it is.
        meminfo(figures.path(), 8000 * 1024);
        assert_eq!(memory.gate_page("new").unwrap(), Room::Enough);
        let mut kills = Kills::load(work.path());
        for _ in 0..MAX_KILLS {
            kills.add("other");
        }
        kills.save(work.path()).unwrap();
        assert_eq!(memory.gate_page("new").unwrap(), Room::Short);
    }

    fn events(figures: &Path, oom: u64, oom_kill: u64) {
        write(
            figures,
            "v2/memory.events",
            &format!("low 0\nhigh 0\nmax 0\noom {oom}\noom_kill {oom_kill}\n"),
        );
    }

    #[cfg(unix)]
    pub(crate) fn sigkilled() -> anyhow::Error {
        use std::os::unix::process::ExitStatusExt;
        anyhow::Error::new(usnm_ocr_worker::engine::Exited {
            status: std::process::ExitStatus::from_raw(9),
            stderr: String::new(),
        })
    }

    #[cfg(unix)]
    fn class(error: &anyhow::Error) -> String {
        EngineFailure::from_error(error).unwrap().class
    }

    /// The counts are the ones a kernel left when a VM ran out with each container inside its
    /// limit: `oom_kill` rises and `oom` doesn't.
    #[cfg(unix)]
    #[tokio::test]
    async fn an_engine_killed_for_the_vms_memory_is_retried_then_fails_as_memory() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 4000);
        let exit = work.path().join(TEMPORARY_EXIT_FILE);
        for run in 1..=u64::from(MAX_PAGE_KILLS) {
            let read = async {
                events(figures.path(), 0, run);
                Err::<(), _>(sigkilled())
            };
            let got = memory.read("p1", read).await.unwrap();
            if run < u64::from(MAX_PAGE_KILLS) {
                assert!(got.is_none(), "run {run}");
                let secs = fs::read_to_string(&exit).unwrap();
                let secs: u32 = secs.lines().next().unwrap().parse().unwrap();
                assert!((BACKOFF_SECS..=BACKOFF_SECS + BACKOFF_JITTER_SECS).contains(&secs));
                fs::remove_file(&exit).unwrap();
            } else {
                assert_eq!(class(&got.unwrap().unwrap_err()), "memory");
                assert!(!exit.exists());
            }
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_page_over_the_containers_own_limit_fails_at_once_as_memory() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 4000);
        let read = async {
            events(figures.path(), 2, 1);
            // As a read's error arrives: inside the engine's own.
            let e: usnm_ocr_worker::engine::EngineError = sigkilled().into();
            Err::<(), _>(e.into())
        };
        let error = memory.read("p1", read).await.unwrap().unwrap().unwrap_err();
        assert_eq!(class(&error), "memory");
        assert!(error.to_string().contains("own limit"), "{error}");
        // The kill itself is still there, for the text and for the failure record.
        assert!(format!("{error:#}").contains("signal: 9"), "{error:#}");
        assert_eq!(EngineFailure::from_error(&error).unwrap().signal, Some(9));
        assert!(!work.path().join(TEMPORARY_EXIT_FILE).exists());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_kill_the_kernel_did_not_count_stays_a_signal() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 4000);
        for _ in 1..MAX_PAGE_KILLS {
            let read = async { Err::<(), _>(sigkilled()) };
            assert!(memory.read("p1", read).await.unwrap().is_none());
        }
        let read = async { Err::<(), _>(sigkilled()) };
        let error = memory.read("p1", read).await.unwrap().unwrap().unwrap_err();
        assert_eq!(class(&error), "signal");
    }

    #[tokio::test]
    async fn other_results_pass_through_and_leave_no_request() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        let exit = work.path().join(TEMPORARY_EXIT_FILE);
        let read = async {
            assert!(exit.exists(), "asked before the read");
            Ok(7)
        };
        assert_eq!(memory.read("p1", read).await.unwrap().unwrap().unwrap(), 7);
        assert!(!exit.exists());
        let read = async { Err::<(), _>(anyhow::anyhow!("bad ALTO")) };
        let error = memory.read("p1", read).await.unwrap().unwrap().unwrap_err();
        assert_eq!(error.to_string(), "bad ALTO");
        assert!(!exit.exists());
        assert_eq!(Kills::load(work.path()), Kills::default());
    }

    /// A run killed whole never returns from its read: the request is in the slot, and the next
    /// run counts it.
    #[tokio::test]
    async fn a_container_killed_whole_is_retried_then_the_page_fails() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        let exit = work.path().join(TEMPORARY_EXIT_FILE);
        for run in 1..=MAX_PAGE_KILLS {
            let killed = memory.read("p1", std::future::pending::<anyhow::Result<()>>());
            let ended = tokio::time::timeout(std::time::Duration::from_millis(20), killed).await;
            assert!(ended.is_err(), "run {run}");
            assert!(exit.exists(), "run {run}");
            fs::remove_file(&exit).unwrap();
        }
        let read = async { anyhow::Ok(()) };
        let error = memory.read("p1", read).await.unwrap().unwrap().unwrap_err();
        assert!(error.to_string().contains("killed"), "{error}");
        #[cfg(unix)]
        assert_eq!(class(&error), "signal");
        assert!(!exit.exists());
        // The next page is read as usual.
        let read = async { anyhow::Ok(()) };
        assert!(memory.read("p2", read).await.unwrap().unwrap().is_ok());
    }

    /// cgroup v1 counts kills but not whose limit was hit: memory, and worth a retry.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_kill_counted_by_cgroup_v1_is_memory_and_retried() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 4000);
        fs::remove_file(figures.path().join("v2/memory.events")).unwrap();
        let control = |kills: u32| {
            write(
                figures.path(),
                "v1/memory.oom_control",
                &format!("oom_kill_disable 0\nunder_oom 0\noom_kill {kills}\n"),
            );
        };
        control(0);
        for run in 1..=MAX_PAGE_KILLS {
            let read = async {
                control(run);
                Err::<(), _>(sigkilled())
            };
            let got = memory.read("p1", read).await.unwrap();
            assert_eq!(got.is_none(), run < MAX_PAGE_KILLS, "run {run}");
            if let Some(result) = got {
                let error = result.unwrap_err();
                assert_eq!(class(&error), "memory");
                assert!(!error.to_string().contains("own limit"), "{error}");
            }
        }
    }

    /// A Mac shut down while a page is read has killed nothing for memory.
    #[tokio::test]
    async fn a_restarted_machine_is_not_counted_as_a_kill() {
        let (figures, work) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let memory = vm_with(work.path(), figures.path(), 4000);
        for boot in 0..=MAX_PAGE_KILLS {
            write(figures.path(), "boot_id", &format!("boot-{boot}\n"));
            let stopped = memory.read("p1", std::future::pending::<anyhow::Result<()>>());
            assert!(tokio::time::timeout(Duration::from_millis(20), stopped)
                .await
                .is_err());
        }
        assert_eq!(Kills::load(work.path()).of("p1"), 0);
        write(figures.path(), "boot_id", "last\n");
        let read = async { anyhow::Ok(()) };
        assert!(memory.read("p1", read).await.unwrap().unwrap().is_ok());
        assert_eq!(Kills::load(work.path()), Kills::default());
    }

    /// The client quits and starts again during a page: it deletes the request and unpauses the
    /// same container, whose read is still going on.
    #[tokio::test]
    async fn a_request_the_client_deleted_during_a_read_is_put_back() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        let exit = work.path().join(TEMPORARY_EXIT_FILE);
        let read = async {
            fs::remove_file(&exit).unwrap();
            // Without yielding, as while a scan is decoded.
            for _ in 0..30_000 {
                if exit.exists() {
                    return anyhow::Ok(());
                }
                std::thread::sleep(Duration::from_millis(1));
            }
            anyhow::bail!("the request was not put back")
        };
        assert!(memory.read("p1", read).await.unwrap().unwrap().is_ok());
        assert!(!exit.exists());
    }

    /// A crash of the worker is reported as one, not retried as a kill.
    #[tokio::test]
    async fn a_read_that_panics_leaves_no_request() {
        let work = tempfile::tempdir().unwrap();
        let slot = work.path().to_owned();
        let run = tokio::spawn(async move {
            let memory = Memory::unreadable(&slot);
            let read = async {
                assert!(slot.join(TEMPORARY_EXIT_FILE).exists());
                panic!("a fault in the worker");
                #[allow(unreachable_code)]
                anyhow::Ok(())
            };
            memory.read("p1", read).await.map(|_| ())
        });
        let error = run.await.unwrap_err().into_panic();
        assert_eq!(error.downcast_ref(), Some(&"a fault in the worker"));
        assert!(!work.path().join(TEMPORARY_EXIT_FILE).exists());
    }

    /// `docker_wrapper` kills the container when it can't get its status: that isn't the page's.
    #[tokio::test]
    async fn a_run_the_wrapper_stopped_is_not_charged_to_the_page() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        for _ in 0..=MAX_PAGE_KILLS {
            let stopped = memory.read("p1", std::future::pending::<anyhow::Result<()>>());
            assert!(tokio::time::timeout(Duration::from_millis(20), stopped)
                .await
                .is_err());
            fs::write(work.path().join(WRAPPER_STOPPED_FILE), "").unwrap();
        }
        let read = async { anyhow::Ok(()) };
        assert!(memory.read("p1", read).await.unwrap().unwrap().is_ok());
        let kills = Kills::load(work.path());
        assert_eq!((kills.of("p1"), kills.total()), (0, MAX_PAGE_KILLS + 1));
        assert!(!work.path().join(WRAPPER_STOPPED_FILE).exists());
    }

    /// It also does when BOINC is suspended and it can't pause or freeze it: that counts nowhere.
    #[tokio::test]
    async fn a_run_stopped_for_a_suspend_is_not_counted() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        for _ in 0..=MAX_KILLS {
            let stopped = memory.read("p1", std::future::pending::<anyhow::Result<()>>());
            assert!(tokio::time::timeout(Duration::from_millis(20), stopped)
                .await
                .is_err());
            fs::write(work.path().join(WRAPPER_SUSPENDED_FILE), "").unwrap();
        }
        let read = async { anyhow::Ok(()) };
        assert!(memory.read("p1", read).await.unwrap().unwrap().is_ok());
        let kills = Kills::load(work.path());
        assert_eq!((kills.of("p1"), kills.total()), (0, 0));
        assert!(!work.path().join(WRAPPER_SUSPENDED_FILE).exists());
    }

    /// Loading a bundle that is killed too often goes on without a request: it fails no page.
    #[tokio::test]
    async fn setup_killed_too_often_is_tried_once_more_without_a_request() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        let mut kills = Kills::default();
        for _ in 0..MAX_PAGE_KILLS {
            kills.add(SETUP);
        }
        kills.save(work.path()).unwrap();
        let load = async {
            assert!(!work.path().join(TEMPORARY_EXIT_FILE).exists());
            anyhow::Ok(())
        };
        assert!(memory.read(SETUP, load).await.unwrap().unwrap().is_ok());
    }

    #[tokio::test]
    async fn after_the_tasks_cap_a_kill_is_no_longer_retried() {
        let work = tempfile::tempdir().unwrap();
        let memory = Memory::unreadable(work.path());
        let mut kills = Kills::default();
        for page in 0..MAX_KILLS {
            kills.add(&format!("p{page}"));
        }
        kills.save(work.path()).unwrap();
        let read = async {
            assert!(!work.path().join(TEMPORARY_EXIT_FILE).exists());
            anyhow::Ok(())
        };
        assert!(memory.read("new", read).await.unwrap().unwrap().is_ok());
    }
}
