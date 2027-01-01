//! Copy a campaign's results out of the spool of stock `batch_collect_assimilator`
//! (`<workunit>__file_<open name>`), for study only.
//!
//! It reads the trials' own batch directory, `results/7301`, and no other. That one also holds other
//! campaigns, so only the names of this campaign's own units are looked for. Writes to `--out`:
//!
//! - `<doc id>/<model>.txt` and `<doc id>/<model>.xml` for each reading, `eng` being the control
//! - `index.jsonl`: one line for every page of the campaign, whatever became of it
//! - `campaign.sha256`: which campaign the directory is of, written before anything else
//!
//! A page that an earlier run found finished keeps its line when its files are no longer in the
//! spool, so that the spool can be cleaned up.
use super::campaign::{unit_dir, Campaign, Page};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};
use usnm_ocr_contract::trial::{
    max_layouts, max_texts, Job, Outcome, Result as TrialResult, BATCH, LAYOUTS_FILE, MAX_RESULT,
    RESULT_FILE, TEXTS_FILE,
};

/// Holds [`Campaign::identity`] in `--out`.
const IDENTITY: &str = "campaign.sha256";
const INDEX: &str = "index.jsonl";
const OUTPUTS: [&str; 3] = [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE];

/// How long after the last of a unit's files came the assimilator may still be moving the others. It
/// tries each for some seconds and then goes on without it, and no mark says so.
const MOVING: Duration = Duration::from_secs(3600);

#[derive(Debug, Clone)]
pub struct Options {
    pub root: PathBuf,
    /// The BOINC project, whose `results/7301` is the spool.
    pub project: PathBuf,
    pub out: PathBuf,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Summary {
    pub collected: usize,
    /// Readings that failed in collected pages.
    pub failed_readings: usize,
    /// Collected pages whose control is not the text production has.
    pub control_differs: usize,
    /// Results that are damaged or not of their job.
    pub refused: usize,
    /// Units BOINC gave up on.
    pub failed: usize,
    pub pending: usize,
    /// Never submitted, or uncertain.
    pub not_submitted: usize,
}

impl Summary {
    fn count(&mut self, row: &Value) {
        match row["status"].as_str() {
            Some("collected") => {
                self.collected += 1;
                self.control_differs += usize::from(row["control_is_production_text"] == false);
                self.failed_readings += row["readings"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|r| r["outcome"].get("failed").is_some())
                    .count();
            }
            Some("refused") => self.refused += 1,
            Some("failed") => self.failed += 1,
            Some("pending") => self.pending += 1,
            _ => self.not_submitted += 1,
        }
    }
}

/// Binds `out` to the campaign with its first run. Another campaign's run there would replace the
/// index and mix the pages' readings, and a name doesn't tell two campaigns apart.
fn bind(out: &Path, campaign: &Campaign) -> anyhow::Result<()> {
    let path = out.join(IDENTITY);
    let identity = campaign.identity()?;
    match std::fs::read_to_string(&path) {
        Ok(bound) => ensure!(
            bound.trim_end() == identity,
            "{} is another campaign's; use an --out for each",
            out.display()
        ),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let index = out.join(INDEX);
            ensure!(
                !index
                    .try_exists()
                    .with_context(|| format!("reading {}", index.display()))?,
                "{} has no {IDENTITY} beside it that says which campaign it is of; use a new --out",
                index.display()
            );
            atomic(&path, format!("{identity}\n").as_bytes())?;
        }
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    }
    Ok(())
}

/// The lines of the pages that the last run into `out` found finished, by their workunits.
fn finished(out: &Path) -> anyhow::Result<HashMap<String, Value>> {
    let path = out.join(INDEX);
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(HashMap::new()),
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    };
    let mut rows = HashMap::new();
    for line in text.lines() {
        let row: Value =
            serde_json::from_str(line).with_context(|| format!("reading {}", path.display()))?;
        if let (Some("collected" | "refused" | "failed"), Some(wu)) =
            (row["status"].as_str(), row["workunit"].as_str())
        {
            rows.insert(wu.to_owned(), row);
        }
    }
    Ok(rows)
}

/// Where BOINC's assimilator puts the trials' results. It makes the directory with the first one.
pub(super) fn spool(project: &Path) -> PathBuf {
    project.join("results").join(BATCH.to_string())
}

/// When a file came to its place. Moving it there keeps its modification time.
fn arrived(file: &Path) -> std::io::Result<SystemTime> {
    let meta = std::fs::metadata(file)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt as _;
        let secs = u64::try_from(meta.ctime()).unwrap_or(0);
        Ok(SystemTime::UNIX_EPOCH + Duration::from_secs(secs))
    }
    // The BOINC server is Linux-only.
    #[cfg(not(unix))]
    meta.modified()
}

/// What a unit with only `there` of its files is at `now`, and why.
fn incomplete(
    there: &[&str],
    file: impl Fn(&str) -> PathBuf,
    now: SystemTime,
) -> anyhow::Result<(&'static str, Value)> {
    let mut moving = false;
    for name in there {
        let path = file(name);
        let at = arrived(&path).with_context(|| format!("reading {}", path.display()))?;
        // A time ahead of this clock is a new file's too.
        moving |= now.duration_since(at).map_or(true, |age| age < MOVING);
    }
    let reason = format!(
        "only {} of {} output files: {}",
        there.len(),
        OUTPUTS.len(),
        there.join(", ")
    );
    let status = if moving { "pending" } else { "refused" };
    Ok((status, json!({ "reason": reason })))
}

/// A file of a result, or what is wrong with it. An outer error is trouble in reading it, which
/// says nothing of the result.
fn output(path: &Path, max: usize) -> anyhow::Result<anyhow::Result<Vec<u8>>> {
    match read(path, max) {
        Err(e) if e.chain().any(|cause| cause.is::<std::io::Error>()) => {
            Err(e).with_context(|| format!("reading {}", path.display()))
        }
        read => Ok(read),
    }
}

/// A page's result, checked against its job.
struct Got {
    result: TrialResult,
    texts: Vec<u8>,
    layouts: Vec<u8>,
}

/// The page's result, or why it is refused. A refusal is final, so an outer error, as of
/// [`output`], must stop the run instead.
fn load(job: &Job, file: impl Fn(&str) -> PathBuf) -> anyhow::Result<anyhow::Result<Got>> {
    let readings = job.readings().count();
    let result = output(&file(RESULT_FILE), MAX_RESULT)?;
    let texts = output(&file(TEXTS_FILE), max_texts(readings))?;
    let layouts = output(&file(LAYOUTS_FILE), max_layouts(readings))?;
    Ok(check(job, result, texts, layouts))
}

fn check(
    job: &Job,
    result: anyhow::Result<Vec<u8>>,
    texts: anyhow::Result<Vec<u8>>,
    layouts: anyhow::Result<Vec<u8>>,
) -> anyhow::Result<Got> {
    let got = Got {
        result: serde_json::from_slice(&result?)?,
        texts: texts?,
        layouts: layouts?,
    };
    got.result.check(job, &got.texts, &got.layouts)?;
    for r in &got.result.readings {
        if let Outcome::Ok { layout, .. } = &r.outcome {
            usnm_alto::check(layout.of(&got.layouts)?, &usnm_alto::Limits::default())?;
        }
    }
    Ok(got)
}

/// Writes a reading's file, unless an earlier run has. Each write waits for the disk twice, and a
/// run does every page that has its files in the spool again.
fn save(path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    if read(path, bytes.len()).is_ok_and(|old| old == bytes) {
        return Ok(());
    }
    atomic(path, bytes)
}

/// Writes one page's readings. Returns what the index says of them.
fn write(out: &Path, page: &Page, got: &Got) -> anyhow::Result<Value> {
    let dir = out.join(&page.doc_id);
    let mut matches = None;
    for (i, r) in got.result.readings.iter().enumerate() {
        if let Outcome::Ok { text, layout } = &r.outcome {
            save(&dir.join(format!("{}.txt", r.name)), text.of(&got.texts)?)?;
            save(
                &dir.join(format!("{}.xml", r.name)),
                layout.of(&got.layouts)?,
            )?;
            if i == 0 {
                matches = page
                    .production_text_sha256
                    .as_ref()
                    .map(|p| *p == text.sha256);
            }
        } else {
            // An earlier result of this page may have had it.
            for ext in ["txt", "xml"] {
                let old = dir.join(format!("{}.{ext}", r.name));
                match std::fs::remove_file(&old) {
                    Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                        return Err(e).with_context(|| format!("removing {}", old.display()));
                    }
                    _ => {}
                }
            }
        }
    }
    Ok(json!({
        "completed_at": got.result.completed_at,
        // null when the page list gave no production text.
        "control_is_production_text": matches,
        "engine_base": got.result.engine_base,
        "engine_version": got.result.engine_version,
        // null when the client did not say which computer it is on.
        "host_id": got.result.host_id,
        "readings": got.result.readings,
    }))
}

pub fn run(opts: &Options) -> anyhow::Result<Summary> {
    run_at(opts, SystemTime::now())
}

/// [`run`], with the time that tells whether the assimilator can still be moving a unit's files.
pub(super) fn run_at(opts: &Options, now: SystemTime) -> anyhow::Result<Summary> {
    let campaign = Campaign::load(&opts.root)?;
    ensure!(
        opts.project.join("results").is_dir(),
        "--project has no results directory: {}",
        opts.project.display()
    );
    let spool = spool(&opts.project);
    bind(&opts.out, &campaign)?;
    let mut finished = finished(&opts.out)?;
    let mut summary = Summary::default();
    let mut index = String::new();
    for page in &campaign.pages {
        let unit = unit_dir(&opts.root, &page.doc_id);
        let wu = &page.workunit;
        let file = |name: &str| spool.join(format!("{wu}__file_{name}"));
        // A file that can't be looked up isn't a missing one.
        let exists = |path: PathBuf| {
            path.try_exists()
                .with_context(|| format!("reading {}", path.display()))
        };
        let marked = |what: &str| exists(spool.join(format!("{wu}_{what}")));
        let mut there = vec![];
        for name in OUTPUTS {
            if exists(file(name))? {
                there.push(name);
            }
        }
        let (status, detail) = if marked("error")? {
            ("failed", json!({ "reason": "error" }))
        // The assimilator moves the files before it marks the unit in the database. One that stops in
        // between does the unit again and leaves `no_output_files` beside a whole result.
        } else if there.len() == OUTPUTS.len() {
            match load(&campaign.job(&page.doc_id, &page.scan)?, file)? {
                Ok(got) => ("collected", write(&opts.out, page, &got)?),
                Err(e) => ("refused", json!({ "reason": format!("{e:#}") })),
            }
        // Before that mark, which can be left when the files it stood beside are cleaned up.
        } else if let Some(row) = finished.remove(wu) {
            summary.count(&row);
            index.push_str(&format!("{row}\n"));
            continue;
        } else if marked("no_output_files")? {
            ("failed", json!({ "reason": "no_output_files" }))
        } else if !there.is_empty() {
            incomplete(&there, file, now)?
        } else if unit.join("submitted").exists() {
            ("pending", json!({}))
        } else if unit.join("submitting").exists() {
            ("uncertain", json!({}))
        } else {
            ("not_submitted", json!({}))
        };
        let mut row = json!({
            "campaign": campaign.campaign,
            "control": campaign.control.name,
            "doc_id": page.doc_id,
            "scan_sha256": page.scan.sha256,
            "status": status,
            "use": "study",
            "workunit": wu,
        });
        if let (Some(row), Value::Object(detail)) = (row.as_object_mut(), detail) {
            row.extend(detail);
        }
        summary.count(&row);
        index.push_str(&format!("{row}\n"));
    }
    for r in &campaign.refused {
        let row = json!({
            "campaign": campaign.campaign,
            "doc_id": r.doc_id,
            "reason": r.reason,
            "status": "not_staged",
            "use": "study",
        });
        index.push_str(&format!("{row}\n"));
    }
    atomic(&opts.out.join(INDEX), index.as_bytes())?;
    Ok(summary)
}
