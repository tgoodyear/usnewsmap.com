//! Write a campaign: one job per page, the models, and the manifest. The scans stay where they
//! are and are only read.
use super::campaign::{
    check_relative, find_scans, model_path, unit_dir, Campaign, Page, Refused, MANIFEST,
};
use super::{work::locked_sum, JOB_FILE};
use crate::{atomic, read};
use anyhow::{bail, ensure, Context};
use serde::Deserialize;
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use usnm_ocr_contract::boinc::{is_sha256, sha256, MAX_SCAN};
use usnm_ocr_contract::jp2;
use usnm_ocr_contract::trial::{
    check_campaign, Control, Engine, Model, Scan, CONTROL, MAX_MODEL, VERSION,
};

const MAX_PAGES_FILE: usize = 64 << 20;
const MAX_MODELS_LOCK: usize = 1 << 20;

#[derive(Debug, Clone)]
pub struct Options {
    pub root: PathBuf,
    pub scans: Vec<PathBuf>,
    pub pages: PathBuf,
    pub models: Vec<(String, PathBuf)>,
    pub campaign: String,
    pub engine_image: String,
    /// The models.lock in `engine_image`. This build's own can be another image's.
    pub engine_models_lock: PathBuf,
    pub engine_bases: Vec<String>,
    pub engine_version: String,
    pub timeout_secs: u32,
    pub max_pages: usize,
}

#[derive(Debug, Default)]
pub struct Summary {
    pub staged: usize,
    pub refused: usize,
}

/// One line of the page list.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    doc_id: String,
    /// The scan's path under a directory of `--scans`.
    scan: PathBuf,
    /// The sum of production's text of the page, to compare the control with.
    #[serde(default)]
    production_text_sha256: Option<String>,
}

/// Why no OCR worker could read all of a scan. Production's scans are JP2s and JPEGs.
pub(super) fn unreadable(scan: &[u8]) -> Option<String> {
    if scan.is_empty() {
        return Some("the scan is empty".into());
    }
    if jp2::is_jp2(scan) {
        return jp2::truncation(scan).map(|reason| format!("the scan is cut short: {reason}"));
    }
    if !scan.starts_with(&[0xFF, 0xD8, 0xFF]) {
        return Some("the scan is neither a JP2 nor a JPEG".into());
    }
    // A decoder pads the rest of a JPEG that was cut short, so its readings would look whole.
    let end = scan.iter().rposition(|&b| b != 0).map_or(0, |i| i + 1);
    (!scan[..end].ends_with(&[0xFF, 0xD9]))
        .then(|| "the scan is cut short: the JPEG has no end-of-image marker".into())
}

/// The scan at `path`, or why its page can't be sent.
fn usable_scan(scans: &[PathBuf], path: &Path) -> anyhow::Result<Scan> {
    let bytes = read(&find_scans(scans, path)?[0], MAX_SCAN)?;
    if let Some(reason) = unreadable(&bytes) {
        bail!(reason);
    }
    Ok(Scan {
        sha256: sha256(&bytes),
        bytes: bytes.len() as u64,
    })
}

/// The control's sum in the image's models.lock, and the sum of that file.
fn control(lock: &Path) -> anyhow::Result<(Control, String)> {
    let bytes = read(lock, MAX_MODELS_LOCK)?;
    let sum = sha256(&bytes);
    let text = String::from_utf8(bytes)
        .with_context(|| format!("{} is not a models.lock", lock.display()))?;
    let control = locked_sum(&text, CONTROL)
        .filter(|s| is_sha256(s))
        .with_context(|| format!("{} has no checksum of {CONTROL}", lock.display()))?;
    Ok((
        Control {
            name: CONTROL.into(),
            sha256: control.to_owned(),
        },
        sum,
    ))
}

pub fn run(opts: &Options) -> anyhow::Result<Summary> {
    check_campaign(&opts.campaign)?;
    ensure!(
        !opts.root.join(MANIFEST).exists(),
        "{} already holds a campaign; use a fresh root",
        opts.root.display()
    );
    let list = String::from_utf8(read(&opts.pages, MAX_PAGES_FILE)?)?;
    let rows = list
        .lines()
        .enumerate()
        .filter(|(_, l)| !l.trim().is_empty())
        .map(|(i, l)| {
            let row: Row =
                serde_json::from_str(l).with_context(|| format!("--pages line {}", i + 1))?;
            check_relative(&row.scan)?;
            ensure!(
                row.production_text_sha256.as_deref().is_none_or(is_sha256),
                "{}: invalid production text checksum",
                row.doc_id
            );
            Ok(row)
        })
        .collect::<anyhow::Result<Vec<_>>>()?;
    ensure!(!rows.is_empty(), "--pages lists no page");
    ensure!(
        rows.len() <= opts.max_pages,
        "--pages lists {} pages, over --max-pages {}",
        rows.len(),
        opts.max_pages
    );
    let distinct: BTreeSet<_> = rows.iter().map(|r| &r.doc_id).collect();
    ensure!(distinct.len() == rows.len(), "--pages lists a page twice");
    let (control, models_lock_sha256) = control(&opts.engine_models_lock)?;

    let mut models = Vec::new();
    for (name, path) in &opts.models {
        let bytes = read(path, MAX_MODEL)?;
        let sum = sha256(&bytes);
        atomic(&model_path(&opts.root, &sum), &bytes)?;
        models.push(Model {
            name: name.clone(),
            sha256: sum,
            bytes: bytes.len() as u64,
        });
    }
    let staged_at = chrono::Utc::now().to_rfc3339();
    let mut campaign = Campaign {
        v: VERSION,
        campaign: opts.campaign.clone(),
        instance: sha256(&serde_json::to_vec(&(
            &opts.campaign,
            &staged_at,
            std::process::id(),
            &list,
        ))?),
        r#use: "study".into(),
        staged_at,
        engine: Engine {
            image: opts.engine_image.clone(),
            bases: opts.engine_bases.clone(),
            version: opts.engine_version.clone(),
            psm: 3,
            dpi: 300,
            timeout_secs: opts.timeout_secs,
        },
        control,
        models_lock_sha256,
        models,
        pages: vec![],
        refused: vec![],
        submits: vec![],
    };
    for row in rows {
        let scan = match usable_scan(&opts.scans, &row.scan) {
            Ok(scan) => scan,
            Err(e) => {
                campaign.refused.push(Refused {
                    doc_id: row.doc_id,
                    reason: format!("{e:#}"),
                });
                continue;
            }
        };
        let job = campaign.job(&row.doc_id, &scan)?;
        atomic(
            &unit_dir(&opts.root, &row.doc_id).join(JOB_FILE),
            &serde_json::to_vec_pretty(&job)?,
        )?;
        campaign.pages.push(Page {
            doc_id: row.doc_id,
            path: row.scan,
            scan,
            production_text_sha256: row.production_text_sha256,
            workunit: job.workunit()?,
        });
    }
    // Most likely a wrong --scans.
    if let (true, Some(first)) = (campaign.pages.is_empty(), campaign.refused.first()) {
        bail!("no page can be sent; {}: {}", first.doc_id, first.reason);
    }
    // Last: a root without it was not staged to the end, and can be staged again.
    campaign.save(&opts.root)?;
    Ok(Summary {
        staged: campaign.pages.len(),
        refused: campaign.refused.len(),
    })
}
