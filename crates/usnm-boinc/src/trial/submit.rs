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
use super::campaign::{find_scans, model_path, unit_dir, Campaign, Page, Refused, Submit};
use super::limits::{FreeBytes, Limits};
use super::JOB_FILE;
use crate::gold::{prepare, submit as gold};
use crate::{atomic, atomic_download, read};
use anyhow::{bail, ensure, Context};
use serde_json::json;
use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::boinc::sha256;
use usnm_ocr_contract::trial::{
    max_layouts, max_texts, Job, Model, BATCH, LAYOUTS_FILE, MAX_JSON, MAX_RESULT, RESULT_FILE,
    TEXTS_FILE,
};

const APP: &str = "usnm_ocr";

/// How long a computer keeps a model after the last unit that named it: 4 weeks, in seconds. A unit
/// it has keeps its models in any case, and a later one fetches them again.
const MODEL_LIFETIME: u32 = 4 * 7 * 24 * 3600;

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
    pub limits: Limits,
}

#[derive(Debug, Default)]
pub struct Summary {
    pub submitted: usize,
    pub already: usize,
    pub uncertain: usize,
    /// Pages whose scan is gone or is not the staged one, or whose scan or job has another file under
    /// its name in the download tree. A later run tries them again.
    pub skipped: Vec<Refused>,
}

/// The templates' names, by the number of models. A change of either template needs a new `v`:
/// the server reads the result template again when it makes another result.
fn template_names(models: usize) -> (String, String) {
    (
        format!("templates/usnm_trial_v2_{models}_in"),
        format!("templates/usnm_trial_v2_{models}_out"),
    )
}

/// The job, the page's scan and the models. Other units use the scan and the models too, so they
/// are marked as not to be deleted with this one. A computer keeps the models for its later units,
/// for [`MODEL_LIFETIME`].
fn input_template(models: usize) -> String {
    let mut infos = String::from(
        "  <file_info><number>0</number></file_info>\n  \
         <file_info><number>1</number><no_delete/></file_info>\n",
    );
    let mut names = vec![JOB_FILE.to_owned(), "page".to_owned()];
    for n in 0..models {
        infos.push_str(&format!(
            "  <file_info><number>{}</number><sticky/><sticky_lifetime>{MODEL_LIFETIME}</sticky_lifetime><no_delete/></file_info>\n",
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
        &BATCH.to_string(),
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

/// The installed Docker builds of `version` must run the campaign's worker image. The worker can't
/// tell which image it runs in, so the readings would name the wrong one.
fn check_image(project: &Path, version: u32, image: &str) -> anyhow::Result<()> {
    let apps = project.join("apps").join(APP);
    let mut builds = 0;
    for folder in entries(&apps)? {
        let name = folder.file_name().unwrap_or_default().to_string_lossy();
        let number = name.split_once('.').and_then(|(major, minor)| {
            let minor = minor.parse::<u32>().ok().filter(|m| *m < 100)?;
            Some(major.parse::<u32>().ok()?.checked_mul(100)? + minor)
        });
        if number != Some(version) {
            continue;
        }
        for platform in entries(&folder)? {
            if !platform.to_string_lossy().ends_with("__docker") {
                continue;
            }
            let dockerfiles: Vec<PathBuf> = entries(&platform)?
                .into_iter()
                .filter(|f| {
                    let name = f.file_name().unwrap_or_default().to_string_lossy();
                    name.starts_with("Dockerfile_") && !name.ends_with(".sig")
                })
                .collect();
            let [dockerfile] = dockerfiles.as_slice() else {
                bail!("{} must hold one Dockerfile", platform.display());
            };
            let text = String::from_utf8(read(dockerfile, 64 * 1024)?)?;
            let bases: Vec<&str> = text
                .lines()
                .filter_map(|line| line.strip_prefix("FROM "))
                .collect();
            ensure!(
                matches!(bases.as_slice(), [base] if base.trim().ends_with(&format!("@{image}"))),
                "{} doesn't run the campaign's worker image, {image}: --app-version-num must be the \
                 version that --engine-image named when the campaign was staged",
                dockerfile.display()
            );
            builds += 1;
        }
    }
    ensure!(
        builds > 0,
        "{} holds no Docker build of --app-version-num {version}",
        apps.display()
    );
    Ok(())
}

fn entries(dir: &Path) -> anyhow::Result<Vec<PathBuf>> {
    std::fs::read_dir(dir)
        .with_context(|| format!("reading {}", dir.display()))?
        .map(|entry| Ok(entry?.path()))
        .collect()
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

/// A page's scan as it was staged, from the first of the scans directories that has it so.
fn staged_scan(opts: &Options, page: &Page) -> anyhow::Result<(prepare::Staged, PathBuf)> {
    let mut others = vec![];
    for source in find_scans(&opts.scans, &page.path)? {
        match staged(&source, &page.scan.sha256, page.scan.bytes) {
            Ok(scan) => return Ok((scan, source)),
            Err(e) => others.push(format!("{e:#}")),
        }
    }
    bail!(others.join("; "))
}

/// Whether the download tree has a file at `path`. One that can't be looked up isn't a missing one,
/// and is no page's own trouble.
fn exists(path: &Path) -> anyhow::Result<bool> {
    path.try_exists()
        .with_context(|| format!("reading {}", path.display()))
}

/// `there` is the place of `file` in the download tree, and `found` whether that is taken already. A
/// unit on the server may be of another file there, so that one is for a person to look at.
fn check_place(
    what: &str,
    file: &prepare::Staged,
    there: &Path,
    found: bool,
) -> anyhow::Result<()> {
    if found {
        let (bytes, _, sum) =
            prepare::md5_sha256(there).with_context(|| format!("reading {}", there.display()))?;
        ensure!(
            bytes == file.bytes && sum == file.sha256,
            "{} has the {what}'s name and other bytes; check it and remove it",
            there.display()
        );
    }
    Ok(())
}

/// A page to send, checked against what the campaign records.
struct Planned {
    page: Page,
    job: Job,
    job_source: PathBuf,
    job_file: prepare::Staged,
    source: PathBuf,
    scan: prepare::Staged,
    /// The places of the job file and the scan in the download tree.
    job_path: PathBuf,
    scan_path: PathBuf,
}

/// The first `max_units` of `due` whose scan and job can be sent. One bad file must not keep the
/// other pages from being sent, so those before the last one planned are in `skipped`.
async fn plan(
    opts: &Options,
    project: &Path,
    campaign: &Campaign,
    due: &[&Page],
    skipped: &mut Vec<Refused>,
) -> anyhow::Result<Vec<Planned>> {
    let mut planned = vec![];
    for page in due {
        if planned.len() == opts.max_units {
            break;
        }
        let job_source = unit_dir(&opts.root, &page.doc_id).join(JOB_FILE);
        let bytes = read(&job_source, MAX_JSON)?;
        let job: Job = serde_json::from_slice(&bytes)?;
        ensure!(
            job == campaign.job(&page.doc_id, &page.scan)?,
            "{}: the staged job is not the manifest's",
            page.doc_id
        );
        let sum = sha256(&bytes);
        let job_file = staged(&job_source, &sum, bytes.len() as u64)?;
        let job_path = gold::hier_path(project, &job_physical(&job)?).await?;
        let scan_path = gold::hier_path(project, &scan_physical(&page.scan.sha256)).await?;
        let (scan_found, job_found) = (exists(&scan_path)?, exists(&job_path)?);
        let to_send = staged_scan(opts, page).and_then(|(scan, source)| {
            check_place("scan", &scan, &scan_path, scan_found)?;
            check_place("job", &job_file, &job_path, job_found)?;
            Ok((scan, source))
        });
        match to_send {
            Ok((scan, source)) => planned.push(Planned {
                page: (*page).clone(),
                job,
                job_source,
                job_file,
                source,
                scan,
                job_path,
                scan_path,
            }),
            Err(e) => skipped.push(Refused {
                doc_id: page.doc_id.clone(),
                reason: format!("{e:#}"),
            }),
        }
    }
    Ok(planned)
}

/// `summary` is the caller's, so that it says what was done also when this stops on an error.
pub async fn run(opts: &Options, free: FreeBytes<'_>, summary: &mut Summary) -> anyhow::Result<()> {
    ensure!(
        opts.app_version_num > 0,
        "--app-version-num must be positive"
    );
    // Production pages are 0 (the bulk) and above.
    ensure!(
        opts.priority <= 0,
        "--priority must not be above the bulk's 0"
    );
    opts.limits.check()?;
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
    check_image(&project, opts.app_version_num, &campaign.engine.image)?;
    let mut sent = HashSet::new();
    let mut due: Vec<&Page> = vec![];
    for page in &campaign.pages {
        let unit = unit_dir(&opts.root, &page.doc_id);
        if unit.join("submitted").exists() {
            summary.already += 1;
        } else if unit.join("submitting").exists() {
            summary.uncertain += 1;
        } else {
            due.push(page);
            continue;
        }
        sent.insert(page.workunit.clone());
    }

    // Everything is read and counted before the first file is written.
    let planned = plan(opts, &project, &campaign, &due, &mut summary.skipped).await?;
    if planned.is_empty() {
        return Ok(());
    }
    let mut models = vec![];
    for m in &campaign.models {
        let source = model_path(&opts.root, &m.sha256);
        let model = staged(&source, &m.sha256, m.bytes)?;
        let path = gold::hier_path(&project, &model_physical(&m.sha256)).await?;
        models.push((path, source, model));
    }
    let mut files: BTreeMap<PathBuf, u64> = models
        .iter()
        .map(|(path, _, model)| (path.clone(), model.bytes))
        .collect();
    for p in &planned {
        files.insert(p.scan_path.clone(), p.scan.bytes);
        files.insert(p.job_path.clone(), p.job_file.bytes);
    }
    let units: Vec<String> = planned.iter().map(|p| p.page.workunit.clone()).collect();
    // What is still to be written. A file leaves it once it is there, so two pages with the same scan
    // are charged for one copy.
    let mut new = opts.limits.allow(&project, &sent, &units, files, free)?;

    let count = campaign.models.len();
    let (input, output) = template_names(count);
    // BOINC's daemons run as another user, and read the result template once a unit exists.
    atomic_download(&project.join(input), input_template(count).as_bytes())?;
    atomic_download(&project.join(output), result_template(count).as_bytes())?;
    for (path, source, model) in &models {
        gold::publish_original(path, source, model)?;
        new.remove(path);
    }
    let download = project.join("download");
    for Planned {
        page,
        job,
        job_source,
        job_file,
        source,
        scan,
        job_path,
        scan_path,
    } in &planned
    {
        // Something else may be filling the disk meanwhile.
        let copy = [scan_path, job_path]
            .iter()
            .filter_map(|path| new.get(*path))
            .sum();
        opts.limits.allow_copy(&download, copy, free)?;
        if gold::publish_original(scan_path, source, scan).is_err() {
            match staged_scan(opts, page) {
                // It may have moved to another directory since the plan. A good scan that can't be
                // copied now either is the download tree's trouble, and every page's.
                Ok((scan, source)) => gold::publish_original(scan_path, &source, &scan)?,
                // A scan that went bad is its own page's.
                Err(bad) => {
                    summary.skipped.push(Refused {
                        doc_id: page.doc_id.clone(),
                        reason: format!("{bad:#}"),
                    });
                    continue;
                }
            }
        }
        new.remove(scan_path);
        gold::publish_original(job_path, job_source, job_file)?;
        new.remove(job_path);
        let args = create_work_args(job, opts)?;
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
        let unit = unit_dir(&opts.root, &page.doc_id);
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
    Ok(())
}
