//! The BOINC controller as long-running workers over one PostgreSQL job table
//! (`docs/boinc/server/controller-workers-design.md`). It is to replace the Python tick,
//! `boinc/scripts/batch_scheduler.py`, one duty at a time.
//!
//! Stage 2, all there is so far, only watches: [`scheduler`] adds a refill job when a plan runs
//! low, and [`refill`] records what it would do about it.

pub mod admission;
pub mod config;
pub mod db;
pub mod jobs;
pub mod ledger;
pub mod refill;
pub mod report;
pub mod scheduler;
pub mod status;

#[cfg(test)]
mod pgtests;
