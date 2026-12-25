//! The server's checks before a job becomes a workunit (docs/boinc/server/controller-workers-design.md,
//! section 4). A job is one of a few kinds, and CI gives each released worker a new job of each
//! of its kinds (`scripts/ci/released-workers.py`). With `USNM_REFUSE_UNTESTED_KINDS=1` a job of
//! a kind CI does not cover for its worker version gets no workunit: it stays reserved, so the
//! same submit takes it once the worker list covers it, and its reason is kept under
//! `gate/refused/` for `usnm-boinc gate refused`.
use crate::{atomic, load, Record, Stage};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use usnm_ocr_contract::boinc::{self, Job, LINE_WORDS_PROFILE};

/// The setting that has `export` and `retry` write [`Record::exporter_build`]. It goes on only
/// once every reader of the journal record knows the field (docs/boinc/server/job-gate.md).
pub const RECORD_BUILD: &str = "USNM_RECORD_EXPORTER_BUILD";
/// The setting of the kind check: `1` refuses, `preview` only says what it would refuse.
pub const REFUSE_UNTESTED: &str = "USNM_REFUSE_UNTESTED_KINDS";
/// The build of a record that carries none.
pub const UNRECORDED: &str = "unrecorded";

/// The released workers and the kinds CI runs on each, as this binary was built with them.
const WORKERS: &str = include_str!("../../../boinc/project/served-ocr-workers.json");

#[derive(Debug, Deserialize)]
struct Worker {
    app_version_num: u32,
    kinds: Vec<String>,
}
impl Worker {
    fn takes_pages(&self) -> bool {
        self.kinds.iter().any(|k| !k.starts_with("lines"))
    }
}
#[derive(Debug, Deserialize)]
struct Workers {
    workers: Vec<Worker>,
}

fn workers() -> anyhow::Result<Vec<Worker>> {
    let list: Workers = serde_json::from_str(WORKERS).context("reading served-ocr-workers.json")?;
    Ok(list.workers)
}

/// This binary's commit, when its image was built with one.
pub fn build() -> Option<&'static str> {
    option_env!("USNM_GIT_SHA").filter(|sha| !sha.is_empty())
}

/// What a new record carries as its exporter build: this binary's, with [`RECORD_BUILD`] on.
pub(crate) fn exporter_build() -> Option<String> {
    let on = std::env::var(RECORD_BUILD).is_ok_and(|v| v == "1");
    build().filter(|_| on).map(str::to_owned)
}

/// The exporter build that made `record`, or [`UNRECORDED`].
pub fn build_of(record: &Record) -> &str {
    record.exporter_build.as_deref().unwrap_or(UNRECORDED)
}

/// The job's kind, as `boinc/project/served-ocr-workers.json` names it: what a worker does with
/// it that another worker may not know. `bundled` is whether its workunit is a bundle. The
/// language and model profile are not part of it.
pub fn kind(job: &Job, bundled: bool) -> anyhow::Result<&'static str> {
    let retry = job.attempt > 0;
    if !job.engine.kind.is_tesseract() {
        return Ok("ndlocr-lite");
    }
    if job.lines.is_some() {
        let ghn = usnm_core::page_id::ghn_wire_lccn(&job.message.key()?.lccn).is_some();
        return Ok(match (retry, ghn) {
            (true, _) => "lines-retry",
            (false, true) => "lines-ghn",
            (false, _) if job.engine.profile == LINE_WORDS_PROFILE => "lines-words",
            (false, false) => "lines",
        });
    }
    if job.engine.column_cut {
        return Ok(match (bundled, retry) {
            (true, _) => "bundle-column-cut",
            (false, true) => "retry-column-cut",
            (false, false) => "page-column-cut",
        });
    }
    Ok(match (bundled, retry) {
        (true, _) => "bundle",
        (false, true) => "retry",
        // A score whose exact value and legacy reading give two ids (#2600).
        (false, false) if job.identity()? != job.exact_identity()? => "page-score",
        (false, false) => "page",
    })
}

/// Whether a job with no pinned version can go to worker `version`: a listed one that takes
/// pages. Line jobs are always pinned.
pub(crate) fn takes_unpinned(version: u32) -> anyhow::Result<bool> {
    Ok(workers()?
        .iter()
        .any(|w| w.app_version_num == version && w.takes_pages()))
}

/// Why CI does not cover jobs of `kind` on worker `version`, or `None` when it does. A job
/// without a pinned version goes to any page worker, so every one listed must cover it.
pub fn untested(kind: &str, version: Option<u32>) -> anyhow::Result<Option<String>> {
    let workers = workers()?;
    let has = |w: &Worker| w.kinds.iter().any(|k| k == kind);
    let Some(version) = version else {
        let mut pages = workers.iter().filter(|w| w.takes_pages()).peekable();
        ensure!(pages.peek().is_some(), "no released page worker is listed");
        return Ok(pages.find(|w| !has(w)).map(|w| {
            format!(
                "CI runs no {kind} job on worker {}, which could be sent it",
                w.app_version_num
            )
        }));
    };
    Ok(
        match workers.iter().find(|w| w.app_version_num == version) {
            None => Some(format!(
                "worker {version} is not in served-ocr-workers.json"
            )),
            Some(worker) if !has(worker) => {
                Some(format!("CI runs no {kind} job on worker {version}"))
            }
            Some(_) => None,
        },
    )
}

/// How the kind check is set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Off,
    /// Says on stderr what it would refuse, and lets it through.
    Preview,
    On,
}

impl Mode {
    fn parse(name: &str, value: Option<&str>) -> anyhow::Result<Self> {
        match value {
            None | Some("" | "0") => Ok(Self::Off),
            Some("preview") => Ok(Self::Preview),
            Some("1") => Ok(Self::On),
            Some(_) => anyhow::bail!("{name} is 1, preview or 0"),
        }
    }
}

/// The checks' settings, from the environment (`bridge.env` on the BOINC host).
#[derive(Debug, Clone, Copy)]
pub struct Settings {
    pub untested: Mode,
}

impl Settings {
    pub const OFF: Self = Self {
        untested: Mode::Off,
    };
    pub fn from_env() -> anyhow::Result<Self> {
        Ok(Self {
            untested: Mode::parse(
                REFUSE_UNTESTED,
                std::env::var(REFUSE_UNTESTED).ok().as_deref(),
            )?,
        })
    }
}

/// A job that got no workunit, and why (`<root>/gate/refused/<job>.json`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Refused {
    pub job: String,
    pub plan: String,
    pub exporter_build: String,
    pub app_version_num: Option<u32>,
    pub kind: String,
    pub reason: String,
    pub at: String,
}

fn refused_path(root: &Path, id: &str) -> anyhow::Result<PathBuf> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    Ok(root.join("gate/refused").join(format!("{id}.json")))
}

/// Whether the last submit that looked at `id` refused it.
pub(crate) fn is_refused(root: &Path, id: &str) -> anyhow::Result<bool> {
    Ok(refused_path(root, id)?.try_exists()?)
}

/// Whether the checks refuse a workunit for `record`, for a caller that holds the root's lock.
/// A refused job stays reserved, its reason is written down, stderr has it and stdout says
/// `refused <id>`. A job that passes drops an earlier refusal.
pub(crate) fn refuse(
    root: &Path,
    record: &Record,
    version: Option<u32>,
    bundled: bool,
    settings: Settings,
) -> anyhow::Result<bool> {
    let id = &record.job.id;
    if settings.untested == Mode::Off {
        return allow(root, id);
    }
    let kind = kind(&record.job, bundled)?;
    let Some(reason) = untested(kind, version)? else {
        return allow(root, id);
    };
    if settings.untested == Mode::Preview {
        eprintln!("job {id} would be refused (preview): {reason}");
        return allow(root, id);
    }
    let refused = Refused {
        job: id.clone(),
        plan: record.plan.clone(),
        exporter_build: build_of(record).to_owned(),
        app_version_num: version,
        kind: kind.to_owned(),
        reason,
        at: chrono::Utc::now().to_rfc3339(),
    };
    atomic(
        &refused_path(root, id)?,
        &serde_json::to_vec_pretty(&refused)?,
    )?;
    eprintln!(
        "job {id} refused, no workunit made and still reserved: {} (build {})",
        refused.reason, refused.exporter_build
    );
    println!("refused {id}");
    Ok(true)
}

fn allow(root: &Path, id: &str) -> anyhow::Result<bool> {
    match std::fs::remove_file(refused_path(root, id)?) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.into()),
        _ => Ok(false),
    }
}

/// Every job set aside by a refusal that is still reserved, by id.
pub fn refused(root: &Path) -> anyhow::Result<Vec<Refused>> {
    let dir = root.join("gate/refused");
    if !dir.try_exists()? {
        return Ok(vec![]);
    }
    let mut out = vec![];
    for entry in std::fs::read_dir(dir)? {
        let path = entry?.path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let refused: Refused = serde_json::from_slice(&std::fs::read(&path)?)
            .with_context(|| format!("reading {}", path.display()))?;
        // A record that left the root or went on makes the refusal history.
        if load(root, &refused.job).is_ok_and(|r| r.stage == Stage::Reserved) {
            out.push(refused);
        }
    }
    out.sort_by(|a, b| a.job.cmp(&b.job));
    Ok(out)
}

#[derive(Debug, clap::Subcommand)]
pub enum GateCommands {
    /// Print each refused job that is still reserved, with its reason, as one JSON line.
    Refused {
        #[arg(long)]
        root: PathBuf,
    },
}

pub fn run(command: GateCommands) -> anyhow::Result<()> {
    match command {
        GateCommands::Refused { root } => {
            for refused in refused(&root)? {
                println!("{}", serde_json::to_string(&refused)?);
            }
        }
    }
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::bundle::submit::tests::Server;

    #[test]
    fn kinds_are_told_apart_and_only_the_ci_set_is_covered() {
        let (s, ids) = Server::new(&[1]);
        let mut job = load(&s.root, &ids[0]).unwrap().job;
        assert_eq!(kind(&job, false).unwrap(), "page");
        assert_eq!(kind(&job, true).unwrap(), "bundle");
        job.message.score = Some(0.235_294_117_647_058_82);
        assert_eq!(kind(&job, false).unwrap(), "page-score");
        job.engine.column_cut = true;
        assert_eq!(kind(&job, false).unwrap(), "page-column-cut");
        assert_eq!(kind(&job, true).unwrap(), "bundle-column-cut");
        job.attempt = 1;
        assert_eq!(kind(&job, false).unwrap(), "retry-column-cut");
        job.engine.column_cut = false;
        assert_eq!(kind(&job, false).unwrap(), "retry");

        for kind in ["page", "page-score", "retry", "bundle"] {
            assert_eq!(untested(kind, Some(106)).unwrap(), None, "{kind}");
            assert_eq!(untested(kind, None).unwrap(), None, "{kind}");
        }
        assert_eq!(untested("lines", Some(108)).unwrap(), None);
        assert!(takes_unpinned(106).unwrap());
        assert!(!takes_unpinned(108).unwrap() && !takes_unpinned(999).unwrap());
        for (kind, version) in [
            ("page", Some(108)),
            ("lines", Some(106)),
            ("lines-retry", Some(108)),
            ("bundle-column-cut", Some(106)),
            ("page-column-cut", None),
            ("page", Some(999)),
        ] {
            assert!(untested(kind, version).unwrap().is_some(), "{kind}");
        }
    }

    #[test]
    fn the_setting_is_read_strictly() {
        for off in [None, Some(""), Some("0")] {
            assert_eq!(Mode::parse("X", off).unwrap(), Mode::Off);
        }
        assert_eq!(Mode::parse("X", Some("1")).unwrap(), Mode::On);
        assert_eq!(Mode::parse("X", Some("preview")).unwrap(), Mode::Preview);
        assert!(Mode::parse("X", Some("true")).is_err());
    }

    #[test]
    fn a_refused_job_stays_reserved_with_its_reason_until_it_passes() {
        let (s, ids) = Server::new(&[1]);
        let record = load(&s.root, &ids[0]).unwrap();
        let on = Settings { untested: Mode::On };
        let preview = Settings {
            untested: Mode::Preview,
        };
        assert!(!refuse(&s.root, &record, Some(999), false, Settings::OFF).unwrap());
        assert!(!refuse(&s.root, &record, Some(999), false, preview).unwrap());
        assert!(refused(&s.root).unwrap().is_empty());
        assert!(refuse(&s.root, &record, Some(999), false, on).unwrap());
        let list = refused(&s.root).unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(
            (list[0].job.as_str(), list[0].kind.as_str()),
            (ids[0].as_str(), "page")
        );
        assert_eq!(list[0].exporter_build, UNRECORDED);
        assert!(list[0].reason.contains("worker 999"));
        assert_eq!(load(&s.root, &ids[0]).unwrap().stage, Stage::Reserved);
        assert!(!refuse(&s.root, &record, Some(106), false, on).unwrap());
        assert!(refused(&s.root).unwrap().is_empty());
    }

    #[test]
    fn a_record_without_a_build_still_loads_and_writes_none() {
        let (s, ids) = Server::new(&[1]);
        let path = s.root.join("jobs").join(&ids[0]).join("record.json");
        assert!(!std::fs::read_to_string(&path)
            .unwrap()
            .contains("exporter_build"));
        let mut record = load(&s.root, &ids[0]).unwrap();
        assert_eq!(build_of(&record), UNRECORDED);
        record.exporter_build = Some("a".repeat(40));
        crate::save(&s.root, &record).unwrap();
        assert_eq!(build_of(&load(&s.root, &ids[0]).unwrap()), "a".repeat(40));
    }
}
