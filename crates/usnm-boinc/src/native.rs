//! The native `usnm_ocr` and `usnm_gold` apps (#1418): the page contract of the worker image,
//! in a BOINC slot, with no container runtime. docs/boinc/apps/native-ocr.md has the design.
//!
//! A task is three processes, so the client's control channel keeps working while pages are
//! read and a stop reaches everything at once:
//!
//! - [`run_slot`], which the client starts, checks the build and the unit, keeps the channel,
//!   and writes `boinc_finish_called` when the unit is done (not when it asked for a retry).
//! - [`run_unit`], in its own process group, is `usnm-boinc work`: the same [`crate::worker`]
//!   code, so a page, a bundle and a gold unit read and write what they do in the container.
//! - [`exec_engine`] is what `tesseract` resolves to in the unit. It sets the limits the
//!   container's `job.toml` gets from its cgroup and execs the bundled engine.
//!
//! Windows has no process groups, rlimits or exec, so there the unit and everything it starts
//! run in a job object (`win`): kill-on-close takes the place of the parent-death signal, the
//! job's per-process limits those of `exec_engine`, and the unit runs the engine directly.
//!
//! A job names its build by `engine.image`, and host trust is keyed to that digest, so this
//! worker refuses any job that doesn't name exactly this build. Here the digest is the sha256
//! of the build manifest, which lists every file of the build.
use crate::{gold, worker::CPU_DEADLINE_ENV};
use anyhow::{bail, ensure, Context};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    ops::ControlFlow,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};
use usnm_ocr_contract::boinc::{self, bundle, is_sha256, Job};
#[cfg(unix)]
use usnm_ocr_quality::slot::ChildAction;
use usnm_ocr_quality::slot::{
    resolve_slot_file, write_atomic, write_mmap_channel, BoincControl, APP_STATUS_OFFSET,
    FINISH_FILE, FRACTION_FILE, MMAP_FILE,
};
use usnm_ocr_worker::engine;

#[cfg(windows)]
mod win;

/// The manifest's open name in the slot.
pub const MANIFEST_FILE: &str = "usnm_native_build.json";
/// The bundled engine's open name in the slot.
pub const TESSERACT_FILE: &str = "usnm_tesseract";
/// The worker's name in the manifest.
pub const WORKER_FILE: &str = "usnm_ocr";
/// A model's open name is this followed by its file name.
pub const MODEL_PREFIX: &str = "tessdata_";
/// A model's notice and licence, which its licence says ship with it (Apache-2.0 section 4):
/// `notice_<model>_<file>`. The engine image keeps them in `/opt/tessdata/notices/<model>/`.
pub const NOTICE_PREFIX: &str = "notice_";
/// The models whose releases carry a notice and licence, their files, and the release's
/// `SHA256SUMS` (the repository's copy, which `ocr/engines/tesseract/Containerfile` pins by
/// hash): chr_phoenix (#1621).
pub const NOTICES: &[(&str, &[&str], &str)] = &[(
    "chr_phoenix",
    &["NOTICE.md", "LICENSE-Apache-2.0.txt"],
    include_str!("../../../ocr/models/chr-phoenix/SHA256SUMS"),
)];
pub const MANIFEST_VERSION: u32 = 1;
/// The BOINC platform this worker is built for, which its manifest names. Each platform is its
/// own build, with its own digest and its own trust.
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub const PLATFORM: &str = "x86_64-pc-linux-gnu";
#[cfg(all(target_os = "linux", target_arch = "aarch64"))]
pub const PLATFORM: &str = "aarch64-unknown-linux-gnu";
#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
pub const PLATFORM: &str = "arm64-apple-darwin";
#[cfg(all(target_os = "macos", target_arch = "x86_64"))]
pub const PLATFORM: &str = "x86_64-apple-darwin";
#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
pub const PLATFORM: &str = "windows_x86_64";
const MAX_MANIFEST: usize = 64 << 10;
const MAX_BUILD_FILE: u64 = 256 << 20;

/// What the container's `job.toml` allows (`--memory=1536m --memory-swap=1536m`). On Linux it
/// bounds address space, which is stricter than the cgroup's resident limit; on Windows the job
/// bounds the committed memory of each process.
pub const MEMORY_BYTES: u64 = 1536 << 20;
/// The container's scratch tmpfs (`--tmpfs=/tmp:rw,size=512m`), as a limit on any one file.
#[cfg(unix)]
pub const FILE_BYTES: u64 = 512 << 20;
#[cfg(unix)]
const OPEN_FILES: u64 = 256;
/// Where the slot holds the engine's view of the build.
const ENGINE_DIR: &str = "usnm_engine";
const TMP_DIR: &str = "usnm_tmp";
/// In the slot, how the engine ended the page the unit failed ([`engine::EngineFailure`] as
/// JSON): the unit writes it and the task, which sees only the unit's exit status, reads it
/// back so that its own last stderr line can carry it (#1869).
const ENGINE_FAILURE_FILE: &str = "usnm_engine_failure.json";
/// The most of [`ENGINE_FAILURE_FILE`] the task reads: several times a valid record.
const MAX_ENGINE_FAILURE: u64 = 8 << 10;
/// The engine's path, which the unit runs directly on Windows and the `tesseract` link execs on
/// Unix.
pub(crate) const REAL_TESSERACT_ENV: &str = "USNM_TESSERACT_REAL";
#[cfg(unix)]
const PARENT_ENV: &str = "USNM_TASK_PID";
/// These two carry the output configs the engine image copies from Debian's package.
const CONFIGS: [(&str, &str); 2] = [
    ("alto", "tessedit_create_alto 1\n"),
    (
        "txt",
        "# This config file should be used with other config files which create renderers.\n\
         # usage example: tesseract eurotext.tif eurotext txt hocr pdf\n\
         tessedit_create_txt 1\n",
    ),
];

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BuildFile {
    pub bytes: u64,
    pub sha256: String,
}

/// `usnm_native_build.json`: every file of a build, by open name.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub engine_version: String,
    pub files: BTreeMap<String, BuildFile>,
    pub platform: String,
    pub v: u32,
}

/// A build's identity, as a job and the trust list name it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Build {
    /// `sha256:<manifest digest>`, the job's `engine.image`.
    pub image: String,
    /// `sha256:<engine digest>`, a gold job's `engine.base`.
    pub base: String,
    pub manifest: Manifest,
}

/// The locked models, by open name.
fn locked_models() -> anyhow::Result<BTreeMap<String, String>> {
    let mut models = BTreeMap::new();
    for line in engine::MODELS_LOCK.lines().filter(|l| !l.starts_with('#')) {
        let fields: Vec<_> = line.split_whitespace().collect();
        if let [name, _, sum] = fields[..] {
            let file = name
                .strip_prefix("tessdata/")
                .context("model outside tessdata")?;
            models.insert(format!("{MODEL_PREFIX}{file}"), sum.to_owned());
        }
    }
    ensure!(!models.is_empty(), "no models in the lock");
    Ok(models)
}

/// The locked notices, by open name, each with its path under the tessdata directory
/// (`notices/<model>/<file>`), from the release's `SHA256SUMS`.
fn locked_notices() -> anyhow::Result<BTreeMap<String, (String, String)>> {
    let mut out = BTreeMap::new();
    for (model, files, sums) in NOTICES {
        for file in *files {
            let sum = sums
                .lines()
                .find_map(|l| {
                    let (sum, name) = l.split_once("  ")?;
                    (name == *file).then_some(sum)
                })
                .with_context(|| format!("{model}'s SHA256SUMS has no {file}"))?;
            ensure!(is_sha256(sum), "{model}'s {file} has no sha256");
            out.insert(
                format!("{NOTICE_PREFIX}{model}_{file}"),
                (format!("notices/{model}/{file}"), sum.to_owned()),
            );
        }
    }
    Ok(out)
}

impl Manifest {
    fn validate(&self) -> anyhow::Result<()> {
        ensure!(self.v == MANIFEST_VERSION, "unsupported build manifest");
        ensure!(self.platform == PLATFORM, "unsupported build platform");
        for (name, file) in &self.files {
            ensure!(
                is_sha256(&file.sha256) && (1..=MAX_BUILD_FILE).contains(&file.bytes),
                "invalid build file {name}"
            );
        }
        for name in [WORKER_FILE, TESSERACT_FILE] {
            ensure!(self.files.contains_key(name), "the build has no {name}");
        }
        let models = locked_models()?;
        let notices = locked_notices()?;
        ensure!(
            self.files.len() == models.len() + notices.len() + 2,
            "the build's files aren't the locked set"
        );
        for (name, sum) in models {
            ensure!(
                self.files.get(&name).is_some_and(|f| f.sha256 == sum),
                "the build's {name} isn't the locked model"
            );
        }
        for (name, (_, sum)) in notices {
            ensure!(
                self.files.get(&name).is_some_and(|f| f.sha256 == sum),
                "the build's {name} isn't the model release's notice"
            );
        }
        Ok(())
    }

    fn build(self, bytes: &[u8]) -> anyhow::Result<Build> {
        self.validate()?;
        Ok(Build {
            image: format!("sha256:{}", boinc::sha256(bytes)),
            base: format!("sha256:{}", self.files[TESSERACT_FILE].sha256),
            manifest: self,
        })
    }
}

/// The size and sha256 of a file of the build.
fn digest(path: &Path) -> anyhow::Result<BuildFile> {
    let (bytes, sha256) = gold::work::sha256_file(path, MAX_BUILD_FILE)?;
    Ok(BuildFile { bytes, sha256 })
}

/// Writes the build's manifest. Refuses a model that isn't the locked one, a notice that isn't
/// its release's (`<tessdata>/notices/<model>/<file>`), and an engine that isn't the locked
/// engine version.
pub fn write_manifest(
    worker: &Path,
    tesseract: &Path,
    tessdata: &Path,
    out: &Path,
) -> anyhow::Result<Build> {
    let mut files = BTreeMap::new();
    files.insert(WORKER_FILE.to_owned(), digest(worker)?);
    files.insert(TESSERACT_FILE.to_owned(), digest(tesseract)?);
    for name in locked_models()?.keys() {
        let file = name.strip_prefix(MODEL_PREFIX).context("model name")?;
        files.insert(name.clone(), digest(&tessdata.join(file))?);
    }
    for (name, (path, _)) in locked_notices()? {
        files.insert(name, digest(&tessdata.join(path))?);
    }
    let version = Command::new(tesseract).arg("--version").output()?;
    let version = String::from_utf8_lossy(&version.stdout);
    let engine_version = version
        .lines()
        .next()
        .and_then(|l| l.strip_prefix("tesseract "))
        .context("can't read the engine's version")?
        .trim()
        .to_owned();
    let manifest = Manifest {
        engine_version,
        files,
        platform: PLATFORM.into(),
        v: MANIFEST_VERSION,
    };
    let bytes = serde_json::to_vec_pretty(&manifest)?;
    let build = manifest.build(&bytes)?;
    std::fs::write(out, &bytes)?;
    Ok(build)
}

/// The kinds of unit this worker runs. Every other job file is refused, so a unit of another
/// app can't reach the shared dispatch in [`crate::worker::run`].
#[derive(Debug, Clone, PartialEq, Eq)]
struct Unit {
    /// The job's `engine.image`.
    image: String,
    /// The job's `engine.base`, for a gold unit.
    base: Option<String>,
    /// The deadline of one read.
    timeout_secs: u32,
    /// A gold unit reports wall-clock crop times and its validator bounds them, so it starts
    /// again after a suspension rather than stopping mid-crop.
    restart_after_suspend: bool,
}

fn read_unit(work: &Path) -> anyhow::Result<Unit> {
    for other in [
        crate::assess::JOB_FILE,
        crate::surya::JOB_FILE,
        crate::quality::JOB_FILE,
        crate::qwen::JOB_FILE,
        crate::ndlocr::JOB_FILE,
    ] {
        ensure!(
            !work.join(other).exists(),
            "{other} is not a unit of this app"
        );
    }
    if work.join(gold::job::JOB_FILE).exists() {
        let job: gold::job::Job = serde_json::from_slice(&crate::read(
            &work.join(gold::job::JOB_FILE),
            gold::job::MAX_JSON,
        )?)?;
        job.validate()?;
        return Ok(Unit {
            image: job.engine.image,
            base: Some(job.engine.base),
            timeout_secs: job.engine.timeout_secs,
            restart_after_suspend: true,
        });
    }
    if work.join(bundle::JOB_FILE).exists() {
        let unit = crate::bundle::work::load(work)?;
        let engine = &unit.pages.first().context("empty bundle")?.job.engine;
        return Ok(Unit {
            image: engine.image.clone(),
            base: None,
            timeout_secs: engine.timeout_secs,
            restart_after_suspend: false,
        });
    }
    let job: Job = serde_json::from_slice(&crate::read(
        &work.join("request.json"),
        boinc::MAX_REQUEST,
    )?)?;
    job.validate()?;
    Ok(Unit {
        image: job.engine.image,
        base: None,
        timeout_secs: job.engine.timeout_secs,
        restart_after_suspend: false,
    })
}

/// A job for another build is refused here, before anything runs: its result would carry trust
/// that belongs to the build it names.
fn check_unit(unit: &Unit, build: &Build) -> anyhow::Result<()> {
    ensure!(
        unit.image == build.image,
        "the unit was made for build {}, this is {}",
        unit.image,
        build.image
    );
    if let Some(base) = &unit.base {
        ensure!(
            *base == build.base,
            "the unit was made for engine {base}, this build has {}",
            build.base
        );
    }
    Ok(())
}

/// Checks every file of the build against the manifest in the slot.
fn load_build(work: &Path) -> anyhow::Result<(Build, BTreeMap<String, PathBuf>)> {
    let bytes = crate::read_following(&resolve_slot_file(work, MANIFEST_FILE), MAX_MANIFEST)?;
    let manifest: Manifest = serde_json::from_slice(&bytes).context(MANIFEST_FILE)?;
    let build = manifest.build(&bytes)?;
    let mut paths = BTreeMap::new();
    for (name, want) in &build.manifest.files {
        let path = if name == WORKER_FILE {
            crate::plain_path(std::env::current_exe()?)
        } else {
            // The pointer file, or a real link: the client makes either.
            crate::plain_path(
                resolve_slot_file(work, name)
                    .canonicalize()
                    .with_context(|| format!("the build's {name}"))?,
            )
        };
        let got = digest(&path).with_context(|| format!("the build's {name}"))?;
        ensure!(got == *want, "the build's {name} differs from its manifest");
        paths.insert(name.clone(), path);
    }
    Ok((build, paths))
}

/// A regular file at `to` with the bytes of `from`, without a copy where the slot and the
/// project directory share a filesystem. `crate::read` refuses symlinks, and it reads models.
fn link_file(from: &Path, to: &Path) -> anyhow::Result<()> {
    if std::fs::hard_link(from, to).is_err() {
        copy_file(from, to)?;
    }
    Ok(())
}

fn copy_file(from: &Path, to: &Path) -> anyhow::Result<()> {
    std::fs::copy(from, to)
        .with_context(|| format!("copying {} to {}", from.display(), to.display()))?;
    Ok(())
}

/// Puts the engine at `real` and makes it executable. A hard link shares the project file's
/// inode, so under the macOS client's sandbox (the task runs as `boinc_project`, the project
/// directory belongs to `boinc_master`) `chmod` on it fails with EPERM (#1418, result 92572).
/// So the link is kept only if it already has the execute bits, and a `chmod` that is refused
/// falls back to a copy, which the task owns.
#[cfg(unix)]
fn place_engine(
    from: &Path,
    real: &Path,
    chmod: &dyn Fn(&Path) -> std::io::Result<()>,
) -> anyhow::Result<()> {
    use std::os::unix::fs::PermissionsExt as _;
    link_file(from, real)?;
    let mode = std::fs::metadata(real)
        .with_context(|| format!("reading the mode of {}", real.display()))?
        .permissions()
        .mode();
    if mode & 0o111 == 0o111 {
        return Ok(());
    }
    if chmod(real).is_err() {
        // Remove the link, not the project's file: unlinking only drops this name.
        std::fs::remove_file(real)
            .with_context(|| format!("removing the link {} before a copy", real.display()))?;
        copy_file(from, real)?;
        chmod(real).with_context(|| format!("chmod 755 on the copy {}", real.display()))?;
    }
    Ok(())
}

#[cfg(unix)]
fn chmod_755(path: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt as _;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755))
}

/// Lays out the engine in the slot: the models and configs as `TESSDATA_PREFIX` expects them,
/// the engine, and a `tesseract` link back to this executable.
#[cfg(unix)]
fn prepare_engine(
    work: &Path,
    paths: &BTreeMap<String, PathBuf>,
) -> anyhow::Result<(PathBuf, PathBuf)> {
    let dir = work.join(ENGINE_DIR);
    if dir.exists() {
        std::fs::remove_dir_all(&dir)
            .with_context(|| format!("removing the old engine directory {}", dir.display()))?;
    }
    let tessdata = dir.join("tessdata");
    let configs = tessdata.join("configs");
    std::fs::create_dir_all(&configs).with_context(|| format!("creating {}", configs.display()))?;
    for (name, path) in paths {
        if let Some(file) = name.strip_prefix(MODEL_PREFIX) {
            link_file(path, &tessdata.join(file))
                .with_context(|| format!("placing the model {file}"))?;
        }
    }
    for (name, text) in CONFIGS {
        let config = configs.join(name);
        std::fs::write(&config, text).with_context(|| format!("writing {}", config.display()))?;
    }
    let real = dir.join(TESSERACT_FILE);
    place_engine(&paths[TESSERACT_FILE], &real, &chmod_755).context("placing the engine")?;
    let link = dir.join("tesseract");
    std::os::unix::fs::symlink(&paths[WORKER_FILE], &link).with_context(|| {
        format!(
            "linking {} to {}",
            link.display(),
            paths[WORKER_FILE].display()
        )
    })?;
    Ok((dir, real))
}

/// Lays out the engine in the slot: the models and configs as `TESSDATA_PREFIX` expects them,
/// and the engine as `usnm_tesseract.exe`, which the unit runs directly. The `.exe` name is
/// what Windows needs to start it: the build's file is named by its open name, with none.
#[cfg(windows)]
fn prepare_engine(
    work: &Path,
    paths: &BTreeMap<String, PathBuf>,
) -> anyhow::Result<(PathBuf, PathBuf)> {
    let dir = work.join(ENGINE_DIR);
    if dir.exists() {
        std::fs::remove_dir_all(&dir)?;
    }
    let tessdata = dir.join("tessdata");
    std::fs::create_dir_all(tessdata.join("configs"))?;
    for (name, path) in paths {
        if let Some(file) = name.strip_prefix(MODEL_PREFIX) {
            link_file(path, &tessdata.join(file))?;
        }
    }
    for (name, text) in CONFIGS {
        std::fs::write(tessdata.join("configs").join(name), text)?;
    }
    let real = dir.join(format!("{TESSERACT_FILE}.exe"));
    link_file(&paths[TESSERACT_FILE], &real)?;
    Ok((dir, real))
}

#[cfg(unix)]
fn control(work: &Path) -> BoincControl {
    let control = BoincControl::start(work);
    control.set_child_hook(Some(std::sync::Arc::new(|pgid, action| {
        if let Some(pid) = rustix::process::Pid::from_raw(pgid as i32) {
            let signal = match action {
                ChildAction::Suspend => rustix::process::Signal::STOP,
                ChildAction::Resume => rustix::process::Signal::CONT,
                ChildAction::Terminate => rustix::process::Signal::TERM,
            };
            let _ = rustix::process::kill_process_group(pid, signal);
            if action == ChildAction::Terminate {
                let _ = rustix::process::kill_process_group(pid, rustix::process::Signal::CONT);
            }
        }
    })));
    control
}

/// The client's stops reach every process of the unit's job, the engine with the unit.
#[cfg(windows)]
fn control(work: &Path) -> BoincControl {
    let control = BoincControl::start(work);
    control.set_child_hook(Some(std::sync::Arc::new(|unit, action| {
        win::signal_group(unit, action);
    })));
    control
}

#[cfg(unix)]
fn kill_group(child: &mut Child) -> std::io::Result<()> {
    if let Some(pid) = rustix::process::Pid::from_raw(child.id() as i32) {
        let _ = rustix::process::kill_process_group(pid, rustix::process::Signal::KILL);
    }
    child.wait().map(|_| ())
}

#[cfg(windows)]
fn kill_group(child: &mut Child) -> std::io::Result<()> {
    win::terminate_group(child);
    child.wait().map(|_| ())
}

/// Tells the client how far the unit is, from the `fraction_done` the worker writes.
struct Progress {
    channel: Option<PathBuf>,
    fraction: PathBuf,
    sent: String,
    last: Instant,
}

impl Progress {
    fn new(work: &Path) -> Self {
        Self {
            channel: work
                .join("init_data.xml")
                .exists()
                .then(|| work.join(MMAP_FILE)),
            fraction: work.join(FRACTION_FILE),
            sent: String::new(),
            last: Instant::now(),
        }
    }

    fn report(&mut self) {
        let Some(channel) = &self.channel else { return };
        if self.last.elapsed() < Duration::from_secs(1) {
            return;
        }
        self.last = Instant::now();
        if let Ok(text) = std::fs::read_to_string(&self.fraction) {
            let text = text.trim();
            if text != self.sent && text.parse::<f64>().is_ok() {
                let xml = format!("<fraction_done>{text}</fraction_done>\n");
                if write_mmap_channel(channel, APP_STATUS_OFFSET, &xml).is_ok() {
                    self.sent = text.to_owned();
                }
            }
        }
    }
}

/// How the unit ended.
#[derive(Debug, PartialEq, Eq)]
enum Ended {
    Finished,
    /// The client asked the task to stop: exit without `boinc_finish_called`.
    Stopped(&'static str),
}

fn supervise(
    work: &Path,
    start: &dyn Fn() -> anyhow::Result<Child>,
    control: &BoincControl,
    restart_after_suspend: bool,
    cpu_secs: u64,
) -> anyhow::Result<Ended> {
    let mut progress = Progress::new(work);
    loop {
        if let ControlFlow::Break(reason) = control.wait_if_suspended_or_should_exit() {
            return Ok(Ended::Stopped(reason));
        }
        // One left by a unit that was killed says nothing about the unit started now.
        let _ = std::fs::remove_file(work.join(ENGINE_FAILURE_FILE));
        let mut child = start()?;
        control.set_child_pgid(Some(child.id()));
        loop {
            if let Some(status) = child.try_wait()? {
                control.set_child_pgid(None);
                if let Some(reason) = control.should_exit() {
                    return Ok(Ended::Stopped(reason));
                }
                if status.success() {
                    return Ok(Ended::Finished);
                }
                let failure = take_engine_failure(work);
                if status.code() == Some(i32::from(CPU_LIMIT_EXIT)) {
                    // The status alone says the engine ran out of time, whatever the unit
                    // managed to leave.
                    let failure = failure.unwrap_or_else(|| engine::EngineFailure {
                        class: "timeout".into(),
                        exit_status: None,
                        signal: None,
                        stderr_tail: None,
                    });
                    return Err(anyhow::Error::new(CpuLimit {
                        secs: cpu_secs,
                        failure: Some(failure),
                    }));
                }
                return Err(anyhow::Error::new(UnitFailed { status, failure }));
            }
            if let Some(reason) = control.should_exit() {
                kill_group(&mut child)?;
                control.set_child_pgid(None);
                return Ok(Ended::Stopped(reason));
            }
            if restart_after_suspend && control.is_suspended() {
                kill_group(&mut child)?;
                control.set_child_pgid(None);
                break;
            }
            progress.report();
            std::thread::sleep(Duration::from_millis(100));
        }
    }
}

/// The exit status of a native unit whose engine hit its CPU limit (`SIGXCPU`) and of the task
/// that reports it, so BOINC's `result.exit_status` tells a page that is too slow for its
/// `engine.timeout_secs` from any other failure (#1919). Not a status Tesseract, the unit or
/// the BOINC client uses for anything else (the client's own are 192 to 211, such as 197 for
/// its elapsed-time abort).
pub const CPU_LIMIT_EXIT: u8 = 117;

/// A page's read hit the CPU limit `engine.timeout_secs` sets: too slow, not broken. The page
/// is retried with a larger limit (docs/boinc/apps/native-ocr.md, "A page that is too slow").
#[derive(Debug, thiserror::Error)]
#[error("too slow: SIGXCPU at timeout_secs {secs}")]
pub struct CpuLimit {
    pub secs: u64,
    /// How the engine ended, which this error stands in for: kept so the last stderr line can
    /// still say it (#1869).
    pub failure: Option<engine::EngineFailure>,
}

/// The unit, the task's child, failed. `failure` is how the engine ended when the unit left
/// that in [`ENGINE_FAILURE_FILE`]; a unit that failed for another reason leaves none.
#[derive(Debug, thiserror::Error)]
#[error("the unit failed: {status}")]
pub struct UnitFailed {
    pub status: std::process::ExitStatus,
    pub failure: Option<engine::EngineFailure>,
}

/// How the engine ended the page behind `error`, if the engine failed it: read from the
/// engine's own error in the unit, and from what the unit left for the task
/// ([`CpuLimit::failure`], [`UnitFailed::failure`]).
fn engine_failure(error: &anyhow::Error) -> Option<engine::EngineFailure> {
    engine::EngineFailure::from_error(error).or_else(|| {
        error.chain().find_map(|cause| {
            if let Some(limit) = cause.downcast_ref::<CpuLimit>() {
                return limit.failure.clone();
            }
            cause.downcast_ref::<UnitFailed>()?.failure.clone()
        })
    })
}

/// The last line of stderr for `error` when the engine failed the page: how it ended, as
/// [`usnm_ocr_worker::engine::EngineFailure::line`] writes it (#1869). The unit and the task
/// that started it each end their stderr with it, so it is last whichever wrote last.
pub fn engine_failure_line(error: &anyhow::Error) -> Option<String> {
    engine_failure(error).map(|failure| failure.line())
}

/// Leaves how the engine ended in the slot `work` for the task to read back. Best effort: a
/// unit that can't write it still fails with its own status.
fn leave_engine_failure(work: &Path, error: &anyhow::Error) {
    if let Some(failure) = engine_failure(error) {
        if let Ok(json) = serde_json::to_vec(&failure) {
            let _ = write_atomic(&work.join(ENGINE_FAILURE_FILE), &json);
        }
    }
}

/// What the unit left in the slot `work` with [`leave_engine_failure`], removed. None when it
/// left nothing, or something that is not a valid record of a worker's class.
fn take_engine_failure(work: &Path) -> Option<engine::EngineFailure> {
    use std::io::Read as _;
    let path = work.join(ENGINE_FAILURE_FILE);
    let mut json = Vec::new();
    let read = std::fs::File::open(&path).and_then(|file| {
        file.take(MAX_ENGINE_FAILURE + 1)
            .read_to_end(&mut json)
            .map(|_| ())
    });
    let _ = std::fs::remove_file(&path);
    read.ok()?;
    if json.len() as u64 > MAX_ENGINE_FAILURE {
        return None;
    }
    let failure: engine::EngineFailure = serde_json::from_slice(&json).ok()?;
    (failure.is_valid() && failure.class != "no_output").then_some(failure)
}

/// The status the process exits with for `error`: [`CPU_LIMIT_EXIT`] when it is a
/// [`CpuLimit`], else failure.
pub fn exit_code(error: &anyhow::Error) -> u8 {
    if error.chain().any(|cause| cause.is::<CpuLimit>()) {
        CPU_LIMIT_EXIT
    } else {
        1
    }
}

/// `error` as the unit reports it: a [`CpuLimit`] when the engine was killed at its CPU limit
/// of `secs`, else unchanged.
fn classify_unit_error(error: anyhow::Error, secs: Option<u64>) -> anyhow::Error {
    match secs {
        Some(secs) if usnm_ocr_worker::engine::exited_cpu_limit(&error) => {
            let failure = engine::EngineFailure::from_error(&error);
            anyhow::Error::new(CpuLimit { secs, failure }).context(format!("{error:#}"))
        }
        _ => error,
    }
}

/// The exit status for a stopped unit. `quit` and `abort` come from the client, which expects
/// exit 0 for them. Any other reason (a lost heartbeat) is an error: exiting 0 without
/// finishing makes the client restart the unit from scratch until it gives up with
/// "too many exit(0)s", while a non-zero exit is reported as an ordinary failure the
/// server can reissue.
fn stopped_result(reason: &str) -> anyhow::Result<()> {
    match reason {
        "quit" | "abort" => Ok(()),
        other => bail!("the unit was stopped: {other}"),
    }
}

/// One task in the slot `work`: the process the BOINC client starts.
pub fn run_slot(work: &Path) -> anyhow::Result<()> {
    let work = crate::plain_path(
        work.canonicalize()
            .with_context(|| format!("resolving the slot {}", work.display()))?,
    );
    // A crash of the unit or the engine shows no dialog nobody is there to close, which the
    // job's own flag then ends. The mode is inherited by every process started below.
    #[cfg(windows)]
    win::silence_crash_dialogs();
    let control = control(&work);
    let unit = read_unit(&work).context("reading the unit")?;
    let (build, paths) = load_build(&work).context("checking the build")?;
    check_unit(&unit, &build)?;
    let (engine_dir, real) = prepare_engine(&work, &paths).context("preparing the engine")?;
    let tmp = work.join(TMP_DIR);
    let worker = paths[WORKER_FILE].clone();
    let start = || -> anyhow::Result<Child> {
        // A unit killed at a suspension or a restart leaves its scratch behind.
        if tmp.exists() {
            std::fs::remove_dir_all(&tmp)
                .with_context(|| format!("clearing the scratch {}", tmp.display()))?;
        }
        std::fs::create_dir_all(&tmp)
            .with_context(|| format!("creating the scratch {}", tmp.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt as _;
            Command::new(&worker)
                .arg("unit")
                .current_dir(&work)
                .env_clear()
                .env("PATH", &engine_dir)
                .env("TESSDATA_PREFIX", engine_dir.join("tessdata"))
                .env("OMP_THREAD_LIMIT", "1")
                .env("TMPDIR", &tmp)
                .env("USNM_TESSERACT_IMAGE", &build.base)
                .env(REAL_TESSERACT_ENV, &real)
                .env(PARENT_ENV, std::process::id().to_string())
                .env(CPU_DEADLINE_ENV, unit.timeout_secs.to_string())
                .process_group(0)
                .stdin(Stdio::null())
                .spawn()
                .with_context(|| format!("starting the unit {}", worker.display()))
        }
        #[cfg(windows)]
        {
            let mut unit_command = Command::new(&worker);
            unit_command
                .arg("unit")
                .current_dir(&work)
                .env_clear()
                // Without the first two, Windows programs can fail to start or to find system DLLs.
                .envs(
                    ["SystemRoot", "windir", "RUST_BACKTRACE"]
                        .into_iter()
                        .filter_map(|name| Some((name, std::env::var_os(name)?))),
                )
                .env("TESSDATA_PREFIX", engine_dir.join("tessdata"))
                .env("OMP_THREAD_LIMIT", "1")
                .env("TMP", &tmp)
                .env("TEMP", &tmp)
                .env("USNM_TESSERACT_IMAGE", &build.base)
                .env(REAL_TESSERACT_ENV, &real)
                .env(CPU_DEADLINE_ENV, unit.timeout_secs.to_string())
                .stdin(Stdio::null());
            Ok(win::spawn_in_job(
                &mut unit_command,
                &win::Limits::engine(unit.timeout_secs),
            )?)
        }
    };
    match supervise(
        &work,
        &start,
        &control,
        unit.restart_after_suspend,
        unit.timeout_secs.into(),
    )? {
        Ended::Stopped(reason) => {
            eprintln!("stopped: {reason}");
            stopped_result(reason)?;
        }
        Ended::Finished => {
            let _ = std::fs::remove_dir_all(work.join(ENGINE_DIR));
            let _ = std::fs::remove_dir_all(&tmp);
            finish(&work)?;
        }
    }
    Ok(())
}

/// Tells the client the task is done, unless the unit asked it to run the task again later
/// ([`crate::memgate`]). The client never deletes a finish file: one left by a postponed task
/// makes it abort the task five minutes after the restart (#2732).
fn finish(work: &Path) -> anyhow::Result<()> {
    if work.join(crate::memgate::TEMPORARY_EXIT_FILE).exists() {
        eprintln!("the unit asked for a retry later: not marking the task as finished");
        return Ok(());
    }
    let finish = work.join(FINISH_FILE);
    write_atomic(&finish, b"0\n").with_context(|| format!("writing {}", finish.display()))
}

/// The unit, in the child [`run_slot`] starts: what `usnm-boinc work` does in the container.
pub async fn run_unit(work: &Path) -> anyhow::Result<()> {
    // The client can kill the parent alone, even with this group stopped, when only a signal
    // from the kernel still reaches it. The engine sets the same in `exec_engine`. On Windows
    // the job object, whose handle the parent holds, does this (`win`).
    #[cfg(target_os = "linux")]
    rustix::process::set_parent_process_death_signal(Some(rustix::process::Signal::KILL))?;
    #[cfg(unix)]
    {
        let parent = std::env::var(PARENT_ENV)?;
        ensure!(parent == parent_pid(), "the task's parent has gone");
        #[cfg(target_os = "macos")]
        watch_parent(parent);
    }
    let secs = std::env::var(CPU_DEADLINE_ENV)
        .ok()
        .and_then(|secs| secs.parse().ok());
    crate::worker::run(work).await.map_err(|error| {
        let error = classify_unit_error(error, secs);
        leave_engine_failure(work, &error);
        error
    })
}

#[cfg(unix)]
fn parent_pid() -> String {
    rustix::process::getppid()
        .map(|pid| pid.as_raw_pid().to_string())
        .unwrap_or_default()
}

/// macOS has no parent-death signal, so a thread of the unit stands in for it while the group
/// runs: once the task's parent has gone, it kills the group, the engine with it. While the
/// group is stopped this thread is stopped too. The parent's death then leaves the group
/// orphaned with stopped members, and the kernel sends each of them `SIGHUP` and `SIGCONT`
/// (POSIX orphaned process groups), whose default action ends them. The client also kills a
/// task's descendants when it aborts or quits one.
#[cfg(target_os = "macos")]
fn watch_parent(parent: String) {
    std::thread::spawn(move || loop {
        if parent_pid() != parent {
            let _ = rustix::process::kill_process_group(
                rustix::process::getpgrp(),
                rustix::process::Signal::KILL,
            );
        }
        std::thread::sleep(Duration::from_millis(500));
    });
}

/// Whether this process was started through the `tesseract` link. Windows has none: the unit
/// runs the engine itself.
#[cfg(windows)]
pub fn is_engine_launch() -> bool {
    false
}

/// Whether this process was started through the `tesseract` link.
#[cfg(unix)]
pub fn is_engine_launch() -> bool {
    std::env::args_os()
        .next()
        .is_some_and(|arg| Path::new(&arg).file_name() == Some("tesseract".as_ref()))
}

#[cfg(unix)]
fn limit(resource: rustix::process::Resource, soft: u64, hard: u64) -> anyhow::Result<()> {
    use rustix::process::{getrlimit, setrlimit, Rlimit};
    // A host's hard limit below ours stands: only root could raise it.
    let ceiling = getrlimit(resource).maximum.unwrap_or(u64::MAX);
    setrlimit(
        resource,
        Rlimit {
            current: Some(soft.min(ceiling)),
            maximum: Some(hard.min(ceiling)),
        },
    )
    .context("setting a resource limit")
}

/// Becomes the engine, under the limits of one read. Only returns on failure.
#[cfg(unix)]
pub fn exec_engine() -> anyhow::Error {
    let setup = || -> anyhow::Result<std::ffi::OsString> {
        use rustix::process::Resource;
        let real = std::env::var_os(REAL_TESSERACT_ENV).context("no engine named")?;
        let cpu: u64 = std::env::var(CPU_DEADLINE_ENV)?.parse()?;
        #[cfg(target_os = "linux")]
        {
            rustix::thread::set_no_new_privs(true)?;
            rustix::process::set_parent_process_death_signal(Some(rustix::process::Signal::KILL))?;
        }
        // The unit leads this process group. If it died before the line above, nothing else
        // would stop this engine.
        ensure!(
            rustix::process::getppid() == Some(rustix::process::getpgrp()),
            "the unit has gone"
        );
        // CPU time, not wall time: a suspended task stops its engine, and this stops with it.
        limit(Resource::Cpu, cpu, cpu + 5)?;
        // macOS keeps an address-space limit but doesn't enforce it, so there the client's
        // `rsc_memory_bound` is the only memory bound (docs/boinc/apps/native-ocr.md).
        #[cfg(target_os = "linux")]
        limit(Resource::As, MEMORY_BYTES, MEMORY_BYTES)?;
        limit(Resource::Fsize, FILE_BYTES, FILE_BYTES)?;
        limit(Resource::Nofile, OPEN_FILES, OPEN_FILES)?;
        limit(Resource::Core, 0, 0)?;
        Ok(real)
    };
    use std::os::unix::process::CommandExt as _;
    match setup() {
        Ok(real) => Command::new(real)
            .args(std::env::args_os().skip(1))
            .exec()
            .into(),
        Err(error) => error,
    }
}

#[cfg(test)]
mod tests;
