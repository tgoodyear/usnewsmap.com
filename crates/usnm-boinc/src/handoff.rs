//! The remote hand-off (#469): one blob container (`boinc-handoff` on the OCR exchange
//! account) between three places that share no filesystem.
//!
//! - The scan fetcher pushes scans it already fetched, with their sidecars, under
//!   `scans/`, and the prefetch manifest under `manifests/`
//!   (`scripts/ocr-node/push-boinc-scan.sh`).
//! - The hand-off job (in the main Container Apps environment, which reaches Cosmos and the
//!   lake) copies those down (`get`), runs `usnm-boinc export`, and keeps its dispatch root
//!   under `dispatch/` (`put`). Later it brings the spool and `trust.json` down and runs
//!   `collect --trust`.
//! - The BOINC bridge job copies one exported job into its own hand-off root (`pull`),
//!   submits it, and after assimilation puts the job's spool files and the gold
//!   `trust.json` under `spool/<job>/` and `gold/` (`put_spool`).
//!
//! Page bytes reach the BOINC server only from this container, never from LoC or the
//! scan cache. `pull` checks them against the request's size and sha256, and `submit`
//! checks again before it stages them as a BOINC download.
use crate::{dir, load, read, scan_share::Scans, Lock, Stage};
use anyhow::{ensure, Context};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use usnm_ocr_contract::boinc;
use usnm_store::ObjectStore;

pub mod cli;

/// Where the dispatch root lives in the container.
pub const DISPATCH: &str = "dispatch";
/// The largest object `get` copies (a scan at its limit).
const MAX_OBJECT: usize = boinc::MAX_SCAN;
const MAX_MARKER: usize = 64 * 1024;
const MAX_TRUST: usize = 16 << 20;

fn join(prefix: &str, rest: &str) -> String {
    let prefix = prefix.trim_matches('/');
    if prefix.is_empty() {
        rest.to_string()
    } else {
        format!("{prefix}/{rest}")
    }
}

/// Copies every object under `prefix` into `to`, keeping the path below `prefix`. Returns
/// how many it copied.
pub async fn get(store: &dyn ObjectStore, prefix: &str, to: &Path) -> anyhow::Result<usize> {
    let base = prefix.trim_matches('/');
    let prefix = format!("{base}/");
    let mut n = 0;
    for path in store.list(base).await? {
        // A listing matches names, so `scans` also lists `scans2/...`.
        let Some(rel) = path.strip_prefix(&prefix) else {
            continue;
        };
        usnm_store::validate_path(rel)?;
        let bytes = store
            .get(&path)
            .await?
            .with_context(|| format!("{path} went away"))?;
        ensure!(bytes.len() <= MAX_OBJECT, "{path} is over the size limit");
        crate::atomic(&to.join(rel), &bytes)?;
        n += 1;
    }
    Ok(n)
}

/// Copy exactly one named object, without listing or downloading its neighbors.
pub async fn get_file(store: &dyn ObjectStore, path: &str, to: &Path) -> anyhow::Result<()> {
    usnm_store::validate_path(path)?;
    let bytes = store
        .get(path)
        .await?
        .with_context(|| format!("{path} is not in the hand-off container"))?;
    ensure!(bytes.len() <= MAX_OBJECT, "{path} is over the size limit");
    crate::atomic(to, &bytes)
}

/// A line job's sidecars (#1621), from the dispatch root in `store`: exactly
/// `dispatch/jobs/<id>/line-read/loc.xml` (`boxes.jsonl` for a GHN page, #1622) and
/// `.../record.json`, beside the job's record under
/// `root` (which must be there already, to say it is a line job), and checked against each
/// other. Nothing for a page job. Returns how many objects it copied.
pub async fn get_line_read(
    store: &dyn ObjectStore,
    root: &Path,
    id: &str,
) -> anyhow::Result<usize> {
    let record = load(root, id)?;
    if record.job.lines.is_none() {
        return Ok(0);
    }
    let job_dir = dir(root, id)?;
    let mut n = 0;
    // A GHN page's job (#1622) has the line finder's boxes in place of LoC's ALTO.
    let basis = if crate::lines::is_ghn(&record.job) {
        crate::lines::BOXES_FILE
    } else {
        crate::lines::LOC_ALTO_FILE
    };
    for file in [basis, crate::lines::LINE_READ_FILE] {
        get_file(
            store,
            &format!("{DISPATCH}/jobs/{id}/{file}"),
            &job_dir.join(file),
        )
        .await?;
        n += 1;
    }
    crate::lines::sidecars(&job_dir)?;
    Ok(n)
}

/// Every regular file under `dir`, as `/`-separated paths below it, without the lock and
/// unfinished temporary files.
fn files(dir: &Path) -> anyhow::Result<Vec<String>> {
    let mut out = Vec::new();
    let mut stack = vec![PathBuf::new()];
    while let Some(rel) = stack.pop() {
        for e in std::fs::read_dir(dir.join(&rel))? {
            let e = e?;
            let name = e
                .file_name()
                .into_string()
                .map_err(|_| anyhow::anyhow!("non-UTF-8 file name under {}", dir.display()))?;
            let t = e.file_type()?;
            if t.is_dir() {
                stack.push(rel.join(name));
            } else if t.is_file() && name != ".lock" && !name.starts_with(".tmp") {
                let p = rel.join(name);
                let parts: Vec<&str> = p
                    .components()
                    .map(|c| c.as_os_str().to_str().context("non-UTF-8 path"))
                    .collect::<anyhow::Result<_>>()?;
                out.push(parts.join("/"));
            }
        }
    }
    out.sort();
    Ok(out)
}

/// Writes every file under `from` to `prefix/` in the store, replacing what is there (the
/// journal changes stage). A directory's `record.json` goes last, so a put that failed part way
/// leaves a new job without a record, never a record without its other files. Returns how many it
/// wrote.
pub async fn put(store: &dyn ObjectStore, from: &Path, prefix: &str) -> anyhow::Result<usize> {
    let mut names = files(from)?;
    names.sort_by_key(|name| name == "record.json" || name.ends_with("/record.json"));
    for rel in &names {
        usnm_store::validate_path(rel)?;
        let bytes = read(&from.join(rel), MAX_OBJECT)?;
        store
            .put(&join(prefix, rel), bytes, "application/octet-stream")
            .await?;
    }
    Ok(names.len())
}

/// The three files an exported job needs on the server, with their size limits.
const JOB_FILES: [(&str, usize); 3] = [
    ("page", boinc::MAX_SCAN),
    ("request.json", boinc::MAX_REQUEST),
    ("record.json", boinc::MAX_REQUEST * 2),
];

/// What `pull` found.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Pulled {
    /// The job is in the server's hand-off root and reserved: submit it.
    Reserved,
    /// The server already had this job, past reservation: leave it.
    Already(Stage),
}

/// Server side: copies job `id` from the container's dispatch root into the server's
/// hand-off root `root`. A job the server already has must be the same job; one past
/// reservation is left as it is, so a repeated run submits nothing.
pub async fn pull(store: &dyn ObjectStore, root: &Path, id: &str) -> anyhow::Result<Pulled> {
    pull_with(store, root, id, Scans::default()).await
}

/// The staged copy of a job's scan in `scans` (`keep/<batch>/<lccn>/<date>/<ed>/<seq>.<ext>`,
/// as the controller's push puts it on the BOINC host, #1116), if one is there and is the page
/// the job was exported with (size and sha256).
fn staged_page(scans: &Path, job: &boinc::Job) -> anyhow::Result<Option<Vec<u8>>> {
    for path in crate::scan_share::staged_paths(scans, job)? {
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.is_file() || meta.len() != job.scan.bytes {
            continue;
        }
        let bytes = read(&path, boinc::MAX_SCAN)?;
        if boinc::sha256(&bytes) == job.scan.sha256 {
            return Ok(Some(bytes));
        }
    }
    Ok(None)
}

/// [`pull`], taking the page from `scans` (the scans the controller pushed to the BOINC host)
/// when it holds the job's page, and only otherwise from the container: an export on the
/// BOINC host leaves the page out of the container, so it never travels through Azure. With
/// `scans.share` the job refers to the staged scan instead of copying it, where it can
/// ([`crate::scan_share`]).
pub async fn pull_with(
    store: &dyn ObjectStore,
    root: &Path,
    id: &str,
    scans: impl Into<Scans>,
) -> anyhow::Result<Pulled> {
    dir(root, id)?;
    let _lock = Lock::take_for_submit(root).await?;
    pull_locked(store, root, id, &scans.into()).await
}

/// The most jobs [`pull_many`] copies at once.
pub const MAX_PULL_PARALLEL: usize = 16;

/// [`pull_with`] for every job of `ids` under one take of the root's lock, up to `parallel` at
/// a time (#2387): a step's pages used to be pulled by one process each, one after another,
/// and that was two thirds of a submit step. The results are in the order of `ids`. Every job
/// is tried; if any fails, the error names the first that did, and the jobs that were pulled
/// stay pulled, as after a failed submit. Each job writes only its own directory, so the
/// copies share nothing but the lock.
pub async fn pull_many(
    store: Arc<dyn ObjectStore>,
    root: &Path,
    ids: &[String],
    scans: impl Into<Scans>,
    parallel: usize,
) -> anyhow::Result<Vec<Pulled>> {
    ensure!(
        (1..=MAX_PULL_PARALLEL).contains(&parallel),
        "pull takes 1 to {MAX_PULL_PARALLEL} jobs at a time"
    );
    let mut seen = std::collections::HashSet::new();
    for id in ids {
        dir(root, id)?;
        ensure!(seen.insert(id), "job {id} is listed twice");
    }
    let scans = scans.into();
    let _lock = Lock::take_for_submit(root).await?;
    let gate = Arc::new(tokio::sync::Semaphore::new(parallel));
    let mut tasks = tokio::task::JoinSet::new();
    for (at, id) in ids.iter().enumerate() {
        let (store, gate, id) = (store.clone(), gate.clone(), id.clone());
        let (root, scans) = (root.to_path_buf(), scans.clone());
        tasks.spawn(async move {
            let _permit = gate.acquire_owned().await;
            let pulled = pull_locked(store.as_ref(), &root, &id, &scans).await;
            (at, pulled)
        });
    }
    let mut results: Vec<Option<anyhow::Result<Pulled>>> = ids.iter().map(|_| None).collect();
    while let Some(done) = tasks.join_next().await {
        let (at, pulled) = done?;
        results[at] = Some(pulled);
    }
    ids.iter()
        .zip(results)
        .map(|(id, pulled)| {
            pulled
                .context("a pull did not report")?
                .with_context(|| format!("job {id}"))
        })
        .collect()
}

/// The page of a job that keeps its own copy: the staged scan, else the copy the server already
/// holds for this job (a retry after the staged scan was pruned), else the kept scan if the job
/// was sharing it, else the container's.
async fn job_page(
    store: &dyn ObjectStore,
    src: &str,
    target: &Path,
    job: &boinc::Job,
    scans: &Scans,
) -> anyhow::Result<Vec<u8>> {
    let is_page = |bytes: &[u8]| {
        bytes.len() as u64 == job.scan.bytes && boinc::sha256(bytes) == job.scan.sha256
    };
    let mut page = match &scans.staged {
        Some(dir) => match staged_page(dir, job) {
            Ok(page) => page,
            // A job that was sharing has no copy but the kept one.
            Err(e) => match crate::scan_share::kept_scan(job, &scans.kept) {
                Ok(page) => Some(page),
                Err(_) => return Err(e),
            },
        },
        None => None,
    };
    if page.is_none() && target.join("page").is_file() {
        page = Some(read(&target.join("page"), boinc::MAX_SCAN)?).filter(|b| is_page(b));
    }
    if page.is_none() {
        page = crate::scan_share::kept_page(target, job, scans)?;
    }
    let page = match page {
        Some(bytes) => bytes,
        None => {
            let bytes = match store.get(&format!("{src}/page")).await? {
                Some(bytes) => bytes,
                // An export that read the original in place left no copy anywhere (#2653).
                None => crate::scan_share::kept_scan(job, &scans.kept)
                    .with_context(|| format!("{src}/page is not in the hand-off container"))?,
            };
            ensure!(
                bytes.len() <= boinc::MAX_SCAN,
                "{src}/page is over its size limit"
            );
            bytes
        }
    };
    ensure!(
        is_page(&page),
        "the container's page is not the one exported (size or sha256 differ)"
    );
    Ok(page)
}

/// One job's copy, for a caller that holds the root's lock.
async fn pull_locked(
    store: &dyn ObjectStore,
    root: &Path,
    id: &str,
    scans: &Scans,
) -> anyhow::Result<Pulled> {
    let target = dir(root, id)?;
    let src = join(DISPATCH, &format!("jobs/{id}"));
    let mut got = Vec::new();
    for (name, max) in JOB_FILES {
        if name == "page" {
            got.push((name, Vec::new()));
            continue;
        }
        let bytes = store
            .get(&format!("{src}/{name}"))
            .await?
            .with_context(|| format!("{src}/{name} is not in the hand-off container"))?;
        ensure!(bytes.len() <= max, "{src}/{name} is over its size limit");
        got.push((name, bytes));
    }
    let request: boinc::Job = serde_json::from_slice(&got[1].1)?;
    let incoming: crate::Record = serde_json::from_slice(&got[2].1)?;
    incoming.job.validate()?;
    crate::retry::validate(&incoming)?;
    ensure!(
        // validate() checked the id against the job: its current id, or the exact-score id a
        // journal got between #2574 and #2600, so a replay of one of those still lands.
        incoming.job.id == id,
        "the container's record is not job {id}"
    );
    ensure!(
        request == incoming.job,
        "the container's request and record differ"
    );
    // The journals first: a job the server has past reservation needs no page at all.
    if target.join("record.json").exists() {
        let old = load(root, id)?;
        ensure!(
            old.job == incoming.job && old.plan == incoming.plan && old.stamp == incoming.stamp,
            "the server's journal holds a different entry for this job"
        );
        if old.stage != Stage::Reserved {
            return Ok(Pulled::Already(old.stage));
        }
    }
    // Only a reservation that export completed can be submitted: a prepared entry's ledger
    // reservation may have been refused.
    ensure!(
        incoming.stage == Stage::Reserved,
        "the container's record is {:?}, not reserved",
        incoming.stage
    );
    let mut record = incoming;
    record.error = None;
    // A page taken out of an OCR bundle (#1059) stays marked: alone for good (`unbundled`),
    // or allowed one more bundle (`left_bundle`).
    if target.join("record.json").exists() {
        let old = load(root, id)?;
        record.unbundled = old.unbundled;
        record.left_bundle = old.left_bundle;
        record.error = old.error;
    }
    if !crate::scan_share::refer(&target, &request, scans)? {
        let page = job_page(store, &src, &target, &request, scans).await?;
        crate::atomic(&target.join("page"), &page)?;
    }
    crate::atomic(&target.join("request.json"), &got[1].1)?;
    crate::save(root, &record)?;
    Ok(Pulled::Reserved)
}

/// The spool names one job can have, with their size limits.
pub fn spool_names(workunit: &str) -> [(String, usize); 5] {
    [
        (format!("{workunit}__file_result.json"), boinc::MAX_JSON),
        (format!("{workunit}__file_text.txt"), boinc::MAX_TEXT),
        (format!("{workunit}__file_layout.xml"), boinc::MAX_ALTO),
        (format!("{workunit}_error"), MAX_MARKER),
        (format!("{workunit}_no_output_files"), MAX_MARKER),
    ]
}

/// The marker `spool-out` leaves for a page that failed in its OCR bundle and went back to
/// `reserved` on the server (#1059): the hand-off `collect` has nothing to do for it.
pub const REQUEUED: &str = "requeued";

/// What `put_spool` did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Spooled {
    /// It wrote this many spool files.
    Files(usize),
    /// The page failed in its bundle for the reason `why` and was put back to `reserved` on the
    /// server, to be submitted `alone` or in one more bundle; it wrote the `requeued` marker.
    Requeued { why: String, alone: bool },
}

/// Server side: writes job `id`'s spool files from `spool` to `spool/<id>/`, the canonical
/// result's host id (when known) to `spool/<id>/host_id`, and `trust` (when given) to
/// `gold/trust.json`. The trust list goes first: the collector takes any job whose spool files
/// are there, so a job whose trust list could not be sent must leave none. The caller sends it
/// again with [`put_trust`] after its last job, for a hold recorded meanwhile. With the server's
/// hand-off `root`, a page submitted in an OCR bundle (#1059) gets its own share of the bundle's result, under the names a single-page unit's
/// would have; or, if it failed in the bundle, it is requeued.
pub async fn put_spool(
    store: &dyn ObjectStore,
    root: Option<&Path>,
    spool: &Path,
    id: &str,
    host_id: Option<u64>,
    trust: Option<&Path>,
) -> anyhow::Result<Spooled> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    let bundled = match root {
        // A job with no server journal here was never bundled.
        Some(root) if dir(root, id)?.join("record.json").exists() => {
            load(root, id)?.bundle.is_some()
        }
        Some(_) => false,
        None => false,
    };
    let mut n = 0;
    if let (true, Some(root)) = (bundled, root) {
        use crate::bundle::spool::{Failure, Share};
        use usnm_ocr_contract::boinc::bundle::PageOutput;
        // A page that failed by itself is the suspect; a page whose whole bundle failed is not.
        let (output, failure) = match crate::bundle::spool::split(root, spool, id)? {
            Share::Page(output) => (output, Failure::Page),
            Share::Bundle(why) => (PageOutput::Failed(why), Failure::Bundle),
        };
        match output {
            PageOutput::Ok { result, text, alto } => {
                put_trust(store, trust).await?;
                let wu = format!("usnm_{id}");
                for (name, bytes) in [
                    (format!("{wu}__file_result.json"), result),
                    (format!("{wu}__file_text.txt"), text),
                    (format!("{wu}__file_layout.xml"), alto),
                ] {
                    store
                        .put(
                            &format!("spool/{id}/{name}"),
                            bytes,
                            "application/octet-stream",
                        )
                        .await?;
                    n += 1;
                }
            }
            // An exact-only page (#2600) would fail alone as it did in the bundle: it is
            // settled as failed with no output files, for an exact-identity retry, instead.
            PageOutput::Failed(why) if load(root, id)?.settles_exact_only()? => {
                put_trust(store, trust).await?;
                let note = format!(
                    "{}failed in its bundle: {}\n",
                    crate::bundle::spool::EXACT_ONLY_NOTE,
                    why.chars().take(2000).collect::<String>()
                );
                store
                    .put(
                        &format!("spool/{id}/usnm_{id}_no_output_files"),
                        note.into_bytes(),
                        "application/octet-stream",
                    )
                    .await?;
                n += 1;
            }
            PageOutput::Failed(why) => {
                let crate::bundle::spool::Requeued { bundle, alone } =
                    crate::bundle::spool::requeue(root, id, &why, failure)?;
                let note = format!("{bundle}\n{why}\n");
                store
                    .put(
                        &format!("spool/{id}/{REQUEUED}"),
                        note.into_bytes(),
                        "text/plain",
                    )
                    .await?;
                return Ok(Spooled::Requeued { why, alone });
            }
        }
    } else {
        put_trust(store, trust).await?;
        for (name, max) in spool_names(&format!("usnm_{id}")) {
            let path = spool.join(&name);
            if path.exists() {
                let bytes = read(&path, max).with_context(|| path.display().to_string())?;
                store
                    .put(
                        &format!("spool/{id}/{name}"),
                        bytes,
                        "application/octet-stream",
                    )
                    .await?;
                n += 1;
            }
        }
    }
    ensure!(
        n > 0,
        "no spool files for usnm_{id} under {} (not assimilated yet?)",
        spool.display()
    );
    if let Some(h) = host_id {
        store
            .put(
                &format!("spool/{id}/host_id"),
                h.to_string().into_bytes(),
                "text/plain",
            )
            .await?;
    }
    Ok(Spooled::Files(n))
}

async fn send_trust(store: &dyn ObjectStore, path: &Path) -> anyhow::Result<()> {
    crate::trust::Trust::load(path)?;
    store
        .put(
            "gold/trust.json",
            read(path, MAX_TRUST)?,
            "application/json",
        )
        .await?;
    Ok(())
}

/// How long an upload of the trust list waits for the others before the job fails (and is
/// tried again by its caller).
const TRUST_UPLOAD_WAIT: Duration = Duration::from_secs(120);

/// Copies the trust list at `path` (when given) to `gold/trust.json`. Jobs are handed off side
/// by side, so each read and its upload hold one lock: otherwise an upload of an older read could finish
/// last and take a new hold out of the hand-off's copy. The lock is on the list's directory,
/// opened for reading, so a list that is mounted read-only works too. It is the uploads' own,
/// not the `.lock` file of the list's writers: they replace the list whole, and give up at
/// once when theirs is held.
pub async fn put_trust(store: &dyn ObjectStore, path: Option<&Path>) -> anyhow::Result<()> {
    let Some(path) = path else { return Ok(()) };
    let lock_path = match path.parent() {
        Some(dir) if !dir.as_os_str().is_empty() => dir,
        _ => Path::new("."),
    };
    let lock = std::fs::File::open(lock_path).with_context(|| lock_path.display().to_string())?;
    let deadline = tokio::time::Instant::now() + TRUST_UPLOAD_WAIT;
    loop {
        match lock.try_lock() {
            Ok(()) => break,
            Err(std::fs::TryLockError::WouldBlock) => {
                ensure!(
                    tokio::time::Instant::now() < deadline,
                    "another upload of the trust list held its lock for {} s",
                    TRUST_UPLOAD_WAIT.as_secs()
                );
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            Err(std::fs::TryLockError::Error(e)) => {
                return Err(e).with_context(|| lock_path.display().to_string())
            }
        }
    }
    let sent = send_trust(store, path).await;
    // Unlocked by name: a process forked meanwhile may still hold the descriptor.
    let _ = lock.unlock();
    sent
}

/// What the hand-off container holds for one job.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Spool {
    /// Its spool files (now in `spool`) and the host id the server recorded, if any.
    Files(Option<u64>),
    /// Only the `requeued` marker: the page failed in its OCR bundle and goes to BOINC again,
    /// so there is nothing to collect yet.
    Requeued,
}

/// Hand-off job side: copies job `id`'s spool into `spool` (only the job's own spool names)
/// and returns the host id the server recorded, if any. Spool files win over a `requeued`
/// marker: a requeued page's own result arrives later under the same prefix.
pub async fn get_spool(store: &dyn ObjectStore, id: &str, spool: &Path) -> anyhow::Result<Spool> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    let mut n = 0;
    for (name, max) in spool_names(&format!("usnm_{id}")) {
        if let Some(bytes) = store.get(&format!("spool/{id}/{name}")).await? {
            ensure!(bytes.len() <= max, "{name} is over its size limit");
            crate::atomic(&spool.join(&name), &bytes)?;
            n += 1;
        }
    }
    if n == 0 && store.exists(&format!("spool/{id}/{REQUEUED}")).await? {
        return Ok(Spool::Requeued);
    }
    ensure!(n > 0, "no spool for job {id} in the hand-off container");
    match store.get(&format!("spool/{id}/host_id")).await? {
        Some(b) => Ok(Spool::Files(Some(
            std::str::from_utf8(&b)?
                .trim()
                .parse()
                .context("bad host_id")?,
        ))),
        None => Ok(Spool::Files(None)),
    }
}

/// Hand-off job side: copies `gold/trust.json` to `out`, after checking it is one. Returns
/// false when the container has none (a terminal failure needs none).
pub async fn get_trust(store: &dyn ObjectStore, out: &Path) -> anyhow::Result<bool> {
    let Some(bytes) = store.get("gold/trust.json").await? else {
        return Ok(false);
    };
    ensure!(bytes.len() <= MAX_TRUST, "trust.json is too large");
    let _: crate::trust::Trust = serde_json::from_slice(&bytes)?;
    crate::atomic(out, &bytes)?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    use usnm_store::StoreError;

    /// Notes each name written, and fails the write of one.
    #[derive(Debug)]
    struct Puts {
        fails: &'static str,
        done: Mutex<Vec<String>>,
    }

    #[async_trait::async_trait]
    impl ObjectStore for Puts {
        async fn get(&self, _: &str) -> Result<Option<Vec<u8>>, StoreError> {
            Ok(None)
        }
        async fn put_new(&self, _: &str, _: Vec<u8>, _: &str) -> Result<bool, StoreError> {
            unreachable!("put replaces what is there")
        }
        async fn put(&self, path: &str, _: Vec<u8>, _: &str) -> Result<(), StoreError> {
            if path == self.fails {
                return Err(StoreError::Io("down".into()));
            }
            self.done.lock().unwrap().push(path.to_owned());
            Ok(())
        }
        async fn list(&self, _: &str) -> Result<Vec<String>, StoreError> {
            Ok(Vec::new())
        }
    }

    #[tokio::test]
    async fn put_writes_a_jobs_record_after_its_other_files() {
        let dir = tempfile::tempdir().unwrap();
        for name in ["request.json", "record.json", "line-read/a.json", "page"] {
            let path = dir.path().join(name);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, b"{}").unwrap();
        }
        let run = |fails| Puts {
            fails,
            done: Mutex::default(),
        };
        let store = run("");
        assert_eq!(put(&store, dir.path(), "jobs/a").await.unwrap(), 4);
        assert_eq!(
            *store.done.lock().unwrap(),
            [
                "jobs/a/line-read/a.json",
                "jobs/a/page",
                "jobs/a/request.json",
                "jobs/a/record.json"
            ]
        );
        // With the request not written there is no record either.
        let store = run("jobs/a/request.json");
        put(&store, dir.path(), "jobs/a").await.unwrap_err();
        assert!(!store
            .done
            .lock()
            .unwrap()
            .iter()
            .any(|p| p.ends_with("record.json")));
    }

    /// A pull that meets another process at work waits for it, and then looks for its job.
    /// The export step in handoff-job.sh reads a Penn State page's job with this call. Once
    /// `archive_history.py --include-penn-state` has moved the record out, `accepted/` without
    /// `record.json` is how it knows the page was read (#1592).
    #[tokio::test]
    async fn get_shows_an_archived_job_by_its_accepted_result_alone() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("store");
        let store = usnm_store::open(root.to_str().unwrap()).unwrap();
        let from = dir.path().join("job");
        for name in [
            "record.json",
            "page",
            "accepted/text.txt",
            "accepted/result.json",
        ] {
            let path = from.join(name);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, b"{}").unwrap();
        }
        let prefix = "dispatch/jobs/a";
        put(store.as_ref(), &from, prefix).await.unwrap();
        let before = dir.path().join("before");
        assert_eq!(get(store.as_ref(), prefix, &before).await.unwrap(), 4);
        assert!(before.join("record.json").is_file());
        for name in ["record.json", "page"] {
            std::fs::remove_file(root.join(prefix).join(name)).unwrap();
        }
        let after = dir.path().join("after");
        assert_eq!(get(store.as_ref(), prefix, &after).await.unwrap(), 2);
        assert!(after.join("accepted/result.json").is_file());
        assert!(!after.join("record.json").exists());
        // A job that was never exported leaves nothing.
        let never = dir.path().join("never");
        let n = get(store.as_ref(), "dispatch/jobs/b", &never)
            .await
            .unwrap();
        assert_eq!((n, never.exists()), (0, false));
    }

    #[tokio::test]
    async fn a_pull_waits_for_the_state_directory() {
        let id = "a".repeat(64);
        let empty = || Puts {
            fails: "",
            done: Mutex::default(),
        };
        for many in [false, true] {
            let dir = tempfile::tempdir().unwrap();
            let owner = Lock::take(dir.path()).unwrap();
            let other = std::thread::spawn(move || {
                std::thread::sleep(std::time::Duration::from_millis(300));
                drop(owner);
            });
            let error = if many {
                pull_many(
                    Arc::new(empty()),
                    dir.path(),
                    std::slice::from_ref(&id),
                    Scans::default(),
                    1,
                )
                .await
                .unwrap_err()
            } else {
                pull(&empty(), dir.path(), &id).await.unwrap_err()
            };
            other.join().unwrap();
            assert!(
                !format!("{error:#}").contains("owns this state"),
                "{error:#}"
            );
        }
    }
}
