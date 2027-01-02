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

/// Times this task has waited for other programs to free GPU memory, and the crops it had read
/// then; kept in the slot across restarts.
pub(crate) const GPU_BUSY_FILE: &str = "usnm_gpu_busy";
/// A task that has read nothing loses nothing by ending: an hour, in short waits, outlasts a
/// program that is closing or another task that is finishing.
const GPU_BUSY_NEW: Wait = Wait { max: 4, secs: 900 };
/// A task with saved readings waits out an evening of games or a working day (12 hours). The
/// client aborts a task after 100 temporary exits of any kind, so the waits are longer, not more.
const GPU_BUSY_SAVED: Wait = Wait {
    max: 24,
    secs: 1800,
};

/// How often a task may be postponed for one reason, and for how long each time.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Wait {
    pub(crate) max: u32,
    pub(crate) secs: u32,
}

/// The assigned GPU is large enough, but other programs hold its memory now. Ending the task
/// would throw away what it has read, so it waits, and BOINC Manager shows the volunteer why.
/// `saved` is the number of crops the checkpoint holds. The count starts again only when crops
/// were read since the last wait, so a card that stays busy still ends the task. Returns the
/// attempt number and the wait, or `None` once the attempts are used and the refusal must stand
/// as `no_gpu`.
pub(crate) fn postpone_gpu_busy(
    work: &Path,
    free: u64,
    need: u64,
    saved: usize,
) -> anyhow::Result<Option<(u32, Wait)>> {
    let wait = if saved > 0 {
        GPU_BUSY_SAVED
    } else {
        GPU_BUSY_NEW
    };
    let counter = work.join(GPU_BUSY_FILE);
    let text = std::fs::read_to_string(&counter).unwrap_or_default();
    let mut fields = text.split_whitespace();
    let used = fields.next().and_then(|n| n.parse().ok()).unwrap_or(0u32);
    let saved_then = fields.next().and_then(|n| n.parse().ok()).unwrap_or(0usize);
    let used = if saved > saved_then { 0 } else { used };
    if used >= wait.max {
        return Ok(None);
    }
    let attempt = used + 1;
    write_atomic(&counter, format!("{attempt} {saved}\n").as_bytes())?;
    request_restart(
        work,
        wait.secs,
        &format!(
            "GPU memory in use by other programs: {free} MiB free, {need} MiB needed (try {attempt}/{})",
            wait.max
        ),
    )?;
    Ok(Some((attempt, wait)))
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
/// task after `secs`, or returns `None` when `max` have been used.
fn postpone(
    work: &Path,
    counter: &str,
    max: u32,
    secs: u32,
    reason: &str,
) -> anyhow::Result<Option<u32>> {
    let counter = work.join(counter);
    let used = std::fs::read_to_string(&counter)
        .ok()
        .and_then(|s| s.trim().parse::<u32>().ok())
        .unwrap_or(0);
    if used >= max {
        return Ok(None);
    }
    let attempt = used + 1;
    write_atomic(&counter, format!("{attempt}\n").as_bytes())?;
    request_restart(work, secs, &format!("{reason} {attempt}/{max})"))?;
    Ok(Some(attempt))
}

/// Asks the client to restart the task after `secs`; BOINC Manager shows `reason` meanwhile.
fn request_restart(work: &Path, secs: u32, reason: &str) -> anyhow::Result<()> {
    write_atomic(
        &work.join(TEMPORARY_EXIT_FILE),
        format!("{secs}\n{reason}\n").as_bytes(),
    )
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

    /// A card that stays busy ends the task, however often it is asked. Only new readings start
    /// the count again: a run that read nothing more must not.
    #[test]
    fn a_busy_gpu_is_waited_for_longer_with_saved_readings_and_never_for_ever() {
        let tmp = tempfile::tempdir().unwrap();
        let tries = |saved| {
            let mut n = 0;
            while let Some((attempt, wait)) =
                postpone_gpu_busy(tmp.path(), 536, 7000, saved).unwrap()
            {
                n += 1;
                assert_eq!(attempt, n);
                assert_eq!(
                    std::fs::read_to_string(tmp.path().join(TEMPORARY_EXIT_FILE)).unwrap(),
                    format!(
                        "{}\nGPU memory in use by other programs: 536 MiB free, 7000 MiB needed \
                         (try {n}/{})\n",
                        wait.secs, wait.max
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
}
