//! How long one page may take, with the time the worker itself was stopped left out when asked.
//!
//! BOINC pauses a task's container while the computer is in use. The worker and the engine stop
//! together, but the system's clock runs on, so a deadline by that clock ends a page that had hardly
//! run. `usnm-ocr-worker` has the same rule for Tesseract (`engine/page_clock.rs`).

use std::time::{Duration, Instant};

/// The most that one look at the clock adds to the running time. The engine is looked at every few
/// milliseconds, so a longer gap means that the worker was stopped, and the engine with it. A gap
/// this short counts in full, so a busy machine can't hide much running time.
const MAX_STEP: Duration = Duration::from_secs(5);

/// One page's time, from when it is made.
#[derive(Debug)]
pub struct PageTime {
    limit: Duration,
    /// With a value, `limit` is running time and this bounds the page by the system's clock.
    /// Without one, `limit` is by the system's clock.
    wall: Option<Duration>,
    started: Instant,
    seen: Instant,
    used: Duration,
}

impl PageTime {
    /// Until `deadline` by the system's clock.
    pub fn until(deadline: Instant) -> Self {
        let now = Instant::now();
        Self::new(deadline.saturating_duration_since(now), None, now)
    }

    /// `limit` of running time, and at most `wall` by the system's clock, stops included.
    pub fn running(limit: Duration, wall: Duration) -> Self {
        Self::new(limit, Some(wall), Instant::now())
    }

    fn new(limit: Duration, wall: Option<Duration>, now: Instant) -> Self {
        Self {
            limit,
            wall,
            started: now,
            seen: now,
            used: Duration::ZERO,
        }
    }

    /// Whether the page's time is up. Until it is, [`Self::used`] is under the limit.
    pub fn is_up(&mut self) -> bool {
        self.is_up_at(Instant::now())
    }

    /// The time used at the last look.
    pub fn used(&self) -> Duration {
        self.used
    }

    fn is_up_at(&mut self, now: Instant) -> bool {
        let gap = now.saturating_duration_since(self.seen);
        self.seen = now;
        self.used += match self.wall {
            Some(_) => gap.min(MAX_STEP),
            None => gap,
        };
        self.used >= self.limit
            || self
                .wall
                .is_some_and(|wall| now.saturating_duration_since(self.started) >= wall)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMIT: Duration = Duration::from_secs(600);
    const WALL: Duration = Duration::from_secs(72 * 3600);

    /// Looks every second for `secs` seconds from `at`: whether the time was up, and the time then.
    fn run(time: &mut PageTime, mut at: Instant, secs: u64) -> (bool, Instant) {
        for _ in 0..secs {
            at += Duration::from_secs(1);
            if time.is_up_at(at) {
                return (true, at);
            }
        }
        (false, at)
    }

    #[test]
    fn a_stop_is_not_part_of_the_limit() {
        let start = Instant::now();
        for (wall, up) in [(Some(WALL), false), (None, true)] {
            let mut time = PageTime::new(LIMIT, wall, start);
            let (early, at) = run(&mut time, start, 60);
            assert!(!early);
            assert_eq!(time.is_up_at(at + LIMIT), up, "{wall:?}");
            if !up {
                assert_eq!(time.used(), Duration::from_secs(60) + MAX_STEP);
            }
        }
    }

    #[test]
    fn a_slow_page_ends_at_the_limit() {
        let start = Instant::now();
        for wall in [None, Some(WALL)] {
            let mut time = PageTime::new(LIMIT, wall, start);
            assert_eq!(run(&mut time, start, 700), (true, start + LIMIT));
        }
    }

    #[test]
    fn a_page_stopped_past_the_outer_limit_ends() {
        let start = Instant::now();
        let mut time = PageTime::new(LIMIT, Some(WALL), start);
        assert!(!time.is_up_at(start + WALL - Duration::from_secs(1)));
        assert!(time.is_up_at(start + WALL));
    }
}
