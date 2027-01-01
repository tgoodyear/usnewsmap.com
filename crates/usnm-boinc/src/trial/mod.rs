//! Trial readings of new Tesseract models on volunteer computers, for study only
//! (docs/boinc/apps/trial-models.md). One workunit is one page's scan, which the `usnm_ocr` worker
//! reads with the image's own `eng` as the control and then with each model sent with the job. A
//! unit of several pages has a format and a reader of its own ([`bundle_work`]).
//!
//! None of this makes a production job record, ledger row, scope or trust entry, and nothing in
//! production reads what it returns: the units have names of their own, and only
//! [`collect::run`] looks for them.
pub mod bundle_work;
pub mod campaign;
pub mod cli;
pub mod collect;
pub mod limits;
pub mod prepare;
pub mod stage;
pub mod submit;
pub mod work;

pub use usnm_ocr_contract::{trial::JOB_FILE, trial_bundle::JOB_FILE as BUNDLE_FILE};

#[cfg(all(test, unix))]
mod tests;
