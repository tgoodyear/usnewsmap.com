//! Trusted-friends batch transport. BOINC handles volunteer scheduling;
//! this bridge reserves native work and publishes through ocr-out/ocr-sync.
use anyhow::{bail, ensure, Context};
use chrono::{DateTime, Utc};
use futures::{StreamExt, TryStreamExt};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{File, OpenOptions},
    io::{Read, Write},
    path::{Path, PathBuf},
};
use usnm_core::ids::PageKey;
use usnm_ocr_contract::{
    boinc::{self, Job, ResultManifest},
    message::{OcrMessage, Reason},
    prefetch::ManifestRow,
};
use usnm_ocr_local::{
    self as ocr_local, checks,
    ledger::{self, Queued},
};
use usnm_ocr_worker::{
    engine,
    loc::{ImageSize, ScanFormat},
    prefetch,
};
use usnm_state::state::State;
use usnm_store::{
    retry::{retryable, retrying, Retry},
    ObjectStore,
};

pub mod assess;
pub mod bundle;
pub mod claim;
pub mod cli;
pub mod cloud;
pub mod collect_group;
pub mod controller_retry;
pub mod failed_result;
pub mod gate;
pub mod gold;
pub mod handoff;
pub mod host_trust;
pub mod kept;
pub mod lines;
pub mod memgate;
#[cfg(any(
    target_os = "linux",
    target_os = "macos",
    all(target_os = "windows", target_arch = "x86_64")
))]
pub mod native;
pub mod ndlocr;
pub mod pairlog;
pub mod psu;
pub mod quality;
pub mod qwen;
pub mod readings;
pub mod recall;
pub mod reject;
pub mod retry;
pub mod scan_share;
pub mod scans;
mod selection;
pub mod settle;
pub mod start_failures;
pub mod submit;
pub mod surya;
pub mod trial;
pub mod trust;
pub mod worker;

/// Open a regular file for reading, refusing a symlink.
pub(crate) fn open_regular(path: &Path) -> anyhow::Result<File> {
    ensure!(
        std::fs::symlink_metadata(path)
            .with_context(|| format!("reading {}", path.display()))?
            .file_type()
            .is_file(),
        "not a regular file"
    );
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(rustix::fs::OFlags::NOFOLLOW.bits() as i32);
    }
    let f = options
        .open(path)
        .with_context(|| format!("reading {}", path.display()))?;
    ensure!(f.metadata()?.is_file(), "not a regular file");
    Ok(f)
}

/// Bounded regular-file reads, also used for untrusted volunteer output.
pub fn read(path: &Path, max: usize) -> anyhow::Result<Vec<u8>> {
    let f = open_regular(path)?;
    ensure!(
        f.metadata()?.is_file() && f.metadata()?.len() <= max as u64,
        "file over size limit"
    );
    let mut bytes = Vec::new();
    f.take(max as u64 + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= max, "file over size limit");
    Ok(bytes)
}
/// `bytes` bytes of a regular file, from `offset` on.
pub(crate) fn read_range(path: &Path, offset: u64, bytes: u64) -> anyhow::Result<Vec<u8>> {
    use std::io::Seek as _;
    let mut file = open_regular(path)?;
    file.seek(std::io::SeekFrom::Start(offset))?;
    let mut range = vec![0; usize::try_from(bytes)?];
    file.read_exact(&mut range)?;
    Ok(range)
}
/// As [`read`], for a file the BOINC client may have placed behind a symlink.
#[cfg(any(
    target_os = "linux",
    target_os = "macos",
    all(target_os = "windows", target_arch = "x86_64")
))]
pub(crate) fn read_following(path: &Path, max: usize) -> anyhow::Result<Vec<u8>> {
    let f = File::open(path).with_context(|| format!("reading {}", path.display()))?;
    ensure!(
        f.metadata()?.is_file() && f.metadata()?.len() <= max as u64,
        "file over size limit"
    );
    let mut bytes = Vec::new();
    f.take(max as u64 + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= max, "file over size limit");
    Ok(bytes)
}
pub fn atomic(path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    atomic_with_permissions(path, bytes, None)
}

/// Public BOINC inputs must be readable by the web-server identity before
/// their final names become visible. Journals use the private `atomic` path.
pub(crate) fn atomic_download(path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    let parent = path.parent().context("no parent directory")?;
    public_dirs(parent)?;
    #[cfg(unix)]
    let permissions = {
        use std::os::unix::fs::PermissionsExt;
        Some(std::fs::Permissions::from_mode(0o644))
    };
    // The BOINC server is Linux-only, so `None` is fine on other platforms.
    #[cfg(not(unix))]
    let permissions = None;
    atomic_with_permissions(path, bytes, permissions)
}

/// Gives a download file that is there already, and its directory, the access [`atomic_download`]
/// gives a new one: both gain any missing bits of 0644 and 0755, and the file's bytes, inode and
/// modification time stay.
pub(crate) fn public_download(path: &Path) -> anyhow::Result<()> {
    public_dirs(path.parent().context("no parent directory")?)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let file = open_regular(path)?;
        let mode = file.metadata()?.permissions().mode() & 0o7777;
        if mode & 0o644 != 0o644 {
            file.set_permissions(std::fs::Permissions::from_mode(mode | 0o644))?;
        }
    }
    Ok(())
}

/// Creates missing directories as exactly 0755 whatever the umask, so the
/// web-server identity can traverse new download fan-out directories. Existing
/// directories, including ones made by a concurrent caller, gain any missing
/// 0755 bits; other bits (setgid, group write) stay.
pub(crate) fn public_dirs(dir: &Path) -> anyhow::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let traversable = |d: &Path| -> anyhow::Result<()> {
            let mode = std::fs::metadata(d)?.permissions().mode() & 0o7777;
            if mode & 0o755 != 0o755 {
                std::fs::set_permissions(d, std::fs::Permissions::from_mode(mode | 0o755))?;
            }
            Ok(())
        };
        let mut missing = Vec::new();
        let mut cur = Some(dir);
        while let Some(d) = cur.filter(|d| !d.as_os_str().is_empty() && !d.is_dir()) {
            missing.push(d);
            cur = d.parent();
        }
        let ancestor = cur.filter(|_| !missing.is_empty());
        for d in missing.into_iter().rev() {
            match std::fs::create_dir(d) {
                Ok(()) => {
                    std::fs::set_permissions(d, std::fs::Permissions::from_mode(0o755))?;
                }
                // Another submitter made it, perhaps under its own umask.
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && d.is_dir() => {
                    traversable(d)?;
                }
                Err(e) => return Err(e).with_context(|| format!("creating {}", d.display())),
            }
        }
        // A peer submitter may have just made the first existing ancestor under its
        // umask. Repair it only if it has our new directory's owner, so a directory
        // that belongs to someone else (the project root, say) is left alone.
        if let Some(a) = ancestor {
            use std::os::unix::fs::MetadataExt;
            if std::fs::metadata(a)?.uid() == std::fs::metadata(dir)?.uid() {
                traversable(a)?;
            }
        }
        traversable(dir)?;
    }
    // Other platforms have no mode bits; plain creation is all there is to do.
    #[cfg(not(unix))]
    std::fs::create_dir_all(dir)?;
    Ok(())
}

/// Makes a worker's file in its BOINC slot readable by the host client (0644), or keeps the mode
/// it has if the system refuses the change and the file already grants that. In a container under
/// WSL the slot is a Windows folder whose files show a fixed owner and mode 0777, so a container
/// without `CAP_FOWNER` may not change them, and has no need to. Files the server publishes must
/// get exactly their mode: use [`atomic_with_permissions`] for those.
#[cfg(unix)]
pub(crate) fn slot_readable(file: &File) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt as _;
    let set = file.set_permissions(std::fs::Permissions::from_mode(0o644));
    accept_refusal(file, 0o644, set)
}

/// As [`slot_readable`], for a directory in the slot that any user must be able to empty (0777).
#[cfg(unix)]
pub(crate) fn slot_removable(dir: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt as _;
    let dir = File::open(dir)?;
    let set = dir.set_permissions(std::fs::Permissions::from_mode(0o777));
    accept_refusal(&dir, 0o777, set)
}

/// Turns a refused change to the mode `wanted` into success if the file or directory already
/// grants all of it. Any other result is returned as it is.
#[cfg(unix)]
fn accept_refusal(file: &File, wanted: u32, set: std::io::Result<()>) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt as _;
    if matches!(&set, Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied)
        && file.metadata()?.permissions().mode() & wanted == wanted
    {
        return Ok(());
    }
    set
}

/// Writes a worker's file in its BOINC slot, readable by the host client (see [`slot_readable`])
/// from the moment it appears.
pub(crate) fn atomic_in_slot(path: &Path, bytes: &[u8]) -> anyhow::Result<()> {
    #[cfg(unix)]
    return atomic_prepared(path, bytes, slot_readable);
    #[cfg(not(unix))]
    atomic(path, bytes)
}

/// Writes a file that has exactly `permissions` from the moment it appears.
pub(crate) fn atomic_with_permissions(
    path: &Path,
    bytes: &[u8],
    permissions: Option<std::fs::Permissions>,
) -> anyhow::Result<()> {
    atomic_prepared(path, bytes, |f| {
        permissions.map_or(Ok(()), |p| f.set_permissions(p))
    })
}

/// Writes a temporary file, applies `prepare` to it, then gives it its final name.
fn atomic_prepared(
    path: &Path,
    bytes: &[u8],
    prepare: impl FnOnce(&File) -> std::io::Result<()>,
) -> anyhow::Result<()> {
    let parent = path.parent().context("no parent directory")?;
    std::fs::create_dir_all(parent)?;
    let mut f = tempfile::NamedTempFile::new_in(parent)?;
    f.write_all(bytes)?;
    prepare(f.as_file())?;
    f.as_file().sync_all()?;
    f.persist(path).map_err(|e| e.error)?;
    // Windows can't open a directory as a file, so its entry isn't synced there.
    #[cfg(unix)]
    File::open(parent)?.sync_all()?;
    Ok(())
}

/// Serializes local journal mutations. Kernel lock disappears after a crash.
pub struct Lock {
    _file: File,
}
impl Lock {
    pub fn take(root: &Path) -> anyhow::Result<Self> {
        std::fs::create_dir_all(root)?;
        let f = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(root.join(".lock"))?;
        f.try_lock().map_err(|error| match error {
            std::fs::TryLockError::WouldBlock => anyhow::Error::new(LockHeld),
            std::fs::TryLockError::Error(error) => anyhow::Error::from(error)
                .context("another BOINC bridge process owns this state directory"),
        })?;
        Ok(Self { _file: f })
    }

    /// [`Lock::take`] for a short change that may meet another process at work: asks again until
    /// `wait` is over, then fails as `take` does. Blocks the thread while it waits.
    pub fn take_within(root: &Path, wait: std::time::Duration) -> anyhow::Result<Self> {
        let deadline = std::time::Instant::now() + wait;
        loop {
            match Self::take(root) {
                Err(error) if error.is::<LockHeld>() && std::time::Instant::now() < deadline => {
                    std::thread::sleep(std::time::Duration::from_millis(100));
                }
                taken => return taken,
            }
        }
    }

    /// [`Lock::take_within`] for the steps of a submit, which have [`SUBMIT_WAIT`]. Gives the
    /// thread back while it waits, so a holder in the same task can finish and let go.
    pub(crate) async fn take_for_submit(root: &Path) -> anyhow::Result<Self> {
        let deadline = tokio::time::Instant::now() + SUBMIT_WAIT;
        loop {
            match Self::take(root) {
                Err(error) if error.is::<LockHeld>() && tokio::time::Instant::now() < deadline => {
                    tokio::time::sleep(std::time::Duration::from_millis(100)).await;
                }
                taken => return taken,
            }
        }
    }
}

/// How long a submit waits for a state directory that another process is changing. The others
/// hold it for one page's or one step's bundles, seconds each, and a submit that gives up leaves
/// all its remaining units for the next round, half an hour later.
pub(crate) const SUBMIT_WAIT: std::time::Duration = std::time::Duration::from_secs(60);

/// Another process holds a state directory's lock.
#[derive(Debug)]
struct LockHeld;
impl std::fmt::Display for LockHeld {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("another BOINC bridge process owns this state directory")
    }
}
impl std::error::Error for LockHeld {}

impl Drop for Lock {
    fn drop(&mut self) {
        // A concurrent fork can retain this open file description until exec.
        // Closing only our descriptor would leave its lock held in that child.
        let _ = self._file.unlock();
    }
}

#[cfg(unix)]
pub(crate) struct ProcessGroup(rustix::process::Pid);

#[cfg(unix)]
impl ProcessGroup {
    pub(crate) fn new(id: Option<u32>) -> anyhow::Result<Self> {
        Ok(Self(
            id.and_then(|id| i32::try_from(id).ok())
                .and_then(rustix::process::Pid::from_raw)
                .context("child process group missing")?,
        ))
    }

    pub(crate) fn kill(&self) -> anyhow::Result<()> {
        match rustix::process::kill_process_group(self.0, rustix::process::Signal::KILL) {
            Ok(()) | Err(rustix::io::Errno::SRCH) => Ok(()),
            Err(error) => Err(error).context("could not stop child process group"),
        }
    }
}

#[cfg(unix)]
impl Drop for ProcessGroup {
    fn drop(&mut self) {
        if let Err(error) = self.kill() {
            eprintln!("{error:#}");
        }
    }
}

/// `path` without the `\\?\` prefix that `canonicalize` gives on Windows, where a program's
/// working directory and arguments don't take it. Any other path is returned as it is.
pub(crate) fn plain_path(path: std::path::PathBuf) -> std::path::PathBuf {
    #[cfg(windows)]
    {
        let text = path.to_string_lossy();
        if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
            return std::path::PathBuf::from(format!(r"\\{rest}"));
        }
        if let Some(rest) = text.strip_prefix(r"\\?\") {
            // Only a drive path: other verbatim paths (devices, volumes by GUID) stay as they are.
            let bytes = rest.as_bytes();
            if bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && &bytes[1..3] == b":\\" {
                return std::path::PathBuf::from(rest);
            }
        }
    }
    path
}

/// Starts a command in a process group of its own where the platform has them, so a stop
/// reaches its children. A no-op elsewhere.
pub(crate) trait OwnProcessGroup {
    fn in_own_process_group(&mut self) -> &mut Self;
}

impl OwnProcessGroup for std::process::Command {
    fn in_own_process_group(&mut self) -> &mut Self {
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt as _;
            self.process_group(0);
        }
        self
    }
}

#[cfg(test)]
mod lock_tests {
    use super::*;

    #[test]
    fn dropping_owner_unlocks_even_with_an_inherited_descriptor() {
        let dir = tempfile::tempdir().unwrap();
        let owner = Lock::take(dir.path()).unwrap();
        // dup and fork share the same open file description and flock lifetime.
        let inherited = owner._file.try_clone().unwrap();
        assert!(Lock::take(dir.path()).is_err());
        drop(owner);
        let next = Lock::take(dir.path()).unwrap();
        drop(inherited);
        assert!(Lock::take(dir.path()).is_err());
        drop(next);
        assert!(Lock::take(dir.path()).is_ok());
    }

    #[test]
    fn a_patient_taker_gets_the_lock_once_it_is_free_and_gives_up_when_it_is_not() {
        let dir = tempfile::tempdir().unwrap();
        let owner = Lock::take(dir.path()).unwrap();
        let error = Lock::take_within(dir.path(), std::time::Duration::from_millis(150))
            .err()
            .unwrap();
        assert!(error.to_string().contains("owns this state directory"));
        let root = dir.path().to_path_buf();
        let waiter = std::thread::spawn(move || {
            Lock::take_within(&root, std::time::Duration::from_secs(30)).is_ok()
        });
        std::thread::sleep(std::time::Duration::from_millis(50));
        drop(owner);
        assert!(waiter.join().unwrap());
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    Prepared,
    Reserved,
    Submitting,
    Submitted,
    Published,
    Failed,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Record {
    pub job: Job,
    pub plan: String,
    pub stage: Stage,
    /// Fixed once, so interrupted publishing uses the same native object paths.
    pub stamp: String,
    pub error: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub terminal: Option<TerminalFailure>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry: Option<retry::Retry>,
    /// For a job that came off the work queues (`claim`): the ledger row the
    /// queue message was written with, which the result is imported against.
    /// An explicit cohort has none, and `queued` makes its row.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ledger: Option<LedgerRow>,
    /// The OCR bundle (#1059) this page was submitted in, on the BOINC server's copy of the
    /// record only: its workunit is the bundle's, `usnm_ocrb_<bundle>`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bundle: Option<String>,
    /// The bundle this page failed in and was taken out of, to be submitted alone. Such a page
    /// never goes into another bundle. It is set when the page failed by itself in a bundle
    /// whose result was otherwise readable (the page is the suspect), or when a bundle failed
    /// as a whole for a page that had already left one that way (`left_bundle`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unbundled: Option<String>,
    /// The bundle this page was taken out of when that bundle failed as a whole (its workunit
    /// failed or returned nothing, or its result was unreadable or rejected), so the page is
    /// not a suspect: it may join one more bundle. If a bundle fails as a whole for it again,
    /// it is marked `unbundled` and goes alone from then on.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub left_bundle: Option<String>,
    /// Why the result was kept but not published: its trust scope is held (#835). The feed
    /// treats such a job as settled; collecting it again once the hold is lifted publishes it
    /// and clears this.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub held: Option<String>,
    /// Where the result ran (#1956): the BOINC host and its platform family, saved before the
    /// ALTO is put so a re-run publishes the same bytes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<Origin>,
    /// How the engine ended a page that failed for good (#1869): its class, exit status or
    /// signal and the end of its stderr, or the class `no_output` for a unit that returned no
    /// files. `collect` sets it once, when it first marks the job failed, from what the server
    /// read in the database ([`failed_result`]); it is absent when the server sent nothing.
    /// Private, like the rest of the record.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub engine_failure: Option<usnm_ocr_worker::engine::EngineFailure>,
    /// BOINC's `result.exit_status` for the result that ended the unit (#1869): the task's
    /// status as the client reported it, which is not the engine's. Set with `engine_failure`,
    /// and absent when the server sent none.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result_exit_status: Option<i32>,
    /// For a column-cut job of a page on the plan's pinned re-read list (#2122): the list's
    /// sha256. `import` publishes it in the ALTO as the `usnm_column_cut_reread` note, which
    /// `ocr-sync` stores on the page's row, and the release serves the marked read over the
    /// page's other reads. Set when the job is exported and never changed; a retry keeps it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reread: Option<String>,
    /// The commit of the build that made this job (`gate::exporter_build`), so the jobs of one
    /// build can be found if a worker refuses them. Absent on a record made before the field, or
    /// with its setting off; nothing depends on it to read or publish a job.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exporter_build: Option<String>,
}

/// The host a result came from, as `collect` was told it.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Origin {
    /// The BOINC host id of the canonical result.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<u64>,
    /// `amd64` or `arm64`, from the host row (`host_trust::family`), not the app version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform_family: Option<String>,
    /// Set when the ALTO is put: from then on the origin is frozen, absent entries included, so
    /// a re-run after a partial publication writes the same bytes.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub sealed: bool,
}

/// Saves where `id`'s result ran, before it is published. A value given replaces the one
/// saved; one not given keeps it, except that a new host drops the old host's family. Once the
/// ALTO is put, the origin is sealed and this changes nothing. A published record is left as it is. A host of 0 is none.
pub fn set_origin(
    root: &Path,
    id: &str,
    host: Option<u64>,
    family: Option<host_trust::Family>,
) -> anyhow::Result<()> {
    let host = host.filter(|h| *h > 0);
    if host.is_none() && family.is_none() {
        return Ok(());
    }
    let _lock = Lock::take(root)?;
    let mut record = load(root, id)?;
    if record.stage == Stage::Published {
        return Ok(());
    }
    let mut origin = record.origin.clone().unwrap_or_default();
    if origin.sealed {
        return Ok(());
    }
    if host.is_some() {
        // A different host is a different platform until its own family is given.
        if origin.host.is_some() && origin.host != host {
            origin.platform_family = None;
        }
        origin.host = host;
    }
    if let Some(family) = family {
        origin.platform_family = Some(family.as_str().to_owned());
    }
    if record.origin.as_ref() != Some(&origin) {
        record.origin = Some(origin);
        save(root, &record)?;
    }
    Ok(())
}

/// `collect` found the job's workunit failed for good and its journal now says so. The page
/// is handled, not published, so this is still an error. The command ends with
/// `TERMINAL_RECORDED_EXIT`, which tells the hand-off job this apart from a collect that
/// could not do its work (#2518). No other error of `collect` has this type.
#[derive(Debug)]
pub struct TerminalRecorded;

impl std::fmt::Display for TerminalRecorded {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("BOINC terminal failure")
    }
}

impl std::error::Error for TerminalRecorded {}

/// The exit status of `usnm-boinc collect` for `TerminalRecorded`.
pub const TERMINAL_RECORDED_EXIT: i32 = 10;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TerminalFailure {
    pub error_mask: Option<u32>,
    pub no_output_files: bool,
    pub marker_sha256: Option<String>,
}

impl TerminalFailure {
    pub fn from_marker(marker: Option<&[u8]>) -> Self {
        Self {
            error_mask: terminal_mask(marker),
            no_output_files: marker.is_none(),
            marker_sha256: marker.map(boinc::sha256),
        }
    }

    pub fn retryable(&self) -> bool {
        if self.no_output_files {
            self.error_mask.is_none() && self.marker_sha256.is_none()
        } else {
            self.error_mask.is_some_and(|mask| mask != 0)
                && self.marker_sha256.as_deref().is_some_and(boinc::is_sha256)
        }
    }
}
/// A native ledger row as a claim carries it (`ledger::Queued` with its
/// times as RFC 3339 text).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LedgerRow {
    pub batch_version: u16,
    pub reason: String,
    pub language: String,
    pub plan: String,
    pub attempt: u32,
    pub request_day: Option<String>,
    pub queued_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_message_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_run: Option<String>,
    /// The re-read list's sha256 when the row reserves a column-cut re-read (#2122).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub column_cut_reread: Option<String>,
    /// A marked row's message score (`Queued::message_score`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message_score: Option<f64>,
}
impl LedgerRow {
    pub fn from_queued(q: &Queued) -> Self {
        Self {
            batch_version: q.batch_version,
            reason: q.reason.clone(),
            language: q.language.clone(),
            plan: q.plan.clone(),
            attempt: q.attempt,
            request_day: q.request_day.map(|d| d.to_string()),
            retry_run: q.retry_run.clone(),
            column_cut_reread: q.column_cut_reread.clone(),
            message_score: q.message_score,
            retry_message_at: q
                .retry_message_at
                .map(|at| at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true)),
            queued_at: q
                .queued_at
                .to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
        }
    }
    pub fn to_queued(&self, doc_id: &str, batch: &str) -> anyhow::Result<Queued> {
        Ok(Queued {
            doc_id: doc_id.into(),
            batch: batch.into(),
            batch_version: self.batch_version,
            reason: self.reason.clone(),
            language: self.language.clone(),
            plan: self.plan.clone(),
            attempt: self.attempt,
            request_day: self.request_day.as_deref().map(str::parse).transpose()?,
            retry_run: self.retry_run.clone(),
            column_cut_reread: self.column_cut_reread.clone(),
            message_score: self.message_score,
            queued_at: DateTime::parse_from_rfc3339(&self.queued_at)?.with_timezone(&Utc),
            retry_message_at: self
                .retry_message_at
                .as_deref()
                .map(DateTime::parse_from_rfc3339)
                .transpose()?
                .map(|at| at.with_timezone(&Utc)),
        })
    }
}
impl Record {
    /// Whether this is an exact-only job (#2600) that the server settles as failed for an
    /// exact-identity retry instead of submitting: a first attempt that came off the work
    /// queues, so its plan can dead-letter it. Not one of an explicit cohort, as a failed record
    /// would stop its plan's tick, and not a retry: every child has a ledger row, even one of a
    /// cohort, so its ledger says nothing about its plan. Their submit fails instead.
    pub fn settles_exact_only(&self) -> anyhow::Result<bool> {
        Ok(self.settles_unsent() && self.job.exact_only()?)
    }

    /// Whether the plan can dead-letter this job when it fails without a workunit
    /// ([`Self::settles_exact_only`]).
    pub(crate) fn settles_unsent(&self) -> bool {
        self.retry.is_none() && self.ledger.is_some()
    }

    /// Whether the job was taken out of a bundle, whose workunit was made and may have results.
    pub(crate) fn was_bundled(&self) -> bool {
        self.unbundled.is_some() || self.left_bundle.is_some()
    }

    pub fn queued(&self) -> anyhow::Result<Queued> {
        let key = self.job.message.key()?;
        if let Some(row) = &self.ledger {
            return row.to_queued(&key.doc_id(), &self.job.message.batch);
        }
        Ok(Queued {
            doc_id: key.doc_id(),
            batch: self.job.message.batch.clone(),
            batch_version: self.job.batch_version,
            reason: self.job.message.reason.as_str().into(),
            language: self.job.message.language.clone(),
            plan: self.plan.clone(),
            attempt: self.job.attempt + 1,
            request_day: None,
            retry_message_at: None,
            retry_run: None,
            // A manifest-fed re-read writes its mark into the reservation, so only output
            // marked with the same list settles it.
            column_cut_reread: self.reread.clone(),
            message_score: self.reread.as_ref().and(self.job.message.score),
            queued_at: DateTime::parse_from_rfc3339(&self.job.message.queued_at)?
                .with_timezone(&Utc),
        })
    }
    /// The BOINC workunit this page runs in: its own, or its bundle's.
    pub fn workunit(&self) -> String {
        match &self.bundle {
            Some(bundle) => usnm_ocr_contract::boinc::bundle::workunit(bundle),
            None => self.job.workunit(),
        }
    }
    pub fn paths(&self) -> anyhow::Result<(String, String)> {
        let key = self.job.message.key()?;
        // Short IDs keep native filenames compact. put_same refuses differing
        // bytes at an existing path, so a collision fails rather than overwrites.
        Ok((
            format!(
                "alto/{}.boinc-{}.{}.xml",
                key.doc_id(),
                &self.job.id[..12],
                self.stamp
            ),
            format!(
                "pages/{}_{}_ed-{}.boinc-{}.{}.parquet",
                key.lccn,
                key.date,
                key.edition,
                &self.job.id[..12],
                self.stamp
            ),
        ))
    }
}
fn dir(root: &Path, id: &str) -> anyhow::Result<PathBuf> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    Ok(root.join("jobs").join(id))
}
pub fn load(root: &Path, id: &str) -> anyhow::Result<Record> {
    let record: Record = serde_json::from_slice(&read(
        &dir(root, id)?.join("record.json"),
        boinc::MAX_REQUEST * 2,
    )?)?;
    record.job.validate()?;
    retry::validate(&record)?;
    ensure!(record.job.id == id, "journal identity mismatch");
    ensure!(
        record
            .engine_failure
            .as_ref()
            .is_none_or(usnm_ocr_worker::engine::EngineFailure::is_valid),
        "invalid engine failure in the journal record"
    );
    Ok(record)
}
pub fn save(root: &Path, record: &Record) -> anyhow::Result<()> {
    atomic(
        &dir(root, &record.job.id)?.join("record.json"),
        &serde_json::to_vec_pretty(record)?,
    )
}
pub fn records(root: &Path) -> anyhow::Result<Vec<Record>> {
    let path = root.join("jobs");
    if !path.exists() {
        return Ok(vec![]);
    }
    let mut out = Vec::new();
    for e in std::fs::read_dir(path)? {
        let e = e?;
        if e.file_type()?.is_dir() {
            let id = e
                .file_name()
                .into_string()
                .map_err(|_| anyhow::anyhow!("invalid journal directory"))?;
            out.push(load(root, &id)?);
        }
    }
    out.sort_by(|a, b| a.job.id.cmp(&b.job.id));
    Ok(out)
}

/// Find a full-resolution cached page in either set. Never fetches from LoC.
/// Whether `batch` is one of Penn State's (`psu_...`, #1592). Its pages' `doc_id`s look like
/// LoC's, so the batch name is what tells them apart.
pub fn is_psu_batch(batch: &str) -> bool {
    batch.starts_with(usnm_core::ids::PSU_BATCH_PREFIX)
}

/// Whether the job reads a Penn State scan (#1592).
pub fn is_psu(job: &Job) -> bool {
    is_psu_batch(&job.message.batch)
}

/// Where a page's full-resolution cached scan is, in either set.
fn cached_path(scans: &Path, row: &ManifestRow) -> Option<(PathBuf, ScanFormat)> {
    for set in ["keep", "buffer"] {
        for format in [ScanFormat::Jp2, ScanFormat::Jpeg] {
            let path = prefetch::page_path(
                &scans.join(set),
                &row.batch,
                &row.lccn,
                row.date,
                row.edition,
                row.seq,
                ImageSize::Full,
                format,
            );
            if path.exists() {
                return Some((path, format));
            }
        }
    }
    None
}

fn cached(scans: &Path, row: &ManifestRow) -> anyhow::Result<(Vec<u8>, prefetch::Sidecar)> {
    let (path, format) =
        cached_path(scans, row).context("selected page has no full-resolution cached scan")?;
    let bytes = read(&path, boinc::MAX_SCAN)?;
    let side: prefetch::Sidecar =
        serde_json::from_slice(&read(&prefetch::sidecar_path(&path), 64 * 1024)?)?;
    ensure!(
        side.doc_id == row.doc_id
            && side.batch == row.batch
            && side.batch_version == row.batch_version
            && side.resolution == "full"
            && side.format == format.name()
            && prefetch::matches_sidecar(&bytes, &side),
        "cached scan does not match its manifest/sidecar"
    );
    Ok((bytes, side))
}
/// Most scans an export reads and checks side by side.
const SCANS_TOGETHER: usize = 8;
/// Most bytes of scans it holds at once, unless one scan alone is larger: the cloud hand-off
/// job has 1 GiB of memory in all, and a scan can be [`boinc::MAX_SCAN`].
const SCAN_BYTES_TOGETHER: u64 = 256 * 1024 * 1024;

/// How many of the first `sizes` go in one group: up to [`SCANS_TOGETHER`] scans and
/// [`SCAN_BYTES_TOGETHER`] bytes, and always at least one.
fn scans_in_group(sizes: impl Iterator<Item = u64>) -> usize {
    let mut bytes = 0u64;
    sizes
        .take(SCANS_TOGETHER)
        .take_while(|size| {
            bytes = bytes.saturating_add(*size);
            bytes <= SCAN_BYTES_TOGETHER
        })
        .count()
        .max(1)
}

/// The next group of pages to read together, taken off the front of `rest`. A scan that isn't
/// there counts as empty: [`cached`] reports it.
fn next_scans<'a>(
    scans: &Path,
    rest: &mut &'a [(String, ManifestRow)],
) -> Option<&'a [(String, ManifestRow)]> {
    if rest.is_empty() {
        return None;
    }
    let sizes = rest.iter().map(|(_, row)| {
        cached_path(scans, row)
            .and_then(|(path, _)| std::fs::metadata(path).ok())
            .map_or(0, |found| found.len())
    });
    let (group, after) = rest.split_at(scans_in_group(sizes));
    *rest = after;
    Some(group)
}

/// What [`cached`] gives for each page's row, in order, one thread a page: the checksums take
/// most of an export's time.
fn cached_together(
    scans: &Path,
    pages: &[(String, ManifestRow)],
) -> Vec<anyhow::Result<(Vec<u8>, prefetch::Sidecar)>> {
    std::thread::scope(|scope| {
        let readers: Vec<_> = pages
            .iter()
            .map(|(_, row)| scope.spawn(move || cached(scans, row)))
            .collect();
        readers
            .into_iter()
            .map(|reader| {
                reader
                    .join()
                    .unwrap_or_else(|_| bail!("reading a scan panicked"))
            })
            .collect()
    })
}
/// The rows `export` builds queue-fed jobs from: one per selected page, from its claim file,
/// with the claims by doc id. The scan is then found and checked against its sidecar (doc id,
/// batch, batch version, checksum) as a manifest page's is.
fn claimed_rows<'a>(
    dir: &Path,
    batch_of: impl Fn(&str) -> &'a str,
    selected: &BTreeSet<String>,
) -> anyhow::Result<(Vec<ManifestRow>, BTreeMap<String, claim::Claim>)> {
    let mut claims = BTreeMap::new();
    let rows = selected
        .iter()
        .map(|page| {
            let key: PageKey = page.parse()?;
            let claim = claim::read_local(dir, &key.doc_id())?;
            let message = claim.message()?;
            ensure!(
                message.page == *page
                    && message.batch == batch_of(page)
                    && message.language == claim.ledger.language,
                "the claim for {} is not this page and batch's queue message and ledger row",
                key.doc_id()
            );
            let row = ManifestRow::new(
                &key,
                &message.batch,
                claim.ledger.batch_version,
                Some(message.language.clone()),
                "claim",
                message.score.unwrap_or(0.0),
            );
            claims.insert(key.doc_id(), claim);
            Ok(row)
        })
        .collect::<anyhow::Result<_>>()?;
    Ok((rows, claims))
}
/// A deadline retry's failed job id, recorded deadline, column cut and re-read mark.
type DeadlineRetry = (String, u32, bool, Option<String>);

/// The selected pages that `opts.deadline_retries` retry with another deadline (#1417), with
/// the failed job, the recorded deadline, the failed job's column cut and its re-read mark.
/// Each retry is checked against its failed journal (this plan's, failed, queue-fed) and the
/// page's claim, which its record names by message.
fn deadline_retries(
    opts: &ExportOptions,
    selected: &BTreeSet<String>,
    claims: Option<&BTreeMap<String, claim::Claim>>,
) -> anyhow::Result<BTreeMap<String, DeadlineRetry>> {
    let mut retried = BTreeMap::new();
    for id in &opts.deadline_retries {
        let failed = load(&opts.root, id)
            .with_context(|| format!("no journal for deadline-retried job {id}"))?;
        ensure!(
            failed.plan == opts.plan
                && failed.stage == Stage::Failed
                && failed.ledger.is_some()
                && failed.retry.is_none(),
            "deadline-retried job {id} is not a failed queue-fed job of this plan"
        );
        let page = &failed.job.message.page;
        if !selected.contains(page) {
            continue;
        }
        let doc_id = failed.job.message.key()?.doc_id();
        let claim = claims
            .and_then(|claims| claims.get(&doc_id))
            .with_context(|| format!("a deadline retry needs the claim for {doc_id} (--claims)"))?;
        let sha = boinc::sha256(claim.text.as_bytes());
        let path = dir(&opts.root, id)?
            .join("deadline-retry")
            .join(format!("{sha}.json"));
        let record: claim::DeadlineRetry = serde_json::from_slice(
            &read(&path, 64 * 1024)
                .with_context(|| format!("no deadline retry of job {id} for {doc_id}'s claim"))?,
        )?;
        record.check(&failed, claim)?;
        ensure!(
            retried
                .insert(
                    page.clone(),
                    (
                        id.clone(),
                        record.timeout_secs,
                        failed.job.engine.column_cut,
                        failed.reread.clone(),
                    ),
                )
                .is_none(),
            "two deadline retries for {page}"
        );
    }
    Ok(retried)
}
#[derive(Debug, Clone)]
pub struct ExportOptions {
    pub manifest: PathBuf,
    pub pages: PathBuf,
    pub batch: String,
    pub scans: PathBuf,
    pub root: PathBuf,
    pub plan: String,
    pub image: String,
    pub timeout_secs: u32,
    /// A directory of `claim` files, one per selected page
    /// (`<doc_id>.json`): the pages came off the work queues, so each job
    /// carries its queue message and ledger row instead of a new one.
    pub claims: Option<PathBuf>,
    /// Dead-lettered jobs of this plan whose page an operator retries with another page
    /// deadline (#1417): each one's journal, and its `deadline-retry/<message_sha256>.json`
    /// for the selected page's claim, are under `root`. That page's job takes the recorded
    /// deadline. A job whose page isn't selected is passed over.
    pub deadline_retries: Vec<String>,
    /// With `claims`, each selected page's base batch, in place of `batch` (which is then
    /// empty): a text file of `<page key> <base batch>` lines, one for each page in `pages`
    /// and no other (#2387). Queued pages come about 2.5 to a base batch, and every export
    /// run loads the whole ledger; with this, one run takes a tick's
    /// pages whatever their batches. Each page's claim must still name the batch given here.
    pub page_batches: Option<PathBuf>,
    /// Read only the page's lines in this language, one LoC ALTO line box at a time, with the
    /// language's line route (#1621): `chr`. Needs `loc_alto` or `line_boxes`; not for queue-fed
    /// pages.
    pub line_read: Option<String>,
    /// LoC's bulk OCR, unpacked: `<lccn>/<yyyy>/<mm>/<dd>/ed-<n>/seq-<m>/ocr.xml`. With
    /// `line_boxes` it is only checked: a page LoC holds is refused.
    pub loc_alto: Option<PathBuf>,
    /// With `line_read`, for pages with no LoC text (#1622): the line finder's boxes,
    /// `<dir>/ghn/<local id>/boxes.jsonl` (`lines::boxes`). Every selected page is then a GHN
    /// page, by its wire key (`usnm_core::page_id::GHN_WIRE_PREFIX`), and no native ledger row
    /// is reserved for it: these pages are not in the search pipeline yet.
    pub line_boxes: Option<PathBuf>,
    /// With `line_read`: read each word in its script (#1666), the line model on the line and
    /// the English model on the words that are Latin, under profile `chr_phoenix+eng` and rule
    /// `line-merge-v2`. Without it the line job is the one of #1621, `chr_phoenix` alone.
    pub line_words: bool,
    /// Every job reads its page in column strips cut at the gutters (#2467, the job's
    /// `engine.column_cut`). Tesseract page jobs only: not with `line_read`, and a page whose
    /// language routes to another engine fails the export. A page this plan journaled already
    /// keeps the job it was exported with.
    pub column_cut: bool,
    /// With `column_cut`: the selected pages on the plan's pinned re-read list (#2122), as a
    /// file of canonical page keys like `pages`, each one among them, and the list's sha256.
    /// The scheduler checks the whole list against the sha256 it pins; the export takes the
    /// pages it is given and records the sha256. A new job for one of these pages carries the
    /// sha256 in [`Record::reread`]; a journaled job keeps what it was exported with.
    /// The scheduler passes it for every export of a plan with a list, the file empty when
    /// none of the selected pages is listed. A queue-fed page's reservation must carry the
    /// mark this gives it, and without it no reservation may be marked.
    pub reread_pages: Option<(PathBuf, String)>,
    /// Leave each new job's scan out of its directory. Every scan is still read and checked
    /// against its sidecar. For a caller that submits from the scans themselves and would
    /// delete the copies at once. A later export of a waiting job without this flag doesn't add
    /// the copy, as it never has where the caller deleted it.
    pub no_page_copy: bool,
}
/// The page keys of `ExportOptions::reread_pages` (#2122): one canonical page key a line, none
/// twice, each one among `selected`, and a sha256 of 64 lowercase hex digits. The file may be
/// empty: the export still knows the plan's list, so it refuses a page reserved under another.
pub fn read_reread_pages(
    path: &Path,
    sha256: &str,
    selected: &BTreeSet<String>,
) -> anyhow::Result<BTreeSet<String>> {
    ensure!(
        boinc::is_sha256(sha256),
        "the re-read list's sha256 must be 64 lowercase hex digits"
    );
    let mut pages = BTreeSet::new();
    for line in String::from_utf8(read(path, 64 * 1024)?)?.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let key: PageKey = line
            .parse()
            .with_context(|| format!("the re-read pages hold `{line}`, not a page key"))?;
        ensure!(
            key.to_string() == line,
            "the re-read pages hold `{line}`, not a canonical page key"
        );
        ensure!(
            selected.contains(line),
            "the re-read pages name {line}, which --pages does not select"
        );
        ensure!(
            pages.insert(line.to_owned()),
            "the re-read pages name {line} twice"
        );
    }
    Ok(pages)
}
/// `ExportOptions::page_batches`: {page key: base batch} from `<page key> <base batch>` lines.
/// A page named twice, a line of another shape or an invalid batch name is refused.
fn read_page_batches(path: &Path) -> anyhow::Result<BTreeMap<String, String>> {
    let mut batches = BTreeMap::new();
    for line in String::from_utf8(read(path, 128 * 1024)?)?.lines() {
        let mut fields = line.split_whitespace();
        let (Some(page), Some(batch), None) = (fields.next(), fields.next(), fields.next()) else {
            ensure!(
                line.trim().is_empty(),
                "--page-batches lines are `<page key> <base batch>`"
            );
            continue;
        };
        ensure!(
            usnm_ocr_contract::message::is_base_batch_name(batch),
            "invalid base batch for {page}"
        );
        ensure!(
            !is_psu_batch(batch),
            "{page} is in a Penn State batch; its pages are exported with --batch"
        );
        ensure!(
            batches.insert(page.to_owned(), batch.to_owned()).is_none(),
            "--page-batches names {page} twice"
        );
    }
    Ok(batches)
}
/// The Tesseract models the worker image holds, from the model lock.
pub fn installed_models() -> BTreeSet<String> {
    engine::MODELS_LOCK
        .lines()
        .filter(|s| !s.starts_with('#'))
        .filter_map(|s| s.split_whitespace().next())
        .filter_map(|s| s.strip_prefix("tessdata/")?.strip_suffix(".traineddata"))
        .map(str::to_owned)
        .collect()
}
/// Why an export may not read a queued page with the column-cut re-read mark `reserved` (#2122), if
/// it may not. `list` is the sha256 of the export's re-read list, and `expected` is the mark that
/// this list gives the page.
fn not_this_exports(
    reserved: Option<&str>,
    column_cut: bool,
    list: Option<&str>,
    expected: Option<&str>,
) -> Option<String> {
    if reserved.is_some() && !column_cut {
        return Some(
            "it is reserved as a column-cut re-read, and this export has no --column-cut".into(),
        );
    }
    match (reserved, list) {
        // The reservation and the list agree: a listed page is reserved under this list, and no
        // page is reserved under another one.
        (_, Some(list)) => (reserved != expected).then(|| {
            format!(
                "it is reserved with column-cut re-read mark {reserved:?}, but this export's re-read list {list} gives {expected:?}"
            )
        }),
        // The plan has no list, so a marked reservation is another list's.
        (Some(_), None) => {
            Some("it is reserved as a column-cut re-read, but this export has no re-read list".into())
        }
        (None, None) => None,
    }
}
/// Export a small, explicitly allocated cohort and register native requests.
pub async fn export(
    opts: &ExportOptions,
    state: &State,
    curated: &dyn ObjectStore,
    reference: &dyn ObjectStore,
) -> anyhow::Result<Vec<String>> {
    ensure!(
        opts.plan.len() <= 64
            && !opts.plan.is_empty()
            && opts
                .plan
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'-'),
        "invalid plan id"
    );
    let page_batches = match &opts.page_batches {
        Some(path) => {
            ensure!(
                opts.batch.is_empty() && opts.claims.is_some() && opts.line_read.is_none(),
                "--page-batches is for queue-fed pages (--claims), in place of --batch"
            );
            Some(read_page_batches(path)?)
        }
        None => {
            ensure!(
                usnm_ocr_contract::message::is_base_batch_name(&opts.batch),
                "invalid base batch"
            );
            None
        }
    };
    // Penn State's pages (#1592) are not in the search pipeline yet: a cohort of their own, read
    // whole, with no queue message, ledger row or published title behind them.
    let psu = is_psu_batch(&opts.batch);
    ensure!(
        !psu || (opts.claims.is_none()
            && opts.deadline_retries.is_empty()
            && opts.line_read.is_none()
            && !opts.column_cut),
        "a Penn State batch is exported as whole pages of an explicit cohort"
    );
    // Its jobs carry no scan.json to find the scan by again.
    ensure!(
        !(psu && opts.no_page_copy),
        "a Penn State batch is exported with its page copies"
    );
    if let Some(language) = &opts.line_read {
        ensure!(
            boinc::LINE_LANGUAGES.contains(&language.as_str()),
            "no line route for {language}"
        );
        ensure!(
            opts.loc_alto.is_some() || opts.line_boxes.is_some(),
            "a line read needs LoC's ALTO or the line finder's boxes"
        );
        ensure!(
            opts.claims.is_none() && opts.deadline_retries.is_empty(),
            "a line read is for cohort pages, not queue-fed ones"
        );
    }
    ensure!(
        opts.line_boxes.is_none() || opts.line_read.is_some(),
        "the line finder's boxes are for a line read"
    );
    ensure!(
        !opts.column_cut || opts.line_read.is_none(),
        "the column cut is for page jobs, not a line read"
    );
    ensure!(
        opts.reread_pages.is_none() || opts.column_cut,
        "a re-read list is for a column-cut plan"
    );
    let _lock = Lock::take(&opts.root)?;
    // A page this plan journaled already keeps the deadline it was exported with, so a resumed
    // export builds the same job, whatever --timeout-secs is now (#1159). A page journaled
    // again with another deadline (#1417) keeps its latest message's: the greatest
    // (`queued_at`, deadline), where a `queued_at` that doesn't parse sorts first and the longer
    // deadline breaks a tie, so the choice never depends on directory order. Its column cut
    // (#2122) is kept with the deadline, so a resumed export with another --column-cut builds
    // the same job rather than a second one for the page.
    #[allow(clippy::type_complexity)]
    let mut kept: BTreeMap<String, (Option<chrono::DateTime<chrono::FixedOffset>>, u32, bool)> =
        BTreeMap::new();
    // The (page, `queued_at`) of each message this plan has a job for past `prepared`: its
    // ledger row was checked before the job was reserved.
    let mut reserved = BTreeSet::new();
    if let Ok(entries) = std::fs::read_dir(opts.root.join("jobs")) {
        for entry in entries.flatten() {
            let id = entry.file_name().to_string_lossy().into_owned();
            if let Ok(old) = load(&opts.root, &id) {
                let at = chrono::DateTime::parse_from_rfc3339(&old.job.message.queued_at).ok();
                if old.plan == opts.plan {
                    if old.stage != Stage::Prepared {
                        let message = &old.job.message;
                        reserved.insert((message.page.clone(), message.queued_at.clone()));
                    }
                    let this = (at, old.job.engine.timeout_secs, old.job.engine.column_cut);
                    let latest = kept.entry(old.job.message.page.clone()).or_insert(this);
                    if this > *latest {
                        *latest = this;
                    }
                }
            }
        }
    }
    let kept_engines: BTreeMap<String, (u32, bool)> = kept
        .into_iter()
        .map(|(page, (_, timeout_secs, cut))| (page, (timeout_secs, cut)))
        .collect();
    let selected: BTreeSet<String> = String::from_utf8(read(&opts.pages, 64 * 1024)?)?
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    ensure!(
        !selected.is_empty() && selected.len() <= 500,
        "select 1 to 500 canonical page keys"
    );
    for s in &selected {
        let k: PageKey = s.parse()?;
        ensure!(k.to_string() == *s, "noncanonical page key");
        // A GHN page (#1622) is read from the line finder's boxes, and only so.
        let ghn = usnm_core::page_id::ghn_wire_lccn(&k.lccn).is_some();
        ensure!(
            ghn == opts.line_boxes.is_some(),
            "{}",
            if ghn {
                format!("{s} is a GHN page: it is read with --line-read and --line-boxes")
            } else {
                format!("{s} is not a GHN page: --line-boxes is for GHN pages only")
            }
        );
    }
    let reread = opts
        .reread_pages
        .as_ref()
        .map(|(path, sha256)| {
            read_reread_pages(path, sha256, &selected).map(|pages| (pages, sha256.clone()))
        })
        .transpose()?;
    if let Some(batches) = &page_batches {
        ensure!(
            batches.len() == selected.len() && selected.iter().all(|s| batches.contains_key(s)),
            "--page-batches names one base batch for each page in --pages, and no other page"
        );
    }
    // Checked just above: every selected page has its batch.
    let batch_of = |page: &str| -> &str {
        match &page_batches {
            Some(batches) => batches.get(page).map_or("", String::as_str),
            None => &opts.batch,
        }
    };
    let selected_docs: BTreeSet<String> = selected
        .iter()
        .map(|page| page.parse::<PageKey>().map(|key| key.doc_id()))
        .collect::<Result<_, _>>()?;
    // A queue-fed page comes from its claim: a user-requested page is in no prefetch
    // manifest (#1055), and its claim already holds the batch version the ledger row and
    // the published snapshot agreed on. A cohort page comes from the manifest.
    let (rows, mut claims) = if let Some(dir) = &opts.claims {
        let (rows, claims) = claimed_rows(dir, batch_of, &selected)?;
        (rows, Some(claims))
    } else {
        let rows = usnm_ocr_contract::prefetch::decode_where(
            bytes::Bytes::from(read(&opts.manifest, 128 << 20)?),
            |row| row.batch == opts.batch && selected_docs.contains(&row.doc_id),
        )?;
        (rows, None)
    };
    let mut chosen = BTreeMap::new();
    for row in rows {
        let page = row.key()?.to_string();
        if selected.contains(&page) && row.batch == batch_of(&page) {
            ensure!(
                chosen.insert(page, row).is_none(),
                "duplicate selected manifest page"
            );
        }
    }
    ensure!(
        chosen.len() == selected.len(),
        "{}",
        if claims.is_some() {
            "selected pages missing from their claims/batch"
        } else {
            "selected pages missing from manifest/batch"
        }
    );
    let retried = deadline_retries(opts, &selected, claims.as_ref())?;
    let installed = installed_models();
    let snapshot = ocr_local::boinc::Snapshot::load(state, reference).await?;
    // The queue-fed pages' ledger rows, checked together before any job is built. A page
    // answered since it was claimed (an `ocr-sync` pass can run meanwhile) is passed over, so it
    // doesn't hold up the others. All are checked again once their jobs are built.
    let mut checked = false;
    // The ledger as the last check read it.
    let mut tracked = ledger::Tracked::default();
    if let Some(claims) = &claims {
        let mut rows = Vec::new();
        for (page, row) in &chosen {
            let claim = claims
                .get(&row.doc_id)
                .context("no claim for a selected page")?;
            let message = (page.clone(), claim.message()?.queued_at);
            if !retried.contains_key(page) && !reserved.contains(&message) {
                rows.push(claim.ledger.to_queued(&row.doc_id, &row.batch)?);
            }
        }
        if !rows.is_empty() {
            let answered: BTreeSet<String> =
                ocr_local::boinc::adopt(state, curated, &snapshot, &mut tracked, &rows)
                    .await?
                    .into_iter()
                    .collect();
            checked = true;
            chosen.retain(|page, row| {
                let skip = answered.contains(&row.doc_id);
                if skip {
                    eprintln!(
                        "skipped {page}: its queued row is no longer outstanding in the ledger"
                    );
                }
                !skip
            });
        }
    }
    let mut records = Vec::new();
    // The jobs this export journals itself: nothing has left this host for them yet.
    let mut built = BTreeSet::new();
    let chosen: Vec<_> = chosen.into_iter().collect();
    let mut rest = chosen.as_slice();
    let groups = std::iter::from_fn(|| next_scans(&opts.scans, &mut rest));
    let with_scans = groups.flat_map(|pages| {
        pages
            .iter()
            .cloned()
            .zip(cached_together(&opts.scans, pages))
    });
    for ((page, row), found) in with_scans {
        let listed = reread
            .as_ref()
            .and_then(|(pages, sha256)| pages.contains(&page).then(|| sha256.clone()));
        let retry = retried.get(&page);
        let timeout_secs = retry
            .map(|(_, timeout_secs, ..)| *timeout_secs)
            .or_else(|| {
                kept_engines
                    .get(&page)
                    .map(|(timeout_secs, _)| *timeout_secs)
            })
            .unwrap_or(opts.timeout_secs);
        // A deadline retry reads the page as the failed job did, and a page this plan
        // journaled already keeps its cut: only a new page takes this export's flag.
        let column_cut = retry.map_or_else(
            || {
                kept_engines
                    .get(&page)
                    .map_or(opts.column_cut, |(_, cut)| *cut)
            },
            |(_, _, cut, _)| *cut,
        );
        // The plan may have journaled LoC's page of the same key with the cut.
        ensure!(
            !(psu && column_cut),
            "a Penn State page is read whole, but this plan has a column-cut job of {page}: \
             export it in a plan of its own"
        );
        let (scan, side) = found?;
        // A GHN page's title is the LoC title of the LCCN inside its wire key (#1622).
        let title_lccn = usnm_core::page_id::ghn_wire_lccn(&row.lccn).unwrap_or(&row.lccn);
        // A Penn State page's title may not be published: its manifest row names the language.
        let title_languages: &[String] = match snapshot.titles.get(title_lccn) {
            _ if psu => &[],
            Some(languages) => languages,
            None => bail!("selected title is not published"),
        };
        let now = Utc::now();
        // A queued page keeps its queue message and ledger row; a cohort page
        // gets a bulk message of its own now.
        let (message, ledger_row) = if let Some(claims) = claims.as_mut() {
            let claim = claims
                .remove(&row.doc_id)
                .context("no claim for a selected page")?;
            let message = claim.message()?;
            ensure!(
                message.page == page
                    && message.batch == row.batch
                    && claim.ledger.batch_version == row.batch_version,
                "the claim for {} is not the manifest's page or batch version",
                row.doc_id
            );
            (message, Some(claim.ledger))
        } else {
            let language =
                ocr_local::enqueue::message_language(row.lang.as_deref(), title_languages)
                    .context("page has no mapped detected or title language")?;
            let message = OcrMessage {
                v: 1,
                page,
                batch: row.batch.clone(),
                language,
                reason: Reason::Bulk,
                score: Some(row.damage_rate),
                queued_at: now.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
            };
            (message, None)
        };
        // A line read: the page's Cherokee lines from LoC's ALTO, in scan pixels. A page
        // without any is passed over.
        let line_read = match (&opts.line_read, &opts.loc_alto, &opts.line_boxes) {
            (Some(language), loc_alto, Some(line_boxes)) => {
                let key = message.key()?;
                let id = usnm_core::page_id::PageId::from_wire_key(&key)?;
                // Never a page LoC holds: its line job is the one with LoC's ALTO.
                if let Some(loc_alto) = loc_alto {
                    let lccn =
                        usnm_core::page_id::ghn_wire_lccn(&key.lccn).context("not a GHN page")?;
                    let loc = PageKey::new(lccn, key.date, key.edition, key.seq)?;
                    let path = lines::loc_alto_path(loc_alto, &loc)?;
                    ensure!(
                        !path.exists(),
                        "{id} is a page LoC holds ({}); read it with LoC's ALTO",
                        path.display()
                    );
                }
                let path = lines::boxes::path(line_boxes, &id);
                if !path.is_file() {
                    eprintln!("skipped {id}: no line boxes at {}", path.display());
                    continue;
                }
                let bytes = read(&path, lines::boxes::MAX_BOXES)?;
                let found = lines::boxes::parse(&bytes)
                    .with_context(|| format!("the line boxes for {id}"))?;
                let (scan_width, scan_height) = lines::scan_size(&scan)?;
                ensure!(
                    found.id == id
                        && found.page.scan_sha256 == side.sha256
                        && (found.page.width, found.page.height) == (scan_width, scan_height),
                    "the line boxes at {} are not for {id}'s scan",
                    path.display()
                );
                if found.page.held {
                    eprintln!(
                        "skipped {id}: held by the merged-lines check (share {:.3})",
                        found.page.tall_share
                    );
                    continue;
                }
                let boxes = found.cherokee();
                if boxes.is_empty() || boxes.len() > boinc::MAX_LINES {
                    eprintln!(
                        "skipped {id}: {} {language} lines (1 to {} are read)",
                        boxes.len(),
                        boinc::MAX_LINES
                    );
                    continue;
                }
                let record = lines::LineReadRecord {
                    loc_alto_sha256: None,
                    boxes_sha256: Some(boinc::sha256(&bytes)),
                    scan_height,
                    scan_width,
                    title_languages: title_languages.to_vec(),
                };
                let read = boinc::LineRead {
                    language: language.clone(),
                    psm: boinc::LINE_PSM,
                    lines: boxes,
                };
                Some((read, (lines::BOXES_FILE, bytes), record))
            }
            (Some(language), Some(loc_alto), None) => {
                let path = lines::loc_alto_path(loc_alto, &message.key()?)?;
                if !path.is_file() {
                    eprintln!(
                        "skipped {}: no LoC ALTO at {}",
                        message.page,
                        path.display()
                    );
                    continue;
                }
                let alto = read(&path, boinc::MAX_ALTO)?;
                let (scan_width, scan_height) = lines::scan_size(&scan)?;
                let boxes = lines::select_lines(&alto, (scan_width, scan_height), language)
                    .with_context(|| format!("LoC's ALTO for {}", message.page))?;
                if boxes.is_empty() || boxes.len() > boinc::MAX_LINES {
                    eprintln!(
                        "skipped {}: {} {language} lines (1 to {} are read)",
                        message.page,
                        boxes.len(),
                        boinc::MAX_LINES
                    );
                    continue;
                }
                let record = lines::LineReadRecord {
                    loc_alto_sha256: Some(boinc::sha256(&alto)),
                    boxes_sha256: None,
                    scan_height,
                    scan_width,
                    title_languages: title_languages.to_vec(),
                };
                let read = boinc::LineRead {
                    language: language.clone(),
                    psm: boinc::LINE_PSM,
                    lines: boxes,
                };
                Some((read, (lines::LOC_ALTO_FILE, alto), record))
            }
            _ => None,
        };
        let selected = match &line_read {
            Some((read, ..)) if opts.line_words => {
                engine::route_line_words(&read.language, &installed)
            }
            Some((read, ..)) => engine::route_lines(&read.language, &installed),
            None => engine::route(&message.language, &installed),
        }
        .context("selected engine/profile unavailable on this Tesseract node")?;
        let profile = selected.profile;
        let mut job = Job {
            v: Job::version_for(false, line_read.is_some()),
            id: String::new(),
            attempt: 0,
            retry_of: None,
            message,
            batch_version: row.batch_version,
            scan: boinc::Scan {
                url: side.loc_url,
                iiif_base: side.iiif_base,
                sha256: side.sha256,
                bytes: side.bytes,
                md5: side.md5,
            },
            engine: boinc::Engine {
                kind: selected.kind,
                image: opts.image.clone(),
                version: "5.5.0".into(),
                profile: profile.clone(),
                models: engine::models_digest(engine::MODELS_LOCK, &profile)
                    .context("unlocked model")?
                    .to_string(),
                psm: if line_read.is_some() {
                    boinc::LINE_PSM
                } else {
                    3
                },
                dpi: 300,
                timeout_secs,
                column_cut,
            },
            lines: line_read.as_ref().map(|(read, ..)| read.clone()),
        };
        job.id = job.identity()?;
        job.validate()?;
        if let Some((failed, ..)) = retry {
            ensure!(
                job.id != *failed,
                "the deadline retry of job {failed} builds that job again"
            );
        }
        // A journal written between #2574 and #2600 sits under the exact-score id. Exporting
        // the page again under the new id would give it two root journals, so stop: settle or
        // cancel that job first.
        let exact = job.exact_identity()?;
        ensure!(
            exact == job.id || !dir(&opts.root, &exact)?.join("record.json").exists(),
            "page {} has job {exact} journaled under its exact-score id (#2600); settle or cancel it before exporting the page again",
            row.doc_id
        );
        let job_dir = dir(&opts.root, &job.id)?;
        let record = if job_dir.join("record.json").exists() {
            let old = load(&opts.root, &job.id)?;
            ensure!(
                old.plan == opts.plan,
                "job belongs to another allocation plan"
            );
            // Two scores one ulp apart can share an id (#2600): reuse the journal only for the
            // same score, or for the reading a pre-#2574 exporter stored of it.
            let (stored, score) = (old.job.message.score, job.message.score);
            ensure!(
                stored == score || stored == score.map(boinc::legacy_score),
                "job {} was journaled for page {} with score {stored:?}, not {score:?}",
                job.id,
                row.doc_id
            );
            if let Some((failed, timeout_secs, ..)) = retry {
                ensure!(
                    old.job.message.queued_at == job.message.queued_at,
                    "the deadline retry of job {failed} with a {timeout_secs} s deadline builds job {}, which the plan journaled for an earlier message",
                    job.id
                );
            }
            old
        } else {
            // A listed page read with the cut is a re-read; a page this plan journaled already
            // keeps its record, marked or not, and a page read whole is never marked. A
            // deadline retry reads the page as the failed job did, its mark included, whatever
            // this export's list says. The mark is settled before the first file is written, so
            // a refused or skipped page leaves no job directory behind.
            let reread = match (&ledger_row, retry) {
                // A queue-fed page is a re-read when its reservation says so: `ocr-enqueue
                // --column-cut-reread` wrote the list's sha256 on the ledger row.
                (Some(reserved), Some((failed, _, _, failed_reread))) => {
                    ensure!(
                        reserved.column_cut_reread.is_none() || job.engine.column_cut,
                        "page {} is reserved as a column-cut re-read; export it with --column-cut",
                        row.doc_id
                    );
                    ensure!(
                        *failed_reread == reserved.column_cut_reread,
                        "the deadline retry of job {failed} differs from its reservation in the column-cut re-read mark"
                    );
                    reserved.column_cut_reread.clone()
                }
                (Some(reserved), None) => {
                    // Any plan that claims from the queue can get a page that only another plan
                    // may read. It gets no job here and its claim goes back; the others go on.
                    let list = reread.as_ref().map(|(_, sha256)| sha256.as_str());
                    let expected = listed.as_deref().filter(|_| job.engine.column_cut);
                    if let Some(why) = not_this_exports(
                        reserved.column_cut_reread.as_deref(),
                        job.engine.column_cut,
                        list,
                        expected,
                    ) {
                        eprintln!("skipped {}: {why}", job.message.page);
                        continue;
                    }
                    reserved.column_cut_reread.clone()
                }
                (None, Some((.., failed_reread))) => failed_reread.clone(),
                (None, None) => listed.clone().filter(|_| job.engine.column_cut),
            };
            if let Some((_, (name, bytes), record)) = &line_read {
                atomic(&job_dir.join(name), bytes)?;
                atomic(
                    &job_dir.join(lines::LINE_READ_FILE),
                    &serde_json::to_vec_pretty(record)?,
                )?;
            }
            if !opts.no_page_copy {
                atomic(&job_dir.join("page"), &scan)?;
            }
            atomic(
                &job_dir.join("request.json"),
                &serde_json::to_vec_pretty(&job)?,
            )?;
            let record = Record {
                job,
                plan: opts.plan.clone(),
                stage: Stage::Prepared,
                stamp: now.format("%Y%m%dT%H%M%S%6fZ").to_string(),
                error: None,
                terminal: None,
                retry: None,
                ledger: ledger_row,
                bundle: None,
                unbundled: None,
                left_bundle: None,
                held: None,
                origin: None,
                engine_failure: None,
                result_exit_status: None,
                reread,
                exporter_build: gate::exporter_build(),
            };
            save(&opts.root, &record)?;
            built.insert(record.job.id.clone());
            record
        };
        records.push(record);
    }
    if claims.is_some() {
        // Their rows are in the ledger already: check, don't write. A pass can have answered one
        // while the jobs were built, and a job prepared earlier can be for another queued row.
        let rows = records
            .iter()
            .filter(|r| r.stage == Stage::Prepared)
            .map(|r| r.queued())
            .collect::<anyhow::Result<Vec<_>>>()?;
        if !rows.is_empty() {
            let answered = ocr_local::boinc::adopt(state, curated, &snapshot, &mut tracked, &rows)
                .await?
                .iter()
                .map(|id| PageKey::from_doc_id(id).map(|key| key.to_string()))
                .collect::<Result<BTreeSet<_>, _>>()?;
            // The failed job's journal waits for its retry.
            let retries: Vec<_> = answered
                .iter()
                .filter(|page| retried.contains_key(*page))
                .cloned()
                .collect();
            ensure!(
                retries.is_empty(),
                "the queued page is no longer outstanding in the ledger: {}",
                retries.join(", ")
            );
            records = pass_over_answered(&opts.root, records, &answered, &built)?;
        }
    }
    let pending: Vec<_> = records
        .iter()
        .filter(|r| r.stage == Stage::Prepared)
        .collect();
    if pending.is_empty() && checked {
        // Every checked page was passed over: that answer holds only for the published snapshot.
        snapshot.ensure_current(state).await?;
    }
    if !pending.is_empty() {
        let rows = pending
            .iter()
            .map(|r| r.queued())
            .collect::<anyhow::Result<Vec<_>>>()?;
        if opts.line_boxes.is_some() || psu {
            // GHN pages (#1622) and Penn State's (#1592) are not in the search pipeline, and a
            // ledger row would give them a bare id there: nothing is reserved. `import` holds
            // their pages.
        } else if opts.claims.is_some() {
            // Checked just above.
        } else {
            // Deterministic cohort name from full IDs; request times remain in
            // the persisted records. A retry can contain already-written
            // reservations.
            let ids: Vec<_> = pending.iter().map(|r| &r.job.id).collect();
            let run = format!("boinc-{}", boinc::sha256(&serde_json::to_vec(&ids)?));
            ocr_local::boinc::reserve(state, curated, &snapshot, &rows, &run).await?;
        }
        for record in &mut records {
            if record.stage == Stage::Prepared {
                record.stage = Stage::Reserved;
                save(&opts.root, record)?;
            }
        }
    }
    let ids = records.into_iter().map(|r| r.job.id).collect();
    Ok(ids)
}

/// An export's records without the prepared ones whose page is in `answered`: its queued row is no
/// longer outstanding in the ledger. A job in `built`, which this export journaled, is removed, for
/// nothing has been sent for it. One prepared by an earlier export keeps its journal, still
/// `prepared`, to be reconciled.
fn pass_over_answered(
    root: &Path,
    records: Vec<Record>,
    answered: &BTreeSet<String>,
    built: &BTreeSet<String>,
) -> anyhow::Result<Vec<Record>> {
    let (gone, kept): (Vec<_>, Vec<_>) = records
        .into_iter()
        .partition(|r| r.stage == Stage::Prepared && answered.contains(&r.job.message.page));
    for record in &gone {
        let own = built.contains(&record.job.id);
        if own {
            std::fs::remove_dir_all(dir(root, &record.job.id)?)?;
        }
        eprintln!(
            "skipped {}: its queued row is no longer outstanding in the ledger{}",
            record.job.message.page,
            if own { "" } else { "; its job stays prepared" }
        );
    }
    Ok(kept)
}

/// A returned result's `text.txt` as a job's page is stored: normalized for the
/// job's engine and language (`Hyphenation::for_page`), so a word broken at a
/// line end is rejoined after `-`, `⸗`, `¬` or `‐` on any page, and after an
/// em dash `—` only on a German page or one read with a Fraktur model, and
/// then only before a lowercase letter (#1065). `import` stores this text,
/// and the spot check compares two hosts' answers as this text, so a pair
/// agrees exactly when what would be stored agrees.
pub(crate) fn normalized_text(job: &Job, text: &[u8]) -> anyhow::Result<String> {
    Ok(usnm_core::text::stored_form(
        std::str::from_utf8(text)?,
        &job.engine_tag()?.to_string(),
        &job.message.language,
    ))
}

/// A job's result as [`import`] checks it before publishing: the record still awaits one, and
/// the result (the accepted snapshot once publication has begun, else the given files) is
/// complete, within its size limits, the job's own and valid ALTO.
pub(crate) struct Checked {
    pub result_bytes: Vec<u8>,
    pub result: ResultManifest,
    pub text: Vec<u8>,
    pub alto: Vec<u8>,
}

pub(crate) fn checked_result(
    root: &Path,
    record: &Record,
    manifest: &Path,
    text_path: &Path,
    alto_path: &Path,
) -> anyhow::Result<Checked> {
    ensure!(
        matches!(
            record.stage,
            Stage::Reserved | Stage::Submitted | Stage::Submitting
        ),
        "job is not reserved/submitted"
    );
    let accepted = dir(root, &record.job.id)?.join("accepted");
    let (manifest, text_path, alto_path) = if accepted.join("result.json").exists() {
        (
            accepted.join("result.json"),
            accepted.join("text.txt"),
            accepted.join("layout.xml"),
        )
    } else {
        (
            manifest.to_owned(),
            text_path.to_owned(),
            alto_path.to_owned(),
        )
    };
    let result_bytes = read(&manifest, boinc::MAX_JSON)?;
    let result: ResultManifest = serde_json::from_slice(&result_bytes)?;
    let text = read(&text_path, boinc::MAX_TEXT)?;
    let alto = read(&alto_path, boinc::MAX_ALTO)?;
    result.matches(&record.job, &text, &alto)?;
    checks::check_alto(&alto).map_err(|r| anyhow::anyhow!("{}", r.code()))?;
    Ok(Checked {
        result_bytes,
        result,
        text,
        alto,
    })
}

/// The ledger one `collect` process's imports read: loaded in full by the first import that
/// needs it and shared by the rest, so a group of jobs reads and decodes its files once, not
/// once per job.
///
/// Nothing a collect does writes the ledger (an import's outcome is `ocr-sync`'s to write, when
/// it takes the part), but other producers do: a page can be dead-lettered and queued again
/// while a group runs, and the copy loaded for the group's first job would still show the old
/// reservation as the page's latest. So every import brings the shared copy up to date before
/// it reads its page ([`ledger::Tracked`]): the ledger is listed again and only the files that
/// are new are read, which is what a full load at that moment would answer, without the load.
/// An import is then as current as one in a process of its own, which was stale only for as
/// long as its puts took, and `ocr-sync` checks every part against the ledger again before it
/// imports it.
///
/// Bringing the copy up to date is done in rounds: a round lists the ledger, then reads and
/// merges the files the copy has not merged. A lookup is answered from a round that began after
/// the lookup did and found nothing new, so its listing is at least as late as one the lookup
/// would have made itself.
///
/// Up to [`OVERLAP`] rounds list at once. A lookup that finds a round running that began after
/// it did waits for that round and shares it. Otherwise it begins a round of its own if fewer
/// than `OVERLAP` are running, or waits for one to end and looks again: the first lookup to look
/// begins the next round and the others share it. So two jobs collected at once list side by
/// side, as they did when each job listed for itself, and further jobs share listings instead
/// of adding their own. A lookup with nobody to share with (a group of one, or jobs collected one
/// at a time) runs its own rounds, as a process of its own would.
///
/// Listings run unlocked. Reading and merging the files a listing found new, and taking a page,
/// are done one at a time under `merging`, so a page never shows part of a round's files.
#[derive(Default)]
pub struct CollectLedger {
    loaded: std::sync::Mutex<ledger::Tracked>,
    /// Held while a round reads and merges what its listing found new, and while a page is taken.
    merging: futures::lock::Mutex<()>,
    rounds: std::sync::Mutex<Rounds>,
}

/// How many rounds of one [`CollectLedger`] may list at once.
const OVERLAP: usize = 2;

/// How many ledger files a round reads and decodes at a time.
const LEDGER_READS: usize = 8;

/// The rounds of a [`CollectLedger`]. A round takes the next number when it begins, before it
/// lists, so a round numbered above `begun` at some moment began its listing after it.
#[derive(Default)]
struct Rounds {
    /// How many rounds have begun.
    begun: u64,
    /// The rounds that began and have not ended.
    running: std::collections::BTreeSet<u64>,
    /// The newest round that ended having found nothing new.
    clean: u64,
    /// `begun` when a round last ended having read files, or failed after its listing. A round
    /// numbered at or below it listed before those reads ended, so a file written while they ran
    /// (a dead letter's requeue, say) may be missing from its listing, and it is not used.
    stale: u64,
    /// The highest-numbered round that merged all it found, or found nothing new. It is the
    /// latest to begin of those rounds, not always the last to end.
    whole: u64,
    /// `begun` when a round last failed after its listing. It may have merged some of its files
    /// and not others, so until a round numbered above it is `whole` the copy may show part of a
    /// change (an outcome without the requeue that followed it, say).
    partial: u64,
    /// Lookups waiting for a running round to end, each told which round ended and how.
    waiting: Vec<futures::channel::oneshot::Sender<Ended>>,
}

/// A round that ended, as told to the lookups waiting.
#[derive(Clone, Copy)]
struct Ended {
    number: u64,
    /// It listed, then read and merged all it found new.
    whole: bool,
}

/// What a lookup does next.
enum Step {
    /// Answer from the copy as it is.
    Answer,
    /// Wait for a running round to end, then look again.
    Wait(futures::channel::oneshot::Receiver<Ended>),
    /// Run this round.
    Run(u64),
}

/// Ends a round in [`Rounds`] however its future ends, a failure or cancellation included, so
/// waiting lookups are never left waiting for it.
struct Running<'a> {
    ledger: &'a CollectLedger,
    number: u64,
    /// Set once the listing is in hand: a round dropped after it may have merged some files.
    listed: bool,
    /// Set when it merged all it found, with whether that was nothing.
    clean: Option<bool>,
    /// `merging`, once the round holds it. A field is dropped after `drop` runs, so the round is
    /// ended before another lookup can take a page.
    merging: Option<futures::lock::MutexGuard<'a, ()>>,
}

impl Drop for Running<'_> {
    fn drop(&mut self) {
        let mut rounds = self.ledger.rounds();
        rounds.running.remove(&self.number);
        match self.clean {
            Some(true) => rounds.clean = rounds.clean.max(self.number),
            Some(false) => rounds.stale = rounds.begun,
            None if self.listed => {
                rounds.stale = rounds.begun;
                rounds.partial = rounds.begun;
            }
            None => {}
        }
        if self.clean.is_some() {
            rounds.whole = rounds.whole.max(self.number);
        }
        let ended = Ended {
            number: self.number,
            whole: self.clean.is_some(),
        };
        for waiting in rounds.waiting.drain(..) {
            let _ = waiting.send(ended);
        }
    }
}

impl CollectLedger {
    /// What the ledger says of one page now ([`ledger::Ledger::for_page`]), counting in
    /// `timing` the rounds this lookup ran and the ones it shared.
    async fn page(
        &self,
        curated: &dyn ObjectStore,
        doc_id: &str,
        timing: &mut CollectTiming,
    ) -> anyhow::Result<ledger::Ledger> {
        // Taken before anything is awaited: a round numbered above this one began its listing
        // after this lookup began.
        let after = self.rounds().begun;
        self.page_after(curated, doc_id, after, timing).await
    }

    /// [`CollectLedger::page`] for a lookup that began when `after` rounds had begun.
    async fn page_after(
        &self,
        curated: &dyn ObjectStore,
        doc_id: &str,
        after: u64,
        timing: &mut CollectTiming,
    ) -> anyhow::Result<ledger::Ledger> {
        // A listing names the queued files, then the outcomes, before any is read, so a file
        // written while new ones are read (a dead letter and its requeue, say) is not in it.
        // So a round is used only if it found nothing new and began after every round that
        // read files had ended (`stale`): the page is then answered from a listing made after
        // this lookup began and after every read. A lookup still without one after `LISTINGS`
        // whole rounds begun after it began is answered from the copy as it is; `ocr-sync`
        // checks each part against the ledger again before it imports it. If a round failed part
        // way and no round begun after that failure has been whole, the copy may hold only some of
        // the failed round's files, and the lookup fails instead: the job stays uncollected and a
        // later collect takes it. Only whole rounds
        // count, each once as it ends: a wait, or a round that failed, is not a listing the
        // copy was brought up to date from, so another job's failure is retried, not counted.
        const LISTINGS: u32 = 5;
        let mut used = 0;
        let mut mine = None;
        loop {
            let merging = self.merging.lock().await;
            let step = {
                let mut rounds = self.rounds();
                let floor = after.max(rounds.stale);
                if rounds.clean > floor {
                    if mine != Some(rounds.clean) {
                        // Another lookup's round, begun after this lookup needed one: its
                        // listing is as late as this lookup's own would have been.
                        timing.ledger_shared += 1;
                    }
                    Step::Answer
                } else if used >= LISTINGS {
                    ensure!(
                        rounds.whole > rounds.partial,
                        "{LISTINGS} complete refreshes of the ledger gave no usable listing, and one \
                         has failed part way since; collect the job again"
                    );
                    Step::Answer
                } else if rounds.running.range(floor + 1..).next().is_some()
                    || rounds.running.len() >= OVERLAP
                {
                    // A round new enough to use is running, or no more may run: wait for one.
                    let (send, wait) = futures::channel::oneshot::channel();
                    rounds.waiting.push(send);
                    Step::Wait(wait)
                } else {
                    rounds.begun += 1;
                    let number = rounds.begun;
                    rounds.running.insert(number);
                    Step::Run(number)
                }
            };
            match step {
                // Under `merging`, so no round is part way through its files.
                Step::Answer => return Ok(self.tracked().ledger.for_page(doc_id)),
                Step::Wait(wait) => {
                    drop(merging);
                    // Sent, or dropped, as a round ends; look again either way.
                    if let Ok(ended) = wait.await {
                        if ended.whole && ended.number > after {
                            used += 1;
                        }
                    }
                }
                Step::Run(number) => {
                    drop(merging);
                    mine = Some(number);
                    // Counted as it begins, so a job whose round fails still shows its listing.
                    timing.ledger_listed += 1;
                    self.run(curated, number).await?;
                    used += 1;
                }
            }
        }
    }

    /// One round: list unlocked, then read and merge what is new under `merging`.
    async fn run(&self, curated: &dyn ObjectStore, number: u64) -> anyhow::Result<()> {
        let mut round = Running {
            ledger: self,
            number,
            listed: false,
            clean: None,
            merging: None,
        };
        let cache = std::env::var_os("USNM_LEDGER_CACHE").map(PathBuf::from);
        let listed = ledger::list_files(curated).await?;
        round.merging = Some(self.merging.lock().await);
        round.listed = true;
        let new = self.tracked().unseen(listed);
        let clean = new.is_empty();
        // A few files are read and decoded at once, and each is merged in the order listed, under a
        // short lock, so the decoded rows of the whole history are never held at once. One by one,
        // a group's first load took most of its collect.
        let mut files = futures::stream::iter(new)
            .map(|listed| ledger::read_file(curated, listed, cache.as_deref()))
            .buffered(LEDGER_READS);
        while let Some(file) = files.try_next().await? {
            self.tracked().merge(file);
        }
        round.clean = Some(clean);
        Ok(())
    }

    fn rounds(&self) -> std::sync::MutexGuard<'_, Rounds> {
        self.rounds
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    /// The shared copy. A file is marked merged only once its rows are in, and a row merged
    /// twice changes nothing, so a copy whose lock a panic poisoned is still sound.
    fn tracked(&self) -> std::sync::MutexGuard<'_, ledger::Tracked> {
        self.loaded
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
}

/// Where one job's collect spent its time, for the `boinc_collect_timing` log line.
#[derive(Debug, Default, Clone, Copy)]
pub struct CollectTiming {
    /// Getting the ledger: the load or, for the shared one, listing it again and reading the
    /// files that are new, and any wait for another job's round.
    pub ledger: std::time::Duration,
    /// Rounds of the shared ledger (a listing, and reading what it found new) this job ran.
    pub ledger_listed: u32,
    /// 1 if this job's page came from a round another job ran, else 0.
    pub ledger_shared: u32,
    /// The two publishing puts (ALTO, then the part), with their retries.
    pub put: std::time::Duration,
}

/// Publish a validated result using fixed names. No source scans are deleted.
pub async fn import(
    root: &Path,
    id: &str,
    manifest: &Path,
    text_path: &Path,
    alto_path: &Path,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
) -> anyhow::Result<()> {
    import_with(
        root,
        id,
        [manifest, text_path, alto_path],
        curated,
        out,
        &CollectLedger::default(),
        &mut CollectTiming::default(),
    )
    .await
}

/// [`import`] with the ledger its process shares and the job's timing.
pub(crate) async fn import_with(
    root: &Path,
    id: &str,
    [manifest, text_path, alto_path]: [&Path; 3],
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
    ledgers: &CollectLedger,
    timing: &mut CollectTiming,
) -> anyhow::Result<()> {
    let _lock = Lock::take(root)?;
    let mut record = load(root, id)?;
    if record.stage == Stage::Published {
        return Ok(());
    }
    let Checked {
        result_bytes,
        result,
        text,
        alto,
    } = checked_result(root, &record, manifest, text_path, alto_path)?;
    let accepted = dir(root, id)?.join("accepted");
    let key = record.job.message.key()?;
    let raw_text = text.clone();
    let raw_alto = alto.clone();
    // A GHN page's line job (#1622): the page is its Cherokee readings in the boxes' order,
    // judged with line-assemble-v1. It has no LoC row to publish beside, and its ingest into
    // search is separate work, so it is kept and held here under its `ghn:` id, whatever the
    // verdict.
    if record.job.lines.is_some() && lines::is_ghn(&record.job) {
        let job_dir = dir(root, id)?;
        let page = lines::assemble_in(&job_dir, &record.job, &text, Some(&result.completed_at))?;
        let mut file = serde_json::to_value(&page.stats)?;
        file["admission"] = serde_json::to_value(&page.admission)?;
        file["doc_id"] = page.doc_id.clone().into();
        atomic(
            &job_dir.join(lines::MERGE_FILE),
            &serde_json::to_vec_pretty(&file)?,
        )?;
        atomic(
            &job_dir.join(lines::ASSEMBLED_TEXT_FILE),
            normalized_text(&record.job, page.text.as_bytes())?.as_bytes(),
        )?;
        atomic(
            &job_dir.join(lines::ASSEMBLED_ALTO_FILE),
            page.alto.as_bytes(),
        )?;
        if !accepted.join("result.json").exists() {
            atomic(&accepted.join("text.txt"), &raw_text)?;
            atomic(&accepted.join("layout.xml"), &raw_alto)?;
            atomic(&accepted.join("result.json"), &result_bytes)?;
        }
        let reason = format!(
            "{}: {}; {} is not ingested yet (#1622)",
            page.admission.rule, page.admission.verdict, page.doc_id
        );
        if record.held.as_deref() != Some(reason.as_str()) {
            record.held = Some(reason);
            save(root, &record)?;
        }
        return Ok(());
    }
    // A Penn State page (#1592) is not in the search pipeline, and its bare id could be taken for
    // a LoC page's there: its checked result is kept and held here.
    if is_psu(&record.job) {
        if !accepted.join("result.json").exists() {
            atomic(&accepted.join("text.txt"), &raw_text)?;
            atomic(&accepted.join("layout.xml"), &raw_alto)?;
            atomic(&accepted.join("result.json"), &result_bytes)?;
        }
        let reason = format!(
            "Penn State page {} of {} is not ingested yet (#1592)",
            key.doc_id(),
            record.job.message.batch
        );
        if record.held.as_deref() != Some(reason.as_str()) {
            record.held = Some(reason);
            save(root, &record)?;
        }
        return Ok(());
    }
    // A line job's result is its Cherokee lines: the page is LoC's, with them merged in
    // (#1621).
    let (text, alto) = if record.job.lines.is_some() {
        let job_dir = dir(root, id)?;
        let merged = lines::merge_in(&job_dir, &record.job, &text, Some(&result.completed_at))?;
        // Rule line-merge-v1, against LoC's ALTO (#1621): a page it doesn't admit keeps LoC's
        // text, and is settled here, held, like a held trust scope's.
        let admission = lines::admission_in(&job_dir, &record.job, &merged.alto, &text)?;
        let mut file = serde_json::to_value(&merged.stats)?;
        file["admission"] = serde_json::to_value(&admission)?;
        atomic(
            &job_dir.join(lines::MERGE_FILE),
            &serde_json::to_vec_pretty(&file)?,
        )?;
        if admission.verdict != "admit" {
            // The checked result is kept, as a published one is, result.json last as the
            // commit marker, so the readings outlive the spool and `line-report` finds them.
            if !accepted.join("result.json").exists() {
                atomic(&accepted.join("text.txt"), &raw_text)?;
                atomic(&accepted.join("layout.xml"), &raw_alto)?;
                atomic(&accepted.join("result.json"), &result_bytes)?;
            }
            let reason = format!("{}: {}", admission.rule, admission.verdict);
            if record.held.as_deref() != Some(reason.as_str()) {
                record.held = Some(reason);
                save(root, &record)?;
            }
            return Ok(());
        }
        (
            normalized_text(&record.job, merged.text.as_bytes())?,
            merged.alto.into_bytes(),
        )
    } else {
        (normalized_text(&record.job, &text)?, alto)
    };
    if record.origin.as_ref().and_then(|o| o.host).is_none() {
        eprintln!(
            "boinc_import_no_host job={} workunit={}: published without a host id",
            record.job.id,
            record.job.workunit()
        );
    }
    let alto = published_alto(&record, &alto)?;
    let row = usnm_overlay::OverlayRow {
        key: key.clone(),
        batch: record.job.message.batch.clone(),
        ocr_source: format!("usnm-{}", record.job.engine.kind.family()),
        ocr_engine: record.job.engine_tag()?.to_string(),
        loc_text: record.job.message.reason.as_str().into(),
        text,
        image_url: record.job.scan.iiif_base.clone(),
        ocred_at: DateTime::parse_from_rfc3339(&result.completed_at)?.with_timezone(&Utc),
    };
    let part = usnm_overlay::write_part(&[row])?;
    let (alto_name, part_name) = record.paths()?;
    let parsed = checks::parse_part_name(&part_name).context("invalid output name")?;
    let started = std::time::Instant::now();
    let ledger = ledgers.page(curated, &key.doc_id(), timing).await;
    // Recorded before a failure returns, so the timing line shows a failed lookup's wait too.
    timing.ledger += started.elapsed();
    let ledger = ledger?;
    let expected = record.queued()?;
    ensure!(
        record.reread == expected.column_cut_reread,
        "job {} differs from its reservation in the column-cut re-read mark",
        record.job.id
    );
    if ledger
        .outcomes
        .get(&key.doc_id())
        .is_some_and(|o| o.outcome == ledger::IMPORTED && o.source == part_name)
    {
        record.stage = Stage::Published;
        record.held = None;
        save(root, &record)?;
        return Ok(());
    }
    // `ocr-readings-import` answers any waiting page, an explicit cohort's too.
    let answered_by_readings = ledger
        .outcomes
        .get(&key.doc_id())
        .is_some_and(|o| usnm_ocr_local::readings::is_part(&o.source));
    if (record.ledger.is_some() || answered_by_readings)
        && ledger.outstanding(&key.doc_id()).is_none()
        && ledger.imported_for(&expected)
    {
        // Another producer imported the page first: that command, or a node, as a queue-fed
        // job shares its reservation with the nodes and its claim lapsed. That answer stands;
        // this one is not published. No node shares an explicit cohort's reservation, so a
        // node's import of its page is an error below.
        record.stage = Stage::Published;
        record.error = Some("superseded: another producer imported this page".into());
        record.held = None;
        save(root, &record)?;
        return Ok(());
    }
    ensure!(
        ledger.outstanding(&key.doc_id()) == Some(&expected),
        "native reservation is no longer outstanding"
    );
    let ctx = checks::Context {
        published: BTreeMap::from([(record.job.message.batch.clone(), record.job.batch_version)])
            .into_iter()
            .collect(),
        titles: BTreeMap::from([(key.lccn.clone(), vec![record.job.message.language.clone()])])
            .into_iter()
            .collect(),
        // This page's rows only: the part's checks ask only whether this page is outstanding.
        ledger,
    };
    checks::check_part(&parsed, part.clone(), &ctx).map_err(|r| anyhow::anyhow!("{}", r.code()))?;
    // Snapshot first accepted bytes before external publication. The result manifest
    // is the commit marker; retries use this snapshot, even after spool cleanup.
    if !accepted.join("result.json").exists() {
        atomic(&accepted.join("text.txt"), &raw_text)?;
        atomic(&accepted.join("layout.xml"), &raw_alto)?;
        atomic(&accepted.join("result.json"), &result_bytes)?;
    }
    // From the first put on, the origin is frozen: a re-run publishes the same bytes.
    let origin = record.origin.get_or_insert_with(Origin::default);
    if !origin.sealed {
        origin.sealed = true;
        save(root, &record)?;
    }
    let started = std::time::Instant::now();
    let put = async {
        put_same(out, &alto_name, alto.into_bytes(), "application/xml").await?;
        put_same(out, &part_name, part, "application/vnd.apache.parquet").await
    }
    .await;
    timing.put += started.elapsed();
    put?;
    record.stage = Stage::Published;
    record.error = None;
    record.terminal = None;
    record.held = None;
    save(root, &record)?;
    Ok(())
}
/// The ALTO `import` publishes for `record`: the worker's, naming the scan it read and, for a
/// controller-side retry (#1938), the page it re-reads, the build it replaces and why, so a
/// rebuild counts re-reads. Checked as published.
pub fn published_alto(record: &Record, alto: &[u8]) -> anyhow::Result<String> {
    // The column-cut re-read note (#2122) is the controller's alone: the release serves a
    // marked read over the page's other reads, so a worker's ALTO that names it is refused.
    ensure!(
        !alto
            .windows(usnm_ocr_local::pages::COLUMN_CUT_REREAD_NOTE.len())
            .any(|w| w == usnm_ocr_local::pages::COLUMN_CUT_REREAD_NOTE.as_bytes()),
        "the worker's ALTO carries the controller's column-cut re-read note"
    );
    let alto = engine::set_alto_source(
        std::str::from_utf8(alto)?,
        &record.job.scan.url,
        &record.job.scan.sha256,
        record.job.scan.md5.as_deref(),
    );
    let alto = match record.retry.as_ref().and_then(|r| r.provenance.as_ref()) {
        Some(provenance) => provenance.alto_note(&alto)?,
        None => alto,
    };
    let origin = record.origin.as_ref();
    let job_id = record.job.id.as_str();
    let host = origin.and_then(|o| o.host).map(|h| h.to_string());
    let mut notes = vec![
        (retry::ALTO_ENGINE_IMAGE, record.job.engine.image.as_str()),
        (retry::ALTO_JOB_ID, job_id),
    ];
    if let Some(host) = host.as_deref() {
        notes.push((retry::ALTO_BOINC_HOST, host));
    }
    if let Some(family) = origin.and_then(|o| o.platform_family.as_deref()) {
        notes.push((retry::ALTO_PLATFORM_FAMILY, family));
    }
    if let Some(list) = record.reread.as_deref() {
        ensure!(
            boinc::is_sha256(list) && record.job.engine.column_cut,
            "job {job_id} is marked as a column-cut re-read but is not a column-cut job with a list sha256"
        );
        notes.push((usnm_ocr_local::pages::COLUMN_CUT_REREAD_NOTE, list));
    }
    let alto = retry::splice_notes(&alto, &notes)?;
    checks::check_alto(alto.as_bytes()).map_err(|r| anyhow::anyhow!("{}", r.code()))?;
    Ok(alto)
}
/// Publish `bytes` at `path` unless an object is there, and fail if the one there differs.
///
/// A try that fails the way a passing outage does (a connect timeout, a reset connection, 408,
/// 429 or a 5xx: [`usnm_store::retry::retryable`]) is made again after a wait, [`Retry::PUT`]
/// (5 tries, 116 s of waits), and every failed try is logged (`store request failed; trying
/// again`, with the path, try, wait and error). A refusal, an auth failure or anything else
/// fails at once, as does an exhausted schedule. A try that fails may have written the object
/// with its answer lost, so a later "already exists" is read, and only equal bytes count as
/// published: differing bytes still fail the page ("published object conflicts with retry").
async fn put_same(
    store: &dyn ObjectStore,
    path: &str,
    bytes: Vec<u8>,
    mime: &str,
) -> anyhow::Result<()> {
    put_same_with(store, path, bytes, mime, Retry::PUT).await
}

async fn put_same_with(
    store: &dyn ObjectStore,
    path: &str,
    bytes: Vec<u8>,
    mime: &str,
    retry: Retry,
) -> anyhow::Result<()> {
    let created = retrying("put_new", path, retry, retryable, |_| {
        store.put_new(path, bytes.clone(), mime)
    })
    .await?;
    if !created {
        ensure!(
            store.get(path).await? == Some(bytes),
            "published object conflicts with retry"
        );
    }
    Ok(())
}

/// Why a workunit failed for good, from the assimilator's `_error` marker (its error mask, as
/// `0x<hex>`; none means `_no_output_files`). A present but invalid marker has an unknown
/// mask, not a missing-output diagnosis.
fn terminal_mask(marker: Option<&[u8]>) -> Option<u32> {
    marker
        .and_then(|b| std::str::from_utf8(b).ok())
        // The stock assimilator appends: the last mask written is the workunit's.
        .and_then(|s| s.lines().map(str::trim).rfind(|l| !l.is_empty()))
        .and_then(|s| u32::from_str_radix(s.strip_prefix("0x").unwrap_or(s), 16).ok())
}

/// Why a job without an `_error` marker failed, from its `_no_output_files` marker `note`: a job
/// that the server's checks refused for good never had a workunit, and the reason says so. At most
/// a dead letter's length.
pub fn no_output_reason(note: &[u8], timeout_secs: u32) -> String {
    match bundle::spool::refusal_reason(note) {
        Some(reason) => format!("refused by the server's job checks, no workunit made: {reason}")
            .chars()
            .take(usnm_ocr_contract::message::MAX_ERROR_CHARS)
            .collect(),
        None => terminal_reason(None, timeout_secs),
    }
}

pub fn terminal_reason(marker: Option<&[u8]>, timeout_secs: u32) -> String {
    let Some(mask) = terminal_mask(marker) else {
        return if marker.is_some() {
            format!("BOINC workunit failed for good: error mask unknown (invalid error marker); page deadline {timeout_secs} s")
        } else {
            format!("BOINC workunit returned no output files (page deadline {timeout_secs} s)")
        };
    };
    let names: Vec<&str> = [
        (0x1, "couldn't send a result"),
        (0x2, "too many error results"),
        (0x4, "too many success results"),
        (0x8, "too many total results"),
        (0x10, "cancelled"),
        (0x20, "no canonical result"),
    ]
    .into_iter()
    .filter(|(bit, _)| mask & bit != 0)
    .map(|(_, name)| name)
    .collect();
    format!(
        "BOINC workunit failed for good: error mask {mask:#x} ({}); page deadline {timeout_secs} s",
        if mask == 0 {
            "none".to_owned()
        } else if names.is_empty() {
            "unknown".to_owned()
        } else {
            names.join(", ")
        }
    )
}

#[cfg(test)]
mod terminal_log_tests {
    use super::*;

    #[test]
    fn a_page_that_fails_at_the_largest_deadline_is_listed_for_a_slower_class() {
        let mut job = crate::bundle::work::tests::job(1);
        job.engine.timeout_secs = 1800;
        let lines = terminal_log(&job, "BOINC workunit failed for good");
        assert_eq!(lines.len(), 1);
        assert!(
            lines[0].starts_with("boinc_terminal_failure job="),
            "{lines:?}"
        );
        assert!(lines[0].contains("timeout_secs=1800"), "{lines:?}");
        job.engine.timeout_secs = claim::MAX_TIMEOUT_SECS;
        let lines = terminal_log(&job, "BOINC workunit failed for good");
        assert_eq!(lines.len(), 2);
        assert!(
            lines[1].starts_with("boinc_page_at_deadline_cap job="),
            "{lines:?}"
        );
        assert!(
            lines[1].contains(&format!("page={}", job.message.page)),
            "{lines:?}"
        );
    }
}

#[cfg(test)]
mod terminal_reason_tests {
    #[test]
    fn names_the_mask_and_the_deadline() {
        assert_eq!(
            super::terminal_reason(Some(b"0x2\n"), 1800),
            "BOINC workunit failed for good: error mask 0x2 (too many error results); page deadline 1800 s"
        );
        assert_eq!(
            super::terminal_reason(Some(b"0x22"), 600),
            "BOINC workunit failed for good: error mask 0x22 (too many error results, no canonical result); page deadline 600 s"
        );
        assert_eq!(
            super::terminal_reason(None, 600),
            "BOINC workunit returned no output files (page deadline 600 s)"
        );
        assert!(super::terminal_reason(Some(b"0x2"), 1800).len() <= 200);
        // Assimilated twice: the marker holds the mask twice.
        assert!(super::terminal_reason(Some(b"0x2\n0x2\n"), 600).contains("error mask 0x2 "));
    }

    #[test]
    fn invalid_error_markers_are_not_missing_output_or_zero_masks() {
        for marker in [
            &b""[..],
            b"0x",
            b"broken",
            b"\xff",
            b"0x0x2",
            b"0x2\nbroken",
        ] {
            let reason = super::terminal_reason(Some(marker), 600);
            assert!(reason.contains("error mask unknown"), "{reason}");
            assert!(!reason.contains("no output files"), "{reason}");
        }
        assert!(super::terminal_reason(Some(b"0x0\n"), 600).contains("error mask 0x0 (none)"));
    }
}

/// What `collect` logs when a page's workunit fails for good (#1919). A page that fails with
/// the largest page deadline a retry may give (`claim::MAX_TIMEOUT_SECS`) has no larger one
/// left, so it is logged on its own line, to be listed for a slower class of host instead of
/// being retried again or dropped without a trace.
fn terminal_log(job: &boinc::Job, error: &str) -> Vec<String> {
    let page = format!(
        "job={} workunit={} page={} attempt={} timeout_secs={}",
        job.id,
        job.workunit(),
        job.message.page,
        job.attempt,
        job.engine.timeout_secs
    );
    let mut lines = vec![format!("boinc_terminal_failure {page} reason={error:?}")];
    if job.engine.timeout_secs >= claim::MAX_TIMEOUT_SECS {
        lines.push(format!(
            "boinc_page_at_deadline_cap {page}: no larger page deadline is left; \
             list it for a slower class of host (#1919)"
        ));
    }
    lines
}

/// Match stock batch_collect_assimilator's canonical output names.
pub async fn collect(
    root: &Path,
    spool: &Path,
    id: &str,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
) -> anyhow::Result<()> {
    collect_with(
        root,
        spool,
        id,
        curated,
        out,
        &CollectLedger::default(),
        &mut CollectTiming::default(),
    )
    .await
}

/// [`collect`] with the ledger its process shares and the job's timing.
pub(crate) async fn collect_with(
    root: &Path,
    spool: &Path,
    id: &str,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
    ledgers: &CollectLedger,
    timing: &mut CollectTiming,
) -> anyhow::Result<()> {
    let job = load(root, id)?.job;
    let workunit = job.workunit();
    let error_marker = spool.join(format!("{workunit}_error"));
    let marker = if error_marker.try_exists()? {
        Some(read(&error_marker, boinc::MAX_JSON).context("reading BOINC terminal error marker")?)
    } else {
        None
    };
    let no_output = spool.join(format!("{workunit}_no_output_files"));
    if marker.is_some() || no_output.try_exists()? {
        let _lock = Lock::take(root)?;
        let mut record = load(root, id)?;
        ensure!(record.stage != Stage::Published, "already published");
        let terminal = TerminalFailure::from_marker(marker.as_deref());
        let error = match &marker {
            Some(_) => terminal_reason(marker.as_deref(), job.engine.timeout_secs),
            None => {
                let note =
                    read(&no_output, boinc::MAX_JSON).context("reading the no-output marker")?;
                ensure!(
                    !bundle::spool::refused_before(&note, &record),
                    "the marker is of an earlier reservation of the job, which was given up"
                );
                no_output_reason(&note, job.engine.timeout_secs)
            }
        };
        ensure!(
            record
                .terminal
                .as_ref()
                .is_none_or(|proof| proof == &terminal)
                && (record.stage != Stage::Failed
                    || record.error.as_deref() == Some(error.as_str())),
            "terminal disposition changed; preserve the first proof and reconcile"
        );
        let first = record.stage != Stage::Failed;
        record.stage = Stage::Failed;
        record.error = Some(error);
        record.terminal = Some(terminal);
        // What the server read about the failed result (#1869) is saved with the first proof
        // and never after it: a dead letter's text comes from this record and must not change.
        if first {
            if let Some(found) = failed_result::read(spool, &workunit) {
                record.result_exit_status = found.exit_status;
                record.engine_failure = found.engine_failure;
            }
        }
        save(root, &record)?;
        if first {
            for line in terminal_log(&record.job, record.error.as_deref().unwrap_or_default()) {
                eprintln!("{line}");
            }
        }
        return Err(TerminalRecorded.into());
    }
    // The host id the caller gave is already saved (`set_origin`); the spool's is the fallback.
    if load(root, id)?
        .origin
        .as_ref()
        .and_then(|o| o.host)
        .is_none()
    {
        if let Ok(text) = std::fs::read_to_string(spool.join(format!("{workunit}__host_id"))) {
            set_origin(root, id, text.trim().parse().ok(), None)?;
        }
    }
    import_with(
        root,
        id,
        [
            &spool.join(format!("{workunit}__file_result.json")),
            &spool.join(format!("{workunit}__file_text.txt")),
            &spool.join(format!("{workunit}__file_layout.xml")),
        ],
        curated,
        out,
        ledgers,
        timing,
    )
    .await
}

#[cfg(test)]
mod put_same_tests {
    use super::*;
    use std::sync::{
        atomic::{AtomicU32, Ordering},
        Arc,
    };
    use std::time::Duration;
    use usnm_store::{local::LocalStore, StoreError};

    const FAST: Retry = Retry {
        tries: 4,
        first_wait: Duration::from_millis(1),
        max_wait: Duration::from_millis(2),
    };

    /// A store whose first `fail` `put_new` calls fail with `error` (the first
    /// `lose` of them after writing the object, as a lost answer does).
    #[derive(Debug)]
    struct Flaky {
        inner: LocalStore,
        fail: u32,
        lose: u32,
        error: fn() -> StoreError,
        calls: Arc<AtomicU32>,
    }

    #[async_trait::async_trait]
    impl ObjectStore for Flaky {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, StoreError> {
            self.inner.get(path).await
        }
        async fn put_new(&self, path: &str, body: Vec<u8>, ct: &str) -> Result<bool, StoreError> {
            let n = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
            if n <= self.fail {
                if n <= self.lose {
                    self.inner.put_new(path, body, ct).await?;
                }
                return Err((self.error)());
            }
            self.inner.put_new(path, body, ct).await
        }
        async fn put(&self, path: &str, body: Vec<u8>, ct: &str) -> Result<(), StoreError> {
            self.inner.put(path, body, ct).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, StoreError> {
            self.inner.list(prefix).await
        }
    }

    fn timeout() -> StoreError {
        StoreError::Io("put `alto/x.xml`: error sending request (timed out): client error (Connect): operation timed out".into())
    }

    fn flaky(
        fail: u32,
        lose: u32,
        error: fn() -> StoreError,
    ) -> (Flaky, Arc<AtomicU32>, tempfile::TempDir) {
        let dir = tempfile::tempdir().unwrap();
        let calls = Arc::new(AtomicU32::new(0));
        let store = Flaky {
            inner: LocalStore::new(dir.path()),
            fail,
            lose,
            error,
            calls: calls.clone(),
        };
        (store, calls, dir)
    }

    #[tokio::test]
    async fn a_connect_timeout_is_tried_again_and_the_object_published() {
        let (store, calls, _dir) = flaky(2, 0, timeout);
        put_same_with(
            &store,
            "alto/x.xml",
            b"alto".to_vec(),
            "application/xml",
            FAST,
        )
        .await
        .unwrap();
        assert_eq!(calls.load(Ordering::SeqCst), 3);
        assert_eq!(
            store.get("alto/x.xml").await.unwrap(),
            Some(b"alto".to_vec())
        );
    }

    #[tokio::test]
    async fn a_lost_answer_is_read_as_published_when_the_bytes_are_the_same() {
        let (store, calls, _dir) = flaky(1, 1, timeout);
        put_same_with(
            &store,
            "alto/x.xml",
            b"alto".to_vec(),
            "application/xml",
            FAST,
        )
        .await
        .unwrap();
        assert_eq!(calls.load(Ordering::SeqCst), 2);
    }

    #[tokio::test]
    async fn different_bytes_at_the_path_still_fail_after_a_retry() {
        let (store, _calls, _dir) = flaky(1, 0, timeout);
        store
            .inner
            .put_new("alto/x.xml", b"other".to_vec(), "application/xml")
            .await
            .unwrap();
        let e = put_same_with(
            &store,
            "alto/x.xml",
            b"alto".to_vec(),
            "application/xml",
            FAST,
        )
        .await
        .unwrap_err();
        assert!(e.to_string().contains("conflicts with retry"), "{e}");
    }

    #[tokio::test]
    async fn the_tries_are_bounded() {
        let (store, calls, _dir) = flaky(100, 0, timeout);
        let e = put_same_with(&store, "alto/x.xml", b"a".to_vec(), "x", FAST)
            .await
            .unwrap_err();
        assert!(e.to_string().contains("timed out"), "{e}");
        assert_eq!(calls.load(Ordering::SeqCst), FAST.tries);
    }

    #[tokio::test]
    async fn auth_and_refusals_fail_at_once() {
        for error in [
            (|| StoreError::Credential("no token".into())) as fn() -> StoreError,
            || StoreError::Http {
                op: "put",
                path: "p".into(),
                status: 403,
            },
            || StoreError::Http {
                op: "put",
                path: "p".into(),
                status: 400,
            },
        ] {
            let (store, calls, _dir) = flaky(100, 0, error);
            put_same_with(&store, "alto/x.xml", b"a".to_vec(), "x", FAST)
                .await
                .unwrap_err();
            assert_eq!(calls.load(Ordering::SeqCst), 1);
        }
    }

    #[tokio::test]
    async fn busy_and_throttled_responses_are_tried_again() {
        for status in [408, 429, 500, 503] {
            let (store, calls, _dir) = flaky(
                1,
                0,
                match status {
                    408 => || StoreError::Http {
                        op: "put",
                        path: "p".into(),
                        status: 408,
                    },
                    429 => || StoreError::Http {
                        op: "put",
                        path: "p".into(),
                        status: 429,
                    },
                    500 => || StoreError::Http {
                        op: "put",
                        path: "p".into(),
                        status: 500,
                    },
                    _ => || StoreError::Http {
                        op: "put",
                        path: "p".into(),
                        status: 503,
                    },
                },
            );
            put_same_with(&store, "alto/x.xml", b"a".to_vec(), "x", FAST)
                .await
                .unwrap();
            assert_eq!(calls.load(Ordering::SeqCst), 2, "{status}");
        }
    }
}

#[cfg(test)]
mod collect_ledger_tests {
    use super::*;
    use std::sync::Arc;
    use usnm_store::{local::LocalStore, StoreError};

    /// A store that counts its listings of the queued rows. Once armed, the next such listing
    /// is made, then says it is made (`listed`) and waits for `release`, so a file written
    /// meanwhile is not in it. Once armed with `fail`, the next such listing fails. Once armed
    /// with `on_read`, the next read of a file writes those rows first, as a dead letter and
    /// its requeue landing while a lookup reads.
    #[derive(Debug)]
    struct Gated {
        inner: LocalStore,
        lists: std::sync::atomic::AtomicUsize,
        hold: std::sync::Mutex<Option<(Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>)>>,
        fail: std::sync::atomic::AtomicBool,
        on_read: std::sync::Mutex<Option<ledger::Queued>>,
        /// Once set, reads of files whose path holds it fail.
        fail_read: std::sync::Mutex<Option<String>>,
        /// How many held listings still fail once released.
        fail_held: std::sync::atomic::AtomicUsize,
        /// Once armed, the next read of a file whose path holds the text says so and never ends.
        stick_read: std::sync::Mutex<Option<(String, Arc<tokio::sync::Notify>)>>,
    }

    impl Gated {
        fn new(dir: &Path) -> Self {
            Self {
                inner: LocalStore::new(dir),
                lists: Default::default(),
                hold: Default::default(),
                fail: Default::default(),
                on_read: Default::default(),
                fail_read: Default::default(),
                fail_held: Default::default(),
                stick_read: Default::default(),
            }
        }

        fn lists(&self) -> usize {
            self.lists.load(std::sync::atomic::Ordering::SeqCst)
        }

        /// Arms the hold; returns the `listed` and `release` signals.
        fn hold(&self) -> (Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>) {
            let pair: (Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>) =
                (Arc::default(), Arc::default());
            *self.hold.lock().unwrap() = Some((pair.0.clone(), pair.1.clone()));
            pair
        }
    }

    #[async_trait::async_trait]
    impl ObjectStore for Gated {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, StoreError> {
            let write = self.on_read.lock().unwrap().take();
            if let Some(q) = write {
                ledger::write_queued(&self.inner, std::slice::from_ref(&q), q.queued_at, "late")
                    .await
                    .unwrap();
            }
            let fail = self.fail_read.lock().unwrap().clone();
            if fail.is_some_and(|f| path.contains(&f)) {
                return Err(StoreError::Credential("read refused".into()));
            }
            let stuck = self
                .stick_read
                .lock()
                .unwrap()
                .take_if(|(part, _)| path.contains(part.as_str()));
            if let Some((_, reading)) = stuck {
                reading.notify_one();
                std::future::pending::<()>().await;
            }
            self.inner.get(path).await
        }
        async fn put_new(&self, path: &str, body: Vec<u8>, ct: &str) -> Result<bool, StoreError> {
            self.inner.put_new(path, body, ct).await
        }
        async fn put(&self, path: &str, body: Vec<u8>, ct: &str) -> Result<(), StoreError> {
            self.inner.put(path, body, ct).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, StoreError> {
            if !prefix.ends_with("/queued") {
                return self.inner.list(prefix).await;
            }
            self.lists.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if self.fail.swap(false, std::sync::atomic::Ordering::SeqCst) {
                return Err(StoreError::Credential("listing refused".into()));
            }
            let listed = self.inner.list(prefix).await;
            let hold = self.hold.lock().unwrap().take();
            if let Some((made, release)) = hold {
                made.notify_one();
                release.notified().await;
                let fail = self.fail_held.try_update(
                    std::sync::atomic::Ordering::SeqCst,
                    std::sync::atomic::Ordering::SeqCst,
                    |n| n.checked_sub(1),
                );
                if fail.is_ok() {
                    return Err(StoreError::Credential("listing refused".into()));
                }
            }
            listed
        }
    }

    fn queued(doc_id: &str, at: DateTime<Utc>) -> ledger::Queued {
        ledger::Queued {
            doc_id: doc_id.into(),
            batch: "batch".into(),
            batch_version: 1,
            reason: "ocr_bad".into(),
            language: "eng".into(),
            plan: "test".into(),
            attempt: 1,
            request_day: None,
            retry_message_at: None,
            retry_run: None,
            queued_at: at,
            column_cut_reread: None,
            message_score: None,
        }
    }

    fn t0() -> DateTime<Utc> {
        DateTime::from_timestamp_micros(Utc::now().timestamp_micros()).unwrap()
    }

    async fn write(store: &Gated, q: &ledger::Queued, run: &str) {
        ledger::write_queued(store, std::slice::from_ref(q), q.queued_at, run)
            .await
            .unwrap();
    }

    /// One job alone lists for itself, as a process of its own: the first lookup loads the
    /// ledger and lists once more to find nothing new, and each later lookup lists again and
    /// sees a file written since the last.
    #[tokio::test]
    async fn a_lookup_alone_lists_for_itself() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        let mut timing = CollectTiming::default();
        let page = ledgers.page(&store, "a", &mut timing).await.unwrap();
        assert_eq!(page.outstanding("a"), Some(&a));
        assert_eq!((timing.ledger_listed, timing.ledger_shared), (2, 0));
        assert_eq!(store.lists(), 2);
        let mut timing = CollectTiming::default();
        ledgers.page(&store, "a", &mut timing).await.unwrap();
        assert_eq!((timing.ledger_listed, timing.ledger_shared), (1, 0));
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &b, "second").await;
        let page = ledgers
            .page(&store, "b", &mut CollectTiming::default())
            .await
            .unwrap();
        assert_eq!(page.outstanding("b"), Some(&b));
    }

    /// Lookups that need a round while an older one lists run one of their own at once, and
    /// share it: a file written while the older round listed is in their answer, though not in
    /// that round's listing, and the two lookups list twice between them (a round that reads
    /// `b`, then one that finds nothing new), not twice each.
    #[tokio::test]
    async fn lookups_begun_during_a_listing_share_the_next_one() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let before = store.lists();
        let (listed, release) = store.hold();
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        let mut first = CollectTiming::default();
        let (mut tb, mut tc) = (CollectTiming::default(), CollectTiming::default());
        let (pa, (pb, pc)) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(ledgers.page(&store, "a", &mut first), async {
                // The first round has listed, without `b`.
                listed.notified().await;
                write(&store, &b, "second").await;
                // Both began before either runs a round.
                let after = ledgers.rounds().begun;
                let (pb, pc, ()) = futures::join!(
                    ledgers.page_after(&store, "b", after, &mut tb),
                    ledgers.page_after(&store, "b", after, &mut tc),
                    async { release.notify_one() }
                );
                (pb, pc)
            })
        })
        .await
        .expect("the lookups ended");
        assert_eq!(pa.unwrap().outstanding("a"), Some(&a));
        assert_eq!(pb.unwrap().outstanding("b"), Some(&b));
        assert_eq!(pc.unwrap().outstanding("b"), Some(&b));
        // Three rounds: the first lookup's, one that reads `b` and one that finds nothing new.
        // Which lookup runs the last two depends on which listing ends first, but the two later
        // lookups share at least one between them.
        let listed = first.ledger_listed + tb.ledger_listed + tc.ledger_listed;
        assert_eq!(listed, 3);
        assert_eq!(store.lists() - before, 3);
        assert!(tb.ledger_shared + tc.ledger_shared >= 1, "{tb:?} {tc:?}");
    }

    /// A lookup that needs a round while an older one lists does not wait for it: its own
    /// round lists and answers while the older listing is still held.
    #[tokio::test]
    async fn a_lookup_does_not_wait_for_an_older_listing() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let (listed, release) = store.hold();
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        let (mut timing, mut older) = (CollectTiming::default(), CollectTiming::default());
        let (pa, pb) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(ledgers.page(&store, "a", &mut older), async {
                listed.notified().await;
                write(&store, &b, "second").await;
                // Answered with the older listing still held.
                let pb = ledgers.page(&store, "b", &mut timing).await;
                release.notify_one();
                pb
            })
        })
        .await
        .expect("the lookup did not wait for the held listing");
        pa.unwrap();
        assert_eq!(pb.unwrap().outstanding("b"), Some(&b));
        assert_eq!((timing.ledger_listed, timing.ledger_shared), (2, 0));
    }

    /// Staggered lookups on a warm ledger, through `page`: two lists side by side, a third
    /// waits for one to end and begins the next round, and a fourth shares it.
    #[tokio::test]
    async fn lookups_past_the_overlap_share_the_next_round() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let before = store.lists();
        let mut t: [CollectTiming; 4] = Default::default();
        let [t1, t2, t3, t4] = &mut t;
        let (one, release_one) = store.hold();
        let pages = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(ledgers.page(&store, "a", t1), async {
                one.notified().await;
                let (two, release_two) = store.hold();
                futures::join!(ledgers.page(&store, "a", t2), async {
                    two.notified().await;
                    // Two rounds are listing: these two wait, then share one round.
                    futures::join!(
                        ledgers.page(&store, "a", t3),
                        ledgers.page(&store, "a", t4),
                        async {
                            release_one.notify_one();
                            release_two.notify_one();
                        }
                    )
                })
            })
        })
        .await
        .expect("the lookups ended");
        let (p1, (p2, (p3, p4, ()))) = pages;
        for page in [p1, p2, p3, p4] {
            assert_eq!(page.unwrap().outstanding("a"), Some(&a));
        }
        assert_eq!(store.lists() - before, 3, "{t:?}");
        assert_eq!((t[0].ledger_listed, t[1].ledger_listed), (1, 1), "{t:?}");
        assert_eq!(t[2].ledger_listed + t[3].ledger_listed, 1, "{t:?}");
        assert_eq!(t[2].ledger_shared + t[3].ledger_shared, 1, "{t:?}");
    }

    /// Two rounds overlap; the older reads a new file while a requeue lands, and the newer,
    /// which listed before the requeue, then finds nothing new. The newer round is not used:
    /// its lookup lists again and answers with the requeue.
    #[tokio::test]
    async fn a_round_that_listed_before_another_rounds_reads_is_not_used() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        write(
            &store,
            &queued("z", a.queued_at + chrono::Duration::seconds(1)),
            "between",
        )
        .await;
        let again = queued("a", a.queued_at + chrono::Duration::seconds(2));
        let (mut older, mut newer) = (CollectTiming::default(), CollectTiming::default());
        let (one, release_one) = store.hold();
        let (po, pn) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(ledgers.page(&store, "a", &mut older), async {
                one.notified().await;
                let (two, release_two) = store.hold();
                let after = ledgers.rounds().begun;
                futures::join!(ledgers.page_after(&store, "a", after, &mut newer), async {
                    two.notified().await;
                    // The older round reads `z` now, and the requeue lands as it does.
                    *store.on_read.lock().unwrap() = Some(again.clone());
                    release_one.notify_one();
                    // Let the older round end before the newer one finds nothing new.
                    while ledgers.rounds().running.len() > 1 {
                        tokio::task::yield_now().await;
                    }
                    release_two.notify_one();
                })
                .0
            })
        })
        .await
        .expect("the lookups ended");
        assert_eq!(po.unwrap().outstanding("a"), Some(&again));
        assert_eq!(pn.unwrap().outstanding("a"), Some(&again));
        assert!(newer.ledger_listed + newer.ledger_shared >= 2, "{newer:?}");
    }

    /// The other order: the newer round reads a new file while a requeue lands, then the older
    /// round, which listed before it, finds nothing new. The older round is not used either.
    #[tokio::test]
    async fn an_older_round_ending_after_a_newer_ones_reads_is_not_used() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        write(
            &store,
            &queued("z", a.queued_at + chrono::Duration::seconds(1)),
            "between",
        )
        .await;
        let again = queued("a", a.queued_at + chrono::Duration::seconds(2));
        let (mut older, mut newer) = (CollectTiming::default(), CollectTiming::default());
        let (one, release_one) = store.hold();
        let (po, pn) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(ledgers.page(&store, "a", &mut older), async {
                one.notified().await;
                // The newer round lists unheld, reads `z`, and the requeue lands as it does.
                *store.on_read.lock().unwrap() = Some(again.clone());
                let pn = ledgers.page(&store, "a", &mut newer).await;
                release_one.notify_one();
                pn
            })
        })
        .await
        .expect("the lookups ended");
        assert_eq!(po.unwrap().outstanding("a"), Some(&again));
        assert_eq!(pn.unwrap().outstanding("a"), Some(&again));
        assert!(older.ledger_listed + older.ledger_shared >= 2, "{older:?}");
    }

    /// A file written while a round reads the files it found new is not in that round's
    /// listing, so the lookup lists again and answers with it.
    #[tokio::test]
    async fn a_file_written_while_a_round_reads_is_found_by_the_next() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        // A dead letter and a requeue of `a`: the requeue lands while the dead letter is read.
        let again = queued("a", a.queued_at + chrono::Duration::seconds(2));
        let between = queued("z", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &between, "between").await;
        *store.on_read.lock().unwrap() = Some(again.clone());
        let mut timing = CollectTiming::default();
        let page = ledgers.page(&store, "a", &mut timing).await.unwrap();
        assert_eq!(page.outstanding("a"), Some(&again));
        assert_eq!((timing.ledger_listed, timing.ledger_shared), (3, 0));
    }

    /// A round that fails after merging some of its new files leaves the last clean round
    /// behind it unshared: a lookup that began before that clean round, and waited past the
    /// failed one, lists again rather than answer from reads no listing came after.
    #[tokio::test]
    async fn a_round_that_fails_part_way_stops_the_last_one_from_being_shared() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let rounds = ledgers.rounds().begun;
        // Two new files; the round merges one and fails reading the other.
        write(
            &store,
            &queued("b", a.queued_at + chrono::Duration::seconds(1)),
            "ok",
        )
        .await;
        let c = queued("c", a.queued_at + chrono::Duration::seconds(2));
        write(&store, &c, "refused").await;
        *store.fail_read.lock().unwrap() = Some("refused".into());
        let mut failed = CollectTiming::default();
        ledgers.page(&store, "b", &mut failed).await.unwrap_err();
        assert_eq!(
            failed.ledger_listed, 1,
            "a failed round still counts its listing"
        );
        *store.fail_read.lock().unwrap() = None;
        // A lookup that began before the last clean round ended.
        let mut timing = CollectTiming::default();
        let page = ledgers
            .page_after(&store, "c", rounds - 1, &mut timing)
            .await
            .unwrap();
        assert_eq!(page.outstanding("c"), Some(&c));
        assert_eq!(timing.ledger_shared, 0);
        assert_eq!(timing.ledger_listed, 2);
    }

    /// Yields until `ready` holds of the rounds.
    async fn until(ledgers: &CollectLedger, ready: impl Fn(&Rounds) -> bool) {
        tokio::time::timeout(std::time::Duration::from_secs(10), async {
            while !ready(&ledgers.rounds()) {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("the rounds settled");
    }

    /// A lookup woken again and again while the round it waits for still lists (here by other
    /// jobs' rounds that fail) does not count those wakes as listings: it waits for that round
    /// and answers with a file written before it began.
    #[tokio::test]
    async fn wakes_while_a_round_lists_are_not_counted_as_listings() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &b, "second").await;
        let after = ledgers.rounds().begun;
        let (start_l, (listed, release)) = (tokio::sync::Notify::new(), store.hold());
        let (mut tm, mut tl) = (CollectTiming::default(), CollectTiming::default());
        let (_, page, ()) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(
                ledgers.page_after(&store, "a", after, &mut tm),
                async {
                    start_l.notified().await;
                    ledgers.page_after(&store, "b", after, &mut tl).await
                },
                async {
                    listed.notified().await;
                    start_l.notify_one();
                    until(&ledgers, |r| r.waiting.len() == 1).await;
                    for _ in 0..super::OVERLAP + 5 {
                        store.fail.store(true, std::sync::atomic::Ordering::SeqCst);
                        ledgers
                            .page(&store, "a", &mut CollectTiming::default())
                            .await
                            .unwrap_err();
                        until(&ledgers, |r| r.running.len() == 1 && r.waiting.len() == 1).await;
                    }
                    release.notify_one();
                }
            )
        })
        .await
        .expect("the lookups ended");
        assert_eq!(page.unwrap().outstanding("b"), Some(&b));
    }

    /// A lookup that waits on round after round that fails does not count them as listings:
    /// once they have all failed it lists for itself and answers with a file written before
    /// it began.
    #[tokio::test]
    async fn shared_rounds_that_fail_are_not_counted_as_listings() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &b, "second").await;
        const FAILED: usize = 6;
        store
            .fail_held
            .store(FAILED, std::sync::atomic::Ordering::SeqCst);
        let after = ledgers.rounds().begun;
        let starts: Vec<tokio::sync::Notify> =
            (0..=FAILED).map(|_| tokio::sync::Notify::new()).collect();
        // Each failing lookup begins when its round is the newest, so it lists for itself.
        let failing = futures::future::join_all(starts[1..].iter().map(|start| async {
            start.notified().await;
            let begun = ledgers.rounds().begun;
            ledgers
                .page_after(&store, "a", begun, &mut CollectTiming::default())
                .await
        }));
        let mut timing = CollectTiming::default();
        let (failed, page, ()) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
            futures::join!(
                failing,
                async {
                    starts[0].notified().await;
                    ledgers.page_after(&store, "b", after, &mut timing).await
                },
                async {
                    let (listed, mut release) = store.hold();
                    starts[1].notify_one();
                    listed.notified().await;
                    starts[0].notify_one();
                    until(&ledgers, |r| r.waiting.len() == 1).await;
                    for start in &starts[2..] {
                        let (listed, next) = store.hold();
                        start.notify_one();
                        listed.notified().await;
                        release.notify_one();
                        release = next;
                        // The older round has ended and the lookup waits on the newer one.
                        until(&ledgers, |r| r.running.len() == 1 && r.waiting.len() == 1).await;
                    }
                    release.notify_one();
                }
            )
        })
        .await
        .expect("the lookups ended");
        assert!(failed.iter().all(Result::is_err));
        assert_eq!(page.unwrap().outstanding("b"), Some(&b));
        assert!(timing.ledger_listed >= 1, "{timing:?}");
    }

    /// A round that fails is not used by anyone: the next lookup runs one of its own.
    #[tokio::test]
    async fn a_failed_round_is_run_again() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        store.fail.store(true, std::sync::atomic::Ordering::SeqCst);
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap_err();
        let mut timing = CollectTiming::default();
        let page = ledgers.page(&store, "a", &mut timing).await.unwrap();
        assert_eq!(page.outstanding("a"), Some(&a));
        assert_eq!((timing.ledger_listed, timing.ledger_shared), (2, 0));
    }

    /// Begins a round by hand, for tests that end rounds in a set order.
    fn begin(ledgers: &CollectLedger) -> Running<'_> {
        let mut rounds = ledgers.rounds();
        rounds.begun += 1;
        let number = rounds.begun;
        rounds.running.insert(number);
        Running {
            ledger: ledgers,
            number,
            listed: false,
            clean: None,
            merging: None,
        }
    }

    /// A lookup at its listing cap does not answer from a copy that a failed round left part
    /// merged: it fails, unless a whole round has begun and ended since.
    #[tokio::test]
    async fn a_lookup_at_the_cap_fails_after_a_partial_merge_until_a_whole_round() {
        for refreshed in [false, true] {
            let dir = tempfile::tempdir().unwrap();
            let store = Gated::new(dir.path());
            let a = queued("a", t0());
            write(&store, &a, "first").await;
            let ledgers = CollectLedger::default();
            ledgers
                .page(&store, "a", &mut CollectTiming::default())
                .await
                .unwrap();
            let lists = store.lists();
            let after = ledgers.rounds().begun;
            let mut timing = CollectTiming::default();
            // As many rounds as may run are always running, so the lookup only ever waits.
            let mut running: std::collections::VecDeque<_> =
                (0..super::OVERLAP).map(|_| begin(&ledgers)).collect();
            let mut lookup = Box::pin(ledgers.page_after(&store, "a", after, &mut timing));
            assert!(futures::poll!(lookup.as_mut()).is_pending());
            // Five whole rounds, each of which found something new.
            for _ in 0..5 {
                assert_eq!(ledgers.rounds().waiting.len(), 1);
                running.push_back(begin(&ledgers));
                let mut round = running.pop_front().unwrap();
                round.listed = true;
                round.clean = Some(false);
                drop(round);
                if ledgers.rounds().whole < after + 5 {
                    assert!(futures::poll!(lookup.as_mut()).is_pending());
                }
            }
            // Before the lookup looks again, another round fails after its listing.
            let mut failed = running.pop_front().unwrap();
            failed.merging = Some(ledgers.merging.try_lock().unwrap());
            failed.listed = true;
            drop(failed);
            // One that listed before the failure does not make the copy whole.
            let mut older = running.pop_front().unwrap();
            older.listed = true;
            older.clean = Some(true);
            drop(older);
            if refreshed {
                let mut round = begin(&ledgers);
                round.listed = true;
                round.clean = Some(false);
                drop(round);
            }
            let page = tokio::time::timeout(std::time::Duration::from_secs(10), lookup)
                .await
                .expect("the lookup ended");
            if refreshed {
                assert_eq!(page.unwrap().outstanding("a"), Some(&a));
            } else {
                let error = page.unwrap_err().to_string();
                assert!(error.contains("failed part way"), "{error}");
            }
            assert_eq!(store.lists(), lists, "the lookup only shared rounds");
        }
    }

    /// A lookup dropped while its round lists ends that round: a lookup waiting for it wakes
    /// and runs a round of its own.
    #[tokio::test]
    async fn a_lookup_cancelled_while_it_lists_wakes_the_waiting() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let (after, stale) = {
            let rounds = ledgers.rounds();
            (rounds.begun, rounds.stale)
        };
        let (listed, _release) = store.hold();
        let (mut tc, mut tw) = (CollectTiming::default(), CollectTiming::default());
        let mut cancelled = Box::pin(ledgers.page(&store, "a", &mut tc));
        tokio::time::timeout(std::time::Duration::from_secs(10), async {
            tokio::select! {
                _ = &mut cancelled => panic!("the listing is held"),
                () = listed.notified() => {}
            }
        })
        .await
        .expect("the round listed");
        // Not in the held listing.
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &b, "second").await;
        let mut waiter = Box::pin(ledgers.page_after(&store, "b", after, &mut tw));
        assert!(futures::poll!(waiter.as_mut()).is_pending());
        assert_eq!(ledgers.rounds().waiting.len(), 1);
        drop(cancelled);
        {
            let rounds = ledgers.rounds();
            assert!(rounds.running.is_empty());
            assert!(rounds.waiting.is_empty());
            assert_eq!(rounds.stale, stale, "nothing was merged");
        }
        let page = tokio::time::timeout(std::time::Duration::from_secs(10), waiter)
            .await
            .expect("the waiting lookup woke")
            .unwrap();
        assert_eq!(page.outstanding("b"), Some(&b));
        assert_eq!((tw.ledger_listed, tw.ledger_shared), (2, 0));
    }

    /// A lookup dropped after its round merged one of two new files leaves the copy marked
    /// stale: the lookup waiting for it answers only after rounds of its own.
    #[tokio::test]
    async fn a_lookup_cancelled_part_way_through_its_merges_forces_a_fresh_round() {
        let dir = tempfile::tempdir().unwrap();
        let store = Gated::new(dir.path());
        let a = queued("a", t0());
        write(&store, &a, "first").await;
        let ledgers = CollectLedger::default();
        ledgers
            .page(&store, "a", &mut CollectTiming::default())
            .await
            .unwrap();
        let clean = ledgers.rounds().clean;
        let b = queued("b", a.queued_at + chrono::Duration::seconds(1));
        write(&store, &b, "merged").await;
        let c = queued("c", a.queued_at + chrono::Duration::seconds(2));
        write(&store, &c, "stuck").await;
        let reading = Arc::new(tokio::sync::Notify::new());
        *store.stick_read.lock().unwrap() = Some(("stuck".into(), reading.clone()));
        let (mut tc, mut tw) = (CollectTiming::default(), CollectTiming::default());
        let mut cancelled = Box::pin(ledgers.page(&store, "b", &mut tc));
        tokio::time::timeout(std::time::Duration::from_secs(10), async {
            tokio::select! {
                _ = &mut cancelled => panic!("the read is stuck"),
                () = reading.notified() => {}
            }
            // The files are read side by side, so the stuck read can start before the first
            // file is merged.
            while ledgers
                .tracked()
                .ledger
                .for_page("b")
                .outstanding("b")
                .is_none()
            {
                tokio::select! {
                    _ = &mut cancelled => panic!("the read is stuck"),
                    () = tokio::time::sleep(std::time::Duration::from_millis(5)) => {}
                }
            }
        })
        .await
        .expect("the round merged its first file");
        assert_eq!(
            ledgers.tracked().ledger.for_page("b").outstanding("b"),
            Some(&b)
        );
        // Begun before the last clean round, so only the stale mark keeps it from that one.
        let mut waiter = Box::pin(ledgers.page_after(&store, "c", clean - 1, &mut tw));
        assert!(futures::poll!(waiter.as_mut()).is_pending());
        drop(cancelled);
        {
            let rounds = ledgers.rounds();
            assert!(rounds.running.is_empty());
            assert_eq!(rounds.stale, rounds.begun);
            assert_eq!(rounds.partial, rounds.begun);
        }
        let page = tokio::time::timeout(std::time::Duration::from_secs(10), waiter)
            .await
            .expect("the waiting lookup woke")
            .unwrap();
        assert_eq!(page.outstanding("c"), Some(&c));
        assert_eq!((tw.ledger_listed, tw.ledger_shared), (2, 0));
    }
}

#[cfg(test)]
mod ledger_row_score_tests {
    /// A marked row's score must come back bit for bit from a claim or a
    /// journal (#2122): adoption compares it exactly. 0.23529411764705882 is
    /// the value that once read one ulp off without `float_roundtrip`.
    #[test]
    fn a_message_score_round_trips_exactly() {
        for score in [0.23529411764705882_f64, 0.1, 1.0 / 3.0, 0.9999999999999999] {
            let row = super::LedgerRow {
                batch_version: 1,
                reason: "bulk".into(),
                language: "eng".into(),
                plan: "colcut-reread".into(),
                attempt: 1,
                request_day: None,
                queued_at: "2026-12-20T00:00:00.000000Z".into(),
                retry_message_at: Some("2026-12-20T00:00:00.000000Z".into()),
                retry_run: None,
                column_cut_reread: Some("c".repeat(64)),
                message_score: Some(score),
            };
            let text = serde_json::to_string(&row).unwrap();
            let back: super::LedgerRow = serde_json::from_str(&text).unwrap();
            assert_eq!(
                back.message_score.map(f64::to_bits),
                Some(score.to_bits()),
                "{text}"
            );
            let value: serde_json::Value = serde_json::from_str(&text).unwrap();
            let back: super::LedgerRow = serde_json::from_value(value).unwrap();
            assert_eq!(back.message_score.map(f64::to_bits), Some(score.to_bits()));
        }
    }
}

#[cfg(test)]
mod scan_group_tests {
    use super::{scans_in_group, SCANS_TOGETHER, SCAN_BYTES_TOGETHER};

    #[test]
    fn a_group_of_scans_is_bounded_by_count_and_by_bytes() {
        let of = |sizes: &[u64]| scans_in_group(sizes.iter().copied());
        assert_eq!(of(&[1; 20]), SCANS_TOGETHER);
        assert_eq!(of(&[1; 3]), 3);
        let half = SCAN_BYTES_TOGETHER / 2;
        assert_eq!(of(&[half, half, 1]), 2);
        assert_eq!(of(&[half, half + 1, 1]), 1);
        // One larger than the bound still goes, alone.
        assert_eq!(of(&[SCAN_BYTES_TOGETHER + 1, 1]), 1);
    }
}

#[cfg(all(test, unix))]
mod slot_mode_tests {
    use super::{accept_refusal, atomic_in_slot, slot_removable};
    use std::io::{Error, ErrorKind};
    use std::os::unix::fs::PermissionsExt as _;

    #[test]
    fn a_refused_change_passes_only_if_the_file_already_grants_it() {
        let file = tempfile::tempfile().unwrap();
        let after = |has: u32, refusal: ErrorKind| {
            file.set_permissions(std::fs::Permissions::from_mode(has))
                .unwrap();
            accept_refusal(&file, 0o644, Err(Error::from(refusal)))
        };
        // 0777 is what a Windows folder shows under WSL.
        after(0o777, ErrorKind::PermissionDenied).unwrap();
        after(0o644, ErrorKind::PermissionDenied).unwrap();
        for short in [0o600, 0o640] {
            let e = after(short, ErrorKind::PermissionDenied).unwrap_err();
            assert_eq!(e.kind(), ErrorKind::PermissionDenied);
        }
        // Any other failure stands, whatever the mode.
        let e = after(0o777, ErrorKind::ReadOnlyFilesystem).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::ReadOnlyFilesystem);
    }

    #[test]
    fn a_refused_change_of_a_directory_passes_only_if_any_user_can_already_empty_it() {
        let slot = tempfile::tempdir().unwrap();
        let dir = std::fs::File::open(slot.path()).unwrap();
        let after = |has: u32, refusal: ErrorKind| {
            dir.set_permissions(std::fs::Permissions::from_mode(has))
                .unwrap();
            accept_refusal(&dir, 0o777, Err(Error::from(refusal)))
        };
        after(0o777, ErrorKind::PermissionDenied).unwrap();
        for short in [0o755, 0o775] {
            let e = after(short, ErrorKind::PermissionDenied).unwrap_err();
            assert_eq!(e.kind(), ErrorKind::PermissionDenied);
        }
        let e = after(0o777, ErrorKind::ReadOnlyFilesystem).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::ReadOnlyFilesystem);

        after(0o755, ErrorKind::PermissionDenied).unwrap_err();
        slot_removable(slot.path()).unwrap();
        let has = slot.path().metadata().unwrap().permissions().mode();
        assert_eq!(has & 0o777, 0o777);
        let e = slot_removable(&slot.path().join("none")).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::NotFound);
    }

    #[test]
    fn a_slot_file_is_readable_by_the_client() {
        let slot = tempfile::tempdir().unwrap();
        let path = slot.path().join("fraction_done");
        atomic_in_slot(&path, b"0.5\n").unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), b"0.5\n");
        let has = path.metadata().unwrap().permissions().mode();
        assert_eq!(has & 0o7777, 0o644);
    }
}
