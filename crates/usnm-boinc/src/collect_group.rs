//! `usnm-boinc collect` for one job, or for a group of jobs in one process (`--jobs`).
//!
//! A collect's fixed cost is the ledger (listed, read and decoded in full to look up one page)
//! and the stores with their credentials. A tick collects up to 100 jobs, and a process per job
//! paid that cost every time. One process for the group pays it once: the jobs share the stores
//! and a [`CollectLedger`], and each is otherwise collected as it is alone, in its own dispatch
//! root, with its own status.
use crate::{CollectLedger, CollectTiming, TerminalRecorded, TERMINAL_RECORDED_EXIT};
use anyhow::{ensure, Context};
use futures::StreamExt;
use serde::Deserialize;
use std::path::{Path, PathBuf};
use usnm_store::ObjectStore;

/// One job to collect: what `usnm-boinc collect` takes for a single job, and one line of a
/// `--jobs` file.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GroupJob {
    pub job: String,
    /// The job's dispatch root. Each job of a group has its own: a root is locked while its job
    /// is imported, so two jobs at once in one root would refuse each other.
    pub root: PathBuf,
    pub spool: PathBuf,
    /// trust.json from `gold trust`; none collects without the trust check, as a terminal
    /// failure is.
    #[serde(default)]
    pub trust: Option<PathBuf>,
    #[serde(default)]
    pub host_id: Option<u64>,
    #[serde(default)]
    pub host_os_name: Option<String>,
    #[serde(default)]
    pub host_p_vendor: Option<String>,
    /// Where a group's process writes this job's status ([`status`]). Not used for one job,
    /// whose status is the command's.
    #[serde(default)]
    pub status: Option<PathBuf>,
}

/// The status `usnm-boinc collect` ends with for one job's result: 0, [`TERMINAL_RECORDED_EXIT`]
/// for a recorded terminal failure (#2518), 1 for any other error.
pub fn status(result: &anyhow::Result<()>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(error) if error.downcast_ref::<TerminalRecorded>().is_some() => TERMINAL_RECORDED_EXIT,
        Err(_) => 1,
    }
}

/// A `--jobs` file: one JSON object per line ([`GroupJob`]), each with a `status` path. A
/// relative path is taken from the file's own directory. A job is named once, with a status
/// file of its own: named twice, its second collect would start from a journal read before
/// the first, and one status would overwrite the other.
pub fn read_jobs(path: &Path) -> anyhow::Result<Vec<GroupJob>> {
    let base = path.parent().unwrap_or(Path::new(""));
    let text =
        std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
    let mut jobs = Vec::new();
    for (n, line) in text.lines().enumerate() {
        if line.trim().is_empty() {
            continue;
        }
        let mut job: GroupJob = serde_json::from_str(line)
            .with_context(|| format!("{} line {}", path.display(), n + 1))?;
        ensure!(
            job.status.is_some(),
            "{} line {}: a group's job names its status file",
            path.display(),
            n + 1
        );
        ensure!(
            job.host_os_name.is_some() == job.host_p_vendor.is_some(),
            "{} line {}: host_os_name and host_p_vendor go together",
            path.display(),
            n + 1
        );
        job.root = base.join(&job.root);
        job.spool = base.join(&job.spool);
        job.trust = job.trust.map(|p| base.join(p));
        job.status = job.status.map(|p| base.join(p));
        jobs.push(job);
    }
    ensure!(!jobs.is_empty(), "{} names no job", path.display());
    let mut ids = std::collections::HashSet::new();
    let mut statuses = std::collections::HashSet::new();
    for job in &jobs {
        ensure!(
            ids.insert(&job.job),
            "{} names job {} more than once",
            path.display(),
            job.job
        );
        ensure!(
            statuses.insert(&job.status),
            "{} gives job {} another job's status file",
            path.display(),
            job.job
        );
    }
    Ok(jobs)
}

/// Collects one job and logs where the time went (`boinc_collect_timing`), so the ledger's and
/// the puts' share of a collect can be read from the hand-off job's log.
pub async fn collect_job(
    job: &GroupJob,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
    ledgers: &CollectLedger,
) -> anyhow::Result<()> {
    let started = std::time::Instant::now();
    let mut timing = CollectTiming::default();
    let result = collect_timed(job, curated, out, ledgers, &mut timing).await;
    eprintln!(
        "boinc_collect_timing job={} status={} ledger_secs={:.3} put_secs={:.3} total_secs={:.3}",
        job.job,
        status(&result),
        timing.ledger.as_secs_f64(),
        timing.put.as_secs_f64(),
        started.elapsed().as_secs_f64()
    );
    result
}

async fn collect_timed(
    job: &GroupJob,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
    ledgers: &CollectLedger,
    timing: &mut CollectTiming,
) -> anyhow::Result<()> {
    let GroupJob {
        job: id,
        root,
        spool,
        trust,
        host_id,
        ..
    } = job;
    let family = match (&job.host_os_name, &job.host_p_vendor) {
        (Some(os), Some(vendor)) => {
            let family = crate::host_trust::family(os, vendor);
            if family.is_none() {
                eprintln!(
                    "host platform family not known from os_name {os:?}, p_vendor {vendor:?}"
                );
            }
            family
        }
        _ => None,
    };
    crate::set_origin(root, id, *host_id, family)?;
    if let Some(trust) = trust {
        let t = crate::trust::Trust::load(trust)?;
        if let crate::trust::Collected::Held(reason) = crate::trust::collect_with(
            root,
            spool,
            id,
            (&t, *host_id),
            curated,
            out,
            ledgers,
            timing,
        )
        .await?
        {
            eprintln!("kept, not published: {reason}");
        }
    } else {
        crate::collect_with(root, spool, id, curated, out, ledgers, timing).await?;
    }
    Ok(())
}

/// Removes the status files an earlier run of the same group left, before any job starts: a
/// reader takes a status file as its job's end, so an old 0 or 10 would pass for this run's if
/// the process died before the job did. A file that can't be removed stops the group.
fn clear_statuses(jobs: &[GroupJob]) -> anyhow::Result<()> {
    for path in jobs.iter().filter_map(|job| job.status.as_deref()) {
        match std::fs::remove_file(path) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => {
                return Err(error)
                    .with_context(|| format!("removing the old status {}", path.display()))
            }
        }
    }
    Ok(())
}

/// Writes a job's status to its file and returns the status the job ends with: the one given,
/// or 1 when the file could not be written. Its reader would find no file and take the job as
/// failed, so the process must not count it as done.
fn record_status(job: &str, path: &Path, status: i32) -> i32 {
    match crate::atomic(path, status.to_string().as_bytes()) {
        Ok(()) => status,
        Err(error) => {
            eprintln!(
                "collect {job}: status {status} not written to {}: {error:#}",
                path.display()
            );
            1
        }
    }
}

/// Collects a group's jobs, up to `parallel` at once, with one ledger for all of them. A job
/// that fails doesn't stop the rest: each job's status is written to its `status` file as the
/// job ends, and returned in the jobs' order. A job whose status file can't be written has
/// none, which its reader takes as a failure, and its status here is 1. Status files from an
/// earlier run are removed first ([`clear_statuses`]); the error is one that stopped the group
/// before any job started.
pub async fn collect_group(
    jobs: &[GroupJob],
    parallel: usize,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
) -> anyhow::Result<Vec<i32>> {
    clear_statuses(jobs)?;
    let ledgers = CollectLedger::default();
    let ledgers = &ledgers;
    let mut done: Vec<(usize, i32)> = futures::stream::iter(jobs.iter().enumerate())
        .map(|(n, job)| async move {
            let result = collect_job(job, curated, out, ledgers).await;
            let mut status = status(&result);
            if let Err(error) = &result {
                eprintln!("collect {}: Error: {error:?}", job.job);
            }
            if let Some(path) = &job.status {
                status = record_status(&job.job, path, status);
            }
            (n, status)
        })
        .buffer_unordered(parallel.max(1))
        .collect()
        .await;
    done.sort_unstable();
    Ok(done.into_iter().map(|(_, status)| status).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn job(id: &str, status: &Path) -> GroupJob {
        GroupJob {
            job: id.into(),
            root: "root".into(),
            spool: "spool".into(),
            trust: None,
            host_id: None,
            host_os_name: None,
            host_p_vendor: None,
            status: Some(status.into()),
        }
    }

    /// A status that can't be written is the job's failure, not a job done with no file.
    #[test]
    fn a_status_that_cannot_be_written_is_a_failed_job() {
        let tmp = tempfile::tempdir().unwrap();
        let written = tmp.path().join("a/collect.status");
        assert_eq!(record_status("a", &written, 0), 0);
        assert_eq!(std::fs::read_to_string(&written).unwrap(), "0");
        assert_eq!(record_status("a", &written, 10), 10);
        assert_eq!(std::fs::read_to_string(&written).unwrap(), "10");
        // Its directory is a file: nothing can be written there.
        std::fs::write(tmp.path().join("b"), "").unwrap();
        let unwritable = tmp.path().join("b/collect.status");
        for status in [0, 10, 1] {
            assert_eq!(record_status("b", &unwritable, status), 1);
        }
        assert!(!unwritable.exists());
    }

    #[test]
    fn old_statuses_are_removed_and_one_that_cannot_be_stops_the_group() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = (tmp.path().join("a.status"), tmp.path().join("b.status"));
        std::fs::write(&a, "0").unwrap();
        clear_statuses(&[job("a", &a), job("b", &b)]).unwrap();
        assert!(!a.exists() && !b.exists());
        // A directory in a status file's place can't be removed as a file.
        std::fs::create_dir(&b).unwrap();
        let error = clear_statuses(&[job("b", &b)]).unwrap_err();
        assert!(format!("{error:#}").contains("removing the old status"));
    }

    #[test]
    fn a_jobs_file_names_each_job_and_each_status_once() {
        let tmp = tempfile::tempdir().unwrap();
        let file = tmp.path().join("jobs.jsonl");
        let line = |job: &str, n: u8| {
            format!(
                r#"{{"job":"{job}","root":"{n}/dispatch","spool":"{n}/spool","status":"{n}/collect.status"}}"#
            )
        };
        std::fs::write(&file, [line("a", 0), line("b", 1)].join("\n")).unwrap();
        assert_eq!(read_jobs(&file).unwrap().len(), 2);
        std::fs::write(&file, [line("a", 0), line("b", 1), line("a", 2)].join("\n")).unwrap();
        let error = read_jobs(&file).unwrap_err();
        assert!(
            format!("{error:#}").contains("names job a more than once"),
            "{error:#}"
        );
        std::fs::write(&file, [line("a", 0), line("b", 0)].join("\n")).unwrap();
        let error = read_jobs(&file).unwrap_err();
        assert!(
            format!("{error:#}").contains("another job's status file"),
            "{error:#}"
        );
    }
}
