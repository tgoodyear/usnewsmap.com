//! Server side: one `usnm_ocr` workunit for several reserved pages, with the same write-ahead
//! states as a single page. Every member goes to `submitting` together, with the bundle's id
//! on its server record, before stock `create_work` runs; an uncertain submission is reconciled
//! for the whole bundle (`crate::submit::reconcile`).
use super::original;
use crate::{atomic, atomic_download, dir, load, read, save, Lock, Stage};
use anyhow::{ensure, Context};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tokio::process::Command;
use usnm_ocr_contract::boinc::{
    self,
    bundle::{Bundle, JOB_FILE, PAGES_FILE},
    Job,
};

/// Where the server keeps a bundle's inputs, beside the page journals.
pub fn bundle_dir(root: &Path, id: &str) -> anyhow::Result<PathBuf> {
    ensure!(boinc::is_sha256(id), "invalid bundle id");
    Ok(root.join("bundles").join(id))
}

/// What one call submitted.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Submitted {
    /// The bundles made: usually one, more when the pages' scans pass the bundle's byte limit.
    pub bundles: Vec<String>,
    /// Pages submitted as single-page units: those taken out of an earlier bundle, or a lone
    /// page left over. A page the server's checks refused (`crate::gate`) is in neither list.
    pub alone: Vec<String>,
}

/// Stock `create_work`'s arguments for `bundle`; `app_version` pins the worker version that
/// reads bundles (`--app_version_num`), so an older one never gets one.
pub fn create_work_args(bundle: &Bundle, app_version: u32) -> Vec<String> {
    let n = bundle.pages.len() as f64;
    let (delay_bound, priority) = crate::submit::schedule(bundle.pages[0].job.message.reason);
    // The scans, each page's saved outputs and the assembled outputs, with room to spare.
    let disk = (2u64 << 30) + 2 * bundle.bytes();
    let mut args: Vec<String> = [
        "--appname",
        "usnm_ocr",
        "--wu_name",
        &bundle.workunit(),
        "--wu_template",
        "templates/usnm_ocr_bundle_in",
        "--result_template",
        "templates/usnm_ocr_bundle_out",
        "--min_quorum",
        "1",
        "--target_nresults",
        "1",
        "--max_error_results",
        "3",
        "--max_total_results",
        "5",
        "--max_success_results",
        "3",
        "--rsc_fpops_est",
        &format!("{:e}", 1e12 * n),
        "--rsc_fpops_bound",
        &format!("{:e}", 1e14 * n),
        "--rsc_memory_bound",
        "1610612736",
        "--rsc_disk_bound",
        &disk.to_string(),
        "--delay_bound",
        delay_bound,
        "--priority",
        priority,
    ]
    .into_iter()
    .map(str::to_owned)
    .collect();
    args.extend(["--app_version_num".into(), app_version.to_string()]);
    // Template file 0 opens as `pages`, file 1 as `ocr_bundle.json`.
    args.push(super::physical(&bundle.id, PAGES_FILE));
    args.push(super::physical(&bundle.id, JOB_FILE));
    args
}

/// `pages` (id, scan bytes) in order, cut into groups whose scans total at most `limit`.
fn by_bytes(pages: Vec<(String, u64)>, limit: u64) -> Vec<Vec<String>> {
    let mut groups: Vec<Vec<String>> = vec![];
    let mut size = 0u64;
    for (id, bytes) in pages {
        match groups.last_mut() {
            Some(group) if size + bytes <= limit => {
                group.push(id);
                size += bytes;
            }
            _ => {
                groups.push(vec![id]);
                size = bytes;
            }
        }
    }
    groups
}

/// The most bundles [`submit_units`] creates at once.
pub const MAX_SUBMIT_PARALLEL: usize = 16;

/// What [`submit_units`] did.
#[derive(Debug, Default)]
pub struct Units {
    /// What was submitted of each unit, in the order given. After a failure this lists only
    /// what was created before it.
    pub units: Vec<Submitted>,
    /// The failure of the earliest unit that failed, naming it. Nothing was started after a
    /// failure was seen, but with more than one bundle created at a time another may have
    /// failed beside it: the error then lists each one's first page, and each may exist in
    /// BOINC just as the named one may.
    pub error: Option<anyhow::Error>,
}

/// How one unit's pages go: which alone, which together, and the version that reads them. A
/// page the server's checks refused is in neither.
struct Plan {
    alone: Vec<String>,
    bundles: Vec<Vec<String>>,
    lines: std::collections::BTreeSet<String>,
    app_version: u32,
}

/// Whether bundling `group` would make again a bundle that one of its pages already left.
fn rejoins(
    group: &[String],
    records: &std::collections::HashMap<String, crate::Record>,
) -> anyhow::Result<bool> {
    if group.iter().all(|id| records[id].left_bundle.is_none()) {
        return Ok(false);
    }
    let bundle = Bundle::new(group.iter().map(|id| records[id].job.clone()).collect())?;
    Ok(group
        .iter()
        .any(|id| records[id].left_bundle.as_ref() == Some(&bundle.id)))
}

/// Sorts a unit's reserved pages `ids`, for a caller that holds the root's lock, and checks
/// from the records what submitting them checks again: every page is reserved, and each
/// bundle's pages belong to one plan and make a valid bundle. It creates nothing.
fn plan(root: &Path, ids: &[String], app_version: Option<u32>) -> anyhow::Result<Plan> {
    ensure!(
        !ids.is_empty() && ids.len() <= boinc::bundle::MAX_PAGES,
        "a unit holds 1 to {} pages",
        boinc::bundle::MAX_PAGES
    );
    let settings = crate::gate::Settings::from_env()?;
    let mut alone = vec![];
    let mut together = vec![];
    let mut lines = std::collections::BTreeSet::new();
    let mut records = std::collections::HashMap::new();
    for id in ids {
        let record = load(root, id)?;
        ensure!(
            record.retry.is_none(),
            "retry jobs use pinned single-page submit"
        );
        ensure!(
            record.stage == Stage::Reserved,
            "job {id} is not reserved; uncertain submissions require reconciliation"
        );
        // Any worker can be sent a bundle, and one built before #2708 refuses the page's scan URL.
        ensure!(
            !crate::is_psu(&record.job),
            "job {id} is a Penn State page: submit it alone, with --app-version-num"
        );
        // A line job (#1621) never goes in a bundle: it goes alone, pinned like one.
        if record.job.lines.is_some() {
            lines.insert(id.clone());
        }
        // An exact-only page (#2600) fails in any bundle a worker built before #2574 reads,
        // and its single-page submit settles it without a workunit: it goes alone. So does a
        // page that failed by itself in a bundle (`unbundled`); one that only left a bundle
        // that failed as a whole (`left_bundle`) may join another.
        if record.unbundled.is_some() || record.job.lines.is_some() || record.job.exact_only()? {
            alone.push(id.clone());
        } else {
            together.push((id.clone(), record.job.scan.bytes));
        }
        records.insert(id.clone(), record);
    }
    // Split by the bundle's byte limit as well as its page count, in order; a page left on
    // its own goes alone.
    let mut bundles = vec![];
    // With the pairing gate on, a bundle holds the pages of one exporter build, so a build that
    // is refused holds back no other's.
    let mut builds: BTreeMap<Option<&str>, Vec<_>> = BTreeMap::new();
    for page in together {
        let build = (settings.pairings == crate::gate::Mode::On)
            .then(|| crate::gate::build_of(&records[&page.0]));
        builds.entry(build).or_default().push(page);
    }
    let limit = boinc::bundle::MAX_PAGES_BYTES as u64;
    for mut group in builds
        .into_values()
        .flat_map(|pages| by_bytes(pages, limit))
    {
        // A bundle's id comes from its pages, so the pages of a bundle that failed as a whole,
        // claimed together again, would make that same bundle: its old workunit and failed
        // spool would answer for the new attempt. The last page goes alone instead, which
        // gives the others a new id.
        // Only pages still together are checked as a bundle's; one that goes alone is checked
        // by its own submit. A refused page leaves, so the rest are looked at again.
        loop {
            while group.len() > 1 && rejoins(&group, &records)? {
                alone.extend(group.pop());
            }
            if group.len() < 2 {
                break;
            }
            let pages = group.len();
            group = passing(root, group, &records, app_version, settings)?;
            if group.len() == pages {
                break;
            }
        }
        match group.len() {
            0 | 1 => alone.extend(group),
            _ => bundles.push(group),
        }
    }
    for group in &bundles {
        let first = &records[&group[0]];
        for id in group {
            ensure!(
                records[id].bundle.is_none(),
                "job {id} is not reserved; uncertain submissions require reconciliation"
            );
            ensure!(
                records[id].plan == first.plan,
                "a bundle's pages belong to one plan"
            );
        }
        Bundle::new(group.iter().map(|id| records[id].job.clone()).collect())?;
    }
    // A line job's pin is a docker_lines version, which serves only batch 1621 (#1621), and a
    // bundle's is a docker one: one --app-version-num can't serve both, so refuse before
    // creating anything.
    ensure!(
        lines.is_empty() || bundles.is_empty(),
        "line jobs and bundles take different app versions (docker_lines and docker): submit them separately"
    );
    // An unpinned bundle could go to an older worker that can't read it.
    let app_version = match bundles.is_empty() && lines.is_empty() {
        true => 0,
        false => app_version.filter(|v| *v > 0).context(
            "a bundle or a line job needs --app-version-num, the usnm_ocr version whose worker reads it",
        )?,
    };
    Ok(Plan {
        alone,
        bundles,
        lines,
        app_version,
    })
}

/// Takes the bundles whose pairing is refused out of `plan`, and those with a page that was given
/// up since the plan was made, for a caller that holds the root's lock. Their pages stay reserved.
fn drop_refused(root: &Path, plan: &mut Plan) -> anyhow::Result<()> {
    let settings = crate::gate::Settings::from_env()?;
    let mut kept = vec![];
    for group in std::mem::take(&mut plan.bundles) {
        let mut gone = vec![];
        for id in &group {
            if crate::gate::given_up(root, &load(root, id)?)? {
                gone.push(id);
            }
        }
        if !gone.is_empty() {
            eprintln!(
                "a bundle is not made, for {gone:?} were given up; its other jobs can go again"
            );
            // Every page, for the caller takes one that isn't named for submitted.
            for id in &group {
                println!("refused {id}");
            }
            continue;
        }
        if settings.pairings == crate::gate::Mode::Off {
            kept.push(group);
            continue;
        }
        let pages = group
            .iter()
            .map(|id| load(root, id))
            .collect::<anyhow::Result<Vec<_>>>()?;
        let jobs = pages.iter().map(|r| r.job.clone()).collect();
        let name = Bundle::new(jobs)?.workunit();
        if !crate::gate::refuse_bundle(root, &pages, &name, plan.app_version, settings)? {
            kept.push(group);
        }
    }
    plan.bundles = kept;
    Ok(())
}

/// The pages of a bundle `group` that the server's checks let into one.
fn passing(
    root: &Path,
    group: Vec<String>,
    records: &std::collections::HashMap<String, crate::Record>,
    app_version: Option<u32>,
    settings: crate::gate::Settings,
) -> anyhow::Result<Vec<String>> {
    let version = app_version.filter(|v| *v > 0);
    let mut passing = vec![];
    for id in group {
        if !crate::gate::refuse(root, &records[&id], version, true, settings)? {
            passing.push(id);
        }
    }
    Ok(passing)
}

/// Submit reserved pages `ids` as one unit (2 to 32 pages, one image and one queue). A page
/// marked `unbundled`, and a page left on its own, go as single-page units.
pub async fn submit(
    root: &Path,
    project: &Path,
    ids: &[String],
    app_version: Option<u32>,
) -> anyhow::Result<Submitted> {
    let mut done = submit_units(root, project, &[ids.to_vec()], app_version, 1).await?;
    match done.error {
        Some(error) => Err(error),
        None => Ok(done.units.remove(0)),
    }
}

/// [`submit`] for every unit of `units`, with up to `parallel` bundles created at a time
/// (#2387): a step's units used to be one process each, one after another, at 1.2 s or more
/// a unit. Every unit is sorted first, and a unit that can't be submitted as asked fails the
/// call before anything is created. The single-page units then go one at a time, in order,
/// and the bundles after them under one take of the root's lock. A bundle writes only its own
/// directory, its own pages' records and its own two download files, so the bundles share
/// nothing but the lock. After a failure nothing more is started; the bundles already being
/// created finish, and [`Units::error`] names the earliest failed unit and lists any other
/// bundle that failed beside it. What was not started stays reserved. An all-single-page call
/// takes no lock for bundles, and a refused take is reported in [`Units::error`] too, beside
/// the single pages already created. Every take waits up to [`crate::SUBMIT_WAIT`], as results
/// are taken in and pages requeued beside a submit.
pub async fn submit_units(
    root: &Path,
    project: &Path,
    units: &[Vec<String>],
    app_version: Option<u32>,
    parallel: usize,
) -> anyhow::Result<Units> {
    submit_units_with(
        root,
        project,
        units,
        app_version,
        parallel,
        false,
        Lock::take_for_submit,
    )
    .await
}

/// [`submit_units`], with the bundles' scans left in the kept store where they can be
/// ([`original`]).
pub async fn submit_units_from_originals(
    root: &Path,
    project: &Path,
    units: &[Vec<String>],
    app_version: Option<u32>,
    parallel: usize,
) -> anyhow::Result<Units> {
    submit_units_with(
        root,
        project,
        units,
        app_version,
        parallel,
        true,
        Lock::take_for_submit,
    )
    .await
}

/// [`submit_units`] with the take of the root's lock for the bundles given, so a test can
/// refuse it.
pub(crate) async fn submit_units_with(
    root: &Path,
    project: &Path,
    units: &[Vec<String>],
    app_version: Option<u32>,
    parallel: usize,
    from_originals: bool,
    bundles_lock: impl AsyncFn(&Path) -> anyhow::Result<Lock>,
) -> anyhow::Result<Units> {
    ensure!(
        (1..=MAX_SUBMIT_PARALLEL).contains(&parallel),
        "submit creates 1 to {MAX_SUBMIT_PARALLEL} bundles at a time"
    );
    ensure!(!units.is_empty(), "no unit to submit");
    let mut seen = std::collections::HashSet::new();
    for id in units.iter().flatten() {
        ensure!(seen.insert(id), "job {id} is listed twice");
    }
    let mut plans = {
        let _lock = Lock::take_for_submit(root).await?;
        let mut plans = Vec::with_capacity(units.len());
        for (at, ids) in units.iter().enumerate() {
            plans.push(plan(root, ids, app_version).map_err(|error| named(error, at, units))?);
        }
        // One --app-version-num serves the whole call, so the line-job rule of one unit holds
        // across them all: a line job's pin would leave another unit's bundle with no worker.
        ensure!(
            plans.iter().all(|p| p.lines.is_empty()) || plans.iter().all(|p| p.bundles.is_empty()),
            "line jobs and bundles take different app versions (docker_lines and docker): submit them in separate calls"
        );
        plans
    };
    let mut out = Units {
        units: units.iter().map(|_| Submitted::default()).collect(),
        error: None,
    };
    // A page alone names its worker image like a bundled one, so it is pinned to the same version:
    // unpinned, it would go to a newer released worker, on hosts not yet trusted with that image.
    // In a call with line jobs the version is theirs, and a worker for lines takes no pages.
    let page_pin = app_version.filter(|v| *v > 0 && plans.iter().all(|plan| plan.lines.is_empty()));
    for (at, plan) in plans.iter().enumerate() {
        for id in &plan.alone {
            let pin = match plan.lines.contains(id) {
                true => Some(plan.app_version),
                false => page_pin,
            };
            if let Err(error) =
                crate::submit::submit_pinned(root, project, id, None, None, pin).await
            {
                out.error = Some(named(error, at, units));
                return Ok(out);
            }
            if !crate::gate::is_refused(root, &load(root, id)?)? {
                out.units[at].alone.push(id.clone());
            }
        }
    }
    // Single pages are created by now. From here on a failure goes in `out.error`, never out
    // as the call's own error, or the caller would not hear of the units already created.
    let Some(first) = plans.iter().position(|p| !p.bundles.is_empty()) else {
        return Ok(out);
    };
    let _lock = match bundles_lock(root).await {
        Ok(lock) => lock,
        Err(error) => {
            let error = error.context("no bundle was started; the bundles are still reserved");
            out.error = Some(named(error, first, units));
            return Ok(out);
        }
    };
    // Checked under this take of the lock, so a pairing stopped since the plans were made is
    // refused, and before any bundle is created.
    for (at, plan) in plans.iter_mut().enumerate() {
        if let Err(error) = drop_refused(root, plan) {
            let error = error.context("no bundle was started; the bundles are still reserved");
            out.error = Some(named(error, at, units));
            return Ok(out);
        }
    }
    let gate = Arc::new(tokio::sync::Semaphore::new(parallel));
    let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let mut tasks = tokio::task::JoinSet::new();
    let mut slots: Vec<Vec<Option<String>>> = vec![];
    for (at, plan) in plans.into_iter().enumerate() {
        slots.push(plan.bundles.iter().map(|_| None).collect());
        for (nth, group) in plan.bundles.into_iter().enumerate() {
            // Taken here, not in the task, so bundles start in order and none starts after a
            // failure that has already been seen.
            let permit = gate.clone().acquire_owned().await?;
            if stop.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            let (root, project, stop) = (root.to_path_buf(), project.to_path_buf(), stop.clone());
            let app_version = plan.app_version;
            tasks.spawn(async move {
                let made =
                    submit_bundle_locked(&root, &project, &group, app_version, from_originals)
                        .await;
                if made.is_err() {
                    stop.store(true, std::sync::atomic::Ordering::SeqCst);
                }
                drop(permit);
                (at, nth, group, made)
            });
        }
    }
    let mut failed: Vec<(usize, usize, String, anyhow::Error)> = vec![];
    let mut lost = None;
    while let Some(done) = tasks.join_next().await {
        let (at, nth, group, made) = match done {
            Ok(done) => done,
            // A task that panicked or was cancelled names no bundle. Go on reading the others.
            Err(error) => {
                stop.store(true, std::sync::atomic::Ordering::SeqCst);
                lost.get_or_insert(error);
                continue;
            }
        };
        match made {
            Ok(id) => slots[at][nth] = Some(id),
            Err(error) => failed.push((at, nth, group[0].clone(), error)),
        }
    }
    for (at, made) in slots.into_iter().enumerate() {
        out.units[at].bundles.extend(made.into_iter().flatten());
    }
    out.error = failure(failed, units);
    if let Some(lost) = lost {
        let note = "a bundle's task stopped before it reported: any bundle of this call that is not listed may exist in BOINC and needs the same check";
        out.error = Some(match out.error.take() {
            Some(error) => error.context(note),
            None => anyhow::Error::from(lost).context(note),
        });
    }
    Ok(out)
}

/// The call's error from its failed bundles, each `(unit, bundle of the unit, the bundle's
/// first page, error)`: the earliest one, with the others listed.
fn failure(
    mut failed: Vec<(usize, usize, String, anyhow::Error)>,
    units: &[Vec<String>],
) -> Option<anyhow::Error> {
    failed.sort_by_key(|(at, nth, ..)| (*at, *nth));
    let mut failed = failed.into_iter();
    failed.next().map(|(at, _, first, error)| {
        // A unit split at the byte limit has several bundles, and the unit's first page may be
        // in one that was created: say which bundle failed, since that is the one to reconcile.
        let error = match units[at].first() == Some(&first) {
            true => error,
            false => error.context(format!("the bundle that failed starts with job {first}")),
        };
        // The other bundles that failed beside this one are not in `out` either, and each may
        // exist in BOINC: name them, so none is taken for a unit that was never started.
        let beside: Vec<String> = failed.map(|(_, _, first, _)| first).collect();
        let error = match beside.is_empty() {
            true => error,
            false => error.context(format!(
                "{} more bundle(s) failed beside it and need the same check, starting with job(s) {}",
                beside.len(),
                beside.join(", ")
            )),
        };
        named(error, at, units)
    })
}

/// `error` with its unit's place in the call and first page. A call of one unit keeps the
/// error as it is: there is no other unit to tell it from.
fn named(error: anyhow::Error, at: usize, units: &[Vec<String>]) -> anyhow::Error {
    if units.len() == 1 {
        return error;
    }
    let first = units[at].first().map(String::as_str).unwrap_or("no page");
    error.context(format!(
        "unit {} of {}, which starts with job {first}",
        at + 1,
        units.len()
    ))
}

/// Creates one bundle of reserved pages `ids`, for a caller that holds the root's lock. With
/// `from_originals` its scans are not written to the download tree when the web server can join
/// them from the originals ([`original`]).
pub(super) async fn submit_bundle_locked(
    root: &Path,
    project: &Path,
    ids: &[String],
    app_version: u32,
    from_originals: bool,
) -> anyhow::Result<String> {
    let project = project.canonicalize()?;
    let mut records = Vec::with_capacity(ids.len());
    let mut jobs: Vec<Job> = Vec::with_capacity(ids.len());
    let mut scans = Vec::new();
    let mut all_shared = true;
    let mut originals = Vec::with_capacity(ids.len());
    for id in ids {
        let record = load(root, id)?;
        ensure!(
            record.stage == Stage::Reserved && record.bundle.is_none(),
            "job {id} is not reserved; uncertain submissions require reconciliation"
        );
        ensure!(
            records
                .first()
                .is_none_or(|r: &crate::Record| r.plan == record.plan),
            "a bundle's pages belong to one plan"
        );
        let input = dir(root, id)?;
        let job: Job =
            serde_json::from_slice(&read(&input.join("request.json"), boinc::MAX_REQUEST)?)?;
        ensure!(job == record.job, "staged request changed");
        let scan = crate::scan_share::open(&input, &job)?;
        if scan.shared() {
            crate::scan_share::note("submit: read into a bundle".into(), job.scan.bytes);
        }
        all_shared &= scan.shared();
        // One page that can't be read in place settles it for the bundle.
        if from_originals && originals.len() == jobs.len() {
            originals.extend(scan.public_original().map(|path| original::Scan {
                path: path.to_owned(),
                bytes: job.scan.bytes,
                sha256: job.scan.sha256.clone(),
            }));
        }
        scans.extend(scan.bytes);
        jobs.push(job);
        records.push(record);
    }
    let bundle = Bundle::new(jobs)?;
    let bundle_json = serde_json::to_vec_pretty(&bundle)?;
    let held = bundle_dir(root, &bundle.id)?;
    // No step reads the held scans back; pages that share theirs are not copied for it (#2653).
    if !all_shared {
        atomic(&held.join(PAGES_FILE), &scans)?;
    }
    atomic(&held.join(JOB_FILE), &bundle_json)?;
    for record in &mut records {
        record.stage = Stage::Submitting;
        record.bundle = Some(bundle.id.clone());
        save(root, record)?;
    }
    let from_originals =
        from_originals && originals.len() == ids.len() && original::reads_md5_files(&project);
    let result = async {
        let mut stand_in = None;
        for (logical, bytes) in [(PAGES_FILE, &scans), (JOB_FILE, &bundle_json)] {
            let physical = super::physical(&bundle.id, logical);
            let output = Command::new(project.join("bin/dir_hier_path"))
                .arg(&physical)
                .current_dir(&project)
                .output()
                .await?;
            ensure!(output.status.success(), "dir_hier_path failed");
            let path = String::from_utf8(output.stdout)?;
            let path = Path::new(path.trim());
            ensure!(!path.as_os_str().is_empty(), "empty staging path");
            let path = if path.is_absolute() {
                path.to_owned()
            } else {
                project.join(path)
            };
            if from_originals && logical == PAGES_FILE {
                let scans = std::mem::take(&mut originals);
                stand_in = Some(original::publish(&project, &path, scans, bytes)?);
                crate::scan_share::note(
                    "submit: bundle joined from its originals on download".into(),
                    bytes.len() as u64,
                );
            } else {
                atomic_download(&path, bytes)?;
                if logical == PAGES_FILE {
                    original::is_whole(&path)?;
                }
            }
        }
        let status = Command::new(project.join("bin/create_work"))
            .current_dir(&project)
            .args(create_work_args(&bundle, app_version))
            .status()
            .await;
        drop(stand_in);
        ensure!(status?.success(), "create_work failed");
        Ok::<_, anyhow::Error>(())
    }
    .await;
    match result {
        Ok(()) => {
            for record in &mut records {
                record.stage = Stage::Submitted;
                record.error = None;
                save(root, record)?;
                println!("taken {}", record.job.id);
            }
            Ok(bundle.id)
        }
        Err(e) => {
            for record in &mut records {
                record.error = Some(format!(
                    "bundle submission uncertain; inspect BOINC for workunit {} before reconciling",
                    bundle.workunit()
                ));
                save(root, record)?;
            }
            Err(e.context("bundle submission uncertain; automatic resubmission disabled"))
        }
    }
}

/// The BOINC workunit job `id` runs in, for the canonical result's host lookup: its bundle's,
/// or its own (also for a job with no server journal in `root`).
pub fn workunit(root: &Path, id: &str) -> anyhow::Result<String> {
    if !dir(root, id)?.join("record.json").exists() {
        return Ok(format!("usnm_{id}"));
    }
    Ok(load(root, id)?.workunit())
}

#[cfg(all(test, unix))]
pub(crate) mod tests {
    use super::*;
    use crate::bundle::work::tests::{job, scan};
    use crate::Record;

    pub(crate) fn executable(path: &Path, body: &str) {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        usnm_test_support::write_executable(path, body).unwrap();
    }

    /// A server hand-off root with reserved pages `ns`, and a project whose stock tools log
    /// their arguments (`create_work` fails when `fail`).
    pub(crate) struct Server {
        pub _dir: tempfile::TempDir,
        pub root: PathBuf,
        pub project: PathBuf,
    }
    impl Server {
        pub(crate) fn new(ns: &[u8]) -> (Self, Vec<String>) {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().canonicalize().unwrap();
            let (root, project) = (path.join("handoff"), path.join("project"));
            std::fs::create_dir_all(project.join("download")).unwrap();
            executable(
                &project.join("bin/dir_hier_path"),
                "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
            );
            let server = Self {
                _dir: dir,
                root,
                project,
            };
            let ids = ns.iter().map(|n| server.plain(*n)).collect();
            server.tool(false);
            (server, ids)
        }
        /// Reserves page `n` as an exact-only job (#2600): an exporter between #2574 and #2601
        /// gave its id from the exact score, which workers built before #2574 read another way.
        pub(crate) fn exact(&self, n: u8) -> String {
            let mut job = job(n);
            job.message.score = Some(0.235_294_117_647_058_82);
            job.id = job.exact_identity().unwrap();
            assert!(job.exact_only().unwrap());
            let id = self.put(n, job);
            // Off the work queues, as every exact-only job the server settles is.
            let mut r = load(&self.root, &id).unwrap();
            r.ledger = Some(crate::LedgerRow::from_queued(&r.queued().unwrap()));
            save(&self.root, &r).unwrap();
            id
        }
        /// Reserves page `n` as an ordinary job.
        pub(crate) fn plain(&self, n: u8) -> String {
            self.put(n, job(n))
        }
        fn put(&self, n: u8, job: usnm_ocr_contract::boinc::Job) -> String {
            let root = &self.root;
            {
                let d = root.join("jobs").join(&job.id);
                atomic(&d.join("page"), &scan(n)).unwrap();
                atomic(&d.join("request.json"), &serde_json::to_vec(&job).unwrap()).unwrap();
                let id = job.id.clone();
                save(
                    root,
                    &Record {
                        terminal: None,
                        retry: None,
                        job,
                        plan: "test".into(),
                        stage: Stage::Reserved,
                        stamp: "test".into(),
                        error: None,
                        ledger: None,
                        bundle: None,
                        unbundled: None,
                        left_bundle: None,
                        held: None,
                        origin: None,
                        engine_failure: None,
                        result_exit_status: None,
                        reread: None,
                        exporter_build: None,
                    },
                )
                .unwrap();
                id
            }
        }
        pub(crate) fn tool(&self, fail: bool) {
            executable(
                &self.project.join("bin/create_work"),
                &format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> calls\n{}{}",
                    // Stock create_work reads --max_error_results 0 as "not given" (#1919).
                    "case \" $* \" in *\" --max_error_results 0 \"*) echo \"no max_error_results given; can't create job\" >&2; exit 1;; esac\n",
                    if fail { "exit 1\n" } else { "" }
                ),
            );
        }
        pub(crate) fn calls(&self) -> Vec<String> {
            std::fs::read_to_string(self.project.join("calls"))
                .unwrap_or_default()
                .lines()
                .map(str::to_owned)
                .collect()
        }
    }

    #[tokio::test]
    async fn one_workunit_carries_the_pages_and_each_record_names_it() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        let bundle_id = out.bundles[0].clone();
        assert_eq!(out.bundles.len(), 1);
        assert!(out.alone.is_empty());
        let calls = s.calls();
        assert_eq!(calls.len(), 1);
        assert!(calls[0].contains(&format!("--wu_name usnm_ocrb_{bundle_id}")));
        assert!(calls[0].contains("templates/usnm_ocr_bundle_in"));
        assert!(calls[0].contains("--app_version_num 106"));
        assert!(calls[0].contains("--delay_bound 259200 --priority 0"));
        let staged = std::fs::read(
            s.project
                .join("download")
                .join(format!("{bundle_id}_pages")),
        )
        .unwrap();
        assert_eq!(staged, [scan(1), scan(2), scan(3)].concat());
        let bundle: Bundle = serde_json::from_slice(
            &std::fs::read(
                s.project
                    .join("download")
                    .join(format!("{bundle_id}_ocr_bundle_json")),
            )
            .unwrap(),
        )
        .unwrap();
        bundle.validate().unwrap();
        assert_eq!(bundle.pages.len(), 3);
        for id in &ids {
            let r = load(&s.root, id).unwrap();
            assert_eq!(
                (r.stage, r.bundle.as_deref()),
                (Stage::Submitted, Some(bundle_id.as_str()))
            );
            assert_eq!(
                workunit(&s.root, id).unwrap(),
                format!("usnm_ocrb_{bundle_id}")
            );
        }
        let other = "e".repeat(64);
        assert_eq!(workunit(&s.root, &other).unwrap(), format!("usnm_{other}"));
        // A second call submits nothing: the pages are past reserved.
        assert!(submit(&s.root, &s.project, &ids, Some(106)).await.is_err());
        assert_eq!(s.calls().len(), 1);
    }

    /// Makes page `n`'s job share its scan, as a sharing pull leaves it (#2653).
    #[cfg(target_os = "linux")]
    fn share(s: &Server, id: &str, n: u8) {
        let base = s.root.parent().unwrap();
        let scans = crate::scan_share::Scans {
            staged: Some(base.join("staged")),
            kept: vec![base.join("kept")],
            share: true,
        };
        let job = load(&s.root, id).unwrap().job;
        for tree in ["staged", "kept"] {
            let paths = crate::scan_share::staged_paths(&base.join(tree), &job).unwrap();
            atomic(&paths[0], &scan(n)).unwrap();
        }
        let d = dir(&s.root, id).unwrap();
        std::fs::remove_file(d.join("page")).unwrap();
        assert!(crate::scan_share::refer(&d, &job, &scans).unwrap());
    }

    /// What volunteers and BOINC see of a submission: each download file's name, mode, size,
    /// SHA-256 and MD5, and the `create_work` calls.
    #[cfg(target_os = "linux")]
    fn published(s: &Server) -> (Vec<String>, Vec<String>) {
        use md5::Digest;
        use std::os::unix::fs::PermissionsExt;
        let mut files: Vec<_> = std::fs::read_dir(s.project.join("download"))
            .unwrap()
            .map(|entry| {
                let path = entry.unwrap().path();
                let meta = std::fs::symlink_metadata(&path).unwrap();
                assert!(meta.is_file());
                let bytes = std::fs::read(&path).unwrap();
                format!(
                    "{} {:o} {} {} {:?}",
                    path.file_name().unwrap().to_str().unwrap(),
                    meta.permissions().mode(),
                    bytes.len(),
                    boinc::sha256(&bytes),
                    md5::Md5::digest(&bytes)
                )
            })
            .collect();
        files.sort();
        (files, s.calls())
    }

    /// #2653: a released worker can't tell a unit whose pages were shared from one whose pages
    /// were copied, alone or bundled.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn sharing_the_scans_changes_nothing_a_worker_sees() {
        // All copied, all shared, and one of each.
        let mut seen = Vec::new();
        for shared in [vec![], vec![0, 1, 2], vec![1]] {
            let (s, ids) = Server::new(&[1, 2, 3]);
            for i in &shared {
                share(&s, &ids[*i], *i as u8 + 1);
            }
            let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
            for i in &shared {
                assert!(!dir(&s.root, &ids[*i]).unwrap().join("page").exists());
            }
            // The server's own copy of the bundle's scans goes only when no page was copied.
            let held = bundle_dir(&s.root, &out.bundles[0]).unwrap();
            assert_eq!(held.join(PAGES_FILE).exists(), shared.len() < 3);
            assert!(held.join(JOB_FILE).exists());
            seen.push(published(&s));
        }
        assert_eq!(seen[0].0.len(), 2);
        assert_eq!(seen[0], seen[1]);
        assert_eq!(seen[0], seen[2]);

        let mut seen = Vec::new();
        for shared in [false, true] {
            let (s, ids) = Server::new(&[1]);
            if shared {
                share(&s, &ids[0], 1);
            }
            crate::submit::submit(&s.root, &s.project, &ids[0])
                .await
                .unwrap();
            assert_eq!(load(&s.root, &ids[0]).unwrap().stage, Stage::Submitted);
            seen.push(published(&s));
        }
        assert_eq!(seen[0].0.len(), 2);
        assert_eq!(seen[0].1.len(), 1);
        assert_eq!(seen[0], seen[1]);
    }

    /// With --bundle-from-originals the bundle's scans stay where they are: create_work sees their
    /// size and MD5, the download tree keeps no copy, and the web server's answer is the file
    /// that would have been there. One page that isn't read in place, or a create_work that
    /// would read the file itself, and the file is written as before.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_bundle_of_originals_leaves_no_second_copy() {
        use std::os::unix::fs::PermissionsExt;
        let full: Vec<u8> = [1, 2].iter().flat_map(|n| scan(*n)).collect();
        for (cached, second, copied) in [
            (true, 0o644, false),
            (false, 0o644, true),
            (true, 0o640, true),
            // The web server's user may be in the file's group.
            (true, 0o604, true),
        ] {
            let (s, ids) = Server::new(&[1, 2]);
            let base = s.root.parent().unwrap().to_owned();
            for (id, n) in ids.iter().zip([1, 2]) {
                let job = load(&s.root, id).unwrap().job;
                let paths = crate::scan_share::staged_paths(&base.join("kept"), &job).unwrap();
                atomic(&paths[0], &scan(n)).unwrap();
                // Whatever the umask of the test is.
                for dir in paths[0]
                    .ancestors()
                    .skip(1)
                    .take_while(|d| d.starts_with(&base))
                {
                    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o755)).unwrap();
                }
                let mode = if n == 1 { 0o644 } else { second };
                std::fs::set_permissions(&paths[0], std::fs::Permissions::from_mode(mode)).unwrap();
                let scans = crate::scan_share::Scans {
                    staged: None,
                    kept: vec![base.join("kept")],
                    share: true,
                };
                let d = dir(&s.root, id).unwrap();
                std::fs::remove_file(d.join("page")).unwrap();
                assert!(crate::scan_share::refer(&d, &job, &scans).unwrap());
            }
            let config = format!("<cache_md5_info>{}</cache_md5_info>", u8::from(cached));
            std::fs::write(s.project.join("config.xml"), config).unwrap();
            executable(
                &s.project.join("bin/create_work"),
                "#!/bin/sh\nwc -c download/*_pages >seen\ncat download/*_pages.md5 >>seen\n:\n",
            );
            let units = [ids.clone()];
            let done = submit_units_from_originals(&s.root, &s.project, &units, Some(106), 1)
                .await
                .unwrap();
            assert!(done.error.is_none(), "{:?}", done.error);
            let name = super::super::physical(&done.units[0].bundles[0], PAGES_FILE);
            let file = s.project.join("download").join(&name);
            let seen = std::fs::read_to_string(s.project.join("seen")).unwrap();
            assert_eq!(file.exists(), copied);
            if copied {
                assert_eq!(std::fs::read(&file).unwrap(), full);
                assert!(!s.project.join(original::RECIPES).exists());
                continue;
            }
            let md5: String = <md5::Md5 as md5::Digest>::digest(&full)
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            assert!(seen.starts_with("0 ") && seen.ends_with(&format!("{md5} {}\n", full.len())));
            assert_eq!(
                std::fs::read_dir(s.project.join("download"))
                    .unwrap()
                    .count(),
                1,
                "only the manifest is left"
            );
            let mut out = Vec::new();
            let request = original::Request {
                method: "GET",
                path: &format!("/{name}"),
                range: None,
            };
            original::serve(&s.project, &request, &mut out).unwrap();
            assert!(out.ends_with(&full) && out.starts_with(b"Status: 200 "));
        }
    }

    /// A shared scan with no copy left stops the page before BOINC hears of it.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_lost_shared_scan_leaves_its_page_reserved() {
        let (s, ids) = Server::new(&[1, 2]);
        share(&s, &ids[0], 1);
        std::fs::remove_dir_all(s.root.parent().unwrap().join("staged")).unwrap();
        assert!(submit(&s.root, &s.project, &ids, Some(106)).await.is_err());
        assert!(s.calls().is_empty());
        for id in &ids {
            assert_eq!(load(&s.root, id).unwrap().stage, Stage::Reserved);
        }
    }

    /// Server page `n` made a line job (#1621), journaled under its new id; returns the id.
    fn as_line_job(s: &Server, old: &str, n: u8) -> String {
        let mut record = load(&s.root, old).unwrap();
        let mut job = record.job.clone();
        job.v = boinc::LINES_VERSION;
        job.engine.profile = "chr_phoenix".into();
        job.engine.psm = boinc::LINE_PSM;
        job.lines = Some(boinc::LineRead {
            language: "chr".into(),
            psm: boinc::LINE_PSM,
            lines: vec![boinc::LineBox {
                id: "b0l0".into(),
                rect: [1, 1, 50, 20],
            }],
        });
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        let d = s.root.join("jobs").join(&job.id);
        atomic(&d.join("page"), &scan(n)).unwrap();
        atomic(&d.join("request.json"), &serde_json::to_vec(&job).unwrap()).unwrap();
        record.job = job;
        save(&s.root, &record).unwrap();
        record.job.id
    }

    #[tokio::test]
    async fn line_jobs_go_alone_and_pinned() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let line = as_line_job(&s, &ids[0], 1);
        let ids = vec![line.clone(), ids[1].clone(), ids[2].clone()];
        // Unpinned, a line job could reach a worker that predates line jobs.
        assert!(submit(&s.root, &s.project, &ids[..1], None).await.is_err());
        assert!(crate::submit::submit(&s.root, &s.project, &line)
            .await
            .is_err());
        // One pin can't serve a line job (docker_lines, batch 1621) and a bundle (docker,
        // batch 0), so a mixed call submits nothing.
        let mixed = submit(&s.root, &s.project, &ids, Some(108)).await;
        assert!(mixed
            .unwrap_err()
            .to_string()
            .contains("submit them separately"));
        assert!(s.calls().is_empty());
        let out = submit(&s.root, &s.project, &ids[..1], Some(108))
            .await
            .unwrap();
        assert_eq!(out.alone, vec![line.clone()]);
        let out = submit(&s.root, &s.project, &ids[1..], Some(106))
            .await
            .unwrap();
        assert_eq!(out.bundles.len(), 1);
        let calls = s.calls();
        assert!(calls[0].contains(&format!("--wu_name usnm_{line}")));
        assert!(calls[0].contains("templates/usnm_ocr_in"));
        assert!(calls[0].contains("--app_version_num 108"));
        // Only the docker_lines class (batch 1621) can serve the pin; bundles stay in batch 0.
        assert!(calls[0].contains(&format!("--batch {}", crate::submit::LINE_BATCH)));
        assert!(!calls[0].contains("--target_host"));
        assert!(calls[1].contains("--app_version_num 106"));
        assert!(!calls[1].contains("--batch"));
        let staged: Job = serde_json::from_slice(
            &std::fs::read(
                s.project
                    .join("download")
                    .join(format!("{line}_request_json")),
            )
            .unwrap(),
        )
        .unwrap();
        assert!(staged.lines.is_some());
    }

    #[test]
    fn only_the_refused_pages_leave_a_bundle() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let mut records: std::collections::HashMap<_, _> = ids
            .iter()
            .map(|id| (id.clone(), load(&s.root, id).unwrap()))
            .collect();
        records.get_mut(&ids[1]).unwrap().job.engine.column_cut = true;
        let mut settings = crate::gate::Settings::OFF;
        let all = passing(&s.root, ids.clone(), &records, Some(106), settings).unwrap();
        assert_eq!(all, ids);
        settings.untested = crate::gate::Mode::On;
        let kept = passing(&s.root, ids.clone(), &records, Some(106), settings).unwrap();
        assert_eq!(kept, [ids[0].clone(), ids[2].clone()]);
        let refused = crate::gate::refused(&s.root).unwrap();
        assert_eq!(refused.len(), 1);
        assert_eq!(refused[0].kind, "bundle-column-cut");
    }

    #[tokio::test]
    async fn only_a_line_job_can_be_targeted_and_only_with_assignment() {
        let (s, ids) = Server::new(&[1, 2]);
        let line = as_line_job(&s, &ids[0], 1);
        let place = |id: String, host| {
            let (root, project) = (s.root.clone(), s.project.clone());
            async move {
                crate::submit::submit_placed(&root, &project, &id, None, None, Some(108), host)
                    .await
            }
        };
        std::fs::write(s.project.join("config.xml"), "<boinc><config/></boinc>").unwrap();
        assert!(place(line.clone(), Some(2)).await.is_err());
        std::fs::write(
            s.project.join("config.xml"),
            "<boinc><config><enable_assignment>1</enable_assignment></config></boinc>",
        )
        .unwrap();
        assert!(place(line.clone(), Some(0)).await.is_err());
        assert!(place(ids[1].clone(), Some(2)).await.is_err());
        assert!(s.calls().is_empty());
        place(line.clone(), Some(2)).await.unwrap();
        let calls = s.calls();
        assert_eq!(calls.len(), 1);
        assert!(calls[0].contains("--app_version_num 108"));
        assert!(calls[0].contains("--batch 1621"));
        assert!(calls[0].contains("--target_host 2"));
    }

    #[tokio::test]
    async fn requeued_and_lone_pages_go_alone() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let mut r = load(&s.root, &ids[0]).unwrap();
        r.unbundled = Some("b".repeat(64));
        save(&s.root, &r).unwrap();
        // Without a pinned version nothing is bundled, and nothing is submitted.
        assert!(submit(&s.root, &s.project, &ids[1..], None).await.is_err());
        assert!(s.calls().is_empty());
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        assert_eq!(out.alone, vec![ids[0].clone()]);
        assert_eq!(out.bundles.len(), 1);
        let calls = s.calls();
        assert_eq!(calls.len(), 2);
        assert!(calls[0].contains(&format!("--wu_name usnm_{}", ids[0])));
        assert!(calls[0].contains("--app_version_num 106"));
        assert!(!calls[0].contains("--batch"));
        assert!(calls[1].contains("--app_version_num 106"));
        // One page alone is a single-page unit.
        let (s, ids) = Server::new(&[4]);
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        assert_eq!((out.bundles, out.alone), (vec![], ids.clone()));
        assert!(s.calls()[0].contains("templates/usnm_ocr_in"));
    }

    #[tokio::test]
    async fn an_uncertain_bundle_is_reconciled_as_a_whole() {
        let (s, ids) = Server::new(&[1, 2]);
        s.tool(true);
        assert!(submit(&s.root, &s.project, &ids, Some(106)).await.is_err());
        for id in &ids {
            let r = load(&s.root, id).unwrap();
            assert_eq!(r.stage, Stage::Submitting);
            assert!(r.error.unwrap().contains("usnm_ocrb_"));
        }
        // Absent on the server: every member is reserved again, out of the bundle.
        crate::submit::reconcile(&s.root, &ids[0], false).unwrap();
        for id in &ids {
            let r = load(&s.root, id).unwrap();
            assert_eq!((r.stage, r.bundle), (Stage::Reserved, None));
        }
        s.tool(false);
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        // Present: every member is submitted.
        let (s2, ids2) = Server::new(&[3, 4]);
        s2.tool(true);
        assert!(submit(&s2.root, &s2.project, &ids2, Some(106))
            .await
            .is_err());
        // Interrupted half way through marking them submitted: present finishes the rest.
        let mut first = load(&s2.root, &ids2[0]).unwrap();
        first.stage = Stage::Submitted;
        save(&s2.root, &first).unwrap();
        crate::submit::reconcile(&s2.root, &ids2[1], true).unwrap();
        for id in &ids2 {
            assert_eq!(load(&s2.root, id).unwrap().stage, Stage::Submitted);
        }
        // Once all are submitted there is nothing left to reconcile.
        assert!(crate::submit::reconcile(&s2.root, &ids2[0], true).is_err());
        assert_eq!(out.bundles.len(), 1);
    }

    #[tokio::test]
    async fn scans_over_the_byte_limit_are_split_into_more_bundles() {
        let pages = |sizes: &[u64]| -> Vec<(String, u64)> {
            sizes
                .iter()
                .enumerate()
                .map(|(i, b)| (i.to_string(), *b))
                .collect()
        };
        let lens = |g: Vec<Vec<String>>| g.iter().map(Vec::len).collect::<Vec<_>>();
        // Ten 64 MiB scans are two bundles under 512 MiB, not one of 640 MiB.
        assert_eq!(
            lens(by_bytes(pages(&[64 << 20; 10]), 512 << 20)),
            vec![8, 2]
        );
        assert_eq!(lens(by_bytes(pages(&[5, 5, 1, 9, 2]), 10)), vec![2, 2, 1]);
        // In submit, a group of one goes alone and the rest are bundled.
        let (s, ids) = Server::new(&[1, 2, 3]);
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        assert_eq!((out.bundles.len(), out.alone.len()), (1, 0));
    }

    /// Pages alone and bundles both wait while another process changes the state directory.
    #[tokio::test]
    async fn a_submit_waits_for_the_state_directory() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let units = vec![ids[0..1].to_vec(), ids[1..3].to_vec()];
        let owner = Lock::take(&s.root).unwrap();
        let other = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(300));
            drop(owner);
        });
        let done = submit_units(&s.root, &s.project, &units, Some(106), 2)
            .await
            .unwrap();
        other.join().unwrap();
        assert!(done.error.is_none());
        assert_eq!(done.units[0].alone.len(), 1);
        assert_eq!(done.units[1].bundles.len(), 1);
    }

    /// Two submits of one task: the one that waits gives the thread back, so the holder ends.
    #[tokio::test]
    async fn submits_of_one_task_wait_for_each_other() {
        let (s, ids) = Server::new(&[1, 2, 3, 4]);
        let (first, second) = (vec![ids[0..2].to_vec()], vec![ids[2..4].to_vec()]);
        let (a, b) = tokio::join!(
            submit_units(&s.root, &s.project, &first, Some(106), 1),
            submit_units(&s.root, &s.project, &second, Some(106), 1),
        );
        for done in [a.unwrap(), b.unwrap()] {
            assert!(done.error.is_none());
            assert_eq!(done.units[0].bundles.len(), 1);
        }
    }

    /// A step's units in one call (#2387): each is its own workunit, listed in the order given.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn a_steps_units_are_created_together_and_listed_in_order() {
        let (s, ids) = Server::new(&[1, 2, 3, 4, 5, 6, 7]);
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec(), ids[4..7].to_vec()];
        // Nothing is created for a call that can't be run as asked.
        for parallel in [0, MAX_SUBMIT_PARALLEL + 1] {
            let refused = submit_units(&s.root, &s.project, &units, Some(106), parallel).await;
            assert!(refused.unwrap_err().to_string().contains("at a time"));
        }
        assert!(submit_units(&s.root, &s.project, &[], Some(106), 2)
            .await
            .is_err());
        let twice = vec![ids[0..2].to_vec(), ids[1..3].to_vec()];
        let refused = submit_units(&s.root, &s.project, &twice, Some(106), 2).await;
        assert!(refused.unwrap_err().to_string().contains("listed twice"));
        // A unit that needs a version and has none fails the call before the units ahead of it
        // are created, and the error names it.
        let refused = submit_units(&s.root, &s.project, &units, None, 2).await;
        assert!(format!("{:#}", refused.unwrap_err()).contains("unit 1 of 3"));
        assert!(s.calls().is_empty());

        let done = submit_units(&s.root, &s.project, &units, Some(106), 3)
            .await
            .unwrap();
        assert!(done.error.is_none());
        assert_eq!(s.calls().len(), 3);
        for (unit, made) in units.iter().zip(&done.units) {
            assert_eq!((made.bundles.len(), made.alone.len()), (1, 0));
            for id in unit {
                let r = load(&s.root, id).unwrap();
                assert_eq!(
                    (r.stage, r.bundle.as_deref()),
                    (Stage::Submitted, Some(made.bundles[0].as_str()))
                );
            }
            let staged = std::fs::read(
                s.project
                    .join("download")
                    .join(format!("{}_pages", made.bundles[0])),
            )
            .unwrap();
            let pages: usize = unit
                .iter()
                .map(|id| load(&s.root, id).unwrap().job.scan.bytes as usize)
                .sum();
            assert_eq!(staged.len(), pages);
        }
        // The root's lock is free again.
        Lock::take(&s.root).unwrap();
    }

    /// A lone page of one unit goes first, as a single-page unit; the bundles follow.
    #[tokio::test]
    async fn a_lone_page_of_a_step_goes_before_its_bundles() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let units = vec![ids[0..2].to_vec(), ids[2..3].to_vec()];
        let done = submit_units(&s.root, &s.project, &units, Some(106), 2)
            .await
            .unwrap();
        assert!(done.error.is_none());
        assert_eq!(done.units[0].bundles.len(), 1);
        assert!(done.units[0].alone.is_empty());
        assert!(done.units[1].bundles.is_empty());
        assert_eq!(done.units[1].alone, vec![ids[2].clone()]);
        let calls = s.calls();
        assert_eq!(calls.len(), 2);
        assert!(calls[0].contains(&format!("--wu_name usnm_{}", ids[2])));
        assert!(calls[1].contains("--wu_name usnm_ocrb_"));
    }

    /// After a failed bundle nothing more is started, and the error names the unit.
    #[tokio::test]
    async fn a_failed_unit_stops_the_units_after_it() {
        let (s, ids) = Server::new(&[1, 2, 3, 4, 5, 6]);
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec(), ids[4..6].to_vec()];
        s.tool(true);
        let done = submit_units(&s.root, &s.project, &units, Some(106), 1)
            .await
            .unwrap();
        let error = format!("{:#}", done.error.unwrap());
        assert!(error.contains("unit 1 of 3"), "{error}");
        assert!(error.contains(&ids[0]), "{error}");
        assert!(error.contains("automatic resubmission disabled"), "{error}");
        assert_eq!(s.calls().len(), 1);
        assert!(done.units.iter().all(|u| u.bundles.is_empty()));
        for id in &ids[0..2] {
            let r = load(&s.root, id).unwrap();
            assert_eq!(r.stage, Stage::Submitting);
            assert!(r.error.is_some());
        }
        for id in &ids[2..] {
            let r = load(&s.root, id).unwrap();
            assert_eq!((r.stage, r.bundle), (Stage::Reserved, None));
        }
        // Side by side, the first unit still starts first, so it is the one named.
        let (s, ids) = Server::new(&[1, 2, 3, 4, 5, 6]);
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec(), ids[4..6].to_vec()];
        s.tool(true);
        let done = submit_units(&s.root, &s.project, &units, Some(106), 3)
            .await
            .unwrap();
        let error = format!("{:#}", done.error.unwrap());
        assert!(error.contains("unit 1 of 3"), "{error}");
        let calls = s.calls().len();
        assert!((1..=3).contains(&calls));
        // The named unit and every bundle that failed beside it are given by their first page,
        // and no other page was touched.
        for unit in &units {
            let stage = load(&s.root, &unit[0]).unwrap().stage;
            let tried = stage == Stage::Submitting;
            assert_eq!(stage == Stage::Reserved, !tried);
            assert_eq!(tried, error.contains(&unit[0]), "{error}");
        }
        assert_eq!(error.contains("failed beside it"), calls > 1, "{error}");
        Lock::take(&s.root).unwrap();
    }

    /// The lock for the bundles is taken after the single pages are created: a refusal there
    /// still reports them, and a call with no bundle never asks for it.
    #[tokio::test]
    async fn a_refused_lock_for_the_bundles_keeps_the_single_pages_reported() {
        async fn refused(_: &Path) -> anyhow::Result<Lock> {
            anyhow::bail!("another BOINC bridge process owns this state directory")
        }
        let (s, ids) = Server::new(&[1, 2, 3, 4]);
        let units = vec![ids[0..1].to_vec(), ids[1..3].to_vec(), ids[3..4].to_vec()];
        let done = submit_units_with(&s.root, &s.project, &units, Some(106), 2, false, refused)
            .await
            .unwrap();
        assert_eq!(done.units[0].alone, vec![ids[0].clone()]);
        assert_eq!(done.units[2].alone, vec![ids[3].clone()]);
        let error = format!("{:#}", done.error.unwrap());
        assert!(error.contains("unit 2 of 3"), "{error}");
        assert!(error.contains(&ids[1]), "{error}");
        assert!(error.contains("no bundle was started"), "{error}");
        assert!(error.contains("owns this state directory"), "{error}");
        assert_eq!(s.calls().len(), 2);
        for id in &ids[1..3] {
            let r = load(&s.root, id).unwrap();
            assert_eq!((r.stage, r.bundle), (Stage::Reserved, None));
        }
        // Single pages only: nothing asks for the lock, so its refusal is never met.
        let (s, ids) = Server::new(&[1, 2]);
        let units = vec![ids[0..1].to_vec(), ids[1..2].to_vec()];
        let done = submit_units_with(&s.root, &s.project, &units, None, 1, false, refused)
            .await
            .unwrap();
        assert!(done.error.is_none());
        assert_eq!(done.units.iter().map(|u| u.alone.len()).sum::<usize>(), 2);
    }

    #[tokio::test]
    async fn a_page_given_up_after_the_plan_makes_no_bundle() {
        async fn given_up_first(root: &Path) -> anyhow::Result<Lock> {
            let job = std::fs::read_dir(root.join("jobs"))?.next().unwrap()?;
            let job = job.file_name().into_string().unwrap();
            let refused = crate::gate::Refused {
                job: job.clone(),
                plan: "plan".into(),
                stamp: Some(load(root, &job)?.stamp),
                exporter_build: String::new(),
                app_version_num: Some(999),
                kind: "worker".into(),
                reason: "worker 999 is unknown".into(),
                lasting: true,
                given_up: true,
                at: String::new(),
            };
            let dir = root.join("gate/refused");
            std::fs::create_dir_all(&dir)?;
            std::fs::write(
                dir.join(format!("{job}.json")),
                serde_json::to_vec(&refused)?,
            )?;
            Lock::take(root)
        }
        let (s, ids) = Server::new(&[1, 2]);
        let unit = std::slice::from_ref(&ids);
        let done = submit_units_with(
            &s.root,
            &s.project,
            unit,
            Some(106),
            1,
            false,
            given_up_first,
        )
        .await
        .unwrap();
        assert!(done.error.is_none() && done.units[0].bundles.is_empty());
        assert!(s.calls().is_empty());
        for id in &ids {
            let r = load(&s.root, id).unwrap();
            assert_eq!((r.stage, r.bundle), (Stage::Reserved, None));
        }
    }

    /// A unit split at the byte limit: the error gives the first page of the bundle that
    /// failed, not only the unit's, which may be in a bundle that was created.
    #[test]
    fn a_failed_bundle_of_a_split_unit_is_named_by_its_own_first_page() {
        let units = vec![
            vec!["a1".to_string(), "a2".into(), "a3".into(), "a4".into()],
            vec!["b1".to_string(), "b2".into()],
        ];
        let failed = |at, nth, first: &str| (at, nth, first.to_string(), anyhow::anyhow!("boom"));
        // The unit's second bundle failed; its first was created.
        let error = format!("{:#}", failure(vec![failed(0, 1, "a3")], &units).unwrap());
        assert!(
            error.contains("unit 1 of 2, which starts with job a1"),
            "{error}"
        );
        assert!(
            error.contains("the bundle that failed starts with job a3"),
            "{error}"
        );
        // The unit's first bundle: its first page is the unit's, so nothing is added.
        let error = format!("{:#}", failure(vec![failed(1, 0, "b1")], &units).unwrap());
        assert!(error.contains("which starts with job b1"), "{error}");
        assert!(!error.contains("the bundle that failed"), "{error}");
        // A call of one unit keeps the bundle's page too, and the earliest failure leads.
        let one = &units[..1];
        let error = format!(
            "{:#}",
            failure(vec![failed(0, 2, "a4"), failed(0, 1, "a3")], one).unwrap()
        );
        assert!(
            error.contains("the bundle that failed starts with job a3"),
            "{error}"
        );
        assert!(
            error.contains("1 more bundle(s) failed beside it"),
            "{error}"
        );
        assert!(error.contains("job(s) a4"), "{error}");
        assert!(failure(vec![], &units).is_none());
    }

    /// What submitting a unit would refuse is refused for the whole call first (#2401): a
    /// later unit's fault never leaves the units ahead of it created.
    #[tokio::test]
    async fn a_later_units_fault_is_found_before_anything_is_created() {
        // A page that is past reserved.
        let (s, ids) = Server::new(&[1, 2, 3, 4]);
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec()];
        let mut record = load(&s.root, &ids[3]).unwrap();
        record.stage = Stage::Submitting;
        save(&s.root, &record).unwrap();
        let refused = submit_units(&s.root, &s.project, &units, Some(106), 1).await;
        let error = format!("{:#}", refused.unwrap_err());
        assert!(error.contains("unit 2 of 2"), "{error}");
        assert!(error.contains("is not reserved"), "{error}");
        assert!(s.calls().is_empty());
        // Pages of two plans in one bundle.
        let (s, ids) = Server::new(&[1, 2, 3, 4]);
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec()];
        let mut record = load(&s.root, &ids[3]).unwrap();
        record.plan = "another-plan".into();
        save(&s.root, &record).unwrap();
        let refused = submit_units(&s.root, &s.project, &units, Some(106), 1).await;
        let error = format!("{:#}", refused.unwrap_err());
        assert!(error.contains("belong to one plan"), "{error}");
        assert!(s.calls().is_empty());
        // Pages that can't share a bundle, here for their deadlines.
        let (s, mut ids) = Server::new(&[1, 2, 3]);
        let mut other = job(4);
        other.engine.timeout_secs -= 1;
        other.id = other.identity().unwrap();
        ids.push(s.put(4, other));
        let units = vec![ids[0..2].to_vec(), ids[2..4].to_vec()];
        let refused = submit_units(&s.root, &s.project, &units, Some(106), 1).await;
        let error = format!("{:#}", refused.unwrap_err());
        assert!(error.contains("unit 2 of 2"), "{error}");
        assert!(error.contains("share one image"), "{error}");
        assert!(s.calls().is_empty());
        // A line job in one unit and a bundle in another: one version can't serve both.
        let (s, ids) = Server::new(&[1, 2, 3]);
        let line = as_line_job(&s, &ids[2], 9);
        let units = vec![ids[0..2].to_vec(), vec![line]];
        let refused = submit_units(&s.root, &s.project, &units, Some(108), 1).await;
        let error = format!("{:#}", refused.unwrap_err());
        assert!(error.contains("separate calls"), "{error}");
        assert!(s.calls().is_empty());
        assert_eq!(load(&s.root, &ids[0]).unwrap().stage, Stage::Reserved);
    }

    #[test]
    fn work_is_scaled_to_the_bundle() {
        let bundle = Bundle::new(vec![job(1), job(2)]).unwrap();
        let args = create_work_args(&bundle, 106);
        let at = |flag: &str| args[args.iter().position(|a| a == flag).unwrap() + 1].clone();
        assert_eq!(at("--rsc_fpops_est"), "2e12");
        assert_eq!(at("--rsc_fpops_bound"), "2e14");
        assert_eq!(
            at("--rsc_disk_bound"),
            ((2u64 << 30) + 2 * bundle.bytes()).to_string()
        );
        assert_eq!(
            args.last().unwrap(),
            &format!("{}_ocr_bundle_json", bundle.id)
        );
    }
}
