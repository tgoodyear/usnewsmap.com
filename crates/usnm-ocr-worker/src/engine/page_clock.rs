//! How long one page may take, with the time the worker itself was paused left out when asked.
//!
//! BOINC pauses a task's container while the computer is in use. The worker and Tesseract stop
//! together, but the system's clock runs on, so a limit read from that clock alone fails a page
//! that had hardly run.

use std::future::Future;
use std::sync::Mutex;
use std::time::Duration;

use tokio::time::Instant;

/// How often a clock that leaves pauses out looks at the time.
const TICK: Duration = Duration::from_secs(1);
/// The most that one look adds to the running time. A longer gap means that the worker was
/// paused, and Tesseract with it. A gap this short counts in full, so a busy machine that wakes
/// the worker late can't hide much running time.
const MAX_STEP: Duration = Duration::from_secs(5);

/// Why a page's time ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Over {
    /// The page used its limit.
    Limit(Duration),
    /// The page was unfinished this long after it started, pauses included.
    Wall(Duration),
}

impl std::fmt::Display for Over {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            // `single-page-timeouts.py` finds the pages that are too slow by this text.
            Self::Limit(d) => write!(f, "tesseract took over {d:?}"),
            // Not that text: a page that was mostly paused isn't known to be slow.
            Self::Wall(d) => write!(f, "the page was unfinished after {d:?}, pauses included"),
        }
    }
}

#[derive(Debug)]
struct Seen {
    at: Instant,
    running: Duration,
}

/// One page's time, from when it is made.
#[derive(Debug)]
pub struct PageClock {
    limit: Duration,
    /// With a value, `limit` is running time and this bounds the page by the system's clock.
    /// Without one, `limit` is by the system's clock.
    wall: Option<Duration>,
    started: Instant,
    seen: Mutex<Seen>,
}

impl PageClock {
    pub fn new(limit: Duration, wall: Option<Duration>) -> Self {
        let now = Instant::now();
        Self {
            limit,
            wall,
            started: now,
            seen: Mutex::new(Seen {
                at: now,
                running: Duration::ZERO,
            }),
        }
    }

    /// The time that `limit` counts, up to now. With a wall limit, a pause adds at most
    /// [`MAX_STEP`].
    pub fn running(&self) -> Duration {
        self.look(Instant::now())
    }

    fn look(&self, now: Instant) -> Duration {
        let mut seen = self.seen.lock().unwrap_or_else(|e| e.into_inner());
        let gap = now.saturating_duration_since(seen.at);
        seen.at = now;
        seen.running += match self.wall {
            Some(_) => gap.min(MAX_STEP),
            None => gap,
        };
        seen.running
    }

    /// What's left of the page's time.
    fn left(&self) -> Result<Duration, Over> {
        let now = Instant::now();
        let used = self.look(now);
        // First: a pause this long can also use up the last seconds of `limit`, and the page still
        // isn't known to be slow.
        if let Some(wall) = self.wall {
            if now.saturating_duration_since(self.started) >= wall {
                return Err(Over::Wall(wall));
            }
        }
        if used >= self.limit {
            return Err(Over::Limit(self.limit));
        }
        Ok(self.limit - used)
    }

    /// `work`'s output, if it ends within the page's time. Dropped when it doesn't.
    pub async fn within<F: Future>(&self, work: F) -> Result<F::Output, Over> {
        tokio::pin!(work);
        loop {
            let left = self.left()?;
            let wait = match self.wall {
                Some(_) => left.min(TICK),
                None => left,
            };
            // The work is looked at before the time, so one that ended during a pause counts.
            if let Ok(out) = tokio::time::timeout(wait, &mut work).await {
                return Ok(out);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMIT: Duration = Duration::from_secs(1800);
    const WALL: Duration = Duration::from_secs(72 * 3600);

    /// Work that needs `secs` of running time: it stops while the clock jumps, as a paused
    /// container's processes do.
    async fn work(secs: u64) {
        for _ in 0..secs {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
    }

    /// Runs `work(secs)` on `clock`, with a pause of `pause` after `before` seconds.
    async fn paused(
        clock: &PageClock,
        secs: u64,
        before: u64,
        pause: Duration,
    ) -> Result<(), Over> {
        clock
            .within(async {
                work(before).await;
                tokio::time::advance(pause).await;
                work(secs - before).await;
            })
            .await
    }

    #[tokio::test(start_paused = true)]
    async fn a_pause_is_not_part_of_the_limit() {
        // Host 1, 28 December 2026: a page paused for 27 minutes after 5 of running.
        let pause = Duration::from_secs(27 * 60);
        let clock = PageClock::new(LIMIT, Some(WALL));
        assert_eq!(paused(&clock, 600, 288, pause).await, Ok(()));
        let running = clock.running();
        assert!(
            (Duration::from_secs(600)..=Duration::from_secs(606)).contains(&running),
            "{running:?}"
        );
        // By the system's clock the same page is over its limit.
        let clock = PageClock::new(LIMIT, None);
        assert_eq!(
            paused(&clock, 600, 288, pause).await,
            Err(Over::Limit(LIMIT))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn a_slow_page_ends_at_the_limit() {
        for wall in [None, Some(WALL)] {
            let clock = PageClock::new(LIMIT, wall);
            let started = Instant::now();
            assert_eq!(clock.within(work(1790)).await, Ok(()), "{wall:?}");
            // The limit is for the whole page, not for each step of it.
            let over = clock.within(work(60)).await.unwrap_err();
            assert_eq!(over.to_string(), "tesseract took over 1800s", "{wall:?}");
            let took = started.elapsed();
            assert!(
                took >= LIMIT && took < LIMIT + 2 * TICK,
                "{wall:?}: {took:?}"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_paused_past_the_outer_limit_ends() {
        // Also when the pause's own 5 seconds reach the running-time limit.
        for before in [10, 1796] {
            let clock = PageClock::new(LIMIT, Some(WALL));
            let over = paused(&clock, 2000, before, WALL).await.unwrap_err();
            assert_eq!(over, Over::Wall(WALL), "{before}");
            assert!(!over.to_string().contains("tesseract took over"), "{over}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_worker_that_wakes_late_still_reaches_the_limit() {
        let clock = PageClock::new(LIMIT, Some(WALL));
        let started = Instant::now();
        // Looks 4 seconds apart instead of 1 are a busy machine, not a pause.
        let over = loop {
            tokio::time::advance(Duration::from_secs(4)).await;
            if let Err(over) = clock.left() {
                break over;
            }
        };
        assert_eq!(over, Over::Limit(LIMIT));
        assert_eq!(started.elapsed(), LIMIT);
    }
}
