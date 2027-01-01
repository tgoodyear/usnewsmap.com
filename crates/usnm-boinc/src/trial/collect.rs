//! Copy a campaign's results out of the spool of stock `batch_collect_assimilator`
//! (`<workunit>__file_<open name>`), for study only.
//!
//! It reads the trials' own batch directory, `results/7301`, and no other. That one also holds other
//! campaigns, so only the names of this campaign's own units are looked for. Writes to `--out`:
//!
//! - `<doc id>/<model>.txt` and `<doc id>/<model>.xml` for each reading, `eng` being the control
//! - `index.jsonl`: one line for every page of the campaign, whatever became of it
use super::campaign::{unit_dir, Campaign, Page};
use crate::{atomic, read};
use anyhow::ensure;
use serde_json::{json, Value};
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
fn write(out: &Path, page: &Page, got: &Got, summary: &mut Summary) -> anyhow::Result<Value> {
    let dir = out.join(&page.doc_id);
    let mut matches = None;
    for (i, r) in got.result.readings.iter().enumerate() {
        match &r.outcome {
            Outcome::Ok { text, layout } => {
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
            }
            Outcome::Failed { .. } => summary.failed_readings += 1,
        }
    }
    summary.collected += 1;
    summary.control_differs += usize::from(matches == Some(false));
    Ok(json!({
        "completed_at": got.result.completed_at,
        // null when the page list gave no production text.
        "control_is_production_text": matches,
        "engine_base": got.result.engine_base,
        "engine_version": got.result.engine_version,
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
    let mut summary = Summary::default();
    let mut index = String::new();
    for page in &campaign.pages {
        let unit = unit_dir(&opts.root, &page.doc_id);
        let wu = &page.workunit;
        let file = |name: &str| spool.join(format!("{wu}__file_{name}"));
        let gave_up = ["error", "no_output_files"]
            .into_iter()
            .find(|e| spool.join(format!("{wu}_{e}")).exists());
        let (status, detail) = if let Some(why) = gave_up {
            summary.failed += 1;
            ("failed", json!({ "reason": why }))
        } else if [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE]
            .iter()
            .all(|n| file(n).exists())
        {
            match load(&campaign.job(&page.doc_id, &page.scan)?, file) {
                Ok(got) => ("collected", write(&opts.out, page, &got, &mut summary)?),
                Err(e) => {
                    summary.refused += 1;
                    ("refused", json!({ "reason": format!("{e:#}") }))
                }
            }
        } else if unit.join("submitted").exists() {
            summary.pending += 1;
            ("pending", json!({}))
        } else {
            summary.not_submitted += 1;
            let uncertain = unit.join("submitting").exists();
            (
                if uncertain {
                    "uncertain"
                } else {
                    "not_submitted"
                },
                json!({}),
            )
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
        index.push_str(&serde_json::to_string(&row)?);
        index.push('\n');
    }
    for r in &campaign.refused {
        index.push_str(&serde_json::to_string(&json!({
            "campaign": campaign.campaign,
            "doc_id": r.doc_id,
            "reason": r.reason,
            "status": "not_staged",
            "use": "study",
        }))?);
        index.push('\n');
    }
    atomic(&opts.out.join("index.jsonl"), index.as_bytes())?;
    Ok(summary)
}
