//! The campaign's own record, `campaign.json`: every input of its units and the settings of every
//! submit, so that the same units can be made again from it, the models beside it and the scans.
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::path::{Component, Path, PathBuf};
use usnm_ocr_contract::boinc::sha256;
use usnm_ocr_contract::trial::{Control, Engine, Job, Model, Scan, KIND, VERSION};

pub const MANIFEST: &str = "campaign.json";
const MAX_MANIFEST: usize = 64 << 20;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Campaign {
    pub v: u32,
    pub campaign: String,
    /// Made once, when the campaign is staged, and part of every job: a campaign staged again under
    /// the same name has other workunit names, and can't take this one's results.
    pub instance: String,
    /// Always `study`: nothing here may reach production.
    pub r#use: String,
    pub staged_at: String,
    pub engine: Engine,
    /// The reading the models are compared with: the image's own model.
    pub control: Control,
    /// The sum of the image's models.lock, which the control's own sum was read from.
    pub models_lock_sha256: String,
    /// In the order they are read. The files are in `models/<sha256>.traineddata`.
    pub models: Vec<Model>,
    pub pages: Vec<Page>,
    /// Pages that were asked for and can't be sent, with the reason.
    pub refused: Vec<Refused>,
    pub submits: Vec<Submit>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Page {
    pub doc_id: String,
    /// The scan's path under the scans directory that holds it.
    pub path: PathBuf,
    pub scan: Scan,
    /// The sum of the text production has for the page, when the page list gave it.
    pub production_text_sha256: Option<String>,
    pub workunit: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Refused {
    pub doc_id: String,
    pub reason: String,
}

/// The settings of one submit, written before its first unit. The units' markers say which it made.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Submit {
    pub at: String,
    pub app_version_num: u32,
    pub priority: i32,
    pub target_host: Option<u64>,
    pub max_units: usize,
}

impl Campaign {
    pub fn load(root: &Path) -> anyhow::Result<Self> {
        let c: Self = serde_json::from_slice(&read(&root.join(MANIFEST), MAX_MANIFEST)?)
            .context("campaign.json")?;
        ensure!(c.v == VERSION, "unsupported campaign version");
        for p in &c.pages {
            check_relative(&p.path)?;
            let job = c.job(&p.doc_id, &p.scan)?;
            ensure!(
                job.workunit()? == p.workunit,
                "{}: the manifest does not make its own workunit name",
                p.doc_id
            );
        }
        Ok(c)
    }

    pub fn save(&self, root: &Path) -> anyhow::Result<()> {
        let bytes = serde_json::to_vec_pretty(self)?;
        ensure!(
            bytes.len() <= MAX_MANIFEST,
            "the campaign has too many pages"
        );
        atomic(&root.join(MANIFEST), &bytes)
    }

    /// What tells this campaign from any other, also from one staged under the same name: the sum of
    /// everything but its submits, which are added later.
    pub fn identity(&self) -> anyhow::Result<String> {
        let staged = Self {
            submits: vec![],
            ..self.clone()
        };
        Ok(sha256(&serde_json::to_vec(&staged)?))
    }

    /// The job of one page.
    pub fn job(&self, doc_id: &str, scan: &Scan) -> anyhow::Result<Job> {
        let job = Job {
            v: VERSION,
            kind: KIND.into(),
            campaign: self.campaign.clone(),
            instance: self.instance.clone(),
            doc_id: doc_id.to_owned(),
            scan: scan.clone(),
            engine: self.engine.clone(),
            control: self.control.clone(),
            models: self.models.clone(),
        };
        job.validate()?;
        Ok(job)
    }
}

pub fn unit_dir(root: &Path, doc_id: &str) -> PathBuf {
    root.join("units").join(doc_id)
}

pub fn model_path(root: &Path, sha256: &str) -> PathBuf {
    root.join("models").join(format!("{sha256}.traineddata"))
}

/// The files at `path` in the scans directories, in the order of these, with their links followed.
/// A link may lead into another of these directories, such as an older store's, never out of them.
/// There is at least one.
pub fn find_scans(scans: &[PathBuf], path: &Path) -> anyhow::Result<Vec<PathBuf>> {
    check_relative(path)?;
    let roots: Vec<PathBuf> = scans
        .iter()
        .filter_map(|dir| dir.canonicalize().ok())
        .collect();
    let found: Vec<PathBuf> = roots
        .iter()
        .filter_map(|root| root.join(path).canonicalize().ok())
        .filter(|file| file.is_file() && roots.iter().any(|root| file.starts_with(root)))
        .collect();
    ensure!(
        !found.is_empty(),
        "no directory of --scans holds {}",
        path.display()
    );
    Ok(found)
}

/// A scan's path must stay inside the scans directory that holds it.
pub fn check_relative(path: &Path) -> anyhow::Result<()> {
    ensure!(
        path.components().next().is_some()
            && path.components().all(|c| matches!(c, Component::Normal(_))),
        "{}: a scan's path is relative to --scans",
        path.display()
    );
    Ok(())
}
