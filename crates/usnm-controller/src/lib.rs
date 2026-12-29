//! The BOINC controller as long-running workers over one PostgreSQL job table
//! (`docs/boinc/server/controller-workers-design.md`). It is to replace the Python tick,
//! `boinc/scripts/batch_scheduler.py`, one duty at a time.
//!
//! Stage 2 only watches: [`scheduler`] adds a refill job when a plan runs low, and [`refill`]
//! records what it would do about it. Stage 3 is the [`ledger`] of room and pages, the [`lease`]
//! that fences it, and its [`restore`]. Stage 4 is [`live`]: the refill itself, for a plan whose
//! configuration says so. It reads the tick's own files ([`settings`]), counts as the tick does
//! ([`rules`]) and runs the same steps on the BOINC host ([`host`], [`scans`]). [`store`] is its
//! state.
//!
//! [`collect`] publishes finished pages for a plan whose configuration says so
//! (`docs/boinc/server/controller-collect-worker.md`). It needs no database.

pub mod admission;
pub mod collect;
pub mod config;
pub mod db;
pub mod host;
pub mod jobs;
pub mod lease;
pub mod ledger;
pub mod live;
pub mod refill;
pub mod report;
pub mod restore;
pub mod rules;
pub mod scans;
pub mod scheduler;
pub mod settings;
pub mod status;
pub mod store;
pub mod trusted;

#[cfg(test)]
mod ledger_pgtests;
#[cfg(test)]
mod live_tests;
#[cfg(test)]
mod pgtests;
