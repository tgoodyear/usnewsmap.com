//! Hand staged units to stock `create_work`, two results per unit, with the
//! assessment's write-ahead markers (`submitting`, then `submitted`).
//!
//! `places.txt` is the same file for every unit of a campaign: its physical
//! name is its checksum, so the download tree holds it once and a host
//! downloads it once (the input template marks it sticky). The quality
//! measure's resource file (`qe.bin`), in units whose job names one, is
//! shared the same way by every unit of its language
//! (`usnm_quality_qe_in`).
//!
//! Checking and copying the files takes far longer than `create_work`, so it
//! can run before the caller takes its step lock ([`Files::Only`]); the run
//! under the lock ([`Files::Prechecked`]) then only makes sure that nothing
//! changed since.
use super::{units, APP, JOB_FILE, PLACES_FILE, QE_FILE};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::quality::{
    Job, MAX_ALTO, MAX_BUNDLE_ALTO, MAX_BUNDLE_SCAN, MAX_BUNDLE_TEXTS, MAX_JOB_JSON, MAX_PLACES,
    MAX_QE, MAX_SCAN, MAX_TEXTS,
};

#[derive(Debug, Clone)]
pub struct Options {
    pub root: PathBuf,
    pub project: PathBuf,
    pub max_units: usize,
    /// Staging samples: only the units that hold their pages. Empty is every unit of the root.
    pub samples: Vec<PathBuf>,
    pub files: Files,
}

/// When a unit's files are checked and copied into the download tree.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Files {
    /// Right before the unit's `create_work`.
    #[default]
    Copy,
    /// Now, and submit nothing: each unit gets a [`COPIED_FILE`] record. Needs no step lock.
    Only,
    /// Before this run, by [`Files::Only`]. A unit without a record, or with a file that
    /// changed since, is checked and copied again before its `create_work`.
    Prechecked,
}

#[derive(Debug, Default)]
pub struct Summary {
    pub submitted: usize,
    pub uncertain: usize,
    /// Units whose files [`Files::Only`] or [`Files::Prechecked`] checked and copied in this run.
    pub copied: usize,
    /// Selected units that [`Files::Only`] found neither submitted nor uncertain, copied or not:
    /// what the submission that follows has to create.
    pub pending: usize,
}

/// In a unit whose files are in the download tree: what was checked and copied, written last.
pub const COPIED_FILE: &str = "copied.json";
const COPIED_VERSION: u32 = 1;
const MAX_COPIED_JSON: usize = 64 * 1024;

/// In the campaign's root: the units [`Files::Only`] last found for its samples, so the run under
/// the lock doesn't read every unsubmitted job again to find them.
const SELECTED_FILE: &str = "selected.json";
const SELECTED_VERSION: u32 = 2;
const MAX_SELECTED_JSON: usize = 16 * 1024 * 1024;

#[derive(Debug, Serialize, Deserialize)]
struct Selected {
    v: u32,
    /// SHA-256 of each sample.
    samples: Vec<String>,
    /// The units' directory names.
    units: Vec<String>,
    /// The other unsubmitted units whose jobs were read and hold no page of the samples. A unit in
    /// neither list, or whose job changed since, is looked into again.
    others: BTreeMap<String, Stamp>,
}

#[derive(Debug, Serialize, Deserialize)]
struct Copied {
    v: u32,
    /// The project the copies were made for. Another one has a download tree of its own, also when
    /// one's folder lies inside the other's.
    project: PathBuf,
    workunit: String,
    files: Vec<CopiedFile>,
}

#[derive(Debug, Serialize, Deserialize)]
struct CopiedFile {
    file: String,
    physical: String,
    source: Stamp,
    path: PathBuf,
    copy: Stamp,
}

/// What tells that a file is still the one that was checked. Every writer here replaces a file by
/// renaming a new one over it, which changes the inode. The change time is left out: the server's
/// other steps set the group and mode of new download files, which changes nothing in them.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Stamp {
    bytes: u64,
    inode: u64,
    modified_secs: i64,
    modified_nanos: i64,
}

#[cfg(unix)]
fn stamp(path: &Path) -> anyhow::Result<Stamp> {
    use std::os::unix::fs::MetadataExt;
    // Opening the file makes an NFS client ask the server for its attributes; a plain lstat may
    // answer from its cache for up to a minute.
    let m = crate::open_regular(path)?.metadata()?;
    Ok(Stamp {
        bytes: m.len(),
        inode: m.ino(),
        modified_secs: m.mtime(),
        modified_nanos: m.mtime_nsec(),
    })
}

/// The BOINC server is Linux-only.
#[cfg(not(unix))]
fn stamp(path: &Path) -> anyhow::Result<Stamp> {
    anyhow::bail!("no file identity on this platform for {}", path.display())
}

/// One page: a few alignments of some thousand words and one pass over a
/// downscaled image, well under a minute on one core. UNVERIFIED on
/// volunteers' hosts until the first units return.
pub const FPOPS_EST: &str = "1e12";
pub const FPOPS_BOUND: &str = "1e14";
/// 1.5 GiB, the `docker` plan class's container (`boinc/apps/job.toml`).
pub const MEMORY_BOUND: &str = "1610612736";

pub fn create_work_args(job: &Job) -> Vec<String> {
    let n_pages = job.pages.len().max(1);
    let fpops_est = if n_pages == 1 {
        FPOPS_EST.to_owned()
    } else {
        format!("{n_pages}e12")
    };
    let fpops_bound = if n_pages == 1 {
        FPOPS_BOUND.to_owned()
    } else {
        format!("{n_pages}e14")
    };
    let disk_bound = if job.pages.is_empty() {
        "1073741824"
    } else {
        "2147483648"
    };
    let mut args: Vec<String> = [
        "--appname",
        APP,
        "--wu_name",
        &job.workunit(),
        "--wu_template",
        if job.qe.is_some() {
            "templates/usnm_quality_qe_in"
        } else {
            "templates/usnm_quality_in"
        },
        "--result_template",
        "templates/usnm_quality_out",
        "--min_quorum",
        "2",
        "--target_nresults",
        "2",
        "--max_error_results",
        "3",
        "--max_total_results",
        "4",
        "--max_success_results",
        "3",
        "--rsc_fpops_est",
        &fpops_est,
        "--rsc_fpops_bound",
        &fpops_bound,
        "--rsc_memory_bound",
        MEMORY_BOUND,
        "--rsc_disk_bound",
        disk_bound,
        "--delay_bound",
        "259200",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    args.extend(physical_names(job).into_iter().map(|(p, _)| p));
    args
}

/// Physical names in the download tree, in input template order, with the
/// unit file each comes from. The places file is named by its checksum,
/// shared across the campaign.
pub fn physical_names(job: &Job) -> Vec<(String, &'static str)> {
    let mut names = vec![
        (format!("{}_page_jpg", job.id), super::PAGE_FILE),
        (format!("{}_loc_xml", job.id), super::ALTO_FILE),
        (format!("{}_texts_json", job.id), super::TEXTS_FILE),
        (
            format!("usnm_quality_places_v2_{}", job.inputs.places.sha256),
            PLACES_FILE,
        ),
    ];
    if let Some(qe) = &job.qe {
        names.push((format!("usnm_quality_qe_v1_{}", qe.input.sha256), QE_FILE));
    }
    names.push((format!("{}_quality_json", job.id), JOB_FILE));
    names
}

/// The largest a unit's file of this name may be.
pub(crate) fn limit(file: &str) -> usize {
    match file {
        super::PAGE_FILE => MAX_BUNDLE_SCAN.max(MAX_SCAN),
        super::ALTO_FILE => MAX_BUNDLE_ALTO.max(MAX_ALTO),
        super::TEXTS_FILE => MAX_BUNDLE_TEXTS.max(MAX_TEXTS),
        PLACES_FILE => MAX_PLACES,
        QE_FILE => MAX_QE,
        _ => MAX_JOB_JSON,
    }
}

/// Size, SHA-256 and MD5 (lowercase hex) of a regular file in one chunked pass, never holding
/// more than one 1 MiB buffer.
/// The file must be at most `max` bytes: its size is checked first, and the reader is capped at
/// one byte over so a file that grows while it is read still fails.
pub(crate) fn hash_file(
    path: &std::path::Path,
    max: usize,
) -> anyhow::Result<(u64, String, String)> {
    use std::io::Read;
    let file = crate::open_regular(path)?;
    ensure!(file.metadata()?.len() <= max as u64, "file over size limit");
    let hashed = hash_reader(&mut file.take(max as u64 + 1))?;
    ensure!(hashed.0 <= max as u64, "file over size limit");
    Ok(hashed)
}

pub(crate) fn hash_reader(r: &mut impl std::io::Read) -> anyhow::Result<(u64, String, String)> {
    use md5::Md5;
    use sha2::{Digest, Sha256};
    let (mut sha, mut md5) = (Sha256::new(), Md5::new());
    let mut buf = vec![0u8; 1 << 20];
    let mut len = 0u64;
    loop {
        let n = r.read(&mut buf)?;
        if n == 0 {
            break;
        }
        sha.update(&buf[..n]);
        md5.update(&buf[..n]);
        len += n as u64;
    }
    let hex = |d: &[u8]| d.iter().map(|b| format!("{b:02x}")).collect::<String>();
    Ok((len, hex(&sha.finalize()), hex(&md5.finalize())))
}

/// The unit's job record, validated, with every staged input equal to what the record names.
/// What a submission (on-prem or cloud) checks before it sends anything.
pub(crate) fn load_checked(unit: &std::path::Path) -> anyhow::Result<Job> {
    Ok(check_unit(unit, usize::MAX)?.0)
}

/// [`load_checked`], but a file over `stream_over` bytes is checked in one chunked pass instead
/// of being read into memory; its MD5 comes back from that same pass, by unit file name.
pub(crate) fn check_unit(
    unit: &std::path::Path,
    stream_over: usize,
) -> anyhow::Result<(Job, std::collections::BTreeMap<&'static str, String>)> {
    let job: Job = serde_json::from_slice(&read(&unit.join(JOB_FILE), MAX_JOB_JSON)?)?;
    job.validate()?;
    super::page_dims::require_image(unit, "quality submit")?;
    let mut streamed = std::collections::BTreeMap::new();
    let mut inputs = vec![
        (super::PAGE_FILE, &job.inputs.page),
        (super::ALTO_FILE, &job.inputs.alto),
        (super::TEXTS_FILE, &job.inputs.texts),
        (PLACES_FILE, &job.inputs.places),
    ];
    if let Some(qe) = &job.qe {
        inputs.push((QE_FILE, &qe.input));
    }
    for (file, input) in inputs {
        let path = unit.join(file);
        let big = std::fs::metadata(&path).is_ok_and(|m| m.len() > stream_over as u64);
        let matches = if big {
            let (len, sha, md5) = hash_file(&path, limit(file))?;
            streamed.insert(file, md5);
            len == input.bytes && sha == input.sha256
        } else {
            input.matches(&read(&path, limit(file))?)
        };
        ensure!(matches, "staged {file} changed for {}", job.doc_id);
    }
    Ok((job, streamed))
}

/// Checks every file of a unit against its job and copies the bytes it checked into the download
/// tree, then records both in [`COPIED_FILE`]. A copy that is there already with the same bytes
/// stays and is made public if it isn't, so the files a campaign's units share keep the identity
/// earlier records hold, and a run that was cut short goes on where it stopped.
async fn copy_files(project: &Path, unit: &Path) -> anyhow::Result<Job> {
    let job_bytes = read(&unit.join(JOB_FILE), MAX_JOB_JSON)?;
    let job: Job = serde_json::from_slice(&job_bytes)?;
    job.validate()?;
    super::page_dims::require_image(unit, "quality submit")?;
    let mut files = Vec::new();
    for (physical, file) in physical_names(&job) {
        let path = unit.join(file);
        let source = stamp(&path)?;
        let bytes = read(&path, limit(file))?;
        let matches = match file {
            super::PAGE_FILE => job.inputs.page.matches(&bytes),
            super::ALTO_FILE => job.inputs.alto.matches(&bytes),
            super::TEXTS_FILE => job.inputs.texts.matches(&bytes),
            PLACES_FILE => job.inputs.places.matches(&bytes),
            QE_FILE => job.qe.as_ref().is_some_and(|qe| qe.input.matches(&bytes)),
            _ => bytes == job_bytes,
        };
        ensure!(
            matches && stamp(&path)? == source,
            "staged {file} changed for {}",
            job.doc_id
        );
        let copy = crate::assess::submit::download_path(project, &physical).await?;
        // One that can't be made public is replaced too.
        let same = crate::public_download(&copy).is_ok()
            && hash_file(&copy, limit(file))
                .is_ok_and(|(_, sha, _)| sha == usnm_ocr_contract::boinc::sha256(&bytes));
        if !same {
            crate::atomic_download(&copy, &bytes)?;
        }
        files.push(CopiedFile {
            file: file.to_owned(),
            physical,
            source,
            copy: stamp(&copy)?,
            path: copy,
        });
    }
    let record = Copied {
        v: COPIED_VERSION,
        project: project.to_owned(),
        workunit: job.workunit(),
        files,
    };
    atomic(&unit.join(COPIED_FILE), &serde_json::to_vec(&record)?)?;
    Ok(job)
}

/// The unit's job when [`copy_files`] recorded this very job and neither the unit's files nor the
/// copies in the download tree changed since; `None` when the unit must be checked and copied.
/// A stamp doesn't show a copy's mode, so copies that lost their public access get it back here.
/// The server says where each copy belongs. A record that names another place is not used, and no
/// file's access changes before its stamp was found to match.
async fn copied_unchanged(project: &Path, unit: &Path) -> Option<Job> {
    let record = read(&unit.join(COPIED_FILE), MAX_COPIED_JSON).ok()?;
    let record: Copied = serde_json::from_slice(&record).ok()?;
    let job = read(&unit.join(JOB_FILE), MAX_JOB_JSON).ok()?;
    let job: Job = serde_json::from_slice(&job).ok()?;
    job.validate().ok()?;
    let names = physical_names(&job);
    if record.v != COPIED_VERSION
        || record.project != project
        || record.workunit != job.workunit()
        || record.files.len() != names.len()
    {
        return None;
    }
    let same = |path: &Path, recorded: &Stamp| stamp(path).is_ok_and(|s| s == *recorded);
    for (f, (physical, file)) in record.files.iter().zip(&names) {
        if f.file != *file || f.physical != *physical || !same(&unit.join(file), &f.source) {
            return None;
        }
        let copy = crate::assess::submit::download_path(project, physical)
            .await
            .ok()?;
        if f.path != copy || !same(&copy, &f.copy) {
            return None;
        }
        crate::public_download(&copy).ok()?;
    }
    Some(job)
}

/// The units that hold pages of `samples` and aren't submitted, in the samples' order: a unit goes
/// with the earliest sample it holds a page of. Staging a sample checks and
/// repairs the bundles named after its pages only, so a damaged unit named after another chunk's
/// page is left out even when it holds a page of a sample: it stops its own chunk, never one that
/// was just staged. Submitted units
/// aren't looked into: reading every job of a campaign takes minutes. `among` limits the search to
/// these directories, each of which still has to hold a page of a sample. A unit whose files were
/// copied and haven't changed since isn't read through again: the step lock may be held. Also returns the
/// unsubmitted units whose jobs could be read and hold none, by directory name.
async fn units_of_samples(
    project: &Path,
    dir: &Path,
    order: &BTreeMap<String, usize>,
    among: Option<Vec<PathBuf>>,
) -> anyhow::Result<(Vec<PathBuf>, BTreeMap<String, Stamp>)> {
    let paths = match among {
        Some(paths) => paths,
        None => std::fs::read_dir(dir)
            .and_then(|entries| entries.map(|e| Ok(e?.path())).collect())
            .with_context(|| format!("reading {}", dir.display()))?,
    };
    let mut found = Vec::new();
    let mut others = 0;
    let mut read_others = BTreeMap::new();
    for path in paths {
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if path.join("submitted").exists() || !path.join(JOB_FILE).exists() {
            continue;
        }
        // A bundle can hold a page of a sample, or of an earlier one, without being named after it.
        // A job that can't be read counts by its name alone, and is otherwise another chunk's to
        // repair.
        let named = super::stage::first_doc(name).unwrap_or(name);
        // Taken before the job is read, so a change in between shows later.
        let before = stamp(&path.join(JOB_FILE)).ok();
        let job = read(&path.join(JOB_FILE), MAX_JOB_JSON)
            .ok()
            .and_then(|b| serde_json::from_slice::<Job>(&b).ok());
        let pages = job
            .iter()
            .flat_map(|j| j.pages.iter().map(|p| &p.doc_id).chain([&j.doc_id]));
        let at = pages
            .map(String::as_str)
            .chain([named])
            .filter_map(|d| order.get(d))
            .min();
        match at {
            Some(&i) => {
                if !order.contains_key(named)
                    && !path.join("submitting").exists()
                    && copied_unchanged(project, &path).await.is_none()
                {
                    if let Err(e) = load_checked(&path) {
                        eprintln!(
                            "{}: {e:#}; left for the chunk of {named}, which it is named after",
                            path.display()
                        );
                        continue;
                    }
                }
                found.push((i, path));
            }
            None => {
                others += 1;
                if let (Some(_), Some(before)) = (&job, before) {
                    read_others.insert(name.to_owned(), before);
                }
            }
        }
    }
    if others > 0 {
        eprintln!(
            "{}: {others} units not submitted hold none of the samples' pages; left alone",
            dir.display()
        );
    }
    found.sort();
    let found = found.into_iter().map(|(_, path)| path).collect();
    Ok((found, read_others))
}

/// The samples' pages, each with the number of the first sample that holds it, and the samples'
/// sha256. Both come from one read of each file: a sample replaced in between can't be recorded
/// with the units of the one before it.
struct Samples {
    order: BTreeMap<String, usize>,
    sums: Vec<String>,
}

fn load_samples(samples: &[PathBuf]) -> anyhow::Result<Samples> {
    let (mut order, mut sums) = (BTreeMap::new(), Vec::new());
    for (i, sample) in samples.iter().enumerate() {
        let bytes = read(sample, usize::MAX - 1)?;
        sums.push(hash_reader(&mut bytes.as_slice())?.1);
        let text =
            std::str::from_utf8(&bytes).with_context(|| format!("reading {}", sample.display()))?;
        for row in crate::assess::parse_sample(text)? {
            order.entry(row.doc_id).or_insert(i);
        }
    }
    ensure!(!order.is_empty(), "no pages in --sample");
    Ok(Samples { order, sums })
}

fn record_selection(
    root: &Path,
    sums: Vec<String>,
    units: &[PathBuf],
    others: BTreeMap<String, Stamp>,
) -> anyhow::Result<()> {
    let record = Selected {
        v: SELECTED_VERSION,
        samples: sums,
        units: units
            .iter()
            .filter_map(|u| Some(u.file_name()?.to_str()?.to_owned()))
            .collect(),
        others,
    };
    atomic(&root.join(SELECTED_FILE), &serde_json::to_vec(&record)?)
}

/// The directories [`record_selection`] recorded, when it covered every sample of `sums` and each
/// directory still holds a job, then every directory the record doesn't settle: staging may have
/// added or rewritten a unit since. `None` when the whole campaign must be searched.
fn recorded_selection(root: &Path, dir: &Path, sums: &[String]) -> Option<Vec<PathBuf>> {
    let record = read(&root.join(SELECTED_FILE), MAX_SELECTED_JSON).ok()?;
    let record: Selected = serde_json::from_slice(&record).ok()?;
    if record.v != SELECTED_VERSION || !sums.iter().all(|s| record.samples.contains(s)) {
        return None;
    }
    let mut units = Vec::new();
    let mut listed = BTreeSet::new();
    for name in &record.units {
        let plain = Path::new(name).file_name() == Some(std::ffi::OsStr::new(name));
        let unit = dir.join(name);
        if !plain || !unit.join(JOB_FILE).exists() {
            return None;
        }
        listed.insert(name.as_str());
        units.push(unit);
    }
    for entry in std::fs::read_dir(dir).ok()? {
        let unit = entry.ok()?.path();
        let name = unit.file_name().and_then(|n| n.to_str());
        if name.is_some_and(|n| listed.contains(n)) {
            continue;
        }
        let settled = name
            .and_then(|n| record.others.get(n))
            .is_some_and(|s| stamp(&unit.join(JOB_FILE)).is_ok_and(|now| now == *s));
        if !settled && !unit.join("submitted").exists() {
            units.push(unit);
        }
    }
    Some(units)
}

pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    run_selected(opts, None).await
}

pub async fn run_selected(
    opts: &Options,
    members: Option<&std::path::Path>,
) -> anyhow::Result<Summary> {
    let project = opts.project.canonicalize()?;
    let dir = units(&opts.root);
    let names = if opts.samples.is_empty() {
        crate::selection::units(&dir, JOB_FILE, members)?
    } else {
        let Samples { order, sums } = load_samples(&opts.samples)?;
        let among = match opts.files {
            Files::Prechecked => recorded_selection(&opts.root, &dir, &sums),
            Files::Copy | Files::Only => None,
        };
        let (found, others) = units_of_samples(&project, &dir, &order, among).await?;
        if opts.files == Files::Only {
            record_selection(&opts.root, sums, &found, others)?;
        }
        found
    };
    let mut summary = Summary::default();
    if opts.files == Files::Only {
        let marked = |u: &Path| u.join("submitted").exists() || u.join("submitting").exists();
        summary.pending = names.iter().filter(|u| !marked(u)).count();
    }
    for unit in names {
        let done = match opts.files {
            Files::Only => summary.copied,
            Files::Copy | Files::Prechecked => summary.submitted,
        };
        if done >= opts.max_units {
            break;
        }
        if unit.join("submitted").exists() {
            continue;
        }
        if unit.join("submitting").exists() {
            summary.uncertain += 1;
            continue;
        }
        let job = match opts.files {
            Files::Copy => load_checked(&unit)?,
            Files::Only | Files::Prechecked => match copied_unchanged(&project, &unit).await {
                Some(job) => job,
                None => {
                    if opts.files == Files::Prechecked {
                        eprintln!("{}: checking and copying its files now", unit.display());
                    }
                    summary.copied += 1;
                    copy_files(&project, &unit).await?
                }
            },
        };
        if opts.files == Files::Only {
            continue;
        }
        atomic(&unit.join("submitting"), job.workunit().as_bytes())?;
        if opts.files == Files::Copy {
            for (physical, file) in physical_names(&job) {
                crate::assess::submit::stage_file(
                    &project,
                    &physical,
                    &read(&unit.join(file), limit(file))?,
                )
                .await?;
            }
        }
        let status = Command::new(project.join("bin/create_work"))
            .current_dir(&project)
            .args(create_work_args(&job))
            .status()
            .await?;
        ensure!(
            status.success(),
            "create_work failed for {}; {} is uncertain until checked",
            job.workunit(),
            unit.display()
        );
        std::fs::rename(unit.join("submitting"), unit.join("submitted"))?;
        std::fs::File::open(&unit)?.sync_all()?;
        summary.submitted += 1;
    }
    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    #[tokio::test]
    async fn bounded_submission_keeps_unrelated_quality_jobs_pending() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("quality");
        let a = "sn1_1900-01-01_ed-1_seq-1";
        let b = "sn1_1900-01-01_ed-1_seq-2";
        for doc in [a, b] {
            let unit = units(&root).join(doc);
            let mut job = crate::quality::work::tests::unit(&unit);
            job.doc_id = doc.into();
            job.id = job.identity().unwrap();
            atomic(&unit.join(JOB_FILE), &serde_json::to_vec(&job).unwrap()).unwrap();
        }
        let project = tmp.path().join("project");
        crate::bundle::submit::tests::executable(
            &project.join("bin/dir_hier_path"),
            "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
        );
        crate::bundle::submit::tests::executable(
            &project.join("bin/create_work"),
            "#!/bin/sh\nexit 0\n",
        );
        let members = tmp.path().join("members.json");
        atomic(&members, &serde_json::to_vec(&[b]).unwrap()).unwrap();
        let opts = Options {
            root: root.clone(),
            project,
            max_units: 1,
            samples: vec![],
            files: Files::Copy,
        };
        assert_eq!(
            run_selected(&opts, Some(&members)).await.unwrap().submitted,
            1
        );
        assert_eq!(
            run_selected(&opts, Some(&members)).await.unwrap().submitted,
            0
        );
        assert!(units(&root).join(b).join("submitted").is_file());
        assert!(!units(&root).join(a).join("submitted").exists());
    }

    /// A campaign of `n` staged units, and a project whose `create_work` logs each workunit, and
    /// fails while `fail` exists.
    #[cfg(unix)]
    fn campaign(tmp: &Path, n: usize) -> (Options, Vec<PathBuf>) {
        let root = tmp.join("quality");
        let mut dirs = Vec::new();
        for seq in 1..=n {
            let doc = format!("sn1_1900-01-01_ed-1_seq-{seq}");
            let unit = units(&root).join(&doc);
            let mut job = crate::quality::work::tests::unit(&unit);
            job.doc_id = doc;
            job.id = job.identity().unwrap();
            atomic(&unit.join(JOB_FILE), &serde_json::to_vec(&job).unwrap()).unwrap();
            dirs.push(unit);
        }
        let project = tmp.join("project");
        crate::bundle::submit::tests::executable(
            &project.join("bin/dir_hier_path"),
            "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
        );
        crate::bundle::submit::tests::executable(
            &project.join("bin/create_work"),
            "#!/bin/sh\necho \"$4\" >> created\n[ ! -e fail ]\n",
        );
        let opts = Options {
            root,
            project: project.canonicalize().unwrap(),
            max_units: 100,
            samples: vec![],
            files: Files::Only,
        };
        (opts, dirs)
    }

    #[cfg(unix)]
    fn created(opts: &Options) -> usize {
        std::fs::read_to_string(opts.project.join("created"))
            .map(|s| s.lines().count())
            .unwrap_or(0)
    }

    #[cfg(unix)]
    fn download(opts: &Options, unit: &Path, file: &str) -> PathBuf {
        let job: Job =
            serde_json::from_slice(&read(&unit.join(JOB_FILE), MAX_JOB_JSON).unwrap()).unwrap();
        let (physical, _) = physical_names(&job)
            .into_iter()
            .find(|(_, f)| *f == file)
            .unwrap();
        opts.project.join("download").join(physical)
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn files_copied_before_the_lock_are_submitted_once_without_copying_again() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 3);
        // The bound counts the units copied in this run, so a second run goes on.
        opts.max_units = 2;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (2, 0, 0));
        assert!(!dirs[0].join("submitting").exists());
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (1, 0, 0));
        assert_eq!(run(&opts).await.unwrap().copied, 0);

        // Another step setting the group or mode of a copy does not count as a change.
        use std::os::unix::fs::PermissionsExt;
        let page = download(&opts, &dirs[0], crate::quality::PAGE_FILE);
        std::fs::set_permissions(&page, std::fs::Permissions::from_mode(0o664)).unwrap();
        opts.files = Files::Prechecked;
        opts.max_units = 100;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (0, 3, 3));
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (0, 0, 3));
        for unit in &dirs {
            for file in super::super::inputs() {
                let max = limit(file);
                assert_eq!(
                    read(&download(&opts, unit, file), max).unwrap(),
                    read(&unit.join(file), max).unwrap()
                );
            }
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_unit_without_a_record_or_with_a_changed_copy_is_copied_under_the_lock() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 4);
        run(&opts).await.unwrap();
        std::fs::remove_file(dirs[0].join(COPIED_FILE)).unwrap();
        std::fs::write(dirs[1].join(COPIED_FILE), b"{").unwrap();
        let replaced = download(&opts, &dirs[2], crate::quality::PAGE_FILE);
        let good = std::fs::read(&replaced).unwrap();
        atomic(&replaced, &vec![0; good.len()]).unwrap();
        opts.files = Files::Prechecked;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (3, 4, 4));
        assert_eq!(std::fs::read(&replaced).unwrap(), good);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn copies_made_for_a_project_inside_this_one_are_not_taken_for_its_own() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 1);
        let parent = opts.project.clone();
        let child = parent.join("child");
        std::fs::create_dir(&child).unwrap();
        for tool in ["dir_hier_path", "create_work"] {
            crate::bundle::submit::tests::executable(
                &child.join("bin").join(tool),
                &std::fs::read_to_string(parent.join("bin").join(tool)).unwrap(),
            );
        }
        opts.project = child;
        assert_eq!(run(&opts).await.unwrap().copied, 1);
        opts.project = parent;
        opts.files = Files::Prechecked;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (1, 1, 1));
        assert!(download(&opts, &dirs[0], crate::quality::PAGE_FILE).is_file());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_copy_that_lost_its_public_access_gets_it_back_in_either_phase() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 1);
        run(&opts).await.unwrap();
        let page = download(&opts, &dirs[0], crate::quality::PAGE_FILE);
        let fanout = page.parent().unwrap().to_owned();
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o7777;
        let set =
            |p: &Path, m| std::fs::set_permissions(p, std::fs::Permissions::from_mode(m)).unwrap();
        let first = stamp(&page).unwrap();
        // With a record, then without one (an earlier run's file of the same bytes), then under
        // the lock. The file itself stays each time, and so do the modes' other bits.
        for (files, record, copied) in [
            (Files::Only, true, 0),
            (Files::Only, false, 1),
            (Files::Prechecked, true, 0),
        ] {
            set(&page, 0o620);
            set(&fanout, 0o2700);
            if !record {
                std::fs::remove_file(dirs[0].join(COPIED_FILE)).unwrap();
            }
            opts.files = files;
            assert_eq!(run(&opts).await.unwrap().copied, copied);
            assert_eq!((mode(&page), mode(&fanout)), (0o664, 0o2755));
            assert!(stamp(&page).unwrap() == first);
        }
        assert_eq!(created(&opts), 1);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_record_that_names_another_file_changes_nothing_about_that_file() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 1);
        run(&opts).await.unwrap();
        let private = tmp.path().join("private");
        std::fs::create_dir(&private).unwrap();
        let other = private.join("notes");
        atomic(&other, b"not for the web server").unwrap();
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o7777;
        for (path, m) in [(&other, 0o600), (&private, 0o700)] {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(m)).unwrap();
        }
        let path = dirs[0].join(COPIED_FILE);
        let good = read(&path, MAX_COPIED_JSON).unwrap();
        // With the copy's own stamp, and with one that matches the other file.
        for (files, stamped) in [(Files::Only, false), (Files::Prechecked, true)] {
            let mut record: Copied = serde_json::from_slice(&good).unwrap();
            record.files[0].path = other.clone();
            if stamped {
                record.files[0].copy = stamp(&other).unwrap();
            }
            atomic(&path, &serde_json::to_vec(&record).unwrap()).unwrap();
            opts.files = files;
            assert_eq!(run(&opts).await.unwrap().copied, 1);
            assert_eq!((mode(&other), mode(&private)), (0o600, 0o700));
        }
        assert_eq!(created(&opts), 1);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn the_copying_phase_counts_every_unit_left_to_submit() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 5);
        atomic(&dirs[0].join("submitted"), b"").unwrap();
        atomic(&dirs[1].join("submitting"), b"").unwrap();
        // The fifth is another chunk's. The bound and earlier copies don't change the count.
        let docs: Vec<&str> = dirs[..4].iter().map(|d| doc(d)).collect();
        opts.samples = vec![sample(tmp.path(), "sample.jsonl", &docs)];
        opts.max_units = 1;
        for copied in [1, 1, 0] {
            let s = run(&opts).await.unwrap();
            assert_eq!((s.pending, s.copied), (2, copied));
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_stamp_opens_the_file_and_sees_a_replacement() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("page.jpg");
        atomic(&path, b"one").unwrap();
        let first = stamp(&path).unwrap();
        assert!(stamp(&path).unwrap() == first);
        atomic(&path, b"two").unwrap();
        assert!(stamp(&path).unwrap() != first);
        let link = tmp.path().join("link");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(stamp(&link).is_err());
        // Only an open fails on a file without read permission; an lstat doesn't. Root reads it.
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o000)).unwrap();
        if std::fs::File::open(&path).is_err() {
            assert!(stamp(&path).is_err());
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn an_input_that_changed_after_the_copy_is_never_submitted() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 1);
        run(&opts).await.unwrap();
        let page = dirs[0].join(crate::quality::PAGE_FILE);
        let len = std::fs::metadata(&page).unwrap().len() as usize;
        atomic(&page, &vec![0; len]).unwrap();
        for files in [Files::Prechecked, Files::Only] {
            opts.files = files;
            let e = run(&opts).await.unwrap_err();
            assert!(e.to_string().contains("page.jpg changed"), "{e:#}");
            assert!(!dirs[0].join("submitting").exists());
            assert_eq!(created(&opts), 0);
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_failed_create_work_after_the_copy_stays_uncertain() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 2);
        run(&opts).await.unwrap();
        std::fs::write(opts.project.join("fail"), b"").unwrap();
        opts.files = Files::Prechecked;
        assert!(run(&opts).await.is_err());
        assert!(dirs[0].join("submitting").is_file());
        std::fs::remove_file(opts.project.join("fail")).unwrap();
        // Neither phase takes the uncertain unit again.
        opts.files = Files::Only;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.uncertain), (0, 1));
        opts.files = Files::Prechecked;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.submitted, s.uncertain, created(&opts)), (1, 1, 2));
    }

    /// A staging sample of `docs`, as the feeder writes it.
    #[cfg(unix)]
    fn sample(tmp: &Path, name: &str, docs: &[&str]) -> PathBuf {
        let path = tmp.join(name);
        let rows: Vec<String> = docs
            .iter()
            .map(|doc| {
                serde_json::json!({
                    "batch": "batch_mdu_a_ver01", "batch_version": 1, "crash_weight": 1.0,
                    "damage": "low", "damage_rate": 0.0, "decade": 1900, "doc_id": doc,
                    "lang": "eng", "mode": "ocr", "prefix": "mdu", "stratum_pages": 1,
                    "weight": 1.0, "year": 1900,
                })
                .to_string()
            })
            .collect();
        std::fs::write(&path, rows.join("\n") + "\n").unwrap();
        path
    }

    /// The page a [`campaign`] unit holds.
    #[cfg(unix)]
    fn doc(unit: &Path) -> &str {
        unit.file_name().unwrap().to_str().unwrap()
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_damaged_unit_of_another_chunk_never_stops_this_chunks() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 3);
        // Both chunks were copied, then a crash of the share cut short the files of the second's
        // unit, which sorts first.
        run(&opts).await.unwrap();
        let page = dirs[0].join(crate::quality::PAGE_FILE);
        let good = std::fs::read(&page).unwrap();
        atomic(&page, b"cut").unwrap();
        let first = sample(tmp.path(), "first.jsonl", &[doc(&dirs[1]), doc(&dirs[2])]);
        let second = sample(tmp.path(), "second.jsonl", &[doc(&dirs[0])]);
        opts.samples = vec![first.clone()];
        for (files, submitted) in [(Files::Only, 0), (Files::Prechecked, 2)] {
            opts.files = files;
            let s = run(&opts).await.unwrap();
            assert_eq!(
                (s.copied, s.submitted, created(&opts)),
                (0, submitted, submitted)
            );
        }
        // The damaged unit still stops its own chunk, until staging repairs it.
        opts.samples = vec![first, second];
        opts.files = Files::Only;
        let e = run(&opts).await.unwrap_err();
        assert!(e.to_string().contains("page.jpg"), "{e:#}");
        assert_eq!(created(&opts), 2);
        atomic(&page, &good).unwrap();
        opts.files = Files::Prechecked;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (1, 1, 3));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn samples_go_in_their_order_even_when_a_later_one_fails_under_the_lock() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 2);
        run(&opts).await.unwrap();
        atomic(&dirs[0].join(crate::quality::PAGE_FILE), b"cut").unwrap();
        opts.samples = vec![
            sample(tmp.path(), "first.jsonl", &[doc(&dirs[1])]),
            sample(tmp.path(), "second.jsonl", &[doc(&dirs[0])]),
        ];
        opts.files = Files::Prechecked;
        assert!(run(&opts).await.is_err());
        assert!(dirs[1].join("submitted").is_file());
        assert!(!dirs[0].join("submitting").exists());
        assert_eq!(created(&opts), 1);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_sample_finds_its_bundles_by_name_and_by_page() {
        let tmp = tempfile::tempdir().unwrap();
        let docs: Vec<String> = (1..=5)
            .map(|n| format!("sn1_1900-01-01_ed-1_seq-{n}"))
            .collect();
        let bundle = |n: usize, job: &[u8]| {
            let unit = tmp.path().join(format!("bundle-{n:05}-{}", docs[n]));
            std::fs::create_dir(&unit).unwrap();
            atomic(&unit.join(JOB_FILE), job).unwrap();
            unit
        };
        // Named after the sample's page, though its job is damaged: submitting it must fail.
        let named = bundle(0, b"{");
        let holds = bundle(4, b"{");
        let mut job = crate::quality::work::tests::unit(&holds);
        job.doc_id = docs[1].clone();
        job.id = job.identity().unwrap();
        let job = serde_json::to_vec(&job).unwrap();
        atomic(&holds.join(JOB_FILE), &job).unwrap();
        // Submitted, another chunk's, and another chunk's damaged one.
        let sent = bundle(2, &job);
        atomic(&sent.join("submitted"), b"").unwrap();
        bundle(3, b"{");
        let wanted = sample(tmp.path(), "sample.jsonl", &[&docs[0], &docs[1]]);
        let order = load_samples(&[wanted]).unwrap().order;
        assert_eq!(
            units_of_samples(tmp.path(), tmp.path(), &order, None)
                .await
                .unwrap()
                .0,
            vec![named, holds]
        );
        let empty = sample(tmp.path(), "empty.jsonl", &[]);
        assert!(load_samples(&[empty]).is_err());
        assert!(load_samples(&[tmp.path().join("none.jsonl")]).is_err());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_bundle_goes_with_the_earliest_sample_it_holds_a_page_of() {
        let tmp = tempfile::tempdir().unwrap();
        let docs: Vec<String> = (1..=3)
            .map(|n| format!("sn1_1900-01-01_ed-1_seq-{n}"))
            .collect();
        let bundle = |n: usize, holds: &str| {
            let unit = tmp.path().join(format!("bundle-{n:05}-{}", docs[n]));
            let mut job = crate::quality::work::tests::unit(&unit);
            job.doc_id = holds.into();
            job.id = job.identity().unwrap();
            atomic(&unit.join(JOB_FILE), &serde_json::to_vec(&job).unwrap()).unwrap();
            unit
        };
        let later = bundle(0, &docs[0]);
        // Named after a page of the later sample, and holds one of the earlier.
        let both = bundle(1, &docs[2]);
        let samples = [
            sample(tmp.path(), "first.jsonl", &[&docs[2]]),
            sample(tmp.path(), "second.jsonl", &[&docs[0], &docs[1]]),
        ];
        let order = load_samples(&samples).unwrap().order;
        assert_eq!(
            units_of_samples(tmp.path(), tmp.path(), &order, None)
                .await
                .unwrap()
                .0,
            vec![both, later]
        );
    }

    /// Under the lock, a copied bundle named after another chunk's page isn't read through again:
    /// its bytes change here behind an unchanged stamp, and only reading them would show that.
    #[cfg(unix)]
    #[tokio::test]
    async fn an_unchanged_bundle_named_after_another_chunk_is_not_read_again() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 1);
        let crossed = units(&opts.root).join("bundle-00000-sn9_1900-01-01_ed-1_seq-9");
        std::fs::rename(&dirs[0], &crossed).unwrap();
        opts.samples = vec![sample(tmp.path(), "a.jsonl", &[doc(&dirs[0])])];
        assert_eq!(run(&opts).await.unwrap().copied, 1);
        let page = crossed.join(crate::quality::PAGE_FILE);
        let before = stamp(&page).unwrap();
        let modified = std::fs::metadata(&page).unwrap().modified().unwrap();
        std::fs::write(&page, vec![0; before.bytes as usize]).unwrap();
        let file = std::fs::File::options().write(true).open(&page).unwrap();
        file.set_modified(modified).unwrap();
        drop(file);
        assert!(stamp(&page).unwrap() == before);
        assert!(load_checked(&crossed).is_err());
        opts.files = Files::Prechecked;
        let s = run(&opts).await.unwrap();
        assert_eq!((s.copied, s.submitted, created(&opts)), (0, 1, 1));
    }

    /// A damaged bundle named after a page of chunk B that holds a page of chunk A: staging A
    /// can't repair it, so it waits for B, where it stops the submission.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_damaged_bundle_named_after_another_chunk_waits_for_it() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 3);
        let a = sample(tmp.path(), "a.jsonl", &[doc(&dirs[0]), doc(&dirs[1])]);
        let b = sample(tmp.path(), "b.jsonl", &[doc(&dirs[2])]);
        let crossed = units(&opts.root).join(format!("bundle-00000-{}", doc(&dirs[2])));
        std::fs::rename(&dirs[1], &crossed).unwrap();
        let page = crossed.join(crate::quality::PAGE_FILE);
        let good = std::fs::read(&page).unwrap();
        atomic(&page, b"cut").unwrap();
        opts.samples = vec![a.clone()];
        for (files, submitted) in [(Files::Only, 0), (Files::Prechecked, 1)] {
            opts.files = files;
            let s = run(&opts).await.unwrap();
            assert_eq!((s.submitted, created(&opts)), (submitted, submitted));
        }
        opts.samples = vec![a.clone(), b];
        opts.files = Files::Only;
        let e = run(&opts).await.unwrap_err();
        assert!(e.to_string().contains("page.jpg"), "{e:#}");
        // Whole again, it goes with the chunk whose page it holds.
        atomic(&page, &good).unwrap();
        opts.samples = vec![a];
        for (files, submitted) in [(Files::Only, 0), (Files::Prechecked, 1)] {
            opts.files = files;
            assert_eq!(run(&opts).await.unwrap().submitted, submitted);
        }
        assert!(crossed.join("submitted").is_file());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn the_submitting_phase_takes_the_units_the_copying_phase_found() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 4);
        let first = sample(tmp.path(), "first.jsonl", &[doc(&dirs[0])]);
        let second = sample(tmp.path(), "second.jsonl", &[doc(&dirs[1])]);
        let third = sample(tmp.path(), "third.jsonl", &[doc(&dirs[3])]);
        opts.samples = vec![first.clone(), second.clone()];
        assert_eq!(run(&opts).await.unwrap().pending, 2);
        let dir = units(&opts.root);
        let found = |samples: &[&PathBuf]| -> Option<Vec<PathBuf>> {
            let samples: Vec<PathBuf> = samples.iter().map(|s| (*s).clone()).collect();
            recorded_selection(&opts.root, &dir, &load_samples(&samples).unwrap().sums)
        };
        let both = Some(vec![dirs[0].clone(), dirs[1].clone()]);
        assert_eq!(found(&[&first, &second]), both);
        // One of the recorded samples alone is covered too; a sample it never saw isn't.
        assert_eq!(found(&[&first]), both);
        assert_eq!(found(&[&first, &third]), None);

        // Only the sample's own units go out, and one the record doesn't know is still found.
        opts.files = Files::Prechecked;
        opts.samples = vec![first.clone()];
        assert_eq!(run(&opts).await.unwrap().submitted, 1);
        assert!(!dirs[1].join("submitted").exists());
        opts.samples = vec![second.clone(), third];
        assert_eq!(run(&opts).await.unwrap().submitted, 2);
        assert!(dirs[3].join("submitted").is_file());

        // A record that names a directory outside the campaign's, or one that is gone, isn't used.
        for name in ["../units/x", "..", "gone"] {
            let sums = load_samples(std::slice::from_ref(&second)).unwrap().sums;
            let record = Selected {
                v: SELECTED_VERSION,
                samples: sums.clone(),
                units: vec![name.into()],
                others: BTreeMap::new(),
            };
            let bytes = serde_json::to_vec(&record).unwrap();
            atomic(&opts.root.join(SELECTED_FILE), &bytes).unwrap();
            assert_eq!(recorded_selection(&opts.root, &dir, &sums), None);
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn units_staged_after_the_copying_phase_go_out_too() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut opts, dirs) = campaign(tmp.path(), 4);
        let wanted = sample(tmp.path(), "wanted.jsonl", &[doc(&dirs[0]), doc(&dirs[1])]);
        opts.samples = vec![wanted];
        // The second unit isn't staged yet, and the third holds another sample's page.
        let job = std::fs::read(dirs[1].join(JOB_FILE)).unwrap();
        std::fs::remove_file(dirs[1].join(JOB_FILE)).unwrap();
        assert_eq!(run(&opts).await.unwrap().pending, 1);
        atomic(&dirs[1].join(JOB_FILE), &job).unwrap();
        let dir = units(&opts.root);
        let sums = load_samples(&opts.samples).unwrap().sums;
        let looked_at = || recorded_selection(&opts.root, &dir, &sums).unwrap();
        assert_eq!(looked_at(), vec![dirs[0].clone(), dirs[1].clone()]);
        // A unit whose job was written again is looked into again.
        let other = std::fs::read(dirs[2].join(JOB_FILE)).unwrap();
        atomic(&dirs[2].join(JOB_FILE), &other).unwrap();
        assert!(looked_at().contains(&dirs[2]));
        opts.files = Files::Prechecked;
        assert_eq!(run(&opts).await.unwrap().submitted, 2);
        assert!(dirs[1].join("submitted").is_file());
        assert!(!dirs[2].join("submitted").exists());
    }

    #[test]
    fn five_inputs_in_template_order_with_a_shared_places_file() {
        let tmp = tempfile::tempdir().unwrap();
        let j = crate::quality::work::tests::unit(tmp.path());
        let names = physical_names(&j);
        let files: Vec<&str> = names.iter().map(|(_, f)| *f).collect();
        assert_eq!(files, super::super::inputs());
        assert!(names[3].0.starts_with("usnm_quality_places_"));
        assert!(!names[3].0.contains(&j.id));
        // Old workunits can still delete the original shared name.
        assert!(names[3].0.starts_with("usnm_quality_places_v2_"));
        let args = create_work_args(&j);
        assert!(args.contains(&"templates/usnm_quality_in".to_string()));
        assert!(args.ends_with(&[names[3].0.clone(), names[4].0.clone()]));
    }

    #[test]
    fn a_job_with_the_quality_measure_ships_its_shared_resource_file() {
        let tmp = tempfile::tempdir().unwrap();
        let mut j = crate::quality::work::tests::unit(tmp.path());
        j.qe = Some(usnm_ocr_contract::quality::QeInput {
            input: usnm_ocr_contract::quality::Input::of(b"qe", "lake:qe-resources/qe-v1/eng.qe"),
            language: "eng".into(),
        });
        j.id = j.identity().unwrap();
        let names = physical_names(&j);
        let files: Vec<&str> = names.iter().map(|(_, f)| *f).collect();
        assert_eq!(files, super::super::inputs_with_qe());
        assert_eq!(
            names[4].0,
            format!("usnm_quality_qe_v1_{}", j.qe.as_ref().unwrap().input.sha256)
        );
        assert!(!names[4].0.contains(&j.id));
        let args = create_work_args(&j);
        assert!(args.contains(&"templates/usnm_quality_qe_in".to_string()));
        assert!(args.ends_with(&[names[4].0.clone(), names[5].0.clone()]));
    }
}
