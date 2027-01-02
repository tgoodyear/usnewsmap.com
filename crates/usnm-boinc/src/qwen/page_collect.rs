//! The page-mode collector (#1998; design `#1997`, "Gating" and "Cost accounting").
//!
//! `usnm-boinc qwen page-collect` reads a page-mode staging root, the batch-109 spool, the
//! crop-state records `qwen compare --page-rule page-blocks-v1` keeps and, for cost, every
//! checked result (`check --keep`'s `seen` directory), and writes under a HELD root:
//!
//! - `<doc_id>/ours.xml` and `<doc_id>/blocks.json`: the page assembled from LoC's ALTO with
//!   the canonical result's text for each region an agreeing pair judged `agree`
//!   ([`super::page_assemble`]);
//! - `ocr_outputs.jsonl`: one row per held page, for `quality.ocr_outputs` as the reader
//!   `ours-xiaomi` (`load.py xiaomi`), with the engine tag, the damage rate, the completeness
//!   gate's result and the page's agreeing share;
//! - `vlm_page_cost.jsonl`: one row per result and page, for `quality.vlm_page_cost`: GPU
//!   seconds for every returned result, a second replica, a third and an invalid one included;
//! - `summary.json`;
//! - `qwen-coverage.json`, last: which spool files this publication accounts for (#2407,
//!   [`crate::quality::qwen_coverage`]).
//!
//! Nothing here writes `ocr-local`, `ocr-out` or the search index, and the held root may not be
//! under a directory with one of those names. A page is acceptable ([`PageRow::accepted`]) when
//! its agreeing share by characters reaches `--acceptance`; with none given nothing is
//! accepted, as the design has it until the Science Coordinator sets `A`. Every page whose pair
//! was judged is held either way, because `quality_gain` and the blind picks need them to
//! measure it.
use super::consensus::{self, Record, MAX_RECORD};
use super::page_assemble::{self, Facts, Inputs, RegionIn};
use super::page_mode::{BundleProvenance, PageProvenance, PROVENANCE_FILE};
use super::{units, validate, JOB_FILE};
use crate::quality::qwen_coverage;
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde::Serialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use usnm_core::ocr_engine::{Digest, Fields, OcrEngineTag};
use usnm_ocr_contract::{
    boinc::{is_sha256, sha256},
    qwen::{
        Engine, Job, Outcome, Readings, ResultManifest, GPU_MS_CLOCK_ACTIVE, GPU_MS_CLOCK_KEY,
        MAX_JOB_JSON, MAX_RESULT_JSON,
    },
};

/// `boinc/apps/qwen/weights.lock`: the two Xiaomi files' checksums make the tag's `models=`.
pub const WEIGHTS_LOCK: &str = include_str!("../../../../boinc/apps/qwen/weights.lock");
/// The upstream revision `xiaomi-ocr-0-q8_0.gguf` was converted from, short.
pub const XIAOMI_REVISION: &str = "bbd8cf8d21f2";
/// Quantisation and request version.
pub const PROFILE: &str = "q8_0.rv5";
pub const ROUTE: &str = "boinc-page";
/// The reader of `quality.ocr_outputs` and the `ocr_source` of the rows.
pub const READER: &str = "ours-xiaomi";
pub const SOURCE: &str = "usnm-xiaomi";
pub const OCR_OUTPUTS_FILE: &str = "ocr_outputs.jsonl";
pub const COST_FILE: &str = "vlm_page_cost.jsonl";
pub const SUMMARY_FILE: &str = "summary.json";
pub const ALTO_OUT: &str = "ours.xml";
pub const BLOCKS_OUT: &str = "blocks.json";
/// Directories a held page may never be written under.
const FORBIDDEN: [&str; 4] = ["ocr-local", "ocr-out", "ocr-sync", "search"];

/// `models=` of the tag: the first 12 hex digits of the sha256 of the sorted `<name> <sha256>`
/// lines of the model and projector files of `lock` (`weights.lock`'s lines are
/// `<name> <url> <sha256>`).
pub fn models_digest(lock: &str) -> anyhow::Result<String> {
    let mut lines: Vec<String> = Vec::new();
    for name in [super::XIAOMI_FILE, super::XIAOMI_MMPROJ] {
        let line = lock
            .lines()
            .find(|l| l.split_whitespace().next() == Some(name))
            .with_context(|| format!("weights.lock has no {name}"))?;
        let sum = line
            .split_whitespace()
            .last()
            .context("weights.lock line")?;
        ensure!(is_sha256(sum), "weights.lock: {name} has no sha256");
        lines.push(format!("{name} {sum}"));
    }
    lines.sort();
    Ok(sha256(lines.join("\n").as_bytes())[..12].to_owned())
}

fn short(digest: &str) -> anyhow::Result<String> {
    let hex = digest.strip_prefix("sha256:").unwrap_or(digest);
    ensure!(hex.len() >= 12, "digest too short");
    Ok(hex[..12].to_owned())
}

/// The `ocr_engine` tag of a page read with `engine` (13 §13.8.1).
pub fn engine_tag(engine: &Engine, lock: &str) -> anyhow::Result<OcrEngineTag> {
    Ok(OcrEngineTag::new(Fields {
        family: "xiaomi-ocr-0",
        version: XIAOMI_REVISION,
        profile: PROFILE,
        image: Digest::Sha256(short(&engine.image)?),
        models: Digest::Sha256(models_digest(lock)?),
        route: ROUTE,
        route_version: 1,
        contract: 0,
    })?)
}

#[derive(Debug, Clone)]
pub struct Options {
    /// The page-mode staging root (`qwen stage --page-mode --root`).
    pub root: PathBuf,
    /// The `usnm_quality` staging root the pages were cut from, for LoC's ALTO.
    pub quality_root: PathBuf,
    /// Where the batch-109 canonical results land.
    pub spool: PathBuf,
    /// `qwen compare --crop-states`.
    pub crop_states: PathBuf,
    /// `qwen check --keep`: every checked result, for cost. Without it only canonical results
    /// have cost rows.
    pub seen: Option<PathBuf>,
    /// The held root.
    pub held: PathBuf,
    /// The agreeing share by characters a page needs to be acceptable. Unset: none is.
    pub acceptance: Option<f64>,
    /// `weights.lock`'s text (default [`WEIGHTS_LOCK`]).
    pub weights_lock: String,
}

#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct Summary {
    pub units: usize,
    /// Pages assembled and held.
    pub held: usize,
    pub accepted: usize,
    /// Units with no canonical result yet.
    pub pending: usize,
    /// Units whose canonical result no agreeing pair judged region by region.
    pub unjudged: usize,
    /// Units whose canonical result did not finish.
    pub unfinished: usize,
    /// Pages refused: LoC's ALTO is not the one staged, or the regions do not fit it.
    pub refused: usize,
    pub cost_rows: usize,
    /// The staged pages of those units, for the pilot's stop conditions: all of them, those
    /// whose unit has no canonical result yet, and those whose unit came back unfinished or
    /// unjudged (a page `refused` is counted by `refused`).
    pub pages: usize,
    /// Units BOINC gave up (`_error`, `_no_output_files`): settled, invalid, no canonical result.
    pub gave_up: usize,
    /// Units that came back invalid (unfinished, unjudged, given up, or with a page refused):
    /// the pilot's stop condition counts units, as #1998 defines it.
    pub units_invalid: usize,
    pub pages_pending: usize,
    pub pages_invalid: usize,
}

/// One row of `ocr_outputs.jsonl`: the `quality.ocr_outputs` columns (`doc_id`, `reader`,
/// `engine`, `source`, `ocred_at`, `text_chars`, `damage_rate`) and what the page measured.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PageRow {
    pub doc_id: String,
    pub reader: &'static str,
    pub engine: String,
    pub source: &'static str,
    pub ocred_at: String,
    pub text_chars: usize,
    pub damage_rate: Option<f64>,
    pub loc_damage_rate: Option<f64>,
    /// The #1915 completeness gate on the assembled text against LoC's: `pass`, or `short` or
    /// `cover`.
    pub gate: String,
    pub gate_len_ratio: Option<f64>,
    pub gate_cover: Option<f64>,
    pub campaign: String,
    pub job_id: String,
    pub regions: usize,
    pub xiaomi_regions: usize,
    pub loc_by_reason: BTreeMap<&'static str, usize>,
    pub agree_share_regions: Option<f64>,
    pub agree_share_chars: Option<f64>,
    /// Whether `agree_share_chars` reaches `--acceptance`. Never true while it is unset.
    pub accepted: bool,
    pub decade: Option<i32>,
    pub band: Option<String>,
}

/// One row of `vlm_page_cost.jsonl` (`quality.vlm_page_cost`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct CostRow {
    pub doc_id: String,
    pub campaign: String,
    pub job_id: String,
    /// The checked result's name (BOINC's result name); `result_id`, `host_id`, `app_version`
    /// and `platform` are not in a result, and are joined from the BOINC provenance.
    pub result_name: String,
    pub plan_class: Option<String>,
    pub gpu: Option<String>,
    pub gpu_mem_total_mib: Option<u64>,
    pub slots: Option<u32>,
    pub ctx_size: Option<u32>,
    pub load_ms: u64,
    pub engine_ms: u64,
    /// The page's share of the unit's GPU time: the worker's own split by completion tokens,
    /// which counts a discarded generation, else the page's share of the readings' tokens.
    pub page_share: f64,
    /// The worker's own GPU time for the page, over every run of the task and without the time it
    /// was suspended, where the result says it was counted so (`gpu_ms_clock`). Any other result:
    /// `(load_ms + engine_ms) * page_share / 1000`.
    pub gpu_seconds: f64,
    pub regions: usize,
    /// Completion tokens of the page's readings; a discarded generation's are not here.
    pub tokens: u64,
    pub chars_out: usize,
    pub gpu_mem_peak_mib: Option<u64>,
    pub outcome: Outcome,
    /// An agreeing pair includes this result.
    pub validated: bool,
    /// This is the unit's canonical result.
    pub canonical: bool,
}

/// A staged page of a unit: its own regions, and where it was cut from.
struct UnitPage<'a> {
    doc_id: &'a str,
    /// A bundle's crop-id prefix, `<doc_id>:`; empty for a single page.
    prefix: String,
    prov: PageProvenance,
    file_name: String,
}

fn unit_pages<'a>(unit: &Path, job: &'a Job) -> anyhow::Result<Vec<UnitPage<'a>>> {
    let bytes = read(&unit.join(PROVENANCE_FILE), 4 << 20)
        .with_context(|| format!("{}: {PROVENANCE_FILE}", unit.display()))?;
    if job.pages.is_empty() {
        let prov: PageProvenance = serde_json::from_slice(&bytes)
            .with_context(|| format!("{}: {PROVENANCE_FILE}", unit.display()))?;
        ensure!(prov.doc_id == job.doc_id, "{}: wrong page", unit.display());
        return Ok(vec![UnitPage {
            doc_id: &job.doc_id,
            prefix: String::new(),
            prov,
            file_name: job.input.source.clone(),
        }]);
    }
    let bundle: BundleProvenance = serde_json::from_slice(&bytes)
        .with_context(|| format!("{}: {PROVENANCE_FILE}", unit.display()))?;
    job.pages
        .iter()
        .map(|bp| {
            let prov = bundle
                .pages
                .iter()
                .find(|p| p.doc_id == bp.doc_id)
                .cloned()
                .with_context(|| format!("{}: no provenance for {}", unit.display(), bp.doc_id))?;
            Ok(UnitPage {
                doc_id: &bp.doc_id,
                prefix: format!("{}:", bp.doc_id),
                prov,
                file_name: bp.input.source.clone(),
            })
        })
        .collect()
}

/// The `Loaded` of the canonical result of `job`, when its files are in the spool.
fn canonical(spool: &Path, job: &Job) -> anyhow::Result<Option<validate::Loaded>> {
    let wu = job.workunit();
    let files = crate::quality::collect::spool_files(spool, &wu, &super::outputs());
    if !files.iter().all(|f| f.exists()) {
        return Ok(None);
    }
    let got = validate::load(&files).with_context(|| format!("canonical result {wu}"))?;
    ensure!(
        got.result.job_id == job.id,
        "{wu}: result does not belong to its job"
    );
    Ok(Some(got))
}

/// The `readings_sha256` of every result an agreeing pair of `job_id` includes.
fn agreeing(dir: &Path, job_id: &str) -> anyhow::Result<BTreeSet<String>> {
    let mut out = BTreeSet::new();
    for path in consensus::record_paths(dir, job_id)? {
        let r: Record = serde_json::from_slice(&read(&path, MAX_RECORD)?)
            .with_context(|| format!("crop states {}", path.display()))?;
        if r.agree {
            out.extend(r.readings_sha256);
        }
    }
    Ok(out)
}

/// When the canonical result of the unit at `dir` was finished, or None when it has no readable one.
fn finished(spool: &Path, dir: &Path) -> Option<chrono::DateTime<chrono::Utc>> {
    let job: Job = serde_json::from_slice(&read(&dir.join(JOB_FILE), MAX_JOB_JSON).ok()?).ok()?;
    let name = format!("{}__file_{}", job.workunit(), super::RESULT_FILE);
    let result: ResultManifest =
        serde_json::from_slice(&read(&spool.join(name), MAX_RESULT_JSON).ok()?).ok()?;
    completed(&result)
}

fn completed(result: &ResultManifest) -> Option<chrono::DateTime<chrono::Utc>> {
    let at = chrono::DateTime::parse_from_rfc3339(&result.completed_at).ok()?;
    Some(at.with_timezone(&chrono::Utc))
}

fn is_held_path(p: &Path) -> bool {
    p.components().any(|c| {
        c.as_os_str()
            .to_str()
            .is_some_and(|n| FORBIDDEN.contains(&n))
    })
}

fn diag_u32(r: &Readings, key: &str) -> Option<u32> {
    r.diag.get(key)?.parse().ok()
}

/// The worker's own split of a unit's GPU time over its `pages` pages, in milliseconds, from the
/// result's `gpu_ms_by_page` diag entries (`0=ms,1=ms,...`, sixteen pages to an entry). The
/// worker splits by the tokens of every generation, the discarded ones included. None unless
/// every page has exactly one value.
fn worker_split(r: &Readings, pages: usize) -> Option<Vec<u64>> {
    let mut ms = vec![None; pages];
    for (key, value) in &r.diag {
        if key != "gpu_ms_by_page" && !key.starts_with("gpu_ms_by_page_") {
            continue;
        }
        for entry in value.split(',') {
            let (page, v) = entry.split_once('=')?;
            let slot = ms.get_mut(page.parse::<usize>().ok()?)?;
            if slot.replace(v.parse::<u64>().ok()?).is_some() {
                return None;
            }
        }
    }
    ms.into_iter().collect()
}

/// The checked results under `--seen`, listed once for the whole collection and grouped by
/// workunit: a directory is `<workunit>_<n>`, BOINC's result name.
struct Seen {
    by_workunit: BTreeMap<String, Vec<(String, PathBuf)>>,
}

impl Seen {
    fn scan(seen: &Path) -> anyhow::Result<Seen> {
        let mut by_workunit: BTreeMap<String, Vec<(String, PathBuf)>> = BTreeMap::new();
        let entries = match std::fs::read_dir(seen) {
            Ok(e) => e,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Seen { by_workunit }),
            Err(e) => return Err(e).context("reading the seen results"),
        };
        for entry in entries {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().into_owned();
            let Some((workunit, n)) = name.rsplit_once('_') else {
                continue;
            };
            if n.is_empty() || !n.bytes().all(|b| b.is_ascii_digit()) {
                continue;
            }
            by_workunit
                .entry(workunit.to_owned())
                .or_default()
                .push((name, entry.path()));
        }
        Ok(Seen { by_workunit })
    }

    /// Every checked result of `job`, by name.
    fn results(&self, job: &Job) -> Vec<(String, ResultManifest, Readings)> {
        let mut out = Vec::new();
        for (name, dir) in self.by_workunit.get(&job.workunit()).into_iter().flatten() {
            let Ok(manifest) = read(&dir.join(super::RESULT_FILE), MAX_RESULT_JSON) else {
                continue;
            };
            let Ok(readings) = read(
                &dir.join(super::READINGS_FILE),
                usnm_ocr_contract::qwen::MAX_READINGS,
            ) else {
                continue;
            };
            let (Ok(m), Ok(r)) = (
                serde_json::from_slice::<ResultManifest>(&manifest),
                serde_json::from_slice::<Readings>(&readings),
            ) else {
                continue;
            };
            if m.job_id == job.id && m.readings_sha256 == sha256(&readings) {
                out.push((name.clone(), m, r));
            }
        }
        out.sort_by(|a, b| a.0.cmp(&b.0));
        out
    }
}

/// Which of `results` is the canonical one: the first, by result name, whose retained
/// manifest and readings are the canonical result's. Two executions can return the same
/// bytes; only one is marked, and its name is the one the held page cites.
fn canonical_index(
    results: &[(String, ResultManifest, Readings)],
    canon: Option<&validate::Loaded>,
) -> Option<usize> {
    let canon = canon?;
    results.iter().position(|(_, m, _)| {
        m == &canon.result && m.readings_sha256 == canon.result.readings_sha256
    })
}

fn cost_rows(
    pages: &[UnitPage<'_>],
    job: &Job,
    results: &[(String, ResultManifest, Readings)],
    canonical: Option<usize>,
    agreeing: &BTreeSet<String>,
) -> Vec<CostRow> {
    let mut rows = Vec::new();
    for (i, (name, m, r)) in results.iter().enumerate() {
        let total: u64 = r.readings.iter().map(|x| u64::from(x.tokens)).sum();
        // The worker's own split counts the GPU time of every run of the task, and the tokens of
        // a reading discarded as over its region's budget. The result's load and read times are
        // the last run's alone, with any suspension in it. An older worker's split has suspended
        // time in it too: it gives the share where a region was refused, and never the time.
        let active = r.diag.get(GPU_MS_CLOCK_KEY).map(String::as_str) == Some(GPU_MS_CLOCK_ACTIVE);
        let split = worker_split(r, pages.len())
            .filter(|ms| (active || !r.refused.is_empty()) && ms.iter().any(|v| *v > 0));
        for (at, p) in pages.iter().enumerate() {
            let mine: Vec<_> = r
                .readings
                .iter()
                .filter(|x| p.prefix.is_empty() || x.id.starts_with(&p.prefix))
                .collect();
            let tokens: u64 = mine.iter().map(|x| u64::from(x.tokens)).sum();
            // A result that read nothing still held the GPU: its time goes to the pages in
            // equal shares.
            let page_share = if let Some(ms) = &split {
                ms[at] as f64 / ms.iter().map(|v| *v as f64).sum::<f64>()
            } else if total > 0 {
                tokens as f64 / total as f64
            } else {
                1.0 / pages.len() as f64
            };
            rows.push(CostRow {
                doc_id: p.doc_id.to_owned(),
                campaign: p.prov.campaign.clone(),
                job_id: job.id.clone(),
                result_name: name.clone(),
                plan_class: m.host.plan_class.clone(),
                gpu: m.host.gpu.clone(),
                gpu_mem_total_mib: m.host.gpu_mem_total_mib,
                slots: diag_u32(r, "slots"),
                ctx_size: diag_u32(r, "ctx_size"),
                load_ms: m.load_ms,
                engine_ms: m.engine_ms,
                page_share,
                gpu_seconds: split.as_ref().filter(|_| active).map_or_else(
                    || (m.load_ms + m.engine_ms) as f64 * page_share / 1000.0,
                    |ms| ms[at] as f64 / 1000.0,
                ),
                regions: mine.len(),
                tokens,
                chars_out: mine.iter().map(|x| x.text.chars().count()).sum(),
                gpu_mem_peak_mib: m.gpu_mem_peak_mib,
                outcome: m.outcome,
                validated: agreeing.contains(&m.readings_sha256),
                canonical: canonical == Some(i),
            });
        }
    }
    rows
}

fn jsonl<T: Serialize>(rows: &[T]) -> anyhow::Result<Vec<u8>> {
    let mut out = Vec::new();
    for r in rows {
        serde_json::to_writer(&mut out, r)?;
        out.push(b'\n');
    }
    Ok(out)
}

/// The source of LoC's ALTO for `doc` in a `usnm_quality` staging root.
fn loc_alto(quality_root: &Path, doc: &str) -> anyhow::Result<Vec<u8>> {
    for dir in [
        quality_root.join("pages").join(doc),
        crate::quality::units(quality_root).join(doc),
    ] {
        let path = dir.join(crate::quality::ALTO_FILE);
        if path.is_file() {
            return read(&path, usnm_ocr_contract::quality::MAX_ALTO);
        }
    }
    anyhow::bail!("{doc}: no staged ALTO under {}", quality_root.display())
}

/// Collects the root: assembles and holds each page whose canonical result an agreeing pair
/// judged region by region, and writes the rows. Run again, it rewrites the same bytes for
/// the same inputs.
pub fn run(opts: &Options) -> anyhow::Result<Summary> {
    run_with(opts, || {})
}

/// `run`, with `ordered` called between ordering the units and reading their results: the spool
/// is live, and a test puts a result there at that moment.
fn run_with(opts: &Options, ordered: impl FnOnce()) -> anyhow::Result<Summary> {
    ensure!(
        !is_held_path(&opts.held),
        "{}: held pages are never written under ocr-local, ocr-out, ocr-sync or search",
        opts.held.display()
    );
    if let Some(a) = opts.acceptance {
        ensure!((0.0..=1.0).contains(&a), "--acceptance is 0 to 1");
    }
    std::fs::create_dir_all(&opts.held)?;
    // The destination as the filesystem has it: a relative path run from inside a forbidden
    // tree, or a symlink into one, is refused on what it resolves to.
    let held = std::fs::canonicalize(&opts.held)
        .with_context(|| format!("resolving {}", opts.held.display()))?;
    ensure!(
        !is_held_path(&held),
        "{} resolves to {}: held pages are never written under ocr-local, ocr-out, ocr-sync or search",
        opts.held.display(),
        held.display()
    );
    let resolved = Options {
        held,
        ..opts.clone()
    };
    let opts = &resolved;
    let dir = units(&opts.root);
    let unit_dirs: Vec<PathBuf> = match std::fs::read_dir(&dir) {
        Ok(e) => e
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.join(JOB_FILE).exists())
            .collect(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Vec::new(),
        Err(e) => return Err(e).context("reading the staging root"),
    };
    // The spool as it is before any result is read: what the coverage record can claim (#2407).
    let mut coverage = qwen_coverage::list_page_mode(&opts.root, &opts.spool)?;
    // By the time of the result, then by name: when two units read one page, the newest reading is
    // held last and stays, and `quality_gain.py` takes a page's newest row.
    let mut unit_dirs: Vec<_> = unit_dirs
        .into_iter()
        .map(|dir| (finished(&opts.spool, &dir), dir))
        .collect();
    unit_dirs.sort();
    ordered();
    // The units each held page was written from. A page two units read is written twice, and only
    // the last one's text is in the held root. The record accounts for both and lists the page as
    // shared, so the replaced reading can be found in its unit's own files (#1864).
    let mut held_from: BTreeMap<String, Vec<String>> = BTreeMap::new();
    // The checked results are listed once, not for each unit.
    let seen = opts.seen.as_deref().map(Seen::scan).transpose()?;
    let mut summary = Summary::default();
    // One row a page, of the unit whose text stays held.
    let mut pages: BTreeMap<String, PageRow> = BTreeMap::new();
    let mut costs: Vec<CostRow> = Vec::new();
    for (ordered_at, unit) in unit_dirs {
        let job: Job = serde_json::from_slice(&read(&unit.join(JOB_FILE), MAX_JOB_JSON)?)
            .with_context(|| format!("{}", unit.display()))?;
        let Some(page_mode) = &job.page_mode else {
            continue;
        };
        summary.units += 1;
        let staged = unit_pages(&unit, &job)?;
        summary.pages += staged.len();
        let canon = canonical(&opts.spool, &job)?;
        let agreeing_shas = agreeing(&opts.crop_states, &job.id)?;
        // A result that came or changed after the units were ordered may be out of its place, and
        // an older reading would then replace it. The unit waits for the next run.
        let (canon, deferred) = match canon {
            Some(c) if completed(&c.result) != ordered_at => (None, true),
            c => (c, false),
        };
        // A unit is settled once it has a canonical result or BOINC gave it up.
        let gave_up = canon.is_none()
            && !deferred
            && crate::quality::collect::gave_up(&opts.spool, &job.workunit());
        // Cost counts every checked result (`--seen`, whose directory names are BOINC's result
        // names: the key the cost table is unique on), and only for a settled unit, so a row's
        // `validated` and `canonical` are final when it is loaded. Without `--seen` there is
        // no result identity, and no cost row is made.
        let results = match &opts.seen {
            Some(_) if canon.is_some() || gave_up => {
                seen.as_ref().map(|s| s.results(&job)).unwrap_or_default()
            }
            _ => Vec::new(),
        };
        let canonical_at = canonical_index(&results, canon.as_ref());
        let rows = cost_rows(&staged, &job, &results, canonical_at, &agreeing_shas);
        summary.cost_rows += rows.len();
        costs.extend(rows);
        let Some(canon) = canon else {
            if gave_up {
                // `_error` or `_no_output_files`: settled, and invalid.
                summary.gave_up += 1;
                summary.units_invalid += 1;
                summary.pages_invalid += staged.len();
            } else {
                summary.pending += 1;
                summary.pages_pending += staged.len();
            }
            continue;
        };
        if canon.result.outcome != Outcome::Ok {
            // No text of an unfinished result is held, the regions it did read included. Its
            // canonical result's cost rows are what this publication keeps of it: one for each
            // staged page, and only when `--seen` has that result.
            if canonical_at.is_some() {
                for p in &staged {
                    coverage.joined_from(&job.workunit(), p.doc_id);
                }
            }
            summary.unfinished += 1;
            summary.units_invalid += 1;
            summary.pages_invalid += staged.len();
            continue;
        }
        let Some(states) =
            consensus::agreed_states(&opts.crop_states, &job.id, &canon.result.readings_sha256)?
        else {
            summary.unjudged += 1;
            summary.units_invalid += 1;
            summary.pages_invalid += staged.len();
            continue;
        };
        let tag = engine_tag(&job.engine, &opts.weights_lock)?.to_string();
        let pair = states.results.clone();
        let canonical_name = canonical_at.map(|i| results[i].0.clone());
        let refused_before = summary.refused;
        for p in &staged {
            match hold_page(
                opts,
                &job,
                page_mode,
                p,
                &canon,
                &states,
                &tag,
                &pair,
                canonical_name.as_deref(),
            ) {
                Ok(row) => {
                    summary.held += 1;
                    summary.accepted += usize::from(row.accepted);
                    held_from
                        .entry(p.doc_id.to_owned())
                        .or_default()
                        .push(job.workunit());
                    pages.insert(p.doc_id.to_owned(), row);
                }
                Err(e) => {
                    eprintln!("{}: not held: {e:#}", p.doc_id);
                    // A page an earlier unit held may have been written over in part.
                    held_from.remove(p.doc_id);
                    summary.refused += 1;
                }
            }
        }
        summary.units_invalid += usize::from(summary.refused > refused_before);
    }
    let pages: Vec<PageRow> = pages.into_values().collect();
    costs.sort_by(|a, b| (&a.doc_id, &a.result_name).cmp(&(&b.doc_id, &b.result_name)));
    for (doc, workunits) in &held_from {
        for workunit in workunits {
            coverage.joined_from(workunit, doc);
        }
    }
    let mut tables = BTreeMap::new();
    for (name, bytes) in [
        (OCR_OUTPUTS_FILE, jsonl(&pages)?),
        (COST_FILE, jsonl(&costs)?),
    ] {
        atomic(&opts.held.join(name), &bytes)?;
        tables.insert(name.to_owned(), sha256(&bytes));
    }
    atomic(
        &opts.held.join(SUMMARY_FILE),
        &serde_json::to_vec_pretty(&summary)?,
    )?;
    // After the tables it describes and with their digests, as `quality collect` writes it: a
    // run that stops before this leaves a record that does not match its tables. The campaign
    // is the staging root's name.
    let campaign = std::fs::canonicalize(&opts.root)
        .ok()
        .and_then(|p| Some(p.file_name()?.to_string_lossy().into_owned()))
        .unwrap_or_default();
    atomic(
        &opts.held.join(qwen_coverage::FILE),
        &serde_json::to_vec(&coverage.record(&campaign, tables))?,
    )?;
    Ok(summary)
}

#[allow(clippy::too_many_arguments)]
fn hold_page(
    opts: &Options,
    job: &Job,
    page_mode: &usnm_ocr_contract::qwen::PageMode,
    p: &UnitPage<'_>,
    canon: &validate::Loaded,
    states: &consensus::PairStates,
    tag: &str,
    pair: &[String],
    canonical_name: Option<&str>,
) -> anyhow::Result<PageRow> {
    usnm_ocr_contract::quality::check_doc_id(p.doc_id)?;
    let alto = loc_alto(&opts.quality_root, p.doc_id)?;
    ensure!(
        sha256(&alto) == p.prov.loc_alto_sha256,
        "LoC's ALTO changed since staging"
    );
    let regions: Vec<RegionIn<'_>> = page_mode
        .regions
        .iter()
        .filter(|r| p.prefix.is_empty() || r.id.starts_with(&p.prefix))
        .map(|r| RegionIn {
            region: r,
            crop: &r.id[p.prefix.len()..],
            reading: canon
                .readings
                .readings
                .iter()
                .find(|x| x.id == r.id)
                .map(|x| x.text.as_str()),
            state: states.regions.get(&r.id).map(|v| (v.state, v.score)),
        })
        .collect();
    ensure!(!regions.is_empty(), "the unit has no region of this page");
    let other = canonical_name.and_then(|c| pair.iter().find(|n| n.as_str() != c));
    let mut notes = vec![
        ("usnm_engine_image".to_owned(), job.engine.image.clone()),
        ("usnm_llama_image".to_owned(), job.engine.llama.clone()),
        ("usnm_job_id".to_owned(), job.id.clone()),
    ];
    if let Some(c) = &canon.result.host.plan_class {
        notes.push(("usnm_plan_class".to_owned(), c.clone()));
    }
    if let Some(n) = canonical_name {
        notes.push(("usnm_boinc_result".to_owned(), n.to_owned()));
    }
    if let Some(n) = other {
        notes.push(("usnm_pair_result".to_owned(), n.clone()));
    }
    let facts = Facts {
        tag,
        model: &job.engine.models[0].name,
        revision: XIAOMI_REVISION,
        prompt_version: job.prompt_version,
        image: &job.engine.image,
        llama: &job.engine.llama,
        weights: &job.engine.weights,
        completed_at: Some(&canon.result.completed_at),
    };
    let assembled = page_assemble::assemble(&Inputs {
        doc_id: p.doc_id,
        loc_alto: &alto,
        dims: (p.prov.page_width, p.prov.page_height),
        file_name: &p.file_name,
        language: &job.language,
        regions,
        facts,
        notes,
    })?;
    let page_dir = opts.held.join(p.doc_id);
    std::fs::create_dir_all(&page_dir)?;
    // A page directory that is a symlink is not written through, wherever it leads. Out of the
    // held root it could reach a published tree. Into it, two pages would share a directory, and
    // the coverage record would count a page the other one's text had replaced. `opts.held` is
    // resolved, so a real directory resolves to its own path.
    let resolved = std::fs::canonicalize(&page_dir)?;
    ensure!(
        resolved == page_dir,
        "{}: the page directory resolves to {}",
        p.doc_id,
        resolved.display()
    );
    atomic(&page_dir.join(ALTO_OUT), assembled.alto.as_bytes())?;
    atomic(
        &page_dir.join(BLOCKS_OUT),
        &serde_json::to_vec_pretty(&assembled.blocks)?,
    )?;
    // LoC's text, for the gate and the damage rate it is compared with.
    let loc_page = crate::quality::parse_alto(
        &alto,
        f64::from(p.prov.page_width),
        f64::from(p.prov.page_height),
    )?;
    let loc_text = usnm_alto::text(&loc_page);
    let langs = [job.language.as_str()];
    let ours = usnm_ocr_local::pages::Scores::of(&assembled.text, &langs);
    let loc = usnm_ocr_local::pages::Scores::of(&loc_text, &langs);
    let (measure, verdict) =
        usnm_ocr_local::rule::Completeness::default().check(&assembled.text, Some(&loc_text));
    let b = &assembled.blocks;
    Ok(PageRow {
        doc_id: p.doc_id.to_owned(),
        reader: READER,
        engine: tag.to_owned(),
        source: SOURCE,
        ocred_at: chrono::DateTime::parse_from_rfc3339(&canon.result.completed_at)?
            .with_timezone(&chrono::Utc)
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
        text_chars: assembled.text.chars().count(),
        damage_rate: ours.damage_rate,
        loc_damage_rate: loc.damage_rate,
        gate: verdict.map_or_else(|k| k.as_str().to_owned(), |()| "pass".to_owned()),
        gate_len_ratio: measure.map(|m| m.len_ratio),
        gate_cover: measure.map(|m| m.cover),
        campaign: p.prov.campaign.clone(),
        job_id: job.id.clone(),
        regions: b.regions,
        xiaomi_regions: b.xiaomi,
        loc_by_reason: b.loc_by_reason.clone(),
        agree_share_regions: b.agree_share_regions,
        agree_share_chars: b.agree_share_chars,
        accepted: opts
            .acceptance
            .zip(b.agree_share_chars)
            .is_some_and(|(a, s)| s >= a),
        decade: p.prov.stratum.as_ref().map(|s| s.decade),
        band: p.prov.stratum.as_ref().map(|s| s.band.clone()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::qwen::page_mode::{Params, Stats};
    use crate::qwen::validate::{compare_with, load, BundleVerdict, Compare, Rule};
    use usnm_ocr_contract::{
        quality::{BundleSlice, Input},
        qwen::{
            BundlePage, Crop, Model, PageMode, Reading, Region, PROMPT_VERSION_XIAOMI, VERSION,
        },
    };

    const DOC: &str = "sn1_1900-01-01_ed-1_seq-1";
    const ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><MeasurementUnit>pixel</MeasurementUnit></Description><Layout><Page ID="P1" WIDTH="1000" HEIGHT="1400" PHYSICAL_IMG_NR="1"><PrintSpace>
<TextBlock ID="B1" HPOS="0" VPOS="0" WIDTH="1000" HEIGHT="100"><TextLine ID="B1L1" HPOS="0" VPOS="0" WIDTH="600" HEIGHT="30"><String CONTENT="The" HPOS="0" VPOS="0" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="shlp" HPOS="110" VPOS="0" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="sailed" HPOS="220" VPOS="0" WIDTH="150" HEIGHT="30"/><SP/><String CONTENT="for" HPOS="380" VPOS="0" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="England" HPOS="490" VPOS="0" WIDTH="100" HEIGHT="30"/></TextLine></TextBlock>
<TextBlock ID="B2" HPOS="0" VPOS="200" WIDTH="1000" HEIGHT="100"><TextLine ID="B2L1" HPOS="0" VPOS="200" WIDTH="600" HEIGHT="30"><String CONTENT="Eggs" HPOS="0" VPOS="200" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="twelve" HPOS="110" VPOS="200" WIDTH="150" HEIGHT="30"/><SP/><String CONTENT="cents" HPOS="270" VPOS="200" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="dozen" HPOS="380" VPOS="200" WIDTH="100" HEIGHT="30"/></TextLine></TextBlock>
<TextBlock ID="B3" HPOS="0" VPOS="400" WIDTH="1000" HEIGHT="100"><TextLine ID="B3L1" HPOS="0" VPOS="400" WIDTH="600" HEIGHT="30"><String CONTENT="Coal" HPOS="0" VPOS="400" WIDTH="100" HEIGHT="30"/><SP/><String CONTENT="sold" HPOS="110" VPOS="400" WIDTH="100" HEIGHT="30"/></TextLine></TextBlock>
</PrintSpace></Page></Layout></alto>"#;

    fn engine() -> Engine {
        Engine {
            image: format!("sha256:{}", "a".repeat(64)),
            llama: format!("sha256:{}", "b".repeat(64)),
            models: vec![Model {
                file: super::super::XIAOMI_FILE.into(),
                min_gpu_mb: 2000,
                mmproj: super::super::XIAOMI_MMPROJ.into(),
                name: super::super::XIAOMI_MODEL.into(),
            }],
            weights: format!("sha256:{}", "c".repeat(64)),
        }
    }

    fn crop(id: &str, y: u32, text: &str) -> Crop {
        Crop {
            rect: [0, y, 700, y + 40],
            id: id.into(),
            loc_text: text.into(),
            stratum: "region".into(),
        }
    }

    fn job() -> Job {
        let mut j = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: 600,
            crops: vec![
                crop("r0001", 0, "The shlp sailed for England"),
                crop("r0002", 200, "Eggs twelve cents dozen"),
                crop("r0003", 400, "Coal sold"),
            ],
            doc_id: DOC.into(),
            engine: engine(),
            gpu_timeout_secs: 600,
            group: "x08-eng-pilot".into(),
            input: Input {
                bytes: 3,
                sha256: sha256(b"jpg"),
                source: "https://tile.loc.gov/img".into(),
            },
            language: "eng".into(),
            max_tokens_per_1000px2: 4,
            pages: vec![],
            prompt_version: PROMPT_VERSION_XIAOMI,
            model: Some(super::super::XIAOMI_MODEL.into()),
            page_mode: Some(PageMode {
                regions: vec![
                    Region {
                        id: "r0001".into(),
                        block: "B1".into(),
                        lines: vec!["B1L1".into()],
                    },
                    Region {
                        id: "r0002".into(),
                        block: "B2".into(),
                        lines: vec!["B2L1".into()],
                    },
                    Region {
                        id: "r0003".into(),
                        block: "B3".into(),
                        lines: vec!["B3L1".into()],
                    },
                ],
                slots: None,
            }),
            precut: None,
        };
        j.id = j.identity().unwrap();
        j
    }

    #[test]
    fn the_workers_split_is_read_only_when_every_page_has_one_value() {
        let with = |entries: &[(&str, &str)]| Readings {
            refused: vec!["a:r1".into()],
            v: VERSION,
            job_id: "j".into(),
            device: "cuda".into(),
            diag: entries
                .iter()
                .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
                .collect(),
            model: None,
            outcome: Outcome::Ok,
            prompt_version: PROMPT_VERSION_XIAOMI,
            readings: Vec::new(),
        };
        // Page 0's only generation was discarded: its readings have no tokens, its split does.
        let r = with(&[("gpu_ms_by_page", "0=900,1=100"), ("slots", "2")]);
        assert_eq!(worker_split(&r, 2), Some(vec![900, 100]));
        let long = with(&[("gpu_ms_by_page", "0=1"), ("gpu_ms_by_page_2", "1=2")]);
        assert_eq!(worker_split(&long, 2), Some(vec![1, 2]));
        // A page missing, listed twice or past the unit, or a value that is not a number.
        assert_eq!(worker_split(&r, 3), None);
        assert_eq!(worker_split(&r, 1), None);
        assert_eq!(worker_split(&with(&[("slots", "2")]), 2), None);
        let twice = with(&[("gpu_ms_by_page", "0=1,1=2"), ("gpu_ms_by_page_2", "1=2")]);
        assert_eq!(worker_split(&twice, 2), None);
        assert_eq!(
            worker_split(&with(&[("gpu_ms_by_page", "0=x,1=2")]), 2),
            None
        );
    }

    /// The worker's own GPU time is the cost where the result says it has no suspended time in it,
    /// whether or not a region was refused. An older worker's gives at most the page's share.
    #[test]
    fn the_cost_is_the_workers_own_gpu_time_where_the_result_has_it() {
        let job = job();
        let pages = [UnitPage {
            doc_id: DOC,
            prefix: String::new(),
            prov: provenance(DOC),
            file_name: String::new(),
        }];
        let dir = tempfile::tempdir().unwrap();
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let files = write_result(dir.path(), "x_0", &job, &all, "4");
        let l = load(&files).unwrap();
        let cost = |diag: Option<&str>, active: bool, refused: bool| {
            let mut r = l.readings.clone();
            if active {
                r.diag
                    .insert(GPU_MS_CLOCK_KEY.into(), GPU_MS_CLOCK_ACTIVE.into());
            }
            if refused {
                r.refused.push("r0009".into());
            }
            if let Some(v) = diag {
                r.diag.insert("gpu_ms_by_page".into(), v.into());
            }
            let results = [("x_0".to_owned(), l.result.clone(), r)];
            let rows = cost_rows(&pages, &job, &results, None, &BTreeSet::new());
            (rows[0].gpu_seconds, rows[0].page_share)
        };
        for refused in [false, true] {
            assert_eq!(cost(None, true, refused), (100.0, 1.0));
            assert_eq!(cost(Some("0=250000"), true, refused), (250.0, 1.0));
            assert_eq!(cost(Some("0=0"), true, refused), (100.0, 1.0));
            assert_eq!(cost(Some("0=250000"), false, refused), (100.0, 1.0));
        }
    }

    /// A finished Xiaomi result of `job` reading `texts`, as the worker writes it: the three
    /// files in `dir`, named `name`.
    fn write_result(
        dir: &Path,
        name: &str,
        job: &Job,
        texts: &[(&str, &str)],
        slots: &str,
    ) -> Vec<PathBuf> {
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: job.id.clone(),
            device: "vulkan".into(),
            diag: [
                ("slots".to_owned(), slots.to_owned()),
                ("ctx_size".to_owned(), "16384".to_owned()),
            ]
            .into(),
            model: job.model.clone(),
            outcome: Outcome::Ok,
            prompt_version: PROMPT_VERSION_XIAOMI,
            readings: texts
                .iter()
                .map(|(id, t)| Reading {
                    id: (*id).to_owned(),
                    ms: 10,
                    text: (*t).to_owned(),
                    tokens: t.len() as u32,
                })
                .collect(),
        };
        let rb = serde_json::to_vec(&readings).unwrap();
        let host = usnm_ocr_contract::surya::Host {
            plan_class: Some("nvidia_vulkan_x08p".into()),
            gpu: Some("GPU 0".into()),
            ..Default::default()
        };
        let manifest = ResultManifest {
            v: VERSION,
            job_id: job.id.clone(),
            completed_at: "2026-11-20T10:00:00Z".into(),
            crops: job.crops.len() as u32,
            device: "vulkan".into(),
            diag_bytes: 4,
            diag_sha256: sha256(b"diag"),
            engine: job.engine.clone(),
            engine_ms: 90_000,
            gpu_mem_peak_mib: Some(1500),
            host,
            load_ms: 10_000,
            model: job.model.clone(),
            outcome: Outcome::Ok,
            peak_rss_kib: None,
            read: texts.len() as u32,
            readings_bytes: rb.len() as u64,
            readings_sha256: sha256(&rb),
            unit_error: None,
        };
        let files: Vec<PathBuf> = ["rd", "r", "d"]
            .iter()
            .map(|n| dir.join(format!("{name}_{n}")))
            .collect();
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&manifest).unwrap()).unwrap();
        std::fs::write(&files[2], "diag").unwrap();
        files
    }

    struct World {
        _tmp: tempfile::TempDir,
        opts: Options,
        job: Job,
    }

    fn provenance(doc: &str) -> PageProvenance {
        PageProvenance {
            schema: 1,
            campaign: "x08-eng-pilot".into(),
            doc_id: doc.into(),
            quality_sha256: sha256(b"q"),
            loc_alto_sha256: sha256(ALTO.as_bytes()),
            page_sha256: sha256(b"jpg"),
            page_width: 1000,
            page_height: 1400,
            params: Params::default(),
            stats: Stats::default(),
            est_fast_secs: 400,
            deadline_secs: 3600,
            stratum: None,
        }
    }

    fn world(a: &[(&str, &str)], b: &[(&str, &str)]) -> World {
        world_of(
            job(),
            &serde_json::to_vec(&provenance(DOC)).unwrap(),
            &[DOC],
            a,
            b,
        )
    }

    /// One staged unit for `job` over `docs`, with results `a` and `b` from two hosts.
    fn world_of(
        job: Job,
        prov: &[u8],
        docs: &[&str],
        a: &[(&str, &str)],
        b: &[(&str, &str)],
    ) -> World {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        let unit = units(&root.join("stage")).join(DOC);
        std::fs::create_dir_all(&unit).unwrap();
        std::fs::write(unit.join(JOB_FILE), serde_json::to_vec(&job).unwrap()).unwrap();
        std::fs::write(unit.join(PROVENANCE_FILE), prov).unwrap();
        for doc in docs {
            let q = root.join("quality").join("pages").join(doc);
            std::fs::create_dir_all(&q).unwrap();
            std::fs::write(q.join(crate::quality::ALTO_FILE), ALTO).unwrap();
        }
        // Two hosts' results, compared under page-blocks-v1.
        let res = root.join("res");
        std::fs::create_dir_all(&res).unwrap();
        let fa = write_result(&res, &format!("{}_0", job.workunit()), &job, a, "4");
        let fb = write_result(&res, &format!("{}_1", job.workunit()), &job, b, "2");
        let states = root.join("states");
        let _ = compare_with(
            &fa,
            &fb,
            Compare {
                min_dice: 0.5,
                rule: Rule::PageBlocksV1,
                bundle_verdict: BundleVerdict::Unit,
                log: None,
                pages: None,
                crop_states: Some(&states),
                guard_job: None,
            },
        );
        // The canonical result is A's, in the spool as BOINC leaves it; every result is kept.
        let spool = root.join("spool");
        std::fs::create_dir_all(&spool).unwrap();
        for (src, out) in fa.iter().zip(super::super::outputs()) {
            std::fs::copy(src, spool.join(format!("{}__file_{out}", job.workunit()))).unwrap();
        }
        let seen = root.join("seen");
        for (files, n) in [(&fa, 0), (&fb, 1)] {
            let d = seen.join(format!("{}_{n}", job.workunit()));
            std::fs::create_dir_all(&d).unwrap();
            std::fs::copy(&files[0], d.join(super::super::READINGS_FILE)).unwrap();
            std::fs::copy(&files[1], d.join(super::super::RESULT_FILE)).unwrap();
        }
        let _ = load(&fa).unwrap();
        World {
            opts: Options {
                root: root.join("stage"),
                quality_root: root.join("quality"),
                spool,
                crop_states: states,
                seen: Some(seen),
                held: root.join("held"),
                acceptance: None,
                weights_lock: WEIGHTS_LOCK.to_owned(),
            },
            _tmp: tmp,
            job,
        }
    }

    const R1: &str = "The ship sailed for England on Tuesday morning with a cargo of cotton";
    const R2: &str = "Eggs were sold at twelve cents the dozen in town on Saturday";

    #[test]
    fn a_judged_page_is_held_with_provenance_and_rows_and_nothing_is_accepted_without_a_threshold()
    {
        // The hosts agree on two regions of three and not on the second.
        let w = world(
            &[("r0001", R1), ("r0002", R2), ("r0003", R1)],
            &[
                ("r0001", R1),
                ("r0002", "Quite another sentence about coal"),
                ("r0003", R1),
            ],
        );
        let s = run(&w.opts).unwrap();
        assert_eq!(
            (
                s.units,
                s.held,
                s.accepted,
                s.pending,
                s.unjudged,
                s.cost_rows
            ),
            (1, 1, 0, 0, 0, 2)
        );
        let held = w.opts.held.join(DOC);
        let alto = std::fs::read_to_string(held.join(ALTO_OUT)).unwrap();
        assert!(
            alto.contains("PROCESSINGREFS=\"PROC_XIAOMI\"")
                && alto.contains("PROCESSINGREFS=\"PROC_LOC\"")
        );
        assert!(alto.contains("usnm_boinc_result"));
        usnm_ocr_local::checks::check_alto(alto.as_bytes()).unwrap();
        let blocks: serde_json::Value =
            serde_json::from_slice(&std::fs::read(held.join(BLOCKS_OUT)).unwrap()).unwrap();
        assert_eq!(blocks["xiaomi"], 2);
        assert_eq!(blocks["blocks"][0]["source"], "xiaomi");
        assert_eq!(blocks["blocks"][1]["kept"], "disagree");
        let rows: Vec<serde_json::Value> =
            std::fs::read_to_string(w.opts.held.join(OCR_OUTPUTS_FILE))
                .unwrap()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["reader"], "ours-xiaomi");
        assert_eq!(rows[0]["source"], "usnm-xiaomi");
        assert_eq!(rows[0]["accepted"], false);
        assert!(rows[0]["engine"].as_str().unwrap().starts_with(
            "xiaomi-ocr-0/bbd8cf8d21f2 profile=q8_0.rv5 image=sha256:aaaaaaaaaaaa models=sha256:"
        ));
        assert!(rows[0]["agree_share_chars"].as_f64().unwrap() > 0.0);
        // Every result of the unit has a cost row: GPU seconds are load plus engine time.
        let costs: Vec<serde_json::Value> = std::fs::read_to_string(w.opts.held.join(COST_FILE))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(costs.len(), 2);
        assert_eq!(costs[0]["gpu_seconds"], 100.0);
        assert_eq!(
            (costs[0]["slots"].as_u64(), costs[1]["slots"].as_u64()),
            (Some(4), Some(2))
        );
        assert_eq!(
            (
                costs[0]["canonical"].as_bool(),
                costs[1]["canonical"].as_bool()
            ),
            (Some(true), Some(false))
        );
        // With a threshold the page's share decides; the share is the agreeing characters.
        let share = rows[0]["agree_share_chars"].as_f64().unwrap();
        let mut accepting = w.opts.clone();
        accepting.acceptance = Some(share);
        assert_eq!(run(&accepting).unwrap().accepted, 1);
        accepting.acceptance = Some((share + 0.01).min(1.0));
        assert_eq!(
            run(&accepting).unwrap().accepted,
            usize::from(share + 0.01 > 1.0)
        );
        // Another execution that returned the very same bytes is not a second canonical
        // result: one row is marked, the first by name, and the page cites that name.
        let seen = w.opts.seen.clone().unwrap();
        let wu = job().workunit();
        let twin = seen.join(format!("{wu}_2"));
        std::fs::create_dir_all(&twin).unwrap();
        for f in [super::super::READINGS_FILE, super::super::RESULT_FILE] {
            std::fs::copy(seen.join(format!("{wu}_0")).join(f), twin.join(f)).unwrap();
        }
        run(&w.opts).unwrap();
        let costs: Vec<serde_json::Value> = std::fs::read_to_string(w.opts.held.join(COST_FILE))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(costs.len(), 3);
        let canonical: Vec<_> = costs
            .iter()
            .filter(|c| c["canonical"] == true)
            .map(|c| c["result_name"].as_str().unwrap().to_owned())
            .collect();
        assert_eq!(canonical, [format!("{wu}_0")]);
    }

    #[test]
    fn a_result_nobody_judged_and_a_changed_alto_are_not_held() {
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let w = world(&all, &all);
        // No crop-state record: not held, the strict rule's vouch is never taken.
        let mut none = w.opts.clone();
        none.crop_states = w.opts.held.join("empty-states");
        std::fs::create_dir_all(&none.crop_states).unwrap();
        let s = run(&none).unwrap();
        assert_eq!((s.held, s.unjudged), (0, 1));
        // LoC's ALTO changed since staging.
        let alto = w
            .opts
            .quality_root
            .join("pages")
            .join(DOC)
            .join(crate::quality::ALTO_FILE);
        std::fs::write(&alto, ALTO.replace("shlp", "ship")).unwrap();
        let s = run(&w.opts).unwrap();
        assert_eq!((s.held, s.refused), (0, 1));
        // No result yet: pending, and the held root is not under ocr-local.
        let mut early = w.opts.clone();
        early.spool = w.opts.held.join("no-spool");
        assert_eq!(run(&early).unwrap().pending, 1);
        let mut bad = w.opts.clone();
        bad.held = w.opts.held.join("ocr-local").join("pages");
        assert!(run(&bad).is_err());
        // A symlink into a forbidden tree is refused on what it resolves to.
        #[cfg(unix)]
        {
            let target = w.opts.held.join("ocr-out");
            std::fs::create_dir_all(&target).unwrap();
            let link = w.opts.held.join("innocent");
            std::os::unix::fs::symlink(&target, &link).unwrap();
            let mut linked = w.opts.clone();
            linked.held = link;
            let err = run(&linked).unwrap_err().to_string();
            assert!(err.contains("resolves to"), "{err}");
        }
        // BOINC giving the unit up settles it as invalid instead of leaving it pending.
        let mut given_up = w.opts.clone();
        given_up.spool = w.opts.held.join("gave-up-spool");
        std::fs::create_dir_all(&given_up.spool).unwrap();
        std::fs::write(
            given_up.spool.join(format!("{}_error", w.job.workunit())),
            "",
        )
        .unwrap();
        let s = run(&given_up).unwrap();
        assert_eq!((s.pending, s.gave_up, s.units_invalid), (0, 1, 1));
        assert_eq!(s.pages_invalid, s.pages);
        // Without --seen there is no result identity, so no cost row is made.
        let mut unseen = w.opts.clone();
        unseen.seen = None;
        assert_eq!(run(&unseen).unwrap().cost_rows, 0);
    }

    fn coverage(opts: &Options) -> qwen_coverage::Record {
        serde_json::from_slice(&std::fs::read(opts.held.join(qwen_coverage::FILE)).unwrap())
            .unwrap()
    }

    /// The state, joined pages and `accounted` of the record's only unit.
    fn only(opts: &Options) -> (qwen_coverage::State, usize, bool) {
        let record = coverage(opts);
        assert_eq!(record.units.len(), 1);
        let u = &record.units[0];
        (u.state, u.pages_joined, u.accounted)
    }

    #[test]
    fn the_coverage_record_accounts_only_for_what_this_run_kept() {
        use qwen_coverage::State;
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let w = world(&all, &all);
        run(&w.opts).unwrap();
        let record = coverage(&w.opts);
        assert_eq!(record.campaign, "stage");
        assert_eq!(
            record.qwen_root,
            std::fs::canonicalize(&w.opts.root)
                .unwrap()
                .display()
                .to_string()
        );
        assert_eq!((record.counts.staged, record.counts.files), (1, 3));
        assert_eq!(only(&w.opts), (State::Result, 1, true));
        assert_eq!(record.tables.len(), 2);
        for name in [OCR_OUTPUTS_FILE, COST_FILE] {
            let bytes = std::fs::read(w.opts.held.join(name)).unwrap();
            assert_eq!(record.tables[name], sha256(&bytes));
        }

        // Judged by no pair: a later compare may still judge it, so nothing is claimed.
        let mut unjudged = w.opts.clone();
        unjudged.crop_states = w.opts.held.join("empty-states");
        std::fs::create_dir_all(&unjudged.crop_states).unwrap();
        run(&unjudged).unwrap();
        assert_eq!(only(&unjudged), (State::Result, 0, false));

        // One output so far, then a unit BOINC gave up.
        let early = Options {
            spool: w.opts.held.join("early-spool"),
            ..w.opts.clone()
        };
        std::fs::create_dir_all(&early.spool).unwrap();
        let wu = w.job.workunit();
        let diag = early
            .spool
            .join(format!("{wu}__file_{}", super::super::DIAG_FILE));
        std::fs::write(&diag, "diag").unwrap();
        run(&early).unwrap();
        assert_eq!(only(&early), (State::Partial, 0, false));
        std::fs::remove_file(&diag).unwrap();
        std::fs::write(early.spool.join(format!("{wu}_error")), "").unwrap();
        run(&early).unwrap();
        assert_eq!(only(&early), (State::GaveUp, 0, true));

        // A page refused: LoC's ALTO changed since staging.
        let alto = w.opts.quality_root.join("pages").join(DOC);
        std::fs::write(
            alto.join(crate::quality::ALTO_FILE),
            ALTO.replace("shlp", "ship"),
        )
        .unwrap();
        assert_eq!(run(&w.opts).unwrap().refused, 1);
        assert_eq!(only(&w.opts), (State::Result, 0, false));
    }

    const DOC2: &str = "sn1_1900-01-01_ed-1_seq-2";

    /// A two-page bundle: [`job`]'s regions on `DOC` and again on `DOC2`.
    fn bundle_world() -> World {
        let one = job();
        let mut j = one.clone();
        j.crops.clear();
        let regions = &mut j.page_mode.as_mut().unwrap().regions;
        regions.clear();
        for (at, doc) in [DOC, DOC2].into_iter().enumerate() {
            j.pages.push(BundlePage {
                crops: one.crops.clone(),
                doc_id: doc.into(),
                group: one.group.clone(),
                input: BundleSlice::of(3 * at as u64, b"jpg", &one.input.source),
                language: one.language.clone(),
            });
            j.crops.extend(one.crops.iter().map(|c| Crop {
                id: format!("{doc}:{}", c.id),
                ..c.clone()
            }));
            let own = &one.page_mode.as_ref().unwrap().regions;
            regions.extend(own.iter().map(|r| Region {
                id: format!("{doc}:{}", r.id),
                ..r.clone()
            }));
        }
        j.input.bytes = 6;
        j.input.sha256 = sha256(b"jpgjpg");
        j.id = j.identity().unwrap();
        j.validate().unwrap();
        let prov = BundleProvenance {
            schema: 1,
            campaign: "x08-eng-pilot".into(),
            est_fast_secs: 800,
            min_unit_secs: 0,
            pages: vec![provenance(DOC), provenance(DOC2)],
        };
        let ids: Vec<String> = j.crops.iter().map(|c| c.id.clone()).collect();
        let texts: Vec<(&str, &str)> = ids
            .iter()
            .map(String::as_str)
            .zip([R1, R2, R1, R1, R2, R1])
            .collect();
        let prov = serde_json::to_vec(&prov).unwrap();
        world_of(j, &prov, &[DOC, DOC2], &texts, &texts)
    }

    /// The accounting of the record's only unit, and the pages with a canonical cost row.
    fn accounting(opts: &Options) -> (usize, usize, bool, Vec<String>) {
        let record = coverage(opts);
        assert_eq!(record.units.len(), 1);
        let u = &record.units[0];
        let costs = std::fs::read_to_string(opts.held.join(COST_FILE)).unwrap();
        let canonical = costs
            .lines()
            .map(|l| serde_json::from_str::<serde_json::Value>(l).unwrap())
            .filter(|c| c["canonical"] == true)
            .map(|c| c["doc_id"].as_str().unwrap().to_owned())
            .collect();
        (u.pages, u.pages_joined, u.accounted, canonical)
    }

    /// Copies the checked copy of `w`'s first result to another result name, as a later
    /// execution that returned the same bytes leaves it.
    fn duplicate(w: &World, n: u32) {
        let seen = w.opts.seen.as_ref().unwrap();
        let wu = w.job.workunit();
        let to = seen.join(format!("{wu}_{n}"));
        std::fs::create_dir_all(&to).unwrap();
        for f in [super::super::READINGS_FILE, super::super::RESULT_FILE] {
            std::fs::copy(seen.join(format!("{wu}_0")).join(f), to.join(f)).unwrap();
        }
    }

    #[test]
    fn a_partly_held_bundle_is_not_accounted_for() {
        let both = vec![DOC.to_owned(), DOC2.to_owned()];
        let w = bundle_world();
        assert_eq!(run(&w.opts).unwrap().held, 2);
        assert_eq!(accounting(&w.opts), (2, 2, true, both.clone()));
        // One page refused: LoC's ALTO changed since staging. Both pages still have a canonical
        // cost row, which accounts for no page of a result that finished.
        let alto = w.opts.quality_root.join("pages").join(DOC2);
        std::fs::write(
            alto.join(crate::quality::ALTO_FILE),
            ALTO.replace("shlp", "ship"),
        )
        .unwrap();
        for later in [false, true] {
            if later {
                duplicate(&w, 2);
            }
            let s = run(&w.opts).unwrap();
            assert_eq!((s.held, s.refused), (1, 1));
            assert_eq!(accounting(&w.opts), (2, 1, false, both.clone()));
        }
    }

    /// A page directory that is a link to another page's: the second page is refused, so it never
    /// replaces the first one's text while the record counts both.
    #[cfg(unix)]
    #[test]
    fn a_page_directory_linked_to_another_is_refused_and_not_accounted_for() {
        let w = bundle_world();
        let first = w.opts.held.join(DOC);
        std::fs::create_dir_all(&first).unwrap();
        std::os::unix::fs::symlink(&first, w.opts.held.join(DOC2)).unwrap();
        let s = run(&w.opts).unwrap();
        assert_eq!((s.held, s.refused), (1, 1));
        let (_, joined, accounted, _) = accounting(&w.opts);
        assert_eq!((joined, accounted), (1, false));
        let blocks = std::fs::read_to_string(first.join(BLOCKS_OUT)).unwrap();
        assert!(blocks.contains(DOC) && !blocks.contains(DOC2), "{blocks}");
    }

    #[test]
    fn an_unfinished_bundle_is_accounted_for_page_by_page_and_once() {
        let both = vec![DOC.to_owned(), DOC2.to_owned()];
        let w = bundle_world();
        // The deadline passed after the first page's regions.
        let wu = w.job.workunit();
        let path = |f: &str| w.opts.spool.join(format!("{wu}__file_{f}"));
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(path(super::super::READINGS_FILE)).unwrap())
                .unwrap();
        readings.outcome = Outcome::Timeout;
        readings.readings.truncate(3);
        spool_unfinished(&w, &readings);
        let s = run(&w.opts).unwrap();
        assert_eq!((s.unfinished, s.held, s.cost_rows), (1, 0, 4));
        assert_eq!(accounting(&w.opts), (2, 2, true, both.clone()));
        // The same bytes again under a later result name: more cost rows, the same accounting.
        duplicate(&w, 2);
        assert_eq!(run(&w.opts).unwrap().cost_rows, 6);
        assert_eq!(accounting(&w.opts), (2, 2, true, both));
        // The other host's rows are not the canonical result's, so they account for nothing.
        for n in [0, 2] {
            std::fs::remove_dir_all(w.opts.seen.as_ref().unwrap().join(format!("{wu}_{n}")))
                .unwrap();
        }
        assert_eq!(run(&w.opts).unwrap().cost_rows, 2);
        assert_eq!(accounting(&w.opts), (2, 0, false, vec![]));
    }

    /// Makes `readings`, of a result that did not finish, the canonical result of `w`'s unit:
    /// in the spool, and as its first checked result.
    fn spool_unfinished(w: &World, readings: &Readings) {
        let wu = w.job.workunit();
        let spooled = |f: &str| w.opts.spool.join(format!("{wu}__file_{f}"));
        let rb = serde_json::to_vec(readings).unwrap();
        let mut manifest: ResultManifest =
            serde_json::from_slice(&std::fs::read(spooled(super::super::RESULT_FILE)).unwrap())
                .unwrap();
        manifest.outcome = readings.outcome;
        manifest.device = readings.device.clone();
        manifest.model = readings.model.clone();
        manifest.read = readings.readings.len() as u32;
        manifest.readings_bytes = rb.len() as u64;
        manifest.readings_sha256 = sha256(&rb);
        let mb = serde_json::to_vec(&manifest).unwrap();
        let seen = w.opts.seen.clone().unwrap().join(format!("{wu}_0"));
        for (name, bytes) in [
            (super::super::READINGS_FILE, &rb),
            (super::super::RESULT_FILE, &mb),
        ] {
            std::fs::write(spooled(name), bytes).unwrap();
            std::fs::write(seen.join(name), bytes).unwrap();
        }
    }

    #[test]
    fn a_result_that_did_not_finish_is_accounted_for_by_its_cost_row() {
        use qwen_coverage::State;
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let w = world(&all, &all);
        let wu = w.job.workunit();
        // The canonical result, in the spool and among the checked ones, found no GPU.
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: w.job.id.clone(),
            device: "none".into(),
            diag: Default::default(),
            model: None,
            outcome: Outcome::NoGpu,
            prompt_version: PROMPT_VERSION_XIAOMI,
            readings: Vec::new(),
        };
        spool_unfinished(&w, &readings);
        let seen = w.opts.seen.clone().unwrap().join(format!("{wu}_0"));
        assert_eq!(run(&w.opts).unwrap().unfinished, 1);
        assert_eq!(only(&w.opts), (State::Result, 1, true));
        // Without its checked copy no row names it, and with no `--seen` there is no row at all.
        std::fs::remove_dir_all(&seen).unwrap();
        assert_eq!(run(&w.opts).unwrap().unfinished, 1);
        assert_eq!(only(&w.opts), (State::Result, 0, false));
        let mut unseen = w.opts.clone();
        unseen.seen = None;
        run(&unseen).unwrap();
        assert_eq!(only(&unseen), (State::Result, 0, false));
    }

    #[test]
    fn two_units_that_read_one_page_are_both_accounted_for_and_the_page_is_listed() {
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let w = world(&all, &all);
        // The same page staged again under other limits: another job, with its own result and
        // pair record.
        let mut again = w.job.clone();
        again.gpu_timeout_secs += 1;
        again.id = again.identity().unwrap();
        let first = units(&w.opts.root).join(DOC);
        let second = units(&w.opts.root).join(format!("{DOC}-again"));
        std::fs::create_dir_all(&second).unwrap();
        std::fs::write(second.join(JOB_FILE), serde_json::to_vec(&again).unwrap()).unwrap();
        std::fs::copy(first.join(PROVENANCE_FILE), second.join(PROVENANCE_FILE)).unwrap();
        let res = w.opts.held.with_file_name("res");
        let pair: Vec<_> = (0..2)
            .map(|n| {
                write_result(
                    &res,
                    &format!("{}_{n}", again.workunit()),
                    &again,
                    &all,
                    "4",
                )
            })
            .collect();
        let _ = compare_with(
            &pair[0],
            &pair[1],
            Compare {
                min_dice: 0.5,
                rule: Rule::PageBlocksV1,
                bundle_verdict: BundleVerdict::Unit,
                log: None,
                pages: None,
                crop_states: Some(&w.opts.crop_states),
                guard_job: None,
            },
        );
        for (src, out) in pair[0].iter().zip(super::super::outputs()) {
            std::fs::copy(
                src,
                w.opts
                    .spool
                    .join(format!("{}__file_{out}", again.workunit())),
            )
            .unwrap();
        }
        // The page's rows, and whether the held text is of the first unit.
        let kept = || {
            let rows = std::fs::read_to_string(w.opts.held.join(OCR_OUTPUTS_FILE)).unwrap();
            let times: Vec<String> = rows
                .lines()
                .map(|l| serde_json::from_str::<serde_json::Value>(l).unwrap())
                .map(|row| row["ocred_at"].as_str().unwrap().to_owned())
                .collect();
            let held = std::fs::read_to_string(w.opts.held.join(DOC).join(ALTO_OUT)).unwrap();
            assert_ne!(held.contains(&again.id), held.contains(&w.job.id));
            (times, held.contains(&w.job.id))
        };
        // Both were finished at the same time: the directory that sorts last is held.
        assert_eq!(run(&w.opts).unwrap().held, 2);
        assert_eq!(kept(), (vec!["2026-11-20T10:00:00Z".to_owned()], false));
        // The first unit's result was finished later than the second's, so it is held, whatever
        // the directories are called.
        let late = w
            .opts
            .spool
            .join(format!("{}__file_result.json", w.job.workunit()));
        let mut result: ResultManifest =
            serde_json::from_slice(&std::fs::read(&late).unwrap()).unwrap();
        result.completed_at = "2026-11-20T11:00:00Z".into();
        std::fs::write(&late, serde_json::to_vec(&result).unwrap()).unwrap();
        assert_eq!(run(&w.opts).unwrap().held, 2);
        assert_eq!(kept(), (vec!["2026-11-20T11:00:00Z".to_owned()], true));
        let record = coverage(&w.opts);
        assert_eq!(record.units.len(), 2);
        assert!(record.units.iter().all(|u| u.accounted));
        let mut results = vec![w.job.workunit(), again.workunit()];
        results.sort();
        assert_eq!(
            record.shared_pages,
            [qwen_coverage::SharedPage {
                doc_id: DOC.into(),
                staged: 2,
                results
            }]
        );
        // The first unit's result comes after the units were ordered, when it had none: it waits
        // for the next run, and the second's older reading does not replace it.
        let newer = std::fs::read(&late).unwrap();
        std::fs::remove_file(&late).unwrap();
        let s = run_with(&w.opts, || std::fs::write(&late, &newer).unwrap()).unwrap();
        assert_eq!((s.held, s.pending), (1, 1));
        assert_eq!(kept(), (vec!["2026-11-20T10:00:00Z".to_owned()], false));
        let record = coverage(&w.opts);
        assert!(record
            .units
            .iter()
            .all(|u| u.accounted == (u.workunit == again.workunit())));
        // A result replaced by a newer one after the ordering waits too.
        result.completed_at = "2026-11-20T09:00:00Z".into();
        std::fs::write(&late, serde_json::to_vec(&result).unwrap()).unwrap();
        let s = run_with(&w.opts, || std::fs::write(&late, &newer).unwrap()).unwrap();
        assert_eq!((s.held, s.pending), (1, 1));
        assert_eq!(run(&w.opts).unwrap().held, 2);
        assert_eq!(kept(), (vec!["2026-11-20T11:00:00Z".to_owned()], true));
        // The later unit is refused before it writes: what is held can't be told from a page
        // written over in part, so neither unit is accounted for. The page stays listed.
        result.completed_at = "2026-11-20T09:00:00Z".into();
        std::fs::write(&late, serde_json::to_vec(&result).unwrap()).unwrap();
        let prov = second.join(PROVENANCE_FILE);
        let mut changed: PageProvenance =
            serde_json::from_slice(&std::fs::read(&prov).unwrap()).unwrap();
        changed.loc_alto_sha256 = sha256(b"another ALTO");
        std::fs::write(&prov, serde_json::to_vec(&changed).unwrap()).unwrap();
        assert_eq!(run(&w.opts).unwrap().refused, 1);
        let record = coverage(&w.opts);
        assert!(record.units.iter().all(|u| !u.accounted));
        assert_eq!(record.shared_pages.len(), 1);
    }

    #[test]
    fn a_unit_this_collector_does_not_read_is_staged_and_not_listed() {
        let all = [("r0001", R1), ("r0002", R2), ("r0003", R1)];
        let w = world(&all, &all);
        let mut other = w.job.clone();
        other.page_mode = None;
        other.id = other.identity().unwrap();
        let unit = units(&w.opts.root).join("crops");
        std::fs::create_dir_all(&unit).unwrap();
        std::fs::write(unit.join(JOB_FILE), serde_json::to_vec(&other).unwrap()).unwrap();
        let marker = format!("{}_error", other.workunit());
        std::fs::write(w.opts.spool.join(marker), "").unwrap();
        run(&w.opts).unwrap();
        let record = coverage(&w.opts);
        assert_eq!((record.counts.staged, record.units.len()), (2, 1));
        assert_eq!(record.units[0].workunit, w.job.workunit());
    }

    #[test]
    fn the_tag_is_the_designs_and_parses() {
        let tag = engine_tag(&engine(), WEIGHTS_LOCK).unwrap().to_string();
        let digest = models_digest(WEIGHTS_LOCK).unwrap();
        assert_eq!(
            tag,
            format!(
                "xiaomi-ocr-0/bbd8cf8d21f2 profile=q8_0.rv5 image=sha256:aaaaaaaaaaaa models=sha256:{digest} route=boinc-page@r1 contract=0"
            )
        );
        assert!(usnm_core::ocr_engine::EngineTag::parse(&tag).is_ok());
        assert!(models_digest("nothing").is_err());
    }
}
