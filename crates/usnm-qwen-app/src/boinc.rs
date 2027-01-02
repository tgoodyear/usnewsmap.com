//! The BOINC client's side of the slot: the control channel, `init_data.xml`, and the
//! runtime the client runs the app under.
use std::{fmt::Write as _, path::Path};
use usnm_ocr_contract::surya::Host;
use usnm_ocr_quality::slot::{resolve_slot_file, write_atomic, BoincControl, Diag};

/// The file `boinc_temporary_exit()` writes: the client restarts the task after the delay
/// instead of reporting it (BOINC `api/boinc_api.cpp`, `client/app_control.cpp`).
pub(crate) const TEMPORARY_EXIT_FILE: &str = "boinc_temporary_exit";
/// Device-probe timeouts this task has already postponed for; kept in the slot across restarts.
pub(crate) const PROBE_TIMEOUTS_FILE: &str = "usnm_gpu_probe_timeouts";
pub(crate) const MAX_PROBE_POSTPONES: u32 = 3;
pub(crate) const PROBE_POSTPONE_SECS: u32 = 120;

/// Tasks postponed because their NVIDIA or AMD GPU was not listed; kept in the slot across restarts.
pub(crate) const DRIVER_MISSING_FILE: &str = "usnm_gpu_driver_missing";
pub(crate) const MAX_DRIVER_POSTPONES: u32 = 3;
pub(crate) const DRIVER_POSTPONE_SECS: u32 = 7200;

/// Temporary exits of every kind this task has asked for; kept in the slot across restarts.
pub(crate) const TEMPORARY_EXITS_FILE: &str = "usnm_temporary_exits";
/// How often this task was started; kept in the slot across restarts.
pub(crate) const STARTS_FILE: &str = "usnm_starts";
/// The client aborts a task at its 101st temporary exit, whatever the reasons were and however
/// much was read between them, and it adds exits the app did not ask for (a lost heartbeat) to
/// the same count. This is under that, so the app ends the task itself.
pub(crate) const MAX_TASK_EXITS: u32 = 90;

/// Since when this task has waited for other programs to free GPU memory (Unix seconds), how
/// often it has asked, and the crops it had read then; kept in the slot across restarts.
pub(crate) const GPU_BUSY_FILE: &str = "usnm_gpu_busy";
/// A task that has read nothing loses nothing by ending: an hour, in short waits, outlasts a
/// program that is closing or another task that is finishing.
const GPU_BUSY_NEW: Wait = Wait { min: 4, secs: 900 };
/// A task with saved readings waits out an evening of games or a working day (12 hours). The
/// waits are longer, not more, because of [`MAX_TASK_EXITS`].
const GPU_BUSY_SAVED: Wait = Wait {
    min: 24,
    secs: 1800,
};

/// How long a task waits for one reason: `secs` at a time, until it has both asked `min` times
/// and waited as long as `min` full waits take. The client may end a wait early (another GPU
/// task finished), so a count alone would run out too soon; a computer that was off or asleep
/// would use up a time limit alone.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Wait {
    pub(crate) min: u32,
    pub(crate) secs: u32,
}

impl Wait {
    fn is_over(self, asked: u32, waited_secs: u64) -> bool {
        asked >= self.min && waited_secs >= u64::from(self.min) * u64::from(self.secs)
    }
}

/// The assigned GPU is large enough, but other programs hold its memory now. Ending the task
/// would throw away what it has read, so it waits, and BOINC Manager shows the volunteer why.
/// `saved` is the number of crops the checkpoint holds. The wait starts again only when crops
/// were read since the last one, so a card that stays busy still ends the task. Returns the
/// attempt number and the wait, or `None` once the wait is over and the refusal must stand as
/// `no_gpu`.
pub(crate) fn postpone_gpu_busy(
    work: &Path,
    free: u64,
    need: u64,
    saved: usize,
) -> anyhow::Result<Option<(u32, Wait)>> {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    postpone_gpu_busy_at(work, free, need, saved, now)
}

fn postpone_gpu_busy_at(
    work: &Path,
    free: u64,
    need: u64,
    saved: usize,
    now: u64,
) -> anyhow::Result<Option<(u32, Wait)>> {
    let wait = if saved > 0 {
        GPU_BUSY_SAVED
    } else {
        GPU_BUSY_NEW
    };
    let state = work.join(GPU_BUSY_FILE);
    let text = std::fs::read_to_string(&state).unwrap_or_default();
    let fields: Vec<u64> = text
        .split_whitespace()
        .map_while(|n| n.parse().ok())
        .collect();
    let (since, asked) = match fields[..] {
        [since, asked, saved_then] if saved as u64 <= saved_then => {
            (since, u32::try_from(asked).unwrap_or(u32::MAX))
        }
        _ => (now, 0),
    };
    if wait.is_over(asked, now.saturating_sub(since)) {
        return Ok(None);
    }
    let attempt = asked.saturating_add(1);
    write_atomic(&state, format!("{since} {attempt} {saved}\n").as_bytes())?;
    let reason = format!(
        "GPU memory in use by other programs: {free} MiB free, {need} MiB needed (try {attempt})"
    );
    Ok(request_restart(work, wait.secs, &reason)?.then_some((attempt, wait)))
}

/// After a GPU device probe timed out, asks the client to restart the task later, as
/// `boinc_temporary_exit()` does. The timed-out probe has read the driver libraries into the page
/// cache, so the restart usually lists the device at once (#1252). Returns the attempt number, or
/// `None` once [`MAX_PROBE_POSTPONES`] have been used and the timeout must stand as `no_gpu`.
pub(crate) fn postpone_probe_timeout(work: &Path) -> anyhow::Result<Option<u32>> {
    postpone(
        work,
        PROBE_TIMEOUTS_FILE,
        MAX_PROBE_POSTPONES,
        PROBE_POSTPONE_SECS,
        "GPU driver still loading (device probe timed out",
    )
}

/// BOINC assigned an NVIDIA GPU that Vulkan does not list, as after a driver update that waits
/// for a restart of the computer, or an AMD GPU that OpenCL does not list, as after a GPU was
/// switched off or unplugged while BOINC ran: the client looks for GPUs only when it starts.
/// Every task would fail within a second, so the task waits instead, and BOINC Manager shows the
/// volunteer why. Returns the attempt number, or `None` once
/// [`MAX_DRIVER_POSTPONES`] have been used and the refusal must stand as `no_gpu`.
pub(crate) fn postpone_driver_missing(work: &Path, amd: bool) -> anyhow::Result<Option<u32>> {
    postpone(
        work,
        DRIVER_MISSING_FILE,
        MAX_DRIVER_POSTPONES,
        DRIVER_POSTPONE_SECS,
        if amd {
            "AMD GPU no longer available; restarting BOINC may help (try"
        } else {
            "NVIDIA Vulkan driver not available; restarting the computer may help (try"
        },
    )
}

/// Counts one more postponement in the slot's `counter` file and asks the client to restart the
/// task after `secs`, or returns `None` when `max` have been used, or all the task may have.
fn postpone(
    work: &Path,
    counter: &str,
    max: u32,
    secs: u32,
    reason: &str,
) -> anyhow::Result<Option<u32>> {
    let counter = work.join(counter);
    let used = read_count(&counter);
    if used >= max {
        return Ok(None);
    }
    let attempt = used + 1;
    write_atomic(&counter, format!("{attempt}\n").as_bytes())?;
    Ok(request_restart(work, secs, &format!("{reason} {attempt}/{max})"))?.then_some(attempt))
}

fn read_count(path: &Path) -> u32 {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(0)
}

/// Counts this start of the task, for [`request_restart`].
pub(crate) fn count_start(work: &Path) -> anyhow::Result<()> {
    let starts = work.join(STARTS_FILE);
    let n = read_count(&starts).saturating_add(1);
    write_atomic(&starts, format!("{n}\n").as_bytes())
}

/// Takes this start back after a `<quit/>`: the client starts such a task again without counting
/// an exit. Not when the app had already asked for a temporary exit, which the client counts.
pub(crate) fn forget_quit_start(work: &Path) -> anyhow::Result<()> {
    if work.join(TEMPORARY_EXIT_FILE).exists() {
        return Ok(());
    }
    let starts = work.join(STARTS_FILE);
    let n = read_count(&starts).saturating_sub(1);
    write_atomic(&starts, format!("{n}\n").as_bytes())
}

/// Asks the client to restart the task after `secs`; BOINC Manager shows `reason` meanwhile.
/// Every temporary exit goes through here. Returns `false`, and asks for nothing, once the task
/// has had [`MAX_TASK_EXITS`]. The count is saved first, or a lost save would let it go on for ever.
///
/// The client does not tell the app its own count, so every earlier start stands for one exit,
/// except after a quit the client asked for ([`forget_quit_start`]). A sudden restart of the
/// computer counts here though not at the client, which only ends the waiting sooner.
pub(crate) fn request_restart(work: &Path, secs: u32, reason: &str) -> anyhow::Result<bool> {
    let counter = work.join(TEMPORARY_EXITS_FILE);
    let used = read_count(&counter);
    let earlier_starts = read_count(&work.join(STARTS_FILE)).saturating_sub(1);
    if used.max(earlier_starts) >= MAX_TASK_EXITS {
        return Ok(false);
    }
    write_atomic(&counter, format!("{}\n", used + 1).as_bytes())?;
    write_atomic(
        &work.join(TEMPORARY_EXIT_FILE),
        format!("{secs}\n{reason}\n").as_bytes(),
    )?;
    Ok(true)
}

pub(crate) fn start_boinc_control(work: &Path) -> BoincControl {
    let control = BoincControl::start(work);
    #[cfg(unix)]
    {
        use usnm_ocr_quality::slot::ChildAction;
        control.set_child_hook(Some(std::sync::Arc::new(|pgid, action| {
            let sig = match action {
                ChildAction::Suspend => rustix::process::Signal::STOP,
                ChildAction::Resume => rustix::process::Signal::CONT,
                // SIGTERM, then SIGKILL if the server is still there after the grace: a server
                // hung in its teardown would otherwise hold a request open until the deadline.
                ChildAction::Terminate => {
                    crate::shutdown::terminate_group(pgid, crate::shutdown::SHUTDOWN_GRACE);
                    return;
                }
            };
            if let Some(pid) = rustix::process::Pid::from_raw(pgid as i32) {
                let _ = rustix::process::kill_process_group(pid, sig);
            }
        })));
    }
    control
}

pub(crate) fn tag<'a>(xml: &'a str, name: &str) -> Option<&'a str> {
    let open = format!("<{name}>");
    let start = xml.find(&open)? + open.len();
    let end = xml[start..].find(&format!("</{name}>"))? + start;
    Some(xml[start..end].trim())
}

const INIT_FIELDS: [&str; 10] = [
    "major_version",
    "minor_version",
    "release",
    "app_version",
    "plan_class",
    "gpu_type",
    "gpu_device_num",
    "gpu_opencl_dev_index",
    "ncpus",
    "rsc_memory_bound",
];

pub(crate) fn boinc_info(work: &Path, host: &mut Host, diag: &mut Diag) {
    let init_path = resolve_slot_file(work, "init_data.xml");
    let Ok(xml) = std::fs::read_to_string(init_path) else {
        diag.section("boinc", "no init_data.xml in the slot", 256);
        return;
    };
    let mut body = String::new();
    for f in INIT_FIELDS {
        if let Some(v) = tag(&xml, f) {
            if v.len() <= 32
                && v.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
            {
                let _ = writeln!(body, "{f}: {v}");
            }
        }
    }
    if let (Some(a), Some(b), Some(c)) = (
        tag(&xml, "major_version"),
        tag(&xml, "minor_version"),
        tag(&xml, "release"),
    ) {
        host.boinc_client = Some(format!("{a}.{b}.{c}")).filter(|s| s.len() <= 32);
    }
    host.plan_class = tag(&xml, "plan_class")
        .filter(|s| s.len() <= 32)
        .map(str::to_owned);
    host.gpu_type = tag(&xml, "gpu_type")
        .filter(|s| s.len() <= 32)
        .map(str::to_owned);
    host.gpu_device_num = tag(&xml, "gpu_device_num").and_then(|s| s.parse().ok());
    host.ncpus = tag(&xml, "ncpus").and_then(|s| s.parse().ok());
    diag.section("boinc (init_data.xml, selected fields)", &body, 2048);
}

pub(crate) fn runtime_info(host: &mut Host, diag: &mut Diag) {
    let mut body = String::new();
    if let Ok(env) = std::fs::read_to_string("/run/.containerenv") {
        for l in env.lines() {
            if let Some(v) = l.strip_prefix("engine=") {
                let v = v.trim_matches('"');
                host.runtime = Some(v.chars().take(32).collect());
                let _ = writeln!(body, "engine: {v}");
            }
            if let Some(v) = l.strip_prefix("rootless=") {
                host.rootless = Some(v.trim() == "1");
                let _ = writeln!(body, "rootless: {v}");
            }
        }
    } else if Path::new("/.dockerenv").exists() {
        host.runtime = Some("docker".into());
        body.push_str("engine: docker (/.dockerenv)\n");
    } else {
        let rt = format!("native-{}-{}", std::env::consts::OS, std::env::consts::ARCH);
        host.runtime = Some(rt.chars().take(32).collect());
        let _ = writeln!(body, "engine: {rt}");
    }
    host.cpu_threads = std::thread::available_parallelism()
        .ok()
        .and_then(|n| u32::try_from(n.get()).ok());
    let _ = writeln!(body, "available parallelism: {:?}", host.cpu_threads);
    diag.section("runtime", &body, 2048);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn probe_timeouts_postpone_in_the_boinc_format_a_bounded_number_of_times() {
        let tmp = tempfile::tempdir().unwrap();
        for attempt in 1..=MAX_PROBE_POSTPONES {
            assert_eq!(postpone_probe_timeout(tmp.path()).unwrap(), Some(attempt));
            let file = std::fs::read_to_string(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap();
            let mut lines = file.lines();
            assert_eq!(lines.next(), Some("120"));
            assert_eq!(
                lines.next().map(str::to_owned),
                Some(format!(
                    "GPU driver still loading (device probe timed out {attempt}/3)"
                ))
            );
            assert_eq!(lines.next(), None, "not a user notice");
            std::fs::remove_file(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap();
        }
        assert_eq!(postpone_probe_timeout(tmp.path()).unwrap(), None);
        assert!(!tmp.path().join(TEMPORARY_EXIT_FILE).exists());
        std::fs::write(tmp.path().join(PROBE_TIMEOUTS_FILE), "99\n").unwrap();
        assert_eq!(postpone_probe_timeout(tmp.path()).unwrap(), None);
    }

    /// A card that stays busy ends the task. Only new readings start the wait again: a run that
    /// read nothing more must not.
    #[test]
    fn a_busy_gpu_is_waited_for_longer_with_saved_readings_and_never_for_ever() {
        let tmp = tempfile::tempdir().unwrap();
        let mut now = 1_000_000;
        // Restarts on time, as the client was asked to.
        let mut tries = |saved| {
            let mut n = 0;
            while let Some((attempt, wait)) =
                postpone_gpu_busy_at(tmp.path(), 536, 7000, saved, now).unwrap()
            {
                n += 1;
                now += u64::from(wait.secs);
                assert_eq!(attempt, n);
                assert_eq!(
                    std::fs::read_to_string(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap(),
                    format!(
                        "{}\nGPU memory in use by other programs: 536 MiB free, 7000 MiB needed \
                         (try {n})\n",
                        wait.secs
                    )
                );
            }
            n
        };
        assert_eq!(tries(0), 4);
        assert_eq!(tries(0), 0);
        assert_eq!(tries(167), 24);
        assert_eq!(tries(167), 0);
        assert_eq!(tries(168), 24);
        // A checkpoint that was lost is no progress.
        assert_eq!(tries(0), 0);
    }

    /// The client restarts a waiting task early when another GPU task finishes, and a computer
    /// can be off for a night: neither may use up the wait.
    #[test]
    fn neither_early_restarts_nor_a_night_off_end_the_wait_for_a_busy_gpu() {
        let tmp = tempfile::tempdir().unwrap();
        let ask = |now| postpone_gpu_busy_at(tmp.path(), 536, 7000, 9, now).unwrap();
        for n in 0..40 {
            assert!(ask(1_000_000 + n * 60).is_some(), "early restart {n}");
        }
        assert!(ask(1_000_000 + 12 * 3600).is_none());

        std::fs::remove_file(tmp.path().join(GPU_BUSY_FILE)).unwrap();
        assert!(ask(1_000_000).is_some());
        assert!(ask(1_000_000 + 20 * 3600).is_some());
        // A clock that was set back must not panic or end it.
        assert!(ask(5).is_some());
    }

    /// A lost heartbeat ends the app without a request, and the client counts it all the same.
    #[test]
    fn starts_that_were_not_asked_for_count_toward_the_clients_limit() {
        let tmp = tempfile::tempdir().unwrap();
        for _ in 0..MAX_TASK_EXITS {
            count_start(tmp.path()).unwrap();
        }
        assert!(request_restart(tmp.path(), 60, "busy").unwrap());
        std::fs::remove_file(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap();
        count_start(tmp.path()).unwrap();
        assert!(!request_restart(tmp.path(), 60, "busy").unwrap());
        assert!(!tmp.path().join(TEMPORARY_EXIT_FILE).exists());
    }

    /// The client counts temporary exits of every kind together, and never starts again.
    #[test]
    fn all_temporary_exits_together_stay_under_the_clients_limit() {
        let tmp = tempfile::tempdir().unwrap();
        let mut asked = 0;
        for saved in 1.. {
            assert_eq!(postpone_probe_timeout(tmp.path()).unwrap().is_some(), {
                let more = saved <= MAX_PROBE_POSTPONES as usize;
                asked += u32::from(more);
                more
            });
            // New readings each time, so the busy wait itself never ends.
            if postpone_gpu_busy_at(tmp.path(), 536, 7000, saved, 1_000_000)
                .unwrap()
                .is_none()
            {
                break;
            }
            asked += 1;
        }
        assert_eq!(asked, MAX_TASK_EXITS);
        std::fs::remove_file(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap();
        assert_eq!(postpone_driver_missing(tmp.path(), false).unwrap(), None);
        assert!(crate::retry::write_temporary_exit(tmp.path(), 1, 3, "broken").is_err());
        assert!(!tmp.path().join(TEMPORARY_EXIT_FILE).exists());
    }
}
