//! Jobs that share their scan instead of copying it (#2653).
//!
//! A pulled job used to hold its scan's bytes (`jobs/<id>/page`), and submit wrote them again
//! into the project's download tree. With sharing on (`handoff pull --share-scans`), the job
//! folder holds `scan.json` instead: the staged file's path, size and SHA-256. Submit reads the
//! staged file once, checks both, and publishes a single page's download file with
//! `copy_file_range`, so a filesystem with block cloning stores no second copy of the bytes.
//!
//! The download file is always a file of its own, never a link. Once it is published nothing
//! about the job depends on the staged file or the original: either can be pruned, replaced or
//! evicted, and deleting the download file cannot reach them. Only the time between pull and
//! submit needs the staged file, and the kept copy (`crate::kept`) stands in for it there. A
//! later retry or spot-check replay reads the kept copy too, as for a page that was pruned, so a
//! scan is shared only when the kept store holds the same bytes.
//!
//! A scan that was never staged, because the export read the original (`scan_in_place` in the
//! controller's plan), is shared from the kept store itself: `scan.json` names the original. That
//! needs no hold of its own, because nothing deletes or rewrites a cached scan, and submit's check
//! of size and SHA-256 refuses one that did change.
//!
//! Whatever cannot be shared is copied as before, and the command says on stderr how many pages
//! took each way and why ([`report`]).
use crate::{atomic, atomic_download, kept, open_regular, read};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Read,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
    time::Duration,
};
use usnm_ocr_contract::boinc::{self, Job};

/// The reference a sharing job's folder holds in place of `page`.
pub const REFERENCE: &str = "scan.json";
const MAX_REFERENCE: usize = 64 * 1024;

/// `scan.json`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reference {
    pub v: u32,
    /// The staged file or the original, as the server's steps see it.
    pub path: PathBuf,
    pub bytes: u64,
    pub sha256: String,
    /// `path` is an original in the kept store, whose mount may stop answering.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub original: bool,
    /// Why submit could not use it: the next pull copies the page.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refused: Option<String>,
}

impl Reference {
    fn load(dir: &Path) -> anyhow::Result<Option<Self>> {
        let path = dir.join(REFERENCE);
        if !path.try_exists()? {
            return Ok(None);
        }
        let reference: Self = serde_json::from_slice(&read(&path, MAX_REFERENCE)?)
            .with_context(|| format!("reading {}", path.display()))?;
        ensure!(reference.v == 1, "{} is a later version", path.display());
        Ok(Some(reference))
    }

    fn save(&self, dir: &Path) -> anyhow::Result<()> {
        atomic(&dir.join(REFERENCE), &serde_json::to_vec_pretty(self)?)
    }
}

/// Where a pull finds scans, and whether its jobs share them.
#[derive(Clone, Debug, Default)]
pub struct Scans {
    /// The staged tree (`keep/<batch>/...`).
    pub staged: Option<PathBuf>,
    /// The kept store's directories.
    pub kept: Vec<PathBuf>,
    pub share: bool,
}

impl<P: AsRef<Path>> From<Option<P>> for Scans {
    fn from(staged: Option<P>) -> Self {
        Self {
            staged: staged.map(|p| p.as_ref().to_path_buf()),
            ..Self::default()
        }
    }
}

/// The names `job`'s scan can have in the staged tree.
pub(crate) fn staged_paths(scans: &Path, job: &Job) -> anyhow::Result<[PathBuf; 2]> {
    let key = job.message.key()?;
    Ok(["jp2", "jpg"].map(|ext| {
        scans.join(format!(
            "keep/{}/{}/{}/{}/{}.{ext}",
            job.message.batch, key.lccn, key.date, key.edition, key.seq
        ))
    }))
}

/// Puts a reference to the staged scan in `job`'s folder `dir`, when sharing is on and the job
/// can share. False means the caller copies the page. Of the staged file only the size is looked
/// at, since submit checks its bytes, and the kept copy is read and checked: it stands in for the
/// job's own copy from here on. With no staged file the reference names the original in the kept
/// store. Of that one, too, only the size is looked at: submit reads and checks all of it.
pub(crate) fn refer(dir: &Path, job: &Job, scans: &Scans) -> anyhow::Result<bool> {
    if !scans.share {
        return Ok(false);
    }
    let copied = |why: &str| {
        note(format!("pull: copied, {why}"), job.scan.bytes);
        Ok(false)
    };
    if dir.join("page").try_exists()? {
        return copied("the job already has its copy");
    }
    if Reference::load(dir)?.is_some_and(|r| r.refused.is_some()) {
        return copied("submit refused the shared scan");
    }
    let mut staged = None;
    if let Some(root) = &scans.staged {
        // Submit may run in another directory.
        let root = std::path::absolute(root)?;
        staged = staged_paths(&root, job)?
            .into_iter()
            .find(|path| {
                std::fs::symlink_metadata(path)
                    .is_ok_and(|m| m.is_file() && m.len() == job.scan.bytes)
            })
            .map(|path| (root, path));
    }
    let (wanted, kept) = (job.clone(), scans.kept.clone());
    let (path, original) = if let Some((root, path)) = staged {
        let file = path.clone();
        match ask_kept(move || kept::holds(&wanted, &kept, &root, &file)) {
            Some(true) => (path, false),
            Some(false) => return copied("no kept copy to fall back to"),
            None => return copied(NO_ANSWER),
        }
    } else {
        let tree = scans.staged.clone();
        match ask_kept(move || kept::original(&wanted, &kept, tree.as_deref())) {
            Some(Ok(path)) => (path, true),
            Some(Err(_)) => return copied("no staged scan and no original"),
            None => return copied(NO_ANSWER),
        }
    };
    Reference {
        v: 1,
        path,
        bytes: job.scan.bytes,
        sha256: job.scan.sha256.clone(),
        original,
        refused: None,
    }
    .save(dir)?;
    let way = match original {
        true => "pull: shared, read in place",
        false => "pull: shared",
    };
    note(way.into(), job.scan.bytes);
    Ok(true)
}

/// How long a step waits for the kept store to give one scan.
const KEPT_WAIT: Duration = Duration::from_secs(30);
/// Set once the kept store kept this process waiting that long.
static STALLED: AtomicBool = AtomicBool::new(false);
/// The same for the check whether the web server may read an original. It has its own, so that a
/// check that stalls costs a download copy and not the job.
static CHECK_STALLED: AtomicBool = AtomicBool::new(false);
const NO_ANSWER: &str = "the kept store did not answer";

/// What `f` reads from the kept store, or None if the store does not answer. It is a mount of its
/// own: one that stops answering must not hold up a step that holds the hand-off lock. After one
/// wait the process does not ask again.
fn ask_kept<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> Option<T> {
    ask_once(&STALLED, KEPT_WAIT, f)
}

fn ask_once<T: Send + 'static>(
    stalled: &AtomicBool,
    wait: Duration,
    f: impl FnOnce() -> T + Send + 'static,
) -> Option<T> {
    if stalled.load(Ordering::Relaxed) {
        return None;
    }
    let answer = bounded(wait, f);
    if answer.is_none() {
        stalled.store(true, Ordering::Relaxed);
    }
    answer
}

/// The kept copy of the job's scan, checked.
pub(crate) fn kept_scan(job: &Job, roots: &[PathBuf]) -> anyhow::Result<Vec<u8>> {
    let (job, roots) = (job.clone(), roots.to_vec());
    ask_kept(move || kept::kept_scan(&job, &roots)).context(NO_ANSWER)?
}

/// `f`'s answer, or None if it takes longer than `wait`. Its thread is then left behind: a read
/// from a dead mount cannot be cancelled, and it ends with the process.
pub(crate) fn bounded<T: Send + 'static>(
    wait: Duration,
    f: impl FnOnce() -> T + Send + 'static,
) -> Option<T> {
    let (answer, answered) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = answer.send(f());
    });
    answered.recv_timeout(wait).ok()
}

/// The kept copy of a job that was pulled sharing, for a pull that copies it after its staged
/// scan was pruned: neither the job folder nor the container holds the bytes then.
pub(crate) fn kept_page(dir: &Path, job: &Job, scans: &Scans) -> anyhow::Result<Option<Vec<u8>>> {
    Ok(match Reference::load(dir)? {
        Some(_) => kept_scan(job, &scans.kept).ok(),
        None => None,
    })
}

/// A job's scan as submit uses it: its size and SHA-256 are the ones the request names.
pub(crate) struct Input {
    pub bytes: Vec<u8>,
    /// The file the bytes were read from.
    pub path: PathBuf,
    /// The staged file, still open, when the job shares that and not an original.
    source: Option<File>,
    /// The job folder holds no copy.
    shared: bool,
    /// `path` is an original in the kept store.
    original: bool,
}

/// The scan of the job in `dir`: its own `page` if it has one, else the file `scan.json` names.
pub(crate) fn open(dir: &Path, job: &Job) -> anyhow::Result<Input> {
    open_from(dir, job, &kept::roots())
}

/// As [`open`], but the job folder is only read. The path is the job's own `page`, when the bytes
/// came from it: a shared or kept file may be gone by the time a caller opens it again.
pub(crate) fn peek(dir: &Path, job: &Job) -> anyhow::Result<(Vec<u8>, Option<PathBuf>)> {
    peek_from(dir, job, &kept::roots())
}

fn peek_from(
    dir: &Path,
    job: &Job,
    roots: &[PathBuf],
) -> anyhow::Result<(Vec<u8>, Option<PathBuf>)> {
    Ok(match look(dir, job, roots)? {
        Look::Found(input) => {
            let own = (!input.shared).then_some(input.path);
            (input.bytes, own)
        }
        Look::Kept(bytes) => (bytes, None),
        Look::Lost(_, why) => anyhow::bail!("the job's shared scan cannot be used ({why})"),
    })
}

fn open_from(dir: &Path, job: &Job, roots: &[PathBuf]) -> anyhow::Result<Input> {
    match look(dir, job, roots)? {
        Look::Found(input) => Ok(input),
        Look::Kept(bytes) => {
            let page = dir.join("page");
            atomic(&page, &bytes)?;
            note(
                "submit: copied from the kept scan, the staged one was gone or changed".into(),
                job.scan.bytes,
            );
            Ok(Input {
                bytes,
                path: page,
                source: None,
                shared: false,
                original: false,
            })
        }
        Look::Lost(mut reference, why) => {
            reference.refused = Some(why.clone());
            reference.save(dir)?;
            note("submit: refused, no copy left".into(), job.scan.bytes);
            anyhow::bail!("the job's shared scan cannot be used, the next pull copies it ({why})")
        }
    }
}

/// Where a job's scan was found.
enum Look {
    /// In the job folder, or in the staged file.
    Found(Input),
    /// In the kept store only.
    Kept(Vec<u8>),
    /// Nowhere, and why.
    Lost(Reference, String),
}

fn look(dir: &Path, job: &Job, roots: &[PathBuf]) -> anyhow::Result<Look> {
    let page = dir.join("page");
    let reference = match page.try_exists()? {
        true => None,
        false => Reference::load(dir)?.filter(|r| r.refused.is_none()),
    };
    let Some(reference) = reference else {
        let bytes = read(&page, boinc::MAX_SCAN)?;
        ensure!(is_scan(&bytes, job), "staged scan changed");
        return Ok(Look::Found(Input {
            bytes,
            path: page,
            source: None,
            shared: false,
            original: false,
        }));
    };
    ensure!(
        reference.bytes == job.scan.bytes && reference.sha256 == job.scan.sha256,
        "{REFERENCE} names another scan than the job's request"
    );
    // An original is on the kept store's mount, which may stop answering; the staging tree is not.
    let (path, wanted) = (reference.path.clone(), job.clone());
    let answer = match reference.original {
        true => ask_kept(move || read_staged(&path, &wanted)),
        false => Some(read_staged(&path, &wanted)),
    };
    let staged = match answer {
        Some(Ok((bytes, source))) => {
            // The bytes of an original are here already: publishing doesn't read the mount again.
            return Ok(Look::Found(Input {
                bytes,
                path: reference.path,
                source: (!reference.original).then_some(source),
                shared: true,
                original: reference.original,
            }));
        }
        Some(Err(e)) => e,
        None => anyhow::anyhow!("no answer"),
    };
    Ok(match kept_scan(job, roots) {
        Ok(bytes) => Look::Kept(bytes),
        Err(e) => {
            let why = format!("staged scan: {staged:#}; kept scan: {e:#}");
            Look::Lost(reference, why)
        }
    })
}

/// Whether every user of the host may read `path`: the file itself, and each directory on the way
/// to it, also behind links. The mode has to say so for owner, group and others, since the first
/// of these that fits a user decides, and an access list, which could take it away again from one
/// user, counts as a no.
fn readable_by_all(path: &Path) -> bool {
    #[cfg(target_os = "linux")]
    {
        use rustix::io::Errno;
        use std::os::unix::fs::PermissionsExt;
        let plain = |path: &Path| {
            let list = rustix::fs::getxattr_query(path, "system.posix_acl_access");
            matches!(list, Err(Errno::NODATA | Errno::NOTSUP))
        };
        let may = |path: &Path, bits: u32| {
            std::fs::metadata(path).is_ok_and(|m| m.permissions().mode() & bits == bits)
                && plain(path)
        };
        let way = |path: &Path| path.ancestors().skip(1).all(|dir| may(dir, 0o111));
        path.is_absolute()
            && may(path, 0o444)
            && way(path)
            && path.canonicalize().is_ok_and(|real| way(&real))
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = path;
        false
    }
}

fn is_scan(bytes: &[u8], job: &Job) -> bool {
    bytes.len() as u64 == job.scan.bytes && boinc::sha256(bytes) == job.scan.sha256
}

fn read_staged(path: &Path, job: &Job) -> anyhow::Result<(Vec<u8>, File)> {
    let file = open_regular(path)?;
    let size = job.scan.bytes;
    ensure!(
        size <= boinc::MAX_SCAN as u64 && file.metadata()?.len() == size,
        "not the scan's size"
    );
    let mut bytes = Vec::new();
    (&file).take(size + 1).read_to_end(&mut bytes)?;
    ensure!(is_scan(&bytes, job), "not the scan's size and sha256");
    Ok((bytes, file))
}

impl Input {
    /// True when the job folder holds no copy of the scan.
    pub(crate) fn shared(&self) -> bool {
        self.shared
    }

    /// The original the bytes were read from, when every user of the host may read it, the web
    /// server among them. This asks the kept store again; no answer counts as a no.
    pub(crate) fn public_original(&self) -> Option<&Path> {
        let path = self.path.clone();
        let public = self.original
            && ask_once(&CHECK_STALLED, KEPT_WAIT, move || readable_by_all(&path)) == Some(true);
        public.then_some(&*self.path)
    }

    /// Publishes the scan as the download file `path`: the same bytes, mode and name whichever
    /// way they get there. A staged scan goes by `copy_file_range`; if that fails for any
    /// reason the bytes already read are written, as for a job with its own copy.
    pub(crate) fn publish(&self, path: &Path) -> anyhow::Result<()> {
        if let Some(source) = &self.source {
            let size = self.bytes.len() as u64;
            match copy_range(source, path, &self.bytes) {
                Ok(()) => {
                    note("submit: published with copy_file_range".into(), size);
                    return Ok(());
                }
                Err(e) => note(
                    format!(
                        "submit: written, copy_file_range failed ({})",
                        e.root_cause()
                    ),
                    size,
                ),
            }
        }
        atomic_download(path, &self.bytes)
    }
}

/// As [`atomic_download`], with the bytes put there by the kernel. The copy is read back and
/// compared before it gets its name, so a staged file that changed under the copy, or a
/// filesystem that cloned the wrong blocks, is caught here.
#[cfg(target_os = "linux")]
fn copy_range(source: &File, path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let parent = path.parent().context("no parent directory")?;
    crate::public_dirs(parent)?;
    let temp = tempfile::NamedTempFile::new_in(parent)?;
    let (mut from, mut to) = (0u64, 0u64);
    while from < bytes.len() as u64 {
        let left = bytes.len() - from as usize;
        let n = rustix::fs::copy_file_range(
            source,
            Some(&mut from),
            temp.as_file(),
            Some(&mut to),
            left,
        )?;
        ensure!(n > 0, "the staged file ended early");
    }
    temp.as_file()
        .set_permissions(std::fs::Permissions::from_mode(0o644))?;
    temp.as_file().sync_all()?;
    ensure!(
        same(File::open(temp.path())?, bytes)?,
        "the copy differs from the scan"
    );
    temp.persist(path).map_err(|e| e.error)?;
    File::open(parent)?.sync_all()?;
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn copy_range(_: &File, _: &Path, _: &[u8]) -> anyhow::Result<()> {
    anyhow::bail!("not available on this platform")
}

#[cfg(target_os = "linux")]
fn same(mut file: File, bytes: &[u8]) -> anyhow::Result<bool> {
    let mut buffer = vec![0; 1 << 20];
    let mut rest = bytes;
    loop {
        let n = file.read(&mut buffer)?;
        if n == 0 {
            return Ok(rest.is_empty());
        }
        if !rest.starts_with(&buffer[..n]) {
            return Ok(false);
        }
        rest = &rest[n..];
    }
}

/// Pages and bytes by the way they took, in this process.
static TALLY: Mutex<BTreeMap<String, (u64, u64)>> = Mutex::new(BTreeMap::new());

pub(crate) fn note(way: String, bytes: u64) {
    let mut tally = TALLY.lock().unwrap_or_else(|e| e.into_inner());
    let entry = tally.entry(way).or_default();
    entry.0 += 1;
    entry.1 += bytes;
}

/// Prints how many pages this process shared or copied, and why, on stderr. Prints nothing when
/// no job was shared or asked to be.
pub fn report() {
    for (way, (pages, bytes)) in &*TALLY.lock().unwrap_or_else(|e| e.into_inner()) {
        eprintln!("scan sharing: {way}: {pages} pages, {bytes} bytes");
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;
    use crate::bundle::work::tests::{job, scan};

    struct Fixture {
        _tmp: tempfile::TempDir,
        dir: PathBuf,
        scans: Scans,
        staged: PathBuf,
        kept: PathBuf,
        job: Job,
    }

    /// Page 1's job folder, with its scan staged and kept.
    fn fixture() -> Fixture {
        let tmp = tempfile::tempdir().unwrap();
        let job = job(1);
        let (stage, store) = (tmp.path().join("staged"), tmp.path().join("kept"));
        let staged = staged_paths(&stage, &job).unwrap()[0].clone();
        let kept = staged_paths(&store, &job).unwrap()[0].clone();
        atomic(&staged, &scan(1)).unwrap();
        atomic(&kept, &scan(1)).unwrap();
        let dir = tmp.path().join("job");
        std::fs::create_dir_all(&dir).unwrap();
        Fixture {
            dir,
            scans: Scans {
                staged: Some(stage),
                kept: vec![store],
                share: true,
            },
            staged,
            kept,
            job,
            _tmp: tmp,
        }
    }

    impl Fixture {
        fn refer(&self) -> bool {
            refer(&self.dir, &self.job, &self.scans).unwrap()
        }
        fn open(&self) -> anyhow::Result<Input> {
            open_from(&self.dir, &self.job, &self.scans.kept)
        }
    }

    #[test]
    fn a_job_refers_to_its_scan_only_when_it_can_share() {
        let mut f = fixture();
        f.scans.share = false;
        assert!(!f.refer());
        f.scans.share = true;
        assert!(f.refer());
        assert!(!f.dir.join("page").exists());
        let reference = Reference::load(&f.dir).unwrap().unwrap();
        assert_eq!(
            (reference.path.as_path(), reference.bytes),
            (f.staged.as_path(), scan(1).len() as u64)
        );
        assert_eq!(reference.sha256, f.job.scan.sha256);

        // The job's own copy is kept.
        std::fs::write(f.dir.join("page"), scan(1)).unwrap();
        assert!(!f.refer());
        // No kept copy, one with other bytes, or a link into the staging tree.
        let f = fixture();
        std::fs::write(&f.kept, vec![9; scan(1).len()]).unwrap();
        assert!(!f.refer());
        std::fs::remove_file(&f.kept).unwrap();
        assert!(!f.refer());
        std::os::unix::fs::symlink(&f.staged, &f.kept).unwrap();
        assert!(!f.refer());
        // The staged file under a second name.
        std::fs::remove_file(&f.kept).unwrap();
        std::fs::hard_link(&f.staged, &f.kept).unwrap();
        assert!(!f.refer());
        assert!(!f.dir.join(REFERENCE).exists());
    }

    #[test]
    fn a_job_whose_scan_was_never_staged_refers_to_the_original() {
        // Nothing is staged, or a link is in its place.
        for link in [false, true] {
            let f = fixture();
            std::fs::remove_file(&f.staged).unwrap();
            if link {
                std::os::unix::fs::symlink(&f.kept, &f.staged).unwrap();
            }
            assert!(f.refer());
            let reference = Reference::load(&f.dir).unwrap().unwrap();
            assert_eq!(reference.path, f.kept.canonicalize().unwrap());
            let input = f.open().unwrap();
            assert!(input.shared());
            assert_eq!(input.bytes, scan(1));
            assert!(!f.dir.join("page").exists());
            // It is published from the bytes read, with no second read of the original, and a
            // caller that only looks gets no path of the job's own.
            assert!(input.source.is_none());
            let download = f.dir.join("download/x");
            input.publish(&download).unwrap();
            assert_eq!(std::fs::read(&download).unwrap(), scan(1));
            let (bytes, own) = peek_from(&f.dir, &f.job, &f.scans.kept).unwrap();
            assert_eq!((bytes, own), (scan(1), None));
            // One that changed is refused, and nothing is written to it.
            std::fs::write(&f.kept, vec![9; scan(1).len()]).unwrap();
            assert!(f.open().is_err());
            assert_eq!(std::fs::read(&f.kept).unwrap(), vec![9; scan(1).len()]);
        }
        // Outside the store, in the staging tree, changed, or a Penn State page.
        let mut f = fixture();
        std::fs::remove_file(&f.staged).unwrap();
        let away = f._tmp.path().join("away");
        let batch = f.scans.kept[0].join("keep").join(&f.job.message.batch);
        std::fs::rename(&batch, &away).unwrap();
        std::os::unix::fs::symlink(&away, &batch).unwrap();
        assert!(!f.refer());
        std::fs::remove_file(&batch).unwrap();
        std::fs::rename(&away, &batch).unwrap();
        f.scans.staged = Some(f.scans.kept[0].join("keep"));
        assert!(!f.refer());
        f.scans.staged = None;
        std::fs::write(&f.kept, vec![9; scan(1).len() + 1]).unwrap();
        assert!(!f.refer());
        // One of the right size is not read by the pull. Submit refuses it, and the next pull
        // does not refer to it again.
        std::fs::write(&f.kept, vec![9; scan(1).len()]).unwrap();
        assert!(f.refer());
        assert!(f.open().is_err());
        assert!(!f.refer());
        std::fs::remove_file(f.dir.join(REFERENCE)).unwrap();
        // With the scan's bytes under its other name, submit takes those.
        let other = f.kept.with_extension("jpg");
        assert_ne!(other, f.kept);
        std::fs::write(&other, scan(1)).unwrap();
        assert!(f.refer());
        assert_eq!(f.open().unwrap().bytes, scan(1));
        assert!(f.dir.join("page").exists());
        std::fs::remove_file(f.dir.join("page")).unwrap();
        std::fs::remove_file(f.dir.join(REFERENCE)).unwrap();
        std::fs::remove_file(&other).unwrap();
        std::fs::write(&f.kept, scan(1)).unwrap();
        assert!(f.refer());
        std::fs::remove_file(f.dir.join(REFERENCE)).unwrap();
        f.job.message.batch = "psu_ada".into();
        let psu = staged_paths(&f.scans.kept[0], &f.job).unwrap()[0].clone();
        atomic(&psu, &scan(1)).unwrap();
        assert!(!f.refer());
        assert!(!f.dir.join(REFERENCE).exists());
    }

    #[test]
    fn a_reference_says_whether_it_names_an_original() {
        let f = fixture();
        std::fs::remove_file(&f.staged).unwrap();
        let alias = f._tmp.path().join("alias");
        std::os::unix::fs::symlink(&f.scans.kept[0], &alias).unwrap();
        let mut scans = f.scans.clone();
        scans.kept = vec![alias];
        assert!(refer(&f.dir, &f.job, &scans).unwrap());
        // The reference has the real path, which does not start with the root's name.
        let reference = Reference::load(&f.dir).unwrap().unwrap();
        assert!(reference.original && !reference.path.starts_with(&scans.kept[0]));
        let input = open_from(&f.dir, &f.job, &scans.kept).unwrap();
        assert!(input.shared() && input.source.is_none());
        // A staged scan's reference is written as before there were others.
        let f = fixture();
        assert!(f.refer());
        let written = std::fs::read_to_string(f.dir.join(REFERENCE)).unwrap();
        assert!(!written.contains("original"));
        assert!(f.open().unwrap().source.is_some());
    }

    #[test]
    fn a_published_scan_is_a_file_of_its_own() {
        use std::os::unix::fs::MetadataExt;
        let f = fixture();
        assert!(f.refer());
        let input = f.open().unwrap();
        assert!(input.shared());
        assert_eq!(input.path, f.staged);
        let (shared, copied) = (f.dir.join("download/a/x"), f.dir.join("download/b/x"));
        std::fs::create_dir_all(shared.parent().unwrap()).unwrap();
        copy_range(input.source.as_ref().unwrap(), &shared, &input.bytes).unwrap();
        atomic_download(&copied, &scan(1)).unwrap();
        let (a, b, original) = (
            std::fs::metadata(&shared).unwrap(),
            std::fs::metadata(&copied).unwrap(),
            std::fs::metadata(&f.staged).unwrap(),
        );
        assert_eq!(std::fs::read(&shared).unwrap(), scan(1));
        assert_eq!((a.mode(), a.len()), (b.mode(), b.len()));
        assert_eq!(a.nlink(), 1);
        assert_ne!(a.ino(), original.ino());

        // Whatever happens to the staged file, the download stays, and the other way round.
        std::fs::write(&f.staged, b"rewritten in place").unwrap();
        assert_eq!(std::fs::read(&shared).unwrap(), scan(1));
        std::fs::remove_file(&f.staged).unwrap();
        assert_eq!(std::fs::read(&shared).unwrap(), scan(1));
        std::fs::remove_file(&shared).unwrap();
        assert_eq!(std::fs::read(&f.kept).unwrap(), scan(1));
    }

    #[test]
    fn a_scan_that_changes_before_it_is_published_is_written_from_memory() {
        let f = fixture();
        assert!(f.refer());
        let input = f.open().unwrap();
        for changed in [vec![9; scan(1).len()], b"cut".to_vec()] {
            std::fs::write(&f.staged, changed).unwrap();
            let path = f.dir.join("download/x");
            assert!(copy_range(input.source.as_ref().unwrap(), &path, &input.bytes).is_err());
            // The refused copy leaves nothing behind.
            let left = std::fs::read_dir(f.dir.join("download")).unwrap().count();
            assert_eq!(left, 0);
            input.publish(&path).unwrap();
            assert_eq!(std::fs::read(&path).unwrap(), scan(1));
            std::fs::remove_file(&path).unwrap();
        }
    }

    #[test]
    fn a_staged_scan_lost_before_submit_comes_from_the_kept_copy() {
        for lose in [true, false] {
            let f = fixture();
            assert!(f.refer());
            match lose {
                true => std::fs::remove_file(&f.staged).unwrap(),
                false => std::fs::write(&f.staged, vec![9; scan(1).len()]).unwrap(),
            }
            let input = f.open().unwrap();
            assert!(!input.shared());
            assert_eq!(input.bytes, scan(1));
            // The job has its own copy from here on.
            assert_eq!(std::fs::read(f.dir.join("page")).unwrap(), scan(1));
            assert_eq!(f.open().unwrap().path, f.dir.join("page"));
        }
    }

    #[test]
    fn a_check_that_does_not_answer_is_given_up() {
        let (hold, held) = std::sync::mpsc::channel::<()>();
        assert_eq!(
            bounded(Duration::from_millis(20), move || held.recv().is_ok()),
            None
        );
        drop(hold);
        assert_eq!(bounded(Duration::from_secs(30), || 7), Some(7));

        // One stall is waited for once, and only by those that share its flag.
        let (stalled, other) = (AtomicBool::new(false), AtomicBool::new(false));
        let (_hold, held) = std::sync::mpsc::channel::<()>();
        let wait = Duration::from_millis(20);
        assert_eq!(ask_once(&stalled, wait, move || held.recv().is_ok()), None);
        let wait = Duration::from_secs(30);
        assert_eq!(ask_once(&stalled, wait, || 7), None);
        assert_eq!(ask_once(&other, wait, || 7), Some(7));
    }

    #[test]
    fn a_relative_staging_tree_is_recorded_as_an_absolute_path() {
        let mut f = fixture();
        let up = "../".repeat(std::env::current_dir().unwrap().components().count() - 1);
        let full = f.scans.staged.take().unwrap();
        f.scans.staged = Some(Path::new(&up).join(full.strip_prefix("/").unwrap()));
        assert!(f.refer());
        let reference = Reference::load(&f.dir).unwrap().unwrap();
        assert!(reference.path.is_absolute());
        assert!(f.open().unwrap().shared());
    }

    #[test]
    fn peeking_never_writes_to_the_job_folder() {
        let f = fixture();
        assert!(f.refer());
        let before = std::fs::read(f.dir.join(REFERENCE)).unwrap();
        let peek = || peek_from(&f.dir, &f.job, &f.scans.kept);
        assert_eq!(peek().unwrap(), (scan(1), None));
        std::fs::remove_file(&f.staged).unwrap();
        assert_eq!(peek().unwrap(), (scan(1), None));
        std::fs::remove_file(&f.kept).unwrap();
        assert!(peek().is_err());
        assert_eq!(std::fs::read(f.dir.join(REFERENCE)).unwrap(), before);
        assert_eq!(std::fs::read_dir(&f.dir).unwrap().count(), 1);
        // A job with its own copy names it.
        let page = f.dir.join("page");
        std::fs::write(&page, scan(1)).unwrap();
        assert_eq!(peek().unwrap(), (scan(1), Some(page)));
    }

    #[test]
    fn with_no_copy_left_the_reference_is_refused_and_the_next_pull_copies() {
        let f = fixture();
        assert!(f.refer());
        std::fs::remove_file(&f.staged).unwrap();
        std::fs::remove_file(&f.kept).unwrap();
        let error = format!("{:#}", f.open().err().unwrap());
        assert!(error.contains("the next pull copies it"), "{error}");
        atomic(&f.staged, &scan(1)).unwrap();
        atomic(&f.kept, &scan(1)).unwrap();
        assert!(!f.refer());
        assert_eq!(kept_page(&f.dir, &f.job, &f.scans).unwrap(), Some(scan(1)));
        // Submit does not use a refused reference either.
        assert!(f.open().is_err());
    }

    #[test]
    fn a_reference_to_another_scan_is_an_error() {
        let f = fixture();
        assert!(f.refer());
        let mut reference = Reference::load(&f.dir).unwrap().unwrap();
        reference.sha256 = "0".repeat(64);
        reference.save(&f.dir).unwrap();
        assert!(f.open().is_err());
        assert!(!f.dir.join("page").exists());
    }
}
