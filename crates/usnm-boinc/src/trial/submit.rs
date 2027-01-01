//! Make a campaign's units with stock `create_work`, one result each.
//!
//! The scan and the models have content-addressed names in the download tree, so a second campaign
//! on the same pages stores no second copy. They are kept there after the unit ends
//! (docs/boinc/apps/trial-models.md says how to remove them).
//!
//! Write-ahead, as the assessment's submit: `submitting` before `create_work`, `submitted` after.
//! A unit left at `submitting` is skipped until a person checks the server for its workunit name
//! and either removes the marker (absent) or renames it to `submitted` (present). Either marker
//! holds the command's arguments.
use super::campaign::{find_scan, model_path, unit_dir, Campaign, Page, Refused, Submit};
use super::JOB_FILE;
use crate::gold::{prepare, submit as gold};
use crate::{atomic, atomic_download, read};
use anyhow::{ensure, Context};
use serde_json::json;
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::trial::{
    max_layouts, max_texts, Job, Model, LAYOUTS_FILE, MAX_JSON, MAX_RESULT, RESULT_FILE, TEXTS_FILE,
};

const APP: &str = "usnm_ocr";
/// The version checkout's batch (docs/boinc/apps/version-checkout.md): its results go to
/// `results/1`, apart from production's pages.
const BATCH: &str = "1";

#[derive(Debug, Clone)]
pub struct Options {
    pub root: PathBuf,
    pub scans: Vec<PathBuf>,
    pub project: PathBuf,
    /// The `usnm_ocr` version every unit is pinned to. An older one can't read a trial.
    pub app_version_num: u32,
    pub max_units: usize,
    pub target_host: Option<u64>,
    pub priority: i32,
    pub min_free_gib: u64,
}

#[derive(Debug, Default)]
pub struct Summary {
    pub submitted: usize,
    pub already: usize,
    pub uncertain: usize,
    /// Pages whose scan is gone or is not the staged one. A later run tries them again.
    pub skipped: Vec<Refused>,
}

/// The templates' names, by the number of models. A change of either template needs a new `v`:
/// the server reads the result template again when it makes another result.
fn template_names(models: usize) -> (String, String) {
    (
        format!("templates/usnm_trial_v1_{models}_in"),
        format!("templates/usnm_trial_v1_{models}_out"),
    )
}

/// The job, the page's scan and the models. Other units use the scan and the models too, so they
/// are marked as not to be deleted with this one. A computer keeps the models for its later units.
fn input_template(models: usize) -> String {
    let mut infos = String::from(
        "  <file_info><number>0</number></file_info>\n  \
         <file_info><number>1</number><no_delete/></file_info>\n",
    );
    let mut names = vec![JOB_FILE.to_owned(), "page".to_owned()];
    for n in 0..models {
        infos.push_str(&format!(
            "  <file_info><number>{}</number><sticky/><no_delete/></file_info>\n",
            n + 2
        ));
        names.push(Model::input(n));
    }
    let refs: String = names
        .iter()
        .enumerate()
        .map(|(n, name)| {
            format!(
                "    <file_ref><file_number>{n}</file_number><open_name>{name}</open_name><copy_file/></file_ref>\n"
            )
        })
        .collect();
    format!("<input_template>\n{infos}  <workunit>\n{refs}  </workunit>\n</input_template>\n")
}

fn result_template(models: usize) -> String {
    let readings = models + 1;
    let files = [
        (RESULT_FILE, MAX_RESULT),
        (TEXTS_FILE, max_texts(readings)),
        (LAYOUTS_FILE, max_layouts(readings)),
    ];
    let (mut infos, mut refs) = (String::new(), String::new());
    for (n, (name, max)) in files.into_iter().enumerate() {
        infos.push_str(&format!(
            "  <file_info>\n    <name><OUTFILE_{n}/></name>\n    <generated_locally/>\n    \
             <upload_when_present/>\n    <max_nbytes>{max}</max_nbytes>\n    \
             <url><UPLOAD_URL/></url>\n  </file_info>\n"
        ));
        refs.push_str(&format!(
            "    <file_ref><file_name><OUTFILE_{n}/></file_name><open_name>{name}</open_name><copy_file/></file_ref>\n"
        ));
    }
    format!("<output_template>\n{infos}  <result>\n{refs}  </result>\n</output_template>\n")
}

fn scan_physical(sha256: &str) -> String {
    format!("usnm_trial_scan_{sha256}")
}

fn model_physical(sha256: &str) -> String {
    format!("usnm_trial_model_{sha256}")
}

fn job_physical(job: &Job) -> anyhow::Result<String> {
    Ok(format!("{}_json", job.workunit()?))
}

fn create_work_args(job: &Job, opts: &Options) -> anyhow::Result<Vec<String>> {
    let (input, output) = template_names(job.models.len());
    // The page bundle's figures for each reading.
    let readings = job.readings().count() as f64;
    let mut args: Vec<String> = [
        "--appname",
        APP,
        "--wu_name",
        &job.workunit()?,
        "--wu_template",
        &input,
        "--result_template",
        &output,
        "--batch",
        BATCH,
        "--app_version_num",
        &opts.app_version_num.to_string(),
        "--min_quorum",
        "1",
        "--target_nresults",
        "1",
        "--max_success_results",
        "1",
        "--max_error_results",
        "3",
        "--max_total_results",
        "4",
        "--rsc_fpops_est",
        &format!("{:e}", 1e12 * readings),
        "--rsc_fpops_bound",
        &format!("{:e}", 1e14 * readings),
        "--rsc_memory_bound",
        "1610612736",
        "--rsc_disk_bound",
        "2147483648",
        "--delay_bound",
        "259200",
        "--priority",
        &opts.priority.to_string(),
    ]
    .into_iter()
    .map(str::to_owned)
    .collect();
    if let Some(host) = opts.target_host {
        args.extend(["--target_host".into(), host.to_string()]);
    }
    args.push(job_physical(job)?);
    args.push(scan_physical(&job.scan.sha256));
    args.extend(job.models.iter().map(|m| model_physical(&m.sha256)));
    Ok(args)
}

/// What BOINC needs to know of `source`, when it is still the file the campaign records.
fn staged(source: &Path, sha256: &str, bytes: u64) -> anyhow::Result<prepare::Staged> {
    let (size, md5, sum) =
        prepare::md5_sha256(source).with_context(|| format!("reading {}", source.display()))?;
    ensure!(
        size == bytes && sum == sha256,
        "{} is not the file that campaign.json records",
        source.display()
    );
    Ok(prepare::Staged {
        bytes,
        md5,
        name: sha256.to_owned(),
        sha256: sha256.to_owned(),
        url: None,
    })
}

/// Puts `source` in the download tree as `physical`, unless the same bytes are there already.
async fn publish(
    project: &Path,
    physical: &str,
    source: &Path,
    staged: &prepare::Staged,
) -> anyhow::Result<()> {
    let destination = gold::hier_path(project, physical).await?;
    gold::publish_original(&destination, source, staged)
}

fn check_space(download: &Path, min_free_gib: u64) -> anyhow::Result<()> {
    let free = usnm_ocr_worker::disk::free_bytes(download)
        .with_context(|| format!("reading the free space of {}", download.display()))?;
    ensure!(
        free >> 30 >= min_free_gib,
        "the download filesystem has {} GiB free, under --min-free-gib {min_free_gib}",
        free >> 30
    );
    Ok(())
}

pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    ensure!(
        opts.app_version_num > 0,
        "--app-version-num must be positive"
    );
    // Production pages are 0 (the bulk) and above.
    ensure!(
        opts.priority <= 0,
        "--priority must not be above the bulk's 0"
    );
    let project = opts.project.canonicalize()?;
    if let Some(host) = opts.target_host {
        ensure!(host > 0, "--target-host must be positive");
        let config = std::fs::read_to_string(project.join("config.xml"))?;
        ensure!(
            gold::assignment_enabled(&config)?,
            "targeted work requires an explicitly enabled <enable_assignment>1</enable_assignment>"
        );
    }
    let mut campaign = Campaign::load(&opts.root)?;
    let mut summary = Summary::default();
    let mut due: Vec<&Page> = vec![];
    for page in &campaign.pages {
        let unit = unit_dir(&opts.root, &page.doc_id);
        if unit.join("submitted").exists() {
            summary.already += 1;
        } else if unit.join("submitting").exists() {
            summary.uncertain += 1;
        } else {
            due.push(page);
        }
    }
    if due.is_empty() || opts.max_units == 0 {
        return Ok(summary);
    }
    let download = project.join("download");
    check_space(&download, opts.min_free_gib)?;
    let models = campaign.models.len();
    let (input, output) = template_names(models);
    // BOINC's daemons run as another user, and read the result template once a unit exists.
    atomic_download(&project.join(input), input_template(models).as_bytes())?;
    atomic_download(&project.join(output), result_template(models).as_bytes())?;
    for m in &campaign.models {
        let source = model_path(&opts.root, &m.sha256);
        let model = staged(&source, &m.sha256, m.bytes)?;
        publish(&project, &model_physical(&m.sha256), &source, &model).await?;
    }
    let due: Vec<Page> = due.into_iter().cloned().collect();
    for page in &due {
        if summary.submitted == opts.max_units {
            break;
        }
        let unit = unit_dir(&opts.root, &page.doc_id);
        let bytes = read(&unit.join(JOB_FILE), MAX_JSON)?;
        let job: Job = serde_json::from_slice(&bytes)?;
        ensure!(
            job == campaign.job(&page.doc_id, &page.scan)?,
            "{}: the staged job is not the manifest's",
            page.doc_id
        );
        // One bad scan must not keep the other pages from being sent.
        let found = find_scan(&opts.scans, &page.path)
            .and_then(|file| Ok((staged(&file, &page.scan.sha256, page.scan.bytes)?, file)));
        let (scan, source) = match found {
            Ok(found) => found,
            Err(e) => {
                summary.skipped.push(Refused {
                    doc_id: page.doc_id.clone(),
                    reason: format!("{e:#}"),
                });
                continue;
            }
        };
        check_space(&download, opts.min_free_gib)?;
        publish(&project, &scan_physical(&page.scan.sha256), &source, &scan).await?;
        crate::assess::submit::stage_file(&project, &job_physical(&job)?, &bytes).await?;
        let args = create_work_args(&job, opts)?;
        if summary.submitted == 0 {
            campaign.submits.push(Submit {
                at: chrono::Utc::now().to_rfc3339(),
                app_version_num: opts.app_version_num,
                priority: opts.priority,
                target_host: opts.target_host,
                max_units: opts.max_units,
            });
            campaign.save(&opts.root)?;
        }
        atomic(
            &unit.join("submitting"),
            &serde_json::to_vec_pretty(&json!({
                "at": chrono::Utc::now().to_rfc3339(),
                "create_work": args,
                "workunit": page.workunit,
            }))?,
        )?;
        let status = Command::new(project.join("bin/create_work"))
            .current_dir(&project)
            .args(&args)
            .status()
            .await?;
        ensure!(
            status.success(),
            "create_work failed for {}; {} is uncertain until checked",
            page.workunit,
            unit.display()
        );
        std::fs::rename(unit.join("submitting"), unit.join("submitted"))?;
        summary.submitted += 1;
    }
    Ok(summary)
}
