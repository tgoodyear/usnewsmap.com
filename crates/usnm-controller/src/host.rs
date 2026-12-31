//! The BOINC host's steps a refill runs, with the arguments the tick gives them (`_step_argv` in
//! `boinc/scripts/batch_scheduler.py`), under lock records of the worker's own there.
//!
//! The refill worker has two lock scopes on the host, so a claim can run beside an export:
//! `<plan>-claim` for the claim step and `<plan>-refill` for the others. The collect worker has
//! one, `<plan>-collect`. Each has its own lock record.

use std::cell::{Cell, RefCell};
use std::fs::File;
use std::io::{Read, Seek};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{bail, ensure, Context};
use futures::future::join_all;
use serde::Deserialize;
use serde_json::Value;

use crate::rules::{self, hex64, stop, Inventory, Journals};
use crate::settings::Settings;
use crate::store::Refusal;
use crate::trusted::{self, TrustList};

/// The lock record's length, and how long before its end no step may start any more.
const LOCK_TTL: Duration = Duration::from_secs(300);
const DISPATCH_MARGIN: Duration = Duration::from_secs(150);
/// Between two renewals.
pub const RENEW: Duration = Duration::from_secs(30);
const HANDOFF_URL: &str = "/handoff-state";
const DEFAULT_MAX_JOURNALS: i64 = 10_000;
/// Seconds that a read of the journals may take, with its start.
const JOURNALS_LIMIT: u64 = 600;

#[derive(Clone, Debug, Default)]
pub struct Output {
    /// `None` when it was stopped by a signal or at its limit.
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

/// Runs one command to its end, or to `limit`.
#[allow(async_fn_in_trait)] // Used on one task only.
pub trait Runner {
    async fn run(&self, argv: &[String], limit: Duration) -> anyhow::Result<Output>;

    /// Locks that every command started from now on has until it ends; `None` ends that.
    fn keep(&self, _locks: Option<[File; 2]>) {}
}

/// Commands of this computer, run in the checkout.
#[derive(Debug)]
pub struct Commands {
    repo: PathBuf,
    /// The locks of this computer that the worker has: see [`Runner::keep`].
    locks: RefCell<Option<[File; 2]>>,
}

/// A command's output, in a file: unlike a pipe, the command can write to it after this process
/// was killed. The shell around the command removes the file, and so does this end.
struct Written {
    path: PathBuf,
    file: File,
}

impl Written {
    fn new() -> anyhow::Result<Self> {
        let path = std::env::temp_dir().join(format!("usnm-step-{}", nonce()?));
        let file = File::options()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
            .with_context(|| format!("creating {}", path.display()))?;
        Ok(Self { path, file })
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn read(&mut self) -> anyhow::Result<String> {
        let mut bytes = Vec::new();
        self.file.rewind()?;
        self.file.read_to_end(&mut bytes)?;
        Ok(String::from_utf8_lossy(&bytes).into_owned())
    }

    /// Only once the command has ended, or never began.
    fn remove(&self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

impl Commands {
    pub fn new(repo: PathBuf) -> Self {
        Self {
            repo,
            locks: RefCell::new(None),
        }
    }
}

/// Killed by `timeout`, as a shell says it.
const TIMED_OUT: i32 = 128 + 9;

impl Runner for Commands {
    /// The command has the worker's two locks as long as it runs, also when this process is killed
    /// or the future is dropped: until it has ended, a tick would not count what it is about to
    /// write, and the held archive must not begin. ssh closes the files it was given, so a shell
    /// around it has the locks, as its input and its output.
    async fn run(&self, argv: &[String], limit: Duration) -> anyhow::Result<Output> {
        ensure!(!argv.is_empty(), "an empty command");
        let locks = match &*self.locks.borrow() {
            Some([one, two]) => [one.try_clone()?.into(), two.try_clone()?.into()],
            None => [Stdio::null(), Stdio::null()],
        };
        let [stdin, held] = locks;
        let (mut stdout, mut stderr) = (Written::new()?, Written::new()?);
        let script = r#"o=$1 e=$2; shift 2; "$@" </dev/null >"$o" 2>"$e"; c=$?
            rm -f "$o" "$e"; exit $c"#;
        let started = tokio::process::Command::new("sh")
            .args(["-c", script, "sh"])
            .args([stdout.path(), stderr.path()])
            .args(["timeout", "--signal=KILL", &limit.as_secs_f64().to_string()])
            .args(argv)
            .current_dir(&self.repo)
            .stdin(stdin)
            .stdout(held)
            .stderr(Stdio::null())
            // A terminal's stop signals the worker only, which ends after the step.
            .process_group(0)
            .spawn()
            .context("starting a shell");
        let ended = match started {
            Ok(mut child) => child.wait().await.context("waiting for a step"),
            Err(error) => Err(error),
        };
        stdout.remove();
        stderr.remove();
        let code = ended?.code();
        if code == Some(TIMED_OUT) {
            return Ok(Output {
                stderr: format!("killed, or no end after {limit:?}"),
                ..Output::default()
            });
        }
        Ok(Output {
            code,
            stdout: stdout.read()?,
            stderr: stderr.read()?,
        })
    }

    fn keep(&self, locks: Option<[File; 2]>) {
        *self.locks.borrow_mut() = locks;
    }
}

/// The last of a step's own words, for the log.
pub fn tail(text: &str) -> &str {
    let from = text.len().saturating_sub(2000);
    let from = (from..=text.len())
        .find(|i| text.is_char_boundary(*i))
        .unwrap_or(0);
    text[from..].trim()
}

/// The host refused the step because the lock record was no longer this worker's.
fn fenced_off(stderr: &str) -> bool {
    stderr
        .lines()
        .any(|l| l.contains("the controller lock ") && l.trim_end().ends_with(" not run"))
}

/// Nothing of the step ran: it did not get a lock, or the record was no longer this worker's.
fn nothing_ran(stderr: &str) -> bool {
    stderr.contains("error: another bridge step still holds the lock after ")
        || stderr.contains("error: another bridge step is running on this host")
        || stderr.contains(NO_GIVE_UP)
        || fenced_off(stderr)
}

/// What an older `onprem-step.sh` says of the variable, before it runs anything.
const NO_GIVE_UP: &str = "GIVE_UP_REFUSED is not a controller bridge-step input";

#[derive(Debug)]
struct NoGiveUp;

impl std::fmt::Display for NoGiveUp {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(NO_GIVE_UP)
    }
}

impl std::error::Error for NoGiveUp {}

/// A step that ended with a failure, and what it said.
#[derive(Debug)]
struct Failed {
    step: String,
    stderr: String,
}

impl std::fmt::Display for Failed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} failed", self.step)
    }
}

impl std::error::Error for Failed {}

/// What a submit step said of its jobs, above all of those that got no workunit.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct NotSent {
    /// `refused <job id>`: the host's checks refused them. They may be submitted again.
    pub refused: Vec<String>,
    /// `exact-only <job id>`: the host settled them as failed, for the tick to collect.
    pub settled: Vec<String>,
    /// `refused-lasting <job id> <when> <stamp> <reason>`: those of `refused` that the checks
    /// refuse again. An older image has no such line.
    pub lasting: Vec<Refusal>,
    /// `given-up <job id>`: those of `refused` that the host settled as failed.
    pub given_up: Vec<String>,
    /// `taken <job id>`: a job that got its workunit. How many of `lasting` the host had refused
    /// by the last such line, or None without one. An older image has none.
    pub before_taken: Option<usize>,
}

impl NotSent {
    /// Whether any of the `asked` jobs went out, and those refused for good after the last one
    /// that did, in the order of the host's checks: it takes a step's single pages before its
    /// bundles. When the host does not say which it took, a step with such a job has no row.
    pub fn in_a_row(&self, asked: &[String]) -> (bool, &[Refusal]) {
        if let Some(before) = self.before_taken {
            return (true, &self.lasting[before..]);
        }
        let taken = |id| !self.refused.contains(id) && !self.settled.contains(id);
        match asked.iter().any(taken) {
            true => (true, &[]),
            false => (false, &self.lasting),
        }
    }

    /// One job on a line.
    fn parse(said: &str) -> Self {
        let mut not_sent = Self::default();
        for line in said.lines() {
            let Some((what, rest)) = line.trim().split_once(' ') else {
                continue;
            };
            let mut words = rest.splitn(4, ' ').map(str::to_owned);
            let Some(job) = words.next().filter(|id| hex64(id)) else {
                continue;
            };
            match (what, words.next(), words.next(), words.next()) {
                ("refused", None, ..) => not_sent.refused.push(job),
                ("exact-only", None, ..) => not_sent.settled.push(job),
                ("given-up", None, ..) => not_sent.given_up.push(job),
                ("taken", None, ..) => not_sent.before_taken = Some(not_sent.lasting.len()),
                ("refused-lasting", Some(at), Some(stamp), Some(reason)) => {
                    not_sent.lasting.push(Refusal {
                        job,
                        at,
                        stamp,
                        reason,
                    });
                }
                _ => {}
            }
        }
        not_sent
    }
}

#[derive(Clone, Debug)]
struct Lock {
    holder: String,
    generation: i64,
    /// When the acquire or the last good renewal was sent.
    sent: Instant,
}

/// What a claim step said.
#[derive(Clone, Debug, Deserialize)]
pub struct Claimed {
    schema_version: u32,
    nonce: String,
    pub claims: Vec<Value>,
    #[serde(default)]
    pub budget_spent: bool,
    /// The fetcher's sync had its lock: nothing was taken, and the queues may hold more.
    #[serde(default)]
    pub sync_lock_busy: bool,
}

pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// A name no other step or holder has had: 32 hex digits.
pub fn nonce() -> anyhow::Result<String> {
    let id = std::fs::read_to_string("/proc/sys/kernel/random/uuid").context("making a nonce")?;
    Ok(id.trim().replace('-', ""))
}

/// One lock scope on the host and the worker's lock record of it.
struct Record {
    suffix: &'static str,
    lock: RefCell<Option<Lock>>,
    lost: Cell<bool>,
    /// Fenced steps whose end is not known: the next holder has to wait for them.
    open: Cell<u32>,
}

impl Record {
    fn new(suffix: &'static str) -> Self {
        Self {
            suffix,
            lock: RefCell::new(None),
            lost: Cell::new(false),
            open: Cell::new(0),
        }
    }
}

pub struct Host<'a, R> {
    pub runner: &'a R,
    settings: &'a Settings,
    main: Record,
    /// The refill worker's for its claim step, or the collect worker's for its other lanes.
    others: Vec<Record>,
}

/// The collect worker's lock scopes: a lane's steps have the one of its number.
const LANES: [&str; 4] = ["collect", "collect-2", "collect-3", "collect-4"];

type Vars<'v> = &'v [(&'v str, String)];

impl<'a, R: Runner> Host<'a, R> {
    pub fn new(runner: &'a R, settings: &'a Settings) -> Self {
        Self {
            runner,
            settings,
            main: Record::new("refill"),
            others: vec![Record::new("claim")],
        }
    }

    /// The collect worker's, with a lock record for each of its lanes.
    pub fn collecting(runner: &'a R, settings: &'a Settings, lanes: usize) -> Self {
        Self {
            runner,
            settings,
            main: Record::new(LANES[0]),
            others: LANES[1..lanes].iter().map(|s| Record::new(s)).collect(),
        }
    }

    fn records(&self) -> impl Iterator<Item = &Record> {
        std::iter::once(&self.main).chain(&self.others)
    }

    fn record(&self, suffix: &str) -> anyhow::Result<&Record> {
        self.records()
            .find(|record| record.suffix == suffix)
            .with_context(|| format!("no lock record {suffix}"))
    }

    fn scope(&self, record: &Record) -> String {
        format!("{}-{}", self.settings.controller.plan, record.suffix)
    }

    /// The step's command line and time limit. Every step but the lock's and the reads is fenced.
    fn argv(
        &self,
        record: &Record,
        target: &str,
        step: &str,
        vars: Vars<'_>,
    ) -> (Vec<String>, Duration) {
        let locking = step.starts_with("lock-");
        let reading = step.starts_with("read-");
        let mut all: Vec<(&str, String)> = vars.to_vec();
        if !locking && step != "read-object" {
            all.push(("PLAN_SCOPE", self.scope(record)));
        }
        if !locking && !reading && target == "handoff" {
            all.push(("EXPECTED_HANDOFF_URL", HANDOFF_URL.into()));
        }
        if target == "bridge" {
            all.push(("HANDOFF_URL", HANDOFF_URL.into()));
        }
        if reading && self.settings.max_journals != DEFAULT_MAX_JOURNALS {
            all.push(("MAX_JOURNALS", self.settings.max_journals.to_string()));
        }
        if !reading {
            all.push(("LOCK_PLAN", self.scope(record)));
        }
        if !reading && !locking {
            if let Some(lock) = &*record.lock.borrow() {
                all.push(("LOCK_HOLDER", lock.holder.clone()));
                all.push(("LOCK_GENERATION", lock.generation.to_string()));
            }
        }
        let (mut mins, mut secs) = match step {
            "read-journals" => (10, JOURNALS_LIMIT),
            _ if locking || reading => (2, 120),
            _ => (30, 2100),
        };
        let mut wait = Vec::new();
        if let (false, false, Some(lock_secs)) =
            (locking, reading, self.settings.step_lock_wait_secs)
        {
            if lock_secs > 0 {
                mins += lock_secs.div_ceil(60);
                secs += lock_secs + 60;
                wait = vec!["--lock-wait-secs".into(), lock_secs.to_string()];
            }
        }
        let c = &self.settings.controller;
        let mut argv = c.step_command.clone();
        for word in [
            "--env",
            &c.env,
            "--target",
            target,
            "--step",
            step,
            "--wait-mins",
        ] {
            argv.push(word.into());
        }
        argv.push(mins.to_string());
        argv.extend(wait);
        for (key, value) in all {
            argv.push("--var".into());
            argv.push(format!("{key}={value}"));
        }
        (argv, Duration::from_secs(secs))
    }

    /// Refuses once a lock record is lost, or too near its end to start a step.
    pub fn check(&self) -> anyhow::Result<()> {
        for record in self.records() {
            if let Some(lock) = &*record.lock.borrow() {
                if lock.sent.elapsed() >= LOCK_TTL - DISPATCH_MARGIN {
                    record.lost.set(true);
                }
            }
            if record.lost.get() {
                return stop("the worker's lock on the BOINC host was lost");
            }
        }
        Ok(())
    }

    async fn step(&self, target: &str, step: &str, vars: Vars<'_>) -> anyhow::Result<String> {
        self.step_of(&self.main, target, step, vars).await
    }

    async fn step_of(
        &self,
        record: &Record,
        target: &str,
        step: &str,
        vars: Vars<'_>,
    ) -> anyhow::Result<String> {
        if step != "lock-release" {
            self.check()?;
        }
        let (argv, limit) = self.argv(record, target, step, vars);
        let fenced =
            argv.iter().any(|word| word.starts_with("LOCK_HOLDER=")) && !step.starts_with("lock-");
        // Open until its end is known, also when this call is dropped.
        record.open.set(record.open.get() + u32::from(fenced));
        let done = self.runner.run(&argv, limit).await?;
        if done.code == Some(0) || (done.code.is_some() && nothing_ran(&done.stderr)) {
            record.open.set(record.open.get() - u32::from(fenced));
        }
        if done.code != Some(0) {
            // Not only this step: no other one may start under the worker's locks.
            if fenced && fenced_off(&done.stderr) {
                record.lost.set(true);
            }
            tracing::warn!(
                step = format!("{target}/{step}"),
                code = done.code,
                stderr = tail(&done.stderr),
                "a step on the BOINC host failed"
            );
            if done.stderr.contains(NO_GIVE_UP) {
                bail!(NoGiveUp);
            }
            bail!(Failed {
                step: format!("{target}/{step}"),
                stderr: done.stderr,
            });
        }
        Ok(done.stdout)
    }

    /// Takes every lock record, or none.
    pub async fn acquire(&self) -> anyhow::Result<()> {
        let taken: anyhow::Result<()> = join_all(self.records().map(|r| self.take(r)))
            .await
            .into_iter()
            .collect();
        if taken.is_err() {
            self.release().await;
        }
        taken
    }

    async fn take(&self, record: &Record) -> anyhow::Result<()> {
        let sent = Instant::now();
        let holder = format!("{:.45}-{:.12}", self.scope(record), nonce()?);
        let out = self
            .step_of(
                record,
                "handoff",
                "lock-acquire",
                &[
                    ("LOCK_HOLDER", holder.clone()),
                    ("LOCK_HOST", "controller".into()),
                    ("LOCK_PID", std::process::id().to_string()),
                    ("LOCK_TTL", LOCK_TTL.as_secs().to_string()),
                ],
            )
            .await?;
        #[derive(Deserialize)]
        struct Acquired {
            generation: i64,
        }
        let acquired: Acquired = serde_json::from_str(out.trim().lines().last().unwrap_or(""))
            .context("lock-acquire returned no generation")?;
        *record.lock.borrow_mut() = Some(Lock {
            holder,
            generation: acquired.generation,
            sent,
        });
        Ok(())
    }

    /// Renews the lock records there are. A renewal that only failed is tried again at the next
    /// beat, until the record is too old to start a step.
    pub async fn renew(&self) {
        join_all(self.records().map(|r| self.renewed(r))).await;
    }

    async fn renewed(&self, record: &Record) {
        let Some(lock) = record.lock.borrow().clone() else {
            return;
        };
        let vars = [
            ("LOCK_HOLDER", lock.holder.clone()),
            ("LOCK_GENERATION", lock.generation.to_string()),
            ("LOCK_TTL", LOCK_TTL.as_secs().to_string()),
        ];
        let (argv, limit) = self.argv(record, "handoff", "lock-renew", &vars);
        let left = LOCK_TTL.saturating_sub(lock.sent.elapsed());
        let sent = Instant::now();
        let done = self
            .runner
            .run(&argv, limit.min(left).max(Duration::from_secs(1)))
            .await
            .unwrap_or_default();
        if done.code == Some(0) {
            if let Some(held) = &mut *record.lock.borrow_mut() {
                held.sent = sent;
            }
        } else if done.stderr.contains("lock moved on") || done.stderr.contains("lock expired") {
            record.lost.set(true);
        } else {
            tracing::warn!(
                stderr = tail(&done.stderr),
                "lock renewal failed; trying again"
            );
        }
    }

    /// Gives the records back. One that is not given back ends by itself.
    pub async fn release(&self) {
        join_all(self.records().map(|r| self.give(r))).await;
    }

    async fn give(&self, record: &Record) {
        let Some(lock) = record.lock.borrow().clone() else {
            return;
        };
        let mut vars = vec![
            ("LOCK_HOLDER", lock.holder),
            ("LOCK_GENERATION", lock.generation.to_string()),
        ];
        if record.open.get() == 0 && !record.lost.get() {
            vars.push(("LOCK_CLEAN", "1".into()));
        }
        // Not `None` before: a renewal under way must not find the record gone and call it lost.
        let released = self.step_of(record, "handoff", "lock-release", &vars).await;
        *record.lock.borrow_mut() = None;
        if let Err(error) = released {
            tracing::warn!(
                error = format!("{error:#}"),
                "the lock record was not released"
            );
        }
    }

    async fn object(&self, name: &str) -> anyhow::Result<String> {
        self.step("handoff", "read-object", &[("OBJECT", name.into())])
            .await
    }

    /// The trust list that the collect step uses. None when nothing was handed off yet.
    pub async fn trust_list(&self) -> anyhow::Result<Option<TrustList>> {
        let vars = [
            ("OBJECT", trusted::OBJECT.into()),
            ("OBJECT_OPTIONAL", "1".into()),
        ];
        let text = self.step("handoff", "read-object", &vars).await?;
        match text.trim() {
            "null" => Ok(None),
            list => TrustList::parse(list).map(Some),
        }
    }

    pub async fn inventory(&self) -> anyhow::Result<Inventory> {
        let nonce = nonce()?;
        self.step(
            "bridge",
            "batch-inventory",
            &[("BATCH_NONCE", nonce.clone())],
        )
        .await?;
        let name = format!("scheduler/plans/{}/inventory.json", self.scope(&self.main));
        let inventory = Inventory::parse(&self.object(&name).await?, now())?;
        ensure!(
            inventory.nonce == nonce,
            "the inventory is another reader's"
        );
        Ok(inventory)
    }

    pub async fn journals(&self) -> anyhow::Result<Journals> {
        rules::journals(&self.step("handoff", "read-journals", &[]).await?)
    }

    /// The journals written in the last `past`, by the BOINC host's clock. If that clock was set
    /// forward meanwhile, some can be missing: only [`Host::journals`] shows that a job has none.
    pub async fn journals_within(&self, past: Duration) -> anyhow::Result<Journals> {
        let vars = [("CHANGED_WITHIN", changed_within(past).to_string())];
        rules::journals(&self.step("handoff", "read-journals", &vars).await?)
    }

    /// Takes up to `count` pages from the queues. After a failure, [`Host::claimed`] may still
    /// find what it took.
    pub async fn claim(&self, nonce: &str, count: usize) -> anyhow::Result<()> {
        let c = &self.settings.controller;
        let mut vars = vec![
            ("HANDOFF_MANIFEST", c.manifest.clone()),
            ("CLAIM_NONCE", nonce.to_owned()),
            ("CLAIM_MAX", count.to_string()),
            ("CLAIM_QUEUES", c.claim_queues.join(",")),
            ("CLAIM_LEASE_HOURS", c.lease_hours.to_string()),
        ];
        if let Some(languages) = &self.settings.languages {
            vars.push(("CLAIM_LANGUAGES", languages.join(",")));
        }
        let record = self.record("claim")?;
        self.step_of(record, "handoff", "claim", &vars)
            .await
            .map(drop)
    }

    /// The claim step's summary, if it is the one of `nonce`.
    pub async fn claimed(&self, nonce: &str) -> anyhow::Result<Option<Claimed>> {
        // `null`: no claim step has run here yet.
        let vars = [
            ("OBJECT", "scheduler/claims.json".into()),
            ("OBJECT_OPTIONAL", "1".into()),
        ];
        let text = self.step("handoff", "read-object", &vars).await?;
        let claimed: Option<Claimed> =
            serde_json::from_str(&text).context("in the claim summary")?;
        ensure!(
            claimed.as_ref().is_none_or(|c| c.schema_version == 1),
            "an unknown kind of claim summary"
        );
        Ok(claimed.filter(|c| c.nonce == nonce))
    }

    pub async fn export(&self, vars: Vars<'_>) -> anyhow::Result<()> {
        self.step("handoff", "export", vars).await.map(drop)
    }

    /// Submits the units of one step. The jobs that the host's checks refused are returned: they
    /// have no workunit, and may be submitted again.
    pub async fn submit(&self, pin: Option<i64>, units: &[&[String]]) -> anyhow::Result<NotSent> {
        let vars = if units.iter().any(|unit| unit.len() > 1) {
            let pin = pin.context("no bundle_app_version")?;
            vec![
                (
                    "JOB_UNITS",
                    units
                        .iter()
                        .map(|unit| unit.join("+"))
                        .collect::<Vec<_>>()
                        .join(","),
                ),
                ("BUNDLE_APP_VERSION", pin.to_string()),
            ]
        } else {
            self.alone(pin, &units.concat())
        };
        let said = self.step("bridge", "submit-remote", &vars).await?;
        Ok(NotSent::parse(&said))
    }

    /// Submits each of these jobs alone, and has the host settle those as failed that its checks
    /// refuse again for a lasting reason. None when the host can't yet: then nothing ran.
    pub async fn submit_or_give_up(
        &self,
        pin: Option<i64>,
        jobs: &[String],
    ) -> anyhow::Result<Option<NotSent>> {
        let mut vars = self.alone(pin, jobs);
        vars.push(("GIVE_UP_REFUSED", "1".into()));
        match self.step("bridge", "submit-remote", &vars).await {
            Ok(said) => Ok(Some(NotSent::parse(&said))),
            Err(error) if error.is::<NoGiveUp>() => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Pages alone of a plan that sends bundles are pinned to the bundles' version too.
    fn alone(&self, pin: Option<i64>, jobs: &[String]) -> Vec<(&'static str, String)> {
        let c = &self.settings.controller;
        let mut vars = vec![("JOB_IDS", jobs.join(","))];
        if let Some(pin) = pin.filter(|_| c.sends_bundles()) {
            vars.push(("BUNDLE_APP_VERSION", pin.to_string()));
        }
        vars
    }

    /// Copies these jobs' results (job, spool) from the BOINC host to the hand-off store. Also
    /// whether they may be collected: only when the trust list went up after them (#2738). The
    /// step succeeds only then. One that failed says so, with this call's nonce, when only jobs did.
    pub async fn spool_out(
        &self,
        lane: usize,
        jobs: &[(String, String)],
    ) -> (anyhow::Result<()>, bool) {
        let (record, nonce) = match self.record(LANES[lane]).and_then(|r| Ok((r, nonce()?))) {
            Ok(both) => both,
            Err(error) => return (Err(error), false),
        };
        let current = format!("trust list current {nonce}");
        let spools: Vec<_> = jobs.iter().map(|(id, at)| format!("{id}={at}")).collect();
        let vars = [("HANDOFF_SPOOLS", spools.join(",")), ("BATCH_NONCE", nonce)];
        let done = self
            .step_of(record, "bridge", "spool-out", &vars)
            .await
            .map(drop);
        let fresh = match &done {
            Ok(()) => true,
            Err(error) => error
                .downcast_ref::<Failed>()
                .is_some_and(|f| f.stderr.lines().any(|l| l.trim_end().ends_with(&current))),
        };
        (done, fresh)
    }

    /// Imports and publishes these jobs' results, and writes their journals last.
    pub async fn collect(&self, lane: usize, jobs: &[(String, String)]) -> anyhow::Result<()> {
        let record = self.record(LANES[lane])?;
        let ids: Vec<_> = jobs.iter().map(|(id, _)| id.as_str()).collect();
        let mut vars = vec![("JOB_IDS", ids.join(","))];
        if self.settings.collect_parallel > 1 {
            vars.push((
                "COLLECT_PARALLEL",
                self.settings.collect_parallel.to_string(),
            ));
        }
        if let Some(together) = self.settings.collect_group_jobs {
            vars.push(("COLLECT_GROUP_JOBS", together.to_string()));
        }
        self.step_of(record, "handoff", "collect", &vars)
            .await
            .map(drop)
    }
}

/// `CHANGED_WITHIN` for what was written in the last `past`. The time that the step takes to start
/// is added, which its own limit bounds.
fn changed_within(past: Duration) -> u64 {
    past.as_secs() + 1 + JOURNALS_LIMIT
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::tests::{config, settings};

    #[test]
    fn a_read_of_new_journals_reaches_back_past_the_steps_own_start() {
        let secs = |ms| changed_within(Duration::from_millis(ms));
        assert_eq!(secs(0), 601);
        assert_eq!(secs(1), 601);
        assert_eq!(secs(1_999), 602);
        assert_eq!(secs(3_000_000), 3_601);
    }

    fn words(argv: &[String], key: &str) -> Vec<String> {
        argv.iter()
            .filter_map(|w| w.strip_prefix(&format!("{key}=")).map(str::to_owned))
            .collect()
    }

    /// The tick's own argument builder, for the same steps and variables.
    #[test]
    fn the_steps_have_the_ticks_arguments() {
        let s = settings(
            &config(),
            "--max-journals 120000 --step-lock-wait-secs 90 --plan-scope",
        )
        .unwrap();
        let runner = Commands::new("/".into());
        let host = Host::new(&runner, &s);
        for record in host.records() {
            *record.lock.borrow_mut() = Some(Lock {
                holder: "holder-1".into(),
                generation: 4,
                sent: Instant::now(),
            });
        }
        let program = r#"
import json, sys
import batch_scheduler as b
config = json.loads(sys.argv[1])
b.MAX_JOBS = 120000
t = object.__new__(b.Transport)
t.config, t.onprem_steps = config, {"claim", "export", "collect"}
t.plan_scope = t.local_lock = True
t.refill_worker = t.collect_worker = False
t.step_lock_wait_secs, t.lock_fence = 90, ("holder-1", 4)
type(t).handoff_url = "/handoff-state"
steps = json.loads(sys.argv[2])
print(json.dumps([t._step_argv(target, step, {"A": 1})[:2] for target, step in steps]))
"#;
        let steps = [
            ("handoff", "claim"),
            ("handoff", "export"),
            ("handoff", "read-object"),
            ("handoff", "read-journals"),
            ("handoff", "lock-acquire"),
            ("handoff", "lock-renew"),
            ("handoff", "lock-release"),
            ("bridge", "batch-inventory"),
            ("bridge", "submit-remote"),
            ("bridge", "spool-out"),
            ("handoff", "collect"),
        ];
        let scripts = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/scripts");
        let mut plan = config();
        plan["plan"] = "plan-1-refill".into();
        let out = std::process::Command::new("python3")
            .args(["-c", program])
            .arg(plan.to_string())
            .arg(serde_json::to_string(&steps).unwrap())
            .env("PYTHONPATH", scripts)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        let tick: Vec<(Vec<String>, u64)> = serde_json::from_slice(&out.stdout).unwrap();
        let sorted = |mut argv: Vec<String>| {
            argv.sort();
            argv
        };
        for ((target, step), (expected, limit)) in steps.into_iter().zip(tick) {
            // The tick's callers name the hand-off address; here the builder does.
            let (argv, ours) = host.argv(&host.main, target, step, &[("A", "1".into())]);
            let mut expected = expected;
            if target == "bridge" {
                expected.extend(["--var".into(), format!("HANDOFF_URL={HANDOFF_URL}")]);
            }
            assert_eq!(ours.as_secs(), limit, "{step}");
            assert_eq!(sorted(argv), sorted(expected), "{step}");
        }
        let (claim, _) = host.argv(host.record("claim").unwrap(), "handoff", "claim", &[]);
        assert_eq!(words(&claim, "PLAN_SCOPE"), ["plan-1-claim"]);
        assert_eq!(words(&claim, "LOCK_PLAN"), ["plan-1-claim"]);
    }

    #[test]
    fn a_submit_names_the_jobs_without_a_workunit() {
        let [a, b, c] = ["a", "b", "c"].map(|x| x.repeat(64));
        let said = format!(
            "submitted {a}\nrefused {b}\nrefused something else\nexact-only {c}\n\
             refused-lasting {b} 2026-12-26T01:00:00Z s1 worker 9 is unknown\n\
             refused-lasting {b}\ngiven-up {b}\n"
        );
        let expected = NotSent {
            refused: vec![b.clone()],
            lasting: vec![Refusal {
                job: b.clone(),
                at: "2026-12-26T01:00:00Z".into(),
                stamp: "s1".into(),
                reason: "worker 9 is unknown".into(),
            }],
            given_up: vec![b],
            settled: vec![c],
            before_taken: None,
        };
        assert_eq!(NotSent::parse(&said), expected);
        assert_eq!(NotSent::parse(""), NotSent::default());
    }

    #[test]
    fn a_job_that_goes_out_ends_only_the_refusals_before_it() {
        let asked: Vec<String> = (0..100).map(|n| format!("{n:064x}")).collect();
        let said = |taken: usize, line: &str| -> String {
            let one = |(n, id): (usize, &String)| match n == taken {
                true => line.replace("ID", id),
                false => format!("refused {id}\nrefused-lasting {id} now s1 worker 9 is unknown\n"),
            };
            asked.iter().enumerate().map(one).collect()
        };
        let row = |said: &str| {
            let not_sent = NotSent::parse(said);
            let (any, row) = not_sent.in_a_row(&asked);
            (any, row.len())
        };
        let rows = [0, 40, 99].map(|taken| row(&said(taken, "taken ID\n")));
        assert_eq!(rows, [(true, 99), (true, 59), (true, 0)]);
        // The order is the host's and not the one asked for: single pages go before bundles.
        let first = format!("taken {}\n{}", asked[99], said(99, ""));
        assert_eq!(row(&first), (true, 99));
        // An older image doesn't say which jobs went out.
        assert_eq!(row(&said(40, "")), (true, 0));
        // One refused for a reason that can change, or settled by the host, is neither.
        let [a, b, c] = [0, 1, 2].map(|n| &asked[n]);
        let said =
            format!("refused {a}\nrefused-lasting {a} now s1 x\nrefused {b}\nexact-only {c}");
        let not_sent = NotSent::parse(&said);
        assert_eq!(
            not_sent.in_a_row(&asked[..3]),
            (false, &not_sent.lasting[..])
        );
        assert_eq!(not_sent.lasting[0].job, *a);
    }

    /// One lost record stops the steps of both.
    #[test]
    fn both_lock_records_have_to_last() {
        let s = settings(&config(), "").unwrap();
        let runner = Commands::new("/".into());
        for lost in [false, true] {
            let host = Host::new(&runner, &s);
            assert!(host.check().is_ok());
            host.record("claim").unwrap().lost.set(lost);
            assert_eq!(host.check().is_err(), lost);
            let host = Host::collecting(&runner, &s, 3);
            assert!(host.check().is_ok());
            host.record("collect-3").unwrap().lost.set(lost);
            assert_eq!(host.check().is_err(), lost);
        }
    }

    #[test]
    fn only_a_refused_lock_says_that_nothing_ran() {
        for text in [
            "x\nerror: another bridge step still holds the lock after 90s\n",
            "error: another bridge step is running on this host; try again",
            "error: the controller lock is not this controller's; export not run\n",
            "error: GIVE_UP_REFUSED is not a controller bridge-step input; nothing run",
        ] {
            assert!(nothing_ran(text), "{text}");
        }
        for text in ["", "error: the controller lock", "exit 255"] {
            assert!(!nothing_ran(text), "{text}");
        }
    }

    #[tokio::test]
    async fn a_command_ends_at_its_limit() {
        let run = |script: &str, ms| {
            let argv = ["sh", "-c", script].map(String::from);
            async move { runner_run(&argv, ms).await }
        };
        async fn runner_run(argv: &[String], ms: u64) -> Output {
            Commands::new("/".into())
                .run(argv, Duration::from_millis(ms))
                .await
                .unwrap()
        }
        let done = run("pwd; echo no >&2; exit 3", 5000).await;
        assert_eq!(
            (done.code, done.stdout.trim(), done.stderr.trim()),
            (Some(3), "/", "no")
        );
        assert_eq!(run("sleep 5", 50).await.code, None);
        // A failure as any other: nothing says for sure that nothing ran.
        let gone = runner_run(&["/no/such/program".into()], 5000).await;
        assert_eq!(gone.code, Some(127));
    }

    #[tokio::test]
    async fn a_step_that_outlives_its_worker_keeps_its_locks() {
        use crate::admission::Admission;
        let dir = std::env::temp_dir().join(format!("usnm-outlives-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("admission.lock");
        let take = async |secs| {
            Admission::acquire(&path, true, Duration::from_secs(secs))
                .await
                .unwrap()
        };
        let runner = Commands::new(dir.clone());
        let held = take(0).await.unwrap();
        let open = || File::create(dir.join("tick.lock")).unwrap();
        let ticks = open();
        ticks.try_lock_shared().unwrap();
        runner.keep(Some([held.share().unwrap(), ticks.try_clone().unwrap()]));
        let script = "echo said; echo > started; while ! [ -e go ]; do sleep 0.05; done; \
            echo said again; echo > ended";
        let argv = ["sh", "-c", script].map(String::from);
        let started = async {
            while !dir.join("started").exists() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        };
        tokio::select! {
            done = runner.run(&argv, Duration::from_secs(60)) => panic!("{done:?}"),
            () = started => {}
        }
        // All that the worker had of the locks goes with it.
        runner.keep(None);
        drop(held);
        drop(ticks);
        assert!(take(0).await.is_none());
        assert!(open().try_lock().is_err());
        std::fs::write(dir.join("go"), "").unwrap();
        assert!(take(30).await.is_some());
        open().try_lock().unwrap();
        assert!(dir.join("ended").exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
