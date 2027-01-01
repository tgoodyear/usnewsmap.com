//! Copy a campaign's results out of the spool of stock `batch_collect_assimilator`
//! (`<workunit>__file_<open name>`), for study only.
//!
//! It reads the trials' own batch directory, `results/7301`, and no other. That one also holds other
//! campaigns, so only the names of this campaign's own units are looked for. Writes to `--out`:
//!
//! - `<doc id>/<model>.txt` and `<doc id>/<model>.xml` for each reading, `eng` being the control
//! - `index.jsonl`: one line for every page of the campaign, whatever became of it
//!
//! A page that an earlier run found finished keeps its line when its files are no longer in the
//! spool, so that the spool can be cleaned up.
use super::campaign::{unit_dir, Campaign, Page};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use usnm_ocr_contract::trial::{
    max_layouts, max_texts, Job, Outcome, Result as TrialResult, BATCH, LAYOUTS_FILE, MAX_RESULT,
    RESULT_FILE, TEXTS_FILE,
};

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

/// The lines of the pages that the last run into `out` found finished, by their workunits.
fn finished(out: &Path, campaign: &str) -> anyhow::Result<HashMap<String, Value>> {
    let path = out.join("index.jsonl");
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(HashMap::new()),
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    };
    let mut rows = HashMap::new();
    for line in text.lines() {
        let row: Value =
            serde_json::from_str(line).with_context(|| format!("reading {}", path.display()))?;
        // Its index would be lost, and its pages' readings mixed with this one's.
        ensure!(
            row["campaign"] == campaign,
            "{} is another campaign's; use an --out for each",
            path.display()
        );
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

/// A page's result, checked against its job.
struct Got {
    result: TrialResult,
    texts: Vec<u8>,
    layouts: Vec<u8>,
}

fn load(job: &Job, file: impl Fn(&str) -> PathBuf) -> anyhow::Result<Got> {
    let readings = job.readings().count();
    let got = Got {
        result: serde_json::from_slice(&read(&file(RESULT_FILE), MAX_RESULT)?)?,
        texts: read(&file(TEXTS_FILE), max_texts(readings))?,
        layouts: read(&file(LAYOUTS_FILE), max_layouts(readings))?,
    };
    got.result.check(job, &got.texts, &got.layouts)?;
    for r in &got.result.readings {
        if let Outcome::Ok { layout, .. } = &r.outcome {
            usnm_alto::check(layout.of(&got.layouts)?, &usnm_alto::Limits::default())?;
        }
    }
    Ok(got)
}

/// Writes one page's readings. Returns what the index says of them.
fn write(out: &Path, page: &Page, got: &Got) -> anyhow::Result<Value> {
    let dir = out.join(&page.doc_id);
    let mut matches = None;
    for (i, r) in got.result.readings.iter().enumerate() {
        if let Outcome::Ok { text, layout } = &r.outcome {
            atomic(&dir.join(format!("{}.txt", r.name)), text.of(&got.texts)?)?;
            atomic(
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
    let campaign = Campaign::load(&opts.root)?;
    ensure!(
        opts.project.join("results").is_dir(),
        "--project has no results directory: {}",
        opts.project.display()
    );
    let spool = spool(&opts.project);
    let mut finished = finished(&opts.out, &campaign.campaign)?;
    let mut summary = Summary::default();
    let mut index = String::new();
    for page in &campaign.pages {
        let unit = unit_dir(&opts.root, &page.doc_id);
        let wu = &page.workunit;
        let file = |name: &str| spool.join(format!("{wu}__file_{name}"));
        let marked = |what: &str| spool.join(format!("{wu}_{what}")).exists();
        let whole = [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE]
            .iter()
            .all(|n| file(n).exists());
        let (status, detail) = if marked("error") {
            ("failed", json!({ "reason": "error" }))
        // The assimilator moves the files before it marks the unit in the database. One that stops in
        // between does the unit again and leaves `no_output_files` beside a whole result.
        } else if whole {
            match load(&campaign.job(&page.doc_id, &page.scan)?, file) {
                Ok(got) => ("collected", write(&opts.out, page, &got)?),
                Err(e) => ("refused", json!({ "reason": format!("{e:#}") })),
            }
        } else if marked("no_output_files") {
            ("failed", json!({ "reason": "no_output_files" }))
        } else if let Some(row) = finished.remove(wu) {
            summary.count(&row);
            index.push_str(&format!("{row}\n"));
            continue;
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
    atomic(&opts.out.join("index.jsonl"), index.as_bytes())?;
    Ok(summary)
}
