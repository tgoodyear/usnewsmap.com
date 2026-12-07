//! The on-prem OCR worker (#296): takes pages from Azure Storage Queues,
//! fetches their scans from LoC, reads them with a local OCR engine and
//! writes ALTO and an overlay part to the exchange storage account. It holds
//! no LoC text and makes no keep-or-drop decision; a cloud job checks the
//! parts and the release decides.

/// Uploading the keep-set scans to the Cold-tier scan archive (#442).
pub mod archive;
/// LoC's batch directories: a page's JP2 from the bag manifest and the
/// issue METS (#368).
pub mod batch;
/// Chronicling America's bulk OCR archives (#962).
pub mod bulk;
/// Scans read from the prefetch cache over HTTP before LoC (#368).
pub mod cache;
/// Engines behind the engine contract: long-lived instances (#307).
pub mod contract;
mod disk;
pub mod engine;
/// Fetching outside content: host policies and one fetcher (#1413).
pub mod fetcher;
/// Georgia Historic Newspapers' IIIF page images (#1193).
pub mod ghn;
/// Decoding a JP2 to a PNG for the engine when its own JP2 path crashes (#2134).
pub mod jp2_decode;
pub mod loc;
/// LoC's word confidence per page from the bulk OCR archives (#962).
pub mod loc_alto;
/// LoC's ALTO per page in packs read with one seek, from the bulk OCR archives (#1907).
pub mod loc_alto_pack;
pub mod loc_alto_words;
/// Which software made LoC's OCR, one row per bulk OCR archive.
pub mod loc_software;
/// LoC's own text of pages a bulk OCR archive lacks, from loc.gov's item API (#1419).
pub mod loc_text;
/// Fetching scans ahead of the workers (#368).
pub mod prefetch;
/// The page's `run_id` and runs record (13 §13.8, #307).
pub mod provenance;
/// The fetched list relayed to the seeder (12 Step 11).
pub mod publish;
mod run_metadata;
/// The work message and dead letter, from `usnm-ocr-contract` (shared
/// with the cloud jobs that fill and drain the queues).
pub use usnm_ocr_contract::message;
pub mod queue;
/// The scan server on pve-big (#368).
pub mod serve;
/// The worker's status for the LAN dashboard (12 §12.2.5).
pub mod status;
/// The stored ALTO and text from an engine's reading (13 §13.4.7).
pub mod stored;
pub mod telemetry;
pub mod worker;

pub mod testimg;

/// A stand-in LoC for tests (and, with the `standin` feature, other
/// crates' tests).
#[cfg(any(test, feature = "standin"))]
pub mod standin;
