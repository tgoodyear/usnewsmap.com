//! Trial readings of new Tesseract models on volunteer computers, for study only
//! (docs/boinc/apps/trial-models.md). One workunit is one page's scan, which the `usnm_ocr` worker
//! reads with the image's own `eng` as the control and then with each model sent with the job.
//!
//! None of this makes a production job record, ledger row, scope or trust entry, and nothing in
//! production reads what it returns: the units have names of their own.
pub mod work;

pub use usnm_ocr_contract::trial::JOB_FILE;
