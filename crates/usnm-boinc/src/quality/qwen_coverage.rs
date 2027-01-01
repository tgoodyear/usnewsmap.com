//! Which `usnm_qwen` spool files a collector's publication covers (#2407).
//!
//! Nothing archives a Qwen results spool, because nothing showed that a collect had read a
//! file of it. A table's write time is when its collect ended, and collect publishes while a
//! page's quality unit is pending or failed: a page whose Qwen readings it never looked up.
//!
//! A publishing run therefore lists the spool once, before it reads any result, and writes
//! that listing beside its tables as `qwen-coverage.json`: every staged Qwen unit with a file
//! in the spool, each file's size and modification time, and whether the published tables
//! account for the unit. `quality collect` writes it with [`list`] and `qwen page-collect`,
//! the collector of page-mode units, with [`list_page_mode`].
//!
//! The record holds what the run saw at `listed_at`, so a reader compares each spool file
//! with it. A file that is not in the record, or whose size or time is not the record's,
//! arrived or changed after the listing and is not covered.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use anyhow::Context;
use serde::{Deserialize, Serialize};
use usnm_ocr_contract::qwen;

use super::exclusions::Exclusions;

/// The record's name beside the tables it describes.
pub const FILE: &str = "qwen-coverage.json";
/// 2 added `shared_pages` and `staged_sha256`.
pub const SCHEMA: u32 = 2;
/// What the assimilator leaves, after the workunit's name, for a unit BOINC gave up.
const GAVE_UP: [&str; 2] = ["_error", "_no_output_files"];

/// One file of a unit as the listing found it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpoolFile {
    /// The file's name in its spool directory.
    pub name: String,
    pub bytes: u64,
    /// Modification time in nanoseconds since the epoch (Python's `st_mtime_ns`).
    pub mtime_ns: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    /// All three outputs are there: the result collect reads.
    Result,
    /// A give-up marker without all three outputs. Collect reads no result, and none is coming.
    GaveUp,
    /// One or two outputs and no marker. Collect reads no result yet.
    Partial,
}

/// A staged Qwen unit with at least one file in its spool.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Unit {
    pub workunit: String,
    /// Which of the record's `spools` holds the files.
    pub spool: usize,
    pub state: State,
    /// The exclusion list drops the whole unit, so its result reads as none.
    pub excluded: bool,
    /// The pages the unit reads: one, or a bundle's count.
    pub pages: usize,
    /// How many of them have rows in this publication. `quality collect` looks a page's Qwen
    /// readings up when it builds the page's rows, and only then. `qwen page-collect` counts the
    /// pages it held from this unit, also one whose text another unit's then replaced.
    pub pages_joined: usize,
    /// Whether the publication accounts for the unit's files: a result with every page joined,
    /// a result the exclusion list drops, or a unit BOINC gave up.
    pub accounted: bool,
    pub files: Vec<SpoolFile>,
}

/// A page more than one staged unit reads, with a result for at least one of them. The tables
/// hold one unit's reading of it at most, so the others are only in the units' own files (#1864).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SharedPage {
    pub doc_id: String,
    /// The staged units that read the page, with or without a file in the spool, those this
    /// collect reads no result of included.
    pub staged: usize,
    /// The workunits of those with a result in the spool.
    pub results: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Counts {
    /// Qwen units staged under the root, with or without a file in the spool.
    pub staged: usize,
    pub with_result: usize,
    pub gave_up: usize,
    pub partial: usize,
    pub accounted: usize,
    pub files: usize,
}

/// `qwen-coverage.json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Record {
    pub schema: u32,
    pub campaign: String,
    /// When the run began listing the spool (UTC). It read every result after this.
    pub listed_at: String,
    pub listed_at_unix: i64,
    pub qwen_root: String,
    /// The spool directories the campaign reads. A unit's `spool` is an index into this.
    pub spools: Vec<String>,
    /// SHA-256 of each table published with this record.
    pub tables: BTreeMap<String, String>,
    /// SHA-256 of the workunit names of every unit staged under the root, sorted and joined by
    /// newlines. A job's name is made from all it says, its pages included, so with the same
    /// digest `shared_pages` is of the units staged now.
    pub staged_sha256: String,
    pub counts: Counts,
    pub units: Vec<Unit>,
    /// By doc id.
    pub shared_pages: Vec<SharedPage>,
}

/// The spool as a run saw it before it read any result, and the pages the run then joined.
#[derive(Debug, Clone)]
pub struct Listing {
    listed_at: chrono::DateTime<chrono::Utc>,
    qwen_root: String,
    spools: Vec<String>,
    staged: usize,
    staged_workunits: BTreeSet<String>,
    /// Each unit with the doc ids of its pages.
    units: Vec<(Unit, Vec<String>)>,
    /// How many staged units read each page, those without a file in a spool this run lists
    /// included.
    readers: BTreeMap<String, usize>,
    joined: BTreeSet<String>,
    /// Workunit and doc id of each page the run took from that unit.
    unit_joined: BTreeSet<(String, String)>,
}

fn resolved(path: &Path) -> String {
    std::fs::canonicalize(path)
        .unwrap_or_else(|_| path.to_owned())
        .display()
        .to_string()
}

fn mtime_ns(meta: &std::fs::Metadata) -> i64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .and_then(|d| i64::try_from(d.as_nanos()).ok())
        .unwrap_or(0)
}

fn stat(dir: &Path, name: String) -> anyhow::Result<Option<SpoolFile>> {
    let path = dir.join(&name);
    match std::fs::metadata(&path) {
        Ok(m) => Ok(Some(SpoolFile {
            name,
            bytes: m.len(),
            mtime_ns: mtime_ns(&m),
        })),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("{}", path.display())),
    }
}

/// Lists the files of every Qwen unit staged under `root`, in the spool collect reads the unit
/// from. It opens no result: sizes and times only.
pub fn list(
    root: &Path,
    spool: &Path,
    xiaomi_spool: Option<&Path>,
    exclusions: &Exclusions,
) -> anyhow::Result<Listing> {
    let spools: Vec<&Path> = std::iter::once(spool).chain(xiaomi_spool).collect();
    list_units(root, &spools, exclusions, |job| {
        super::collect::qwen_spool_for(job, spool, xiaomi_spool)
    })
}

/// Lists the files of every page-mode unit staged under `root`, for `qwen page-collect`. It
/// reads no other unit, so any other unit is counted as staged and its files are not listed.
pub fn list_page_mode(root: &Path, spool: &Path) -> anyhow::Result<Listing> {
    list_units(root, &[spool], &Exclusions::default(), |job| {
        job.page_mode.is_some().then_some(spool)
    })
}

/// Lists the units of `root` that `spool_for` gives a directory of `spools` for.
fn list_units<'a>(
    root: &Path,
    spools: &[&'a Path],
    exclusions: &Exclusions,
    spool_for: impl Fn(&qwen::Job) -> Option<&'a Path>,
) -> anyhow::Result<Listing> {
    let listed_at = chrono::Utc::now();
    let dir = crate::qwen::units(root);
    let mut unit_dirs: Vec<PathBuf> = match std::fs::read_dir(&dir) {
        Ok(entries) => entries
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.join(crate::qwen::JOB_FILE).exists())
            .collect(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Vec::new(),
        Err(e) => return Err(e).with_context(|| format!("{}", dir.display())),
    };
    unit_dirs.sort();
    let staged = unit_dirs.len();
    let mut units = Vec::new();
    let mut readers = BTreeMap::new();
    let mut staged_workunits = BTreeSet::new();
    for unit in unit_dirs {
        let job: qwen::Job = serde_json::from_slice(&crate::read(
            &unit.join(crate::qwen::JOB_FILE),
            qwen::MAX_JOB_JSON,
        )?)
        .with_context(|| format!("{}", unit.display()))?;
        // Before the units this collect doesn't read are left out: they read the page too.
        let docs: Vec<String> = if job.pages.is_empty() {
            vec![job.doc_id.clone()]
        } else {
            job.pages.iter().map(|p| p.doc_id.clone()).collect()
        };
        for doc in docs.iter().collect::<BTreeSet<_>>() {
            *readers.entry(doc.clone()).or_insert(0) += 1;
        }
        staged_workunits.insert(job.workunit());
        let Some(at) = spool_for(&job) else {
            continue;
        };
        let spool = spools
            .iter()
            .position(|s| *s == at)
            .context("a unit's spool is not one of the collector's")?;
        let wu = job.workunit();
        let mut files = Vec::new();
        for name in crate::qwen::outputs() {
            files.extend(stat(at, format!("{wu}__file_{name}"))?);
        }
        let outputs = files.len();
        for marker in GAVE_UP {
            files.extend(stat(at, format!("{wu}{marker}"))?);
        }
        let state = if outputs == crate::qwen::outputs().len() {
            State::Result
        } else if files.len() > outputs {
            State::GaveUp
        } else if outputs > 0 {
            State::Partial
        } else {
            continue;
        };
        units.push((
            Unit {
                workunit: wu,
                spool,
                state,
                excluded: exclusions.job(&job.id).is_some_and(|e| e.whole),
                pages: docs.len(),
                pages_joined: 0,
                accounted: false,
                files,
            },
            docs,
        ));
    }
    units.sort_by(|a, b| a.0.workunit.cmp(&b.0.workunit));
    Ok(Listing {
        listed_at,
        qwen_root: resolved(root),
        spools: spools.iter().map(|s| resolved(s)).collect(),
        staged,
        staged_workunits,
        units,
        readers,
        joined: BTreeSet::new(),
        unit_joined: BTreeSet::new(),
    })
}

impl Listing {
    /// The page `doc` has rows in the publication: its Qwen readings were looked up for them.
    pub fn joined(&mut self, doc: &str) {
        self.joined.insert(doc.to_owned());
    }

    /// The run took the page `doc` from `workunit`'s result. It says nothing of another unit that
    /// reads the same page.
    pub fn joined_from(&mut self, workunit: &str, doc: &str) {
        self.unit_joined
            .insert((workunit.to_owned(), doc.to_owned()));
    }

    /// The record of a publication of `tables` (name to SHA-256).
    pub fn record(self, campaign: &str, tables: BTreeMap<String, String>) -> Record {
        let mut counts = Counts {
            staged: self.staged,
            ..Counts::default()
        };
        let mut units = Vec::with_capacity(self.units.len());
        let mut results: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
        for (mut unit, docs) in self.units {
            if unit.state == State::Result {
                for doc in docs.iter().filter(|d| self.readers[*d] > 1) {
                    results
                        .entry(doc.clone())
                        .or_default()
                        .insert(unit.workunit.clone());
                }
            }
            unit.pages_joined = docs
                .iter()
                .filter(|d| {
                    self.joined.contains(*d)
                        || self
                            .unit_joined
                            .contains(&(unit.workunit.clone(), (*d).clone()))
                })
                .count();
            unit.accounted = match unit.state {
                State::Result => unit.excluded || unit.pages_joined == unit.pages,
                State::GaveUp => true,
                State::Partial => false,
            };
            match unit.state {
                State::Result => counts.with_result += 1,
                State::GaveUp => counts.gave_up += 1,
                State::Partial => counts.partial += 1,
            }
            counts.accounted += usize::from(unit.accounted);
            counts.files += unit.files.len();
            units.push(unit);
        }
        Record {
            schema: SCHEMA,
            campaign: campaign.to_owned(),
            listed_at: self
                .listed_at
                .to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            listed_at_unix: self.listed_at.timestamp(),
            qwen_root: self.qwen_root,
            spools: self.spools,
            tables,
            staged_sha256: usnm_ocr_contract::boinc::sha256(
                self.staged_workunits
                    .into_iter()
                    .collect::<Vec<_>>()
                    .join("\n")
                    .as_bytes(),
            ),
            counts,
            units,
            shared_pages: results
                .into_iter()
                .map(|(doc_id, results)| SharedPage {
                    staged: self.readers[&doc_id],
                    results: results.into_iter().collect(),
                    doc_id,
                })
                .collect(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::quality::collect::{publish, run, tests::cached_fixture, Options};
    use crate::quality::{ALTO_FILE, PAGE_FILE};
    use usnm_ocr_contract::boinc::sha256;

    /// A single-page Qwen unit for `doc`, staged as `name` under the campaign's Qwen root.
    fn stage(opts: &Options, quality_unit: &Path, name: &str, doc: &str) -> qwen::Job {
        let dir = crate::qwen::units(&opts.qwen_root).join(name);
        let quality: usnm_ocr_contract::quality::Job = serde_json::from_slice(
            &std::fs::read(quality_unit.join(crate::quality::JOB_FILE)).unwrap(),
        )
        .unwrap();
        let mut job = crate::qwen::stage::local_unit(
            &quality_unit.join(PAGE_FILE),
            &quality_unit.join(ALTO_FILE),
            &dir,
            crate::qwen::stage::tests::engine(),
            quality.crop_seed,
            quality.k_crops,
            600,
            4,
        )
        .unwrap();
        job.doc_id = doc.into();
        job.id = job.identity().unwrap();
        std::fs::write(
            dir.join(crate::qwen::JOB_FILE),
            serde_json::to_vec(&job).unwrap(),
        )
        .unwrap();
        job
    }

    fn spool_path(opts: &Options, job: &qwen::Job, name: &str) -> PathBuf {
        opts.qwen_spool
            .join(format!("{}__file_{name}", job.workunit()))
    }

    /// A canonical result for `job` in the Qwen spool, valid enough for collect to join.
    fn result(opts: &Options, job: &qwen::Job) {
        std::fs::create_dir_all(&opts.qwen_spool).unwrap();
        let readings = qwen::Readings {
            refused: Vec::new(),
            v: qwen::VERSION,
            job_id: job.id.clone(),
            device: "cuda".into(),
            diag: Default::default(),
            model: Some("qwen3-vl-8b-q4km".into()),
            outcome: qwen::Outcome::Ok,
            prompt_version: qwen::PROMPT_VERSION,
            readings: job
                .crops
                .iter()
                .map(|c| qwen::Reading {
                    id: c.id.clone(),
                    ms: 1,
                    text: "the council reads this crop".into(),
                    tokens: 3,
                })
                .collect(),
        };
        let bytes = serde_json::to_vec(&readings).unwrap();
        let manifest = qwen::ResultManifest {
            v: qwen::VERSION,
            job_id: job.id.clone(),
            completed_at: "2026-10-14T00:00:00Z".into(),
            crops: job.crops.len() as u32,
            device: "cuda".into(),
            diag_bytes: 4,
            diag_sha256: sha256(b"diag"),
            engine: job.engine.clone(),
            engine_ms: 5,
            gpu_mem_peak_mib: None,
            host: Default::default(),
            load_ms: 1,
            model: Some("qwen3-vl-8b-q4km".into()),
            outcome: qwen::Outcome::Ok,
            peak_rss_kib: None,
            read: job.crops.len() as u32,
            readings_bytes: bytes.len() as u64,
            readings_sha256: sha256(&bytes),
            unit_error: None,
        };
        for (name, bytes) in [
            (crate::qwen::READINGS_FILE, bytes),
            (
                crate::qwen::RESULT_FILE,
                serde_json::to_vec(&manifest).unwrap(),
            ),
            (crate::qwen::DIAG_FILE, b"diag".to_vec()),
        ] {
            std::fs::write(spool_path(opts, job, name), bytes).unwrap();
        }
    }

    fn published(opts: &Options) -> Record {
        serde_json::from_slice(&std::fs::read(opts.out_dir.as_ref().unwrap().join(FILE)).unwrap())
            .unwrap()
    }

    fn unit<'a>(record: &'a Record, job: &qwen::Job) -> &'a Unit {
        let wu = job.workunit();
        record
            .units
            .iter()
            .find(|u| u.workunit == wu)
            .unwrap_or_else(|| panic!("{wu} is not in the record"))
    }

    #[tokio::test]
    async fn a_publication_records_each_qwen_unit_it_listed_and_whether_it_accounts_for_it() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, quality) = cached_fixture(dir.path()).await;
        // The page's own unit, with a result collect joins.
        let page = stage(&opts, &quality_unit, "page", &quality.doc_id);
        result(&opts, &page);
        // A result for a page with no quality unit: collect reads it and joins it to nothing.
        let unjoined = stage(
            &opts,
            &quality_unit,
            "unjoined",
            "a-page-with-no-quality-unit",
        );
        result(&opts, &unjoined);
        // A unit BOINC gave up, and one with a single output so far.
        let failed = stage(&opts, &quality_unit, "failed", "a-page-boinc-gave-up");
        std::fs::write(
            opts.qwen_spool.join(format!("{}_error", failed.workunit())),
            b"",
        )
        .unwrap();
        let partial = stage(&opts, &quality_unit, "partial", "a-page-half-assimilated");
        std::fs::write(spool_path(&opts, &partial, crate::qwen::DIAG_FILE), b"diag").unwrap();
        // A staged unit with nothing in the spool is counted and not listed.
        stage(&opts, &quality_unit, "waiting", "a-page-still-out");

        let before = chrono::Utc::now().timestamp();
        let summary = run(&opts).await.unwrap();
        let after = chrono::Utc::now().timestamp();
        assert_eq!(summary.with_readings, 1);

        let record = published(&opts);
        assert_eq!(record.schema, SCHEMA);
        assert_eq!(record.campaign, "test");
        assert!((before..=after).contains(&record.listed_at_unix));
        assert_eq!(record.spools.len(), 1);
        assert_eq!(
            record.counts,
            Counts {
                staged: 5,
                with_result: 2,
                gave_up: 1,
                partial: 1,
                accounted: 2,
                files: 8,
            }
        );
        let out = opts.out_dir.as_ref().unwrap();
        assert_eq!(
            record.tables["pages.parquet"],
            sha256(&std::fs::read(out.join("pages.parquet")).unwrap())
        );
        assert_eq!(
            record.tables["crops.parquet"],
            sha256(&std::fs::read(out.join("crops.parquet")).unwrap())
        );

        let joined = unit(&record, &page);
        assert_eq!(
            (joined.state, joined.pages, joined.pages_joined),
            (State::Result, 1, 1)
        );
        assert!(joined.accounted);
        // Each file is named as it is in the spool, with the size and time it had.
        for name in crate::qwen::outputs() {
            let path = spool_path(&opts, &page, name);
            let meta = std::fs::metadata(&path).unwrap();
            let file = joined
                .files
                .iter()
                .find(|f| Some(f.name.as_str()) == path.file_name().unwrap().to_str())
                .unwrap();
            assert_eq!(file.bytes, meta.len());
            assert_eq!(file.mtime_ns, mtime_ns(&meta));
            assert!(file.mtime_ns > 0);
        }

        let read_only = unit(&record, &unjoined);
        assert_eq!(
            (read_only.state, read_only.pages_joined),
            (State::Result, 0)
        );
        assert!(!read_only.accounted);
        let gave_up = unit(&record, &failed);
        assert_eq!(gave_up.state, State::GaveUp);
        assert_eq!(gave_up.files.len(), 1);
        assert!(gave_up.accounted);
        let half = unit(&record, &partial);
        assert_eq!(half.state, State::Partial);
        assert!(!half.accounted);
        assert!(record.shared_pages.is_empty());
    }

    /// The tables hold one unit's reading of a page, and the record names every unit with one.
    #[tokio::test]
    async fn a_page_more_than_one_unit_reads_is_listed_with_the_units_that_have_a_result() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, quality) = cached_fixture(dir.path()).await;
        // The same page under other limits is another job.
        let again = |name: &str, doc: &str, more: u32| {
            let mut job = stage(&opts, &quality_unit, name, doc);
            job.gpu_timeout_secs += more;
            job.id = job.identity().unwrap();
            let at = crate::qwen::units(&opts.qwen_root).join(name);
            std::fs::write(
                at.join(crate::qwen::JOB_FILE),
                serde_json::to_vec(&job).unwrap(),
            )
            .unwrap();
            job
        };
        let first = again("a", &quality.doc_id, 0);
        let second = again("b", &quality.doc_id, 1);
        result(&opts, &first);
        result(&opts, &second);
        again("c", &quality.doc_id, 2);
        // Two units and no result for either: no reading to look for.
        again("d", "a-page-still-out", 0);
        again("e", "a-page-still-out", 1);

        run(&opts).await.unwrap();
        let record = published(&opts);
        assert!(unit(&record, &first).accounted && unit(&record, &second).accounted);
        let mut results = vec![first.workunit(), second.workunit()];
        results.sort();
        assert_eq!(
            record.shared_pages,
            [SharedPage {
                doc_id: quality.doc_id.clone(),
                staged: 3,
                results
            }]
        );
    }

    /// A Xiaomi unit collect was given no spool for, and a unit `qwen page-collect` doesn't read,
    /// still read the page.
    #[tokio::test]
    async fn a_unit_the_collect_does_not_read_counts_as_a_reader_of_its_page() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, quality) = cached_fixture(dir.path()).await;
        let first = stage(&opts, &quality_unit, "a", &quality.doc_id);
        result(&opts, &first);
        let mut other = stage(&opts, &quality_unit, "b", &quality.doc_id);
        other.model = Some("xiaomi-ocr-0-q8".into());
        other.id = other.identity().unwrap();
        std::fs::write(
            crate::qwen::units(&opts.qwen_root)
                .join("b")
                .join(crate::qwen::JOB_FILE),
            serde_json::to_vec(&other).unwrap(),
        )
        .unwrap();

        run(&opts).await.unwrap();
        let record = published(&opts);
        assert_eq!(record.units.len(), 1);
        let mut staged = [first.workunit(), other.workunit()];
        staged.sort();
        assert_eq!(record.staged_sha256, sha256(staged.join("\n").as_bytes()));
        assert_eq!(
            record.shared_pages,
            [SharedPage {
                doc_id: quality.doc_id.clone(),
                staged: 2,
                results: vec![first.workunit()]
            }]
        );
        let listing = list_page_mode(&opts.qwen_root, &opts.qwen_spool).unwrap();
        assert!(listing.units.is_empty());
        assert_eq!(listing.readers[&quality.doc_id], 2);
    }

    /// The case #2407 was filed for: the table is published and newer than the Qwen result,
    /// and the result was never looked up.
    #[tokio::test]
    async fn a_result_whose_page_is_pending_is_listed_and_not_accounted_for() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, quality) = cached_fixture(dir.path()).await;
        let page = stage(&opts, &quality_unit, "page", &quality.doc_id);
        result(&opts, &page);
        std::fs::remove_file(opts.spool.join(format!(
            "{}__file_{}",
            quality.workunit(),
            crate::quality::RESULT_FILE
        )))
        .unwrap();

        let summary = run(&opts).await.unwrap();
        assert_eq!((summary.pending, summary.pages), (1, 0));
        assert!(opts
            .out_dir
            .as_ref()
            .unwrap()
            .join("pages.parquet")
            .exists());

        let record = published(&opts);
        let listed = unit(&record, &page);
        assert_eq!(
            (listed.state, listed.pages_joined, listed.files.len()),
            (State::Result, 0, 3)
        );
        assert!(!listed.accounted);
        assert_eq!(record.counts.accounted, 0);
    }

    /// An uploading run writes the record only with `--out-dir`, beside a local copy of the very
    /// tables it uploaded, and only once they are uploaded.
    #[tokio::test]
    async fn an_uploading_run_with_an_out_dir_writes_the_record_beside_the_same_tables() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (mut opts, quality_unit, quality) = cached_fixture(dir.path()).await;
        let page = stage(&opts, &quality_unit, "page", &quality.doc_id);
        result(&opts, &page);
        let listing = || {
            let mut l = list(&opts.qwen_root, &opts.qwen_spool, None, &Default::default()).unwrap();
            l.joined(&quality.doc_id);
            Some(l)
        };
        let tables = |text: &str| {
            ["pages.parquet", "crops.parquet"]
                .map(|name| (name.to_owned(), text.as_bytes().to_vec(), "x/y"))
                .to_vec()
        };
        let (first, second) = (listing(), listing());
        let (third, fourth) = (listing(), listing());
        let store = dir.path().join("curated");
        std::fs::create_dir_all(&store).unwrap();
        let uploaded = store.join("audit/quality/test");
        opts.curated_url = Some(store.to_str().unwrap().to_owned());

        let out = opts.out_dir.take().unwrap();
        publish(&opts, tables("one"), first).await.unwrap();
        assert_eq!(
            std::fs::read(uploaded.join("pages.parquet")).unwrap(),
            b"one"
        );
        assert!(!uploaded.join(FILE).exists() && !out.join(FILE).exists());

        opts.out_dir = Some(out.clone());
        publish(&opts, tables("two"), second).await.unwrap();
        assert!(!uploaded.join(FILE).exists());
        let record = published(&opts);
        assert!(unit(&record, &page).accounted);
        for name in ["pages.parquet", "crops.parquet"] {
            assert_eq!(std::fs::read(uploaded.join(name)).unwrap(), b"two");
            assert_eq!(std::fs::read(out.join(name)).unwrap(), b"two");
            assert_eq!(record.tables[name], sha256(b"two"));
        }

        // A failed upload changes nothing here: the earlier tables keep their own record, and a
        // directory that had none gets none.
        std::fs::remove_dir_all(&uploaded).unwrap();
        std::fs::write(&uploaded, b"not a directory").unwrap();
        assert!(publish(&opts, tables("three"), third).await.is_err());
        assert_eq!(std::fs::read(out.join("pages.parquet")).unwrap(), b"two");
        assert_eq!(published(&opts), record);
        opts.out_dir = Some(dir.path().join("fresh"));
        assert!(publish(&opts, tables("three"), fourth).await.is_err());
        assert!(!dir.path().join("fresh").exists());
    }

    /// A local curated store and the local copy may not be one directory, under any name.
    #[cfg(unix)]
    #[tokio::test]
    async fn an_out_dir_in_the_uploads_own_directory_is_refused() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (mut opts, ..) = cached_fixture(dir.path()).await;
        let store = dir.path().join("curated");
        let uploaded = store.join("audit/quality/test");
        opts.curated_url = Some(store.to_str().unwrap().to_owned());
        let tables = || vec![("pages.parquet".to_owned(), b"new".to_vec(), "x/y")];
        let refused = |opts: &Options, out: PathBuf| {
            let mut opts = opts.clone();
            opts.out_dir = Some(out);
            async move {
                let direct = publish(&opts, tables(), None).await.unwrap_err();
                let whole = run(&opts).await.unwrap_err();
                for error in [direct, whole] {
                    assert!(error.to_string().contains("--curated-url uploads to"));
                }
            }
        };
        // Before either directory exists.
        refused(&opts, uploaded.clone()).await;
        assert!(!store.exists());
        // A symlink to it that dangles until the upload makes its target.
        let early = dir.path().join("early");
        let target = std::path::absolute(&uploaded).unwrap();
        std::os::unix::fs::symlink(target, &early).unwrap();
        for out in [early.clone(), early.join("local")] {
            let mut opts = opts.clone();
            opts.out_dir = Some(out);
            let error = publish(&opts, tables(), None).await.unwrap_err();
            assert!(error.to_string().contains("does not exist"));
            assert!(!store.exists());
        }
        // A local store with "://" in its path is still local.
        let odd = dir.path().join("cache://v1");
        let mut local = opts.clone();
        local.curated_url = Some(odd.to_str().unwrap().to_owned());
        refused(&local, odd.join("audit/quality/test")).await;
        std::fs::create_dir_all(&uploaded).unwrap();
        std::fs::write(uploaded.join("pages.parquet"), b"old").unwrap();
        let link = dir.path().join("link");
        std::os::unix::fs::symlink(std::fs::canonicalize(&uploaded).unwrap(), &link).unwrap();
        for out in [
            uploaded.clone(),
            uploaded.join("local"),
            link.clone(),
            link.join("local"),
        ] {
            refused(&opts, out).await;
        }
        assert_eq!(
            std::fs::read(uploaded.join("pages.parquet")).unwrap(),
            b"old"
        );
        // Beside it is fine.
        opts.out_dir = Some(store.join("audit/quality/test-out"));
        publish(&opts, tables(), None).await.unwrap();
    }

    #[tokio::test]
    async fn a_wholly_excluded_result_is_accounted_for_and_marked() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, _) = cached_fixture(dir.path()).await;
        let job = stage(
            &opts,
            &quality_unit,
            "dropped",
            "a-page-with-no-quality-unit",
        );
        result(&opts, &job);
        let exclusions = Exclusions::from_rows([usnm_ocr_local::quality_db::ExcludedQwenReading {
            job_id: job.id.clone(),
            wu_id: 1,
            crop_id: None,
        }]);
        let listing = list(&opts.qwen_root, &opts.qwen_spool, None, &exclusions).unwrap();
        let record = listing.record("test", BTreeMap::new());
        let dropped = unit(&record, &job);
        assert!(dropped.excluded);
        assert_eq!(dropped.pages_joined, 0);
        assert!(dropped.accounted);
    }

    #[tokio::test]
    async fn a_xiaomi_unit_is_listed_from_its_own_spool_or_not_at_all() {
        let dir = tempfile::tempdir_in(".").unwrap();
        let (opts, quality_unit, _) = cached_fixture(dir.path()).await;
        let mut job = stage(&opts, &quality_unit, "xiaomi", "a-xiaomi-page");
        job.model = Some(format!(
            "{}test",
            usnm_ocr_contract::qwen::XIAOMI_MODEL_PREFIX
        ));
        job.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_XIAOMI;
        job.id = job.identity().unwrap();
        std::fs::write(
            crate::qwen::units(&opts.qwen_root)
                .join("xiaomi")
                .join(crate::qwen::JOB_FILE),
            serde_json::to_vec(&job).unwrap(),
        )
        .unwrap();
        let xiaomi = dir.path().join("xiaomi-spool");
        std::fs::create_dir_all(&xiaomi).unwrap();
        std::fs::create_dir_all(&opts.qwen_spool).unwrap();
        // A marker of the same name in the other spool is not this unit's.
        for spool in [&xiaomi, &opts.qwen_spool] {
            std::fs::write(
                spool.join(format!("{}_no_output_files", job.workunit())),
                b"",
            )
            .unwrap();
        }
        let none = Exclusions::default();
        let without = list(&opts.qwen_root, &opts.qwen_spool, None, &none).unwrap();
        let record = without.record("test", BTreeMap::new());
        assert_eq!((record.counts.staged, record.units.len()), (1, 0));
        let with = list(&opts.qwen_root, &opts.qwen_spool, Some(&xiaomi), &none).unwrap();
        let record = with.record("test", BTreeMap::new());
        assert_eq!(record.spools.len(), 2);
        let listed = unit(&record, &job);
        assert_eq!((listed.spool, listed.state), (1, State::GaveUp));
    }
}
