//! The BOINC controller as long-running workers over one PostgreSQL job table
//! (`docs/boinc/server/controller-workers-design.md`). It is to replace the Python tick,
//! `boinc/scripts/batch_scheduler.py`, one duty at a time.
//!
//! Stage 2 only watches: [`scheduler`] adds a refill job when a plan runs low, and [`refill`]
//! records what it would do about it. Stage 3 is the [`ledger`] of room and pages, the [`lease`]
//! that fences it, and its [`restore`]; no worker uses them yet.

pub mod admission;
pub mod config;
pub mod db;
pub mod jobs;
pub mod lease;
pub mod ledger;
pub mod refill;
pub mod report;
pub mod restore;
pub mod scheduler;
pub mod status;

#[cfg(test)]
mod ledger_pgtests;
#[cfg(test)]
mod pgtests;
