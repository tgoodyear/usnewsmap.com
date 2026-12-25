//! The Python tick's admission lock (`Admission` in `boinc/scripts/batch_scheduler.py`), as a
//! worker takes it for as long as the tick still refills. A tick counts other plans' work from the
//! inventory and the journals it reads under this lock, and cannot see the ledger. So a worker
//! keeps the lock from before its inventory until its submit has ended.

use std::fs::File;
use std::path::Path;
use std::time::Duration;

/// The lock, until it is dropped.
#[derive(Debug)]
pub struct Admission {
    _lock: File,
}

impl Admission {
    /// Waits up to `at_most`. With `priority`, other plans' ticks let this one go first, as
    /// `--admission-priority-plan` does. `None` when the lock stayed taken.
    pub async fn acquire(
        _path: &Path,
        _priority: bool,
        _at_most: Duration,
    ) -> anyhow::Result<Option<Self>> {
        todo!()
    }
}
