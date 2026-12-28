//! A job's scan after its hand-off copy is gone (#2508).
//!
//! The bridge keeps each job's scan as `jobs/<id>/page`. `handoff_retention.py prune-job-pages`
//! frees that copy once the job's result is published, and only after it has read the same
//! scan in the kept-scans store. A reader that comes later (a host retry of a failed parent, a
//! spot-check replay) reads the kept copy here instead. The scan is never fetched again: the
//! kept copy is used only when its sha256 is the one the job's request names, and with no
//! kept store, or no such copy in it, the read is refused.
//!
//! The kept store is named by `USNM_KEPT_SCANS`: one directory or several, separated as `PATH`
//! is, each holding `keep/` and `buffer/` with a scan at
//! `<batch>/<lccn>/<date>/<ed>/<seq>.jp2` or `.jpg`, as `scan_confirm.py` reads them. On the
//! BOINC host `onprem-step.sh` sets it from the host's `kept-scans` file.

use anyhow::{bail, ensure, Context};
use std::{
    io::Read,
    path::{Path, PathBuf},
};
use usnm_ocr_contract::boinc;

/// The environment variable that names the kept-scans store.
pub const KEPT_SCANS_ENV: &str = "USNM_KEPT_SCANS";
const SETS: [&str; 2] = ["keep", "buffer"];
const EXTENSIONS: [&str; 2] = ["jp2", "jpg"];

/// The kept-scans directories the environment names: none when it names none.
pub fn roots() -> Vec<PathBuf> {
    std::env::var_os(KEPT_SCANS_ENV)
        .map(|value| {
            std::env::split_paths(&value)
                .filter(|path| !path.as_os_str().is_empty())
                .collect()
        })
        .unwrap_or_default()
}

/// The scan of `job`, whose hand-off directory is `dir`: its `page` when that is there, read
/// as before and left for the caller to check, else the kept copy.
pub fn job_page(dir: &Path, job: &boinc::Job) -> anyhow::Result<Vec<u8>> {
    job_page_from(dir, job, &roots())
}

/// As [`job_page`], with the kept-scans directories given.
pub fn job_page_from(dir: &Path, job: &boinc::Job, roots: &[PathBuf]) -> anyhow::Result<Vec<u8>> {
    let page = dir.join("page");
    match std::fs::symlink_metadata(&page) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        // There, or not known to be gone: the read answers, as it did before there was a
        // kept copy to turn to.
        _ => return crate::read(&page, boinc::MAX_SCAN),
    }
    kept_scan(job, roots).with_context(|| {
        format!(
            "{} is not there (prune-job-pages frees the page of a published job)",
            page.display()
        )
    })
}

/// The kept copy of `job`'s scan: bytes whose length and sha256 are the ones its request names.
pub fn kept_scan(job: &boinc::Job, roots: &[PathBuf]) -> anyhow::Result<Vec<u8>> {
    Ok(find(job, roots)?.1)
}

/// The kept copy's path and its checked bytes.
fn find(job: &boinc::Job, roots: &[PathBuf]) -> anyhow::Result<(PathBuf, Vec<u8>)> {
    ensure!(
        !roots.is_empty(),
        "no kept-scans store is configured ({KEPT_SCANS_ENV} is not set)"
    );
    let relative = relative(job)?;
    let (mut differs, mut unmounted) = (None, None);
    for root in roots {
        if !SETS.iter().any(|set| root.join(set).is_dir()) {
            unmounted = Some(root);
            continue;
        }
        for set in SETS {
            for extension in EXTENSIONS {
                let path = root.join(set).join(&relative).with_extension(extension);
                match read_kept(&path, job.scan.bytes) {
                    Ok(Some(scan)) if boinc::sha256(&scan) == job.scan.sha256 => {
                        return Ok((path, scan))
                    }
                    Ok(Some(_)) | Err(_) => differs = Some(path),
                    Ok(None) => {}
                }
            }
        }
    }
    if let Some(path) = differs {
        bail!(
            "the kept copy {} is not the job's scan (it cannot be read, or its size or sha256 differs)",
            path.display()
        );
    }
    if let Some(root) = unmounted {
        bail!(
            "the kept-scans store {} holds neither keep/ nor buffer/: is it mounted?",
            root.display()
        );
    }
    bail!(
        "the kept-scans store holds no copy of {} in batch {}",
        job.message.page,
        job.message.batch
    )
}

/// Whether the kept store holds the job's scan, read and checked as [`kept_scan`] does, in a
/// file that is neither inside the staging tree `tree` nor the staged file itself under another
/// name (a hard link, or the tree mounted twice): the staging prune would take it too.
pub(crate) fn holds(job: &boinc::Job, roots: &[PathBuf], tree: &Path, staged: &Path) -> bool {
    let own = |path: &Path| -> std::io::Result<bool> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let (a, b) = (std::fs::metadata(path)?, std::fs::metadata(staged)?);
            if (a.dev(), a.ino()) == (b.dev(), b.ino()) {
                return Ok(false);
            }
        }
        #[cfg(not(unix))]
        let _ = staged;
        Ok(!path.canonicalize()?.starts_with(tree.canonicalize()?))
    };
    find(job, roots).is_ok_and(|(path, _)| own(&path).unwrap_or(false))
}

/// The job's original scan, for a job that reads it in place (#2653): the first kept file of the
/// scan's size, by the name that no link is part of. It has to be inside one of `roots` and
/// outside the staging tree. A Penn State page is not read in place: its file can change under
/// the same name.
///
/// The bytes are not read here. Submit reads the whole file and checks its sha256 before anything
/// is made of it, and turns to [`kept_scan`] when they are not the scan's.
pub(crate) fn original(
    job: &boinc::Job,
    roots: &[PathBuf],
    tree: Option<&Path>,
) -> anyhow::Result<PathBuf> {
    ensure!(!job.message.batch.starts_with("psu_"), "a Penn State page");
    let relative = relative(job)?;
    let of_size = |path: &PathBuf| {
        std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.len() == job.scan.bytes)
    };
    let path = roots
        .iter()
        .flat_map(|root| SETS.map(|set| root.join(set).join(&relative)))
        .flat_map(|path| EXTENSIONS.map(|extension| path.with_extension(extension)))
        .find(of_size)
        .context("the kept-scans store holds no file of the scan's size")?
        .canonicalize()?;
    let inside = |root: &Path| root.canonicalize().is_ok_and(|root| path.starts_with(root));
    ensure!(
        roots.iter().any(|root| inside(root)) && !tree.is_some_and(inside),
        "{} is outside the kept-scans store",
        path.display()
    );
    Ok(path)
}

/// `<batch>/<lccn>/<date>/<ed>/<seq>` for the job's page, from its queue message. Each part is
/// checked: none can name a parent directory.
fn relative(job: &boinc::Job) -> anyhow::Result<PathBuf> {
    let plain = |part: &str, more: &str| {
        !part.is_empty()
            && part
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || more.contains(c))
    };
    let digits = |part: &str| !part.is_empty() && part.chars().all(|c| c.is_ascii_digit());
    let parts: Vec<&str> = job.message.page.split('/').collect();
    let named = match parts[..] {
        [lccn, date, ed, seq] => ed
            .strip_prefix("ed-")
            .zip(seq.strip_prefix("seq-"))
            .filter(|(ed, seq)| {
                plain(lccn, "") && date.len() == 10 && plain(date, "-") && digits(ed) && digits(seq)
            })
            .map(|(ed, seq)| (lccn, date, ed, seq)),
        _ => None,
    };
    let (lccn, date, ed, seq) = named.with_context(|| {
        format!(
            "the job's page {:?} is not lccn/date/ed-N/seq-N",
            job.message.page
        )
    })?;
    ensure!(
        plain(&job.message.batch, "_-"),
        "the job's batch {:?} is not a batch name",
        job.message.batch
    );
    Ok([job.message.batch.as_str(), lccn, date, ed, seq]
        .iter()
        .collect())
}

/// The file's bytes when it is a regular file of `bytes` bytes, None when there is no such
/// file. A link is followed: the cold mover leaves one where it moved a batch.
fn read_kept(path: &Path, bytes: u64) -> anyhow::Result<Option<Vec<u8>>> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        // A named pipe must not hold the open: it is refused below as not a regular file.
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32);
    }
    let file = match options.open(path) {
        Ok(file) => file,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    };
    let metadata = file.metadata()?;
    ensure!(
        metadata.is_file() && metadata.len() == bytes && bytes <= boinc::MAX_SCAN as u64,
        "not a regular file of the scan's size"
    );
    let mut scan = Vec::new();
    file.take(bytes + 1).read_to_end(&mut scan)?;
    ensure!(
        scan.len() as u64 == bytes,
        "the file changed while it was read"
    );
    Ok(Some(scan))
}
