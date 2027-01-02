//! How long the task has worked, without the time BOINC had it suspended.
use std::time::{Duration, Instant};
use usnm_ocr_quality::slot::BoincControl;

/// Counts a run of the task on top of the time its earlier runs used.
pub(crate) struct ActiveClock<'a> {
    control: &'a BoincControl,
    earlier: Duration,
    started: Instant,
    suspended_before: Duration,
}

impl<'a> ActiveClock<'a> {
    pub(crate) fn start(control: &'a BoincControl, earlier_ms: u64) -> Self {
        Self {
            control,
            earlier: Duration::from_millis(earlier_ms),
            suspended_before: control.suspended_for(),
            started: Instant::now(),
        }
    }

    /// The time worked since [`Self::start`].
    pub(crate) fn this_run(&self) -> Duration {
        let suspended = self.control.suspended_for();
        (self.started.elapsed()).saturating_sub(suspended.saturating_sub(self.suspended_before))
    }

    /// The time worked over all runs of the task.
    pub(crate) fn total(&self) -> Duration {
        self.earlier.saturating_add(self.this_run())
    }

    pub(crate) fn this_run_ms(&self) -> u64 {
        millis(self.this_run())
    }

    pub(crate) fn total_ms(&self) -> u64 {
        millis(self.total())
    }
}

pub(crate) fn millis(d: Duration) -> u64 {
    u64::try_from(d.as_millis()).unwrap_or(u64::MAX)
}

/// Waits while BOINC has the task suspended, until it resumes or must exit. `save` is called again
/// and again meanwhile: it writes what is unsaved once the last write is long enough ago.
pub(crate) fn wait_while_suspended(control: &BoincControl, mut save: impl FnMut()) {
    while control.is_suspended() && control.should_exit().is_none() {
        save();
        std::thread::sleep(Duration::from_millis(50));
    }
}
