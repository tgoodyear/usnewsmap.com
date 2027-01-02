//! The on-prem OCR pipeline's wire formats (#296, 13 §13.2): the work
//! message a cloud job puts on `ocr-priority` or `ocr-bulk`, the dead
//! letter a node puts on `ocr-deadletter`, the list of pages whose scans
//! are fetched ahead of the workers (`prefetch`, #368), and the list of
//! those already fetched that a node relays to the seeder (`fetched`). The
//! worker writes and reads them; `usnm-ingest`'s `ocr-sync`, `ocr-enqueue` and
//! `ocr-prefetch-manifest` read and write them from the cloud side, so both
//! sides check them with the same code. `status` is what the LAN dashboard
//! reads from a worker and a Proxmox host (12 §12.2.5). `engine` is the
//! engine contract between the worker and an engine adapter (ADR-0016,
//! 13 §13.4), and `runs` the runs record each written page gets (13 §13.8.3).

#[cfg(feature = "pipeline")]
pub mod engine;
#[cfg(feature = "pipeline")]
pub mod fetched;
#[cfg(feature = "pipeline")]
pub mod message;
#[cfg(feature = "pipeline")]
pub mod prefetch;
#[cfg(feature = "pipeline")]
pub mod runs;
#[cfg(feature = "pipeline")]
pub mod status;

/// File-based jobs for the opt-in stock BOINC pilot.
pub mod boinc;

/// File-based jobs for the JP2 against IIIF JPEG assessment (#456).
#[cfg(feature = "pipeline")]
pub mod assess;

/// File-based jobs for the Surya 2 test on BOINC volunteers (#516).
pub mod surya;

/// File-based jobs for the OCR quality estimate on BOINC (#522): the CPU
/// app `usnm_quality`.
pub mod quality;

/// Trial readings of new Tesseract models, for study only.
pub mod trial;
pub mod trial_bundle;

/// Text-only units that measure LoC's own text with the quality measure.
pub mod qe_text;

/// File-based jobs for the vision-language readings on BOINC (#522): the
/// GPU app `usnm_qwen`, with its CPU fallback.
pub mod qwen;

/// Engine-level production routing shared by jobs and workers.
pub mod routing;

/// Whether a JP2 is cut short at its source (#1457), from its headers.
pub mod jp2;
