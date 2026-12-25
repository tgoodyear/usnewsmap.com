//! The Python tick's admission lock (`Admission` in `boinc/scripts/batch_scheduler.py`), as a
//! worker takes it for as long as the tick still refills. A tick counts other plans' work from the
//! inventory and the journals it reads under this lock, and cannot see the ledger. So a worker
//! keeps the lock from before its inventory until its submit has ended.

use std::fs::{File, OpenOptions, TryLockError};
use std::path::Path;
use std::time::Duration;

use anyhow::Context;

/// Between two tries, as the tick has it.
const POLL: Duration = Duration::from_secs(1);

/// The lock, until it is dropped. It is an flock, so it also ends with the process.
#[derive(Debug)]
pub struct Admission {
    _lock: File,
}

fn open(path: &Path) -> anyhow::Result<File> {
    OpenOptions::new()
        .append(true)
        .create(true)
        .open(path)
        .with_context(|| format!("opening {}", path.display()))
}

fn taken(tried: Result<(), TryLockError>) -> std::io::Result<bool> {
    match tried {
        Ok(()) => Ok(true),
        Err(TryLockError::WouldBlock) => Ok(false),
        Err(TryLockError::Error(error)) => Err(error),
    }
}

impl Admission {
    /// The lock for a process this one starts: it stays taken until both have let go.
    pub fn share(&self) -> std::io::Result<File> {
        self._lock.try_clone()
    }

    /// Waits up to `at_most`. With `priority`, other plans' ticks let this one go first, as
    /// `--admission-priority-plan` does. `None` when the lock stayed taken.
    pub async fn acquire(
        path: &Path,
        priority: bool,
        at_most: Duration,
    ) -> anyhow::Result<Option<Self>> {
        let mut waiting = path.as_os_str().to_owned();
        waiting.push(".waiting");
        // A waiting priority plan holds the marker shared. Any other plan tries for the lock only
        // while it has the marker to itself.
        let marker = open(Path::new(&waiting))?;
        let lock = open(path)?;
        let until = tokio::time::Instant::now() + at_most;
        let mut marked = false;
        loop {
            if priority {
                // Another plan has the marker only for the instant of one try.
                marked = marked || taken(marker.try_lock_shared())?;
            }
            if priority || taken(marker.try_lock())? {
                let got = taken(lock.try_lock());
                if !priority {
                    marker.unlock()?;
                }
                if got? {
                    return Ok(Some(Self { _lock: lock }));
                }
            }
            let left = until.saturating_duration_since(tokio::time::Instant::now());
            if left.is_zero() {
                return Ok(None);
            }
            // The marker was busy for an instant only: ask again soon.
            let pause = if priority && !marked { POLL / 20 } else { POLL };
            tokio::time::sleep(pause.min(left)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: Duration = Duration::ZERO;

    #[tokio::test]
    async fn one_holder_at_a_time_and_a_waiting_priority_plan_goes_first() {
        let dir = std::env::temp_dir().join(format!("usnm-admission-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("admission.lock");
        let held = Admission::acquire(&path, false, NOW)
            .await
            .unwrap()
            .unwrap();
        assert!(Admission::acquire(&path, false, NOW)
            .await
            .unwrap()
            .is_none());
        assert!(Admission::acquire(&path, true, NOW)
            .await
            .unwrap()
            .is_none());

        // While the priority plan waits, another plan does not get the lock even when it is free.
        let first = tokio::spawn({
            let path = path.clone();
            async move { Admission::acquire(&path, true, Duration::from_secs(20)).await }
        });
        let marker = open(&dir.join("admission.lock.waiting")).unwrap();
        while taken(marker.try_lock()).unwrap() {
            marker.unlock().unwrap();
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        drop(held);
        assert!(Admission::acquire(&path, false, NOW)
            .await
            .unwrap()
            .is_none());
        let first = first.await.unwrap().unwrap().unwrap();
        drop(first);
        assert!(Admission::acquire(&path, false, NOW)
            .await
            .unwrap()
            .is_some());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// The lock file and its marker as the tick itself takes them.
    #[tokio::test]
    async fn the_ticks_own_lock_class_and_this_one_exclude_each_other() {
        const HELD: &str = "import sys; from pathlib import Path; \
            sys.path.insert(0, sys.argv[1]); from batch_scheduler import Admission; \
            lock = Admission(Path(sys.argv[2]), 0); \
            print(lock.acquire(), flush=True); sys.stdin.read()";
        let scripts = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/scripts");
        let dir = std::env::temp_dir().join(format!("usnm-admission-py-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("admission.lock");
        let tick = || {
            let mut child = std::process::Command::new("python3")
                .args(["-c", HELD])
                .args([&scripts, &path])
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .spawn()
                .unwrap();
            let mut line = String::new();
            let out = child.stdout.as_mut().unwrap();
            std::io::BufRead::read_line(&mut std::io::BufReader::new(out), &mut line).unwrap();
            (child, line.trim().to_owned())
        };
        let (mut child, got) = tick();
        assert_eq!(got, "True");
        assert!(Admission::acquire(&path, false, NOW)
            .await
            .unwrap()
            .is_none());
        // A killed holder's lock is free at once.
        child.kill().unwrap();
        child.wait().unwrap();
        let held = Admission::acquire(&path, false, NOW).await.unwrap();
        assert!(held.is_some());
        let (mut child, got) = tick();
        assert_eq!(got, "False");
        child.kill().unwrap();
        child.wait().unwrap();
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
