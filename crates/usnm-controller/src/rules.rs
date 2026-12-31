//! What a refill may do, from one reading of the BOINC inventory, the journals and the claims.
//! Each rule is the Python tick's (`tick` and `owned_records` in `boinc/scripts/batch_scheduler.py`).

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use anyhow::{bail, ensure, Context};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::settings::Settings;
use crate::status::AppCounts;
use crate::store::{Lasting, Refusal};
use crate::trusted::{waits_for_gold, TrustList};

/// Job ids or pages in one submit, push or read step.
pub const STEP_IDS: usize = 100;
/// Job ids in one submit step of bundles, as bridge-job.sh takes them (`JOB_UNITS`).
const UNIT_STEP_IDS: usize = 256;
/// Pages in one claim or export step.
pub const WIDE_STEP_IDS: usize = 500;
/// Base batches in one export: together, or each on its own.
const EXPORT_TOGETHER_BATCHES: usize = 300;
/// Most characters the lists of one export take, as in `batch_scheduler.py`:
/// the whole command reaches the server as one string, which Linux limits to 128 KiB.
const EXPORT_LIST_CHARS: usize = 100_000;
const EXPORT_BATCHES: usize = 20;

/// Of each platform and plan class: the versions published, and those the feeder loads.
type Served<'a> = BTreeMap<(&'a str, &'a str), (BTreeSet<i64>, BTreeSet<i64>)>;

/// The refill can't go on, for a reason an operator or the next hold resolves.
#[derive(Debug)]
pub struct Stopped(pub String);

impl std::fmt::Display for Stopped {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Stopped {}

pub fn stop<T>(why: impl Into<String>) -> anyhow::Result<T> {
    Err(Stopped(why.into()).into())
}

#[derive(Clone, Debug, Deserialize)]
pub struct Inventory {
    schema_version: u32,
    pub nonce: String,
    created_at: f64,
    pub pending_workunits: i64,
    active_hosts: i64,
    cohort_active_hosts: Option<i64>,
    pub pending_jobs: BTreeSet<String>,
    pub existing_jobs: BTreeSet<String>,
    pending_ocr_workunits: Option<i64>,
    pending_workunits_by_app: Option<BTreeMap<String, i64>>,
    jobs: BTreeMap<String, Remote>,
    ocr_app_versions: Option<Versions>,
    job_gates: Option<JobGates>,
}

/// How the BOINC host's checks before a workunit are set (docs/boinc/server/job-gate.md): `1`
/// refuses, `preview` and `0` let the job through.
#[derive(Clone, Debug, Deserialize)]
struct JobGates {
    untested_kinds: String,
    pairings: String,
}

/// A job as the BOINC host's own journal has it.
#[derive(Clone, Debug, Deserialize)]
struct Remote {
    stage: Option<String>,
    spool: Option<Value>,
    #[serde(default)]
    spool_failed: bool,
    /// When the host's checks last refused the job a workunit. It stays `reserved`.
    refused_at: Option<String>,
    /// Trying again won't change that, and why. An older image says neither.
    #[serde(default)]
    refused_lasting: bool,
    refused_reason: Option<String>,
    /// The reservation of the job that it refused.
    refused_stamp: Option<String>,
}

#[derive(Clone, Debug, Deserialize)]
struct Versions {
    min_version: i64,
    versions: Vec<Version>,
}

#[derive(Clone, Debug, Deserialize)]
struct Version {
    platform: String,
    plan_class: String,
    version_num: i64,
}

impl Inventory {
    pub fn parse(text: &str, now: f64) -> anyhow::Result<Self> {
        let inventory: Self = serde_json::from_str(text).context("in the inventory")?;
        let age = now - inventory.created_at;
        ensure!(
            inventory.schema_version == 1 && (-60.0..=3600.0).contains(&age),
            "the inventory is stale"
        );
        let ocr = inventory.workunits();
        ensure!(
            inventory.pending_workunits >= 0
                && inventory.active_hosts >= 0
                && inventory.pending_jobs.is_subset(&inventory.existing_jobs)
                && (0..=inventory.pending_jobs.len() as i64).contains(&ocr)
                && (ocr > 0 || inventory.pending_jobs.is_empty())
                && inventory
                    .pending_workunits_by_app
                    .iter()
                    .flat_map(BTreeMap::values)
                    .all(|n| *n >= 0),
            "the inventory's counts are invalid"
        );
        Ok(inventory)
    }

    pub fn hosts(&self) -> i64 {
        self.cohort_active_hosts.unwrap_or(self.active_hosts)
    }

    /// OCR workunits not yet assimilated. A server from before bundles has one a page.
    fn workunits(&self) -> i64 {
        self.pending_ocr_workunits
            .unwrap_or(self.pending_jobs.len() as i64)
    }

    /// Other apps' workunits not yet assimilated.
    fn others(&self, app: &str) -> i64 {
        self.pending_workunits_by_app
            .iter()
            .flatten()
            .filter(|(name, _)| *name != app)
            .map(|(_, n)| n)
            .sum::<i64>()
            .min(self.pending_workunits)
    }

    /// The host's checks that would not refuse a bad job, or None when all of them do. A server
    /// image that does not report its settings has none on.
    pub fn gates_off(&self) -> Option<String> {
        let Some(gates) = &self.job_gates else {
            return Some("the inventory does not say how the host's job checks are set".into());
        };
        let off: Vec<String> = [
            ("USNM_REFUSE_UNTESTED_KINDS", &gates.untested_kinds),
            ("USNM_PAIRING_GATE", &gates.pairings),
        ]
        .into_iter()
        .filter(|(_, mode)| *mode != "1")
        .map(|(name, mode)| format!("{name} is {mode}"))
        .collect();
        (!off.is_empty()).then(|| off.join(", "))
    }

    fn stage(&self, job: &str) -> Option<&str> {
        self.jobs.get(job).and_then(|r| r.stage.as_deref())
    }

    /// Whether a result of the job waits on the BOINC host to be collected.
    fn spooled(&self, job: &str) -> bool {
        self.jobs
            .get(job)
            .and_then(|r| r.spool.as_ref())
            .is_some_and(truthy)
    }

    /// The versions each platform and plan class publishes, and those the feeder loads: all from
    /// the minimum up when one is set, or else the highest only.
    fn served(&self) -> Option<Served<'_>> {
        let all = self.ocr_app_versions.as_ref()?;
        let mut served = Served::new();
        for v in &all.versions {
            served
                .entry((v.platform.as_str(), v.plan_class.as_str()))
                .or_default()
                .0
                .insert(v.version_num);
        }
        for (published, loaded) in served.values_mut() {
            *loaded = if all.min_version > 0 {
                published.range(all.min_version..).copied().collect()
            } else {
                published.last().copied().into_iter().collect()
            };
        }
        Some(served)
    }

    /// Bundles pinned to a version the scheduler does not send would wait for ever. The tick only
    /// logs an inventory without the versions; the worker does not submit on one.
    fn pinned(&self, pin: i64) -> anyhow::Result<()> {
        let Some(served) = self.served() else {
            return stop(format!(
                "the inventory does not say whether BOINC sends bundle_app_version {pin}"
            ));
        };
        if served
            .values()
            .any(|(published, loaded)| published.contains(&pin) && !loaded.contains(&pin))
            || !served.values().any(|(_, loaded)| loaded.contains(&pin))
        {
            return stop(format!(
                "bundle_app_version {pin} is not a version BOINC sends"
            ));
        }
        Ok(())
    }

    /// An older worker refuses a job with the column cut.
    fn column_cut(&self, minimum: i64) -> anyhow::Result<()> {
        let old = self.served().is_none_or(|served| {
            served.iter().any(|((_, class), (_, loaded))| {
                *class != "docker_lines" && loaded.iter().any(|v| *v < minimum)
            })
        });
        if old {
            return stop(format!(
                "BOINC sends a version older than column_cut_app_version {minimum}"
            ));
        }
        Ok(())
    }
}

/// Units of jobs, and the version of the app that they are pinned to.
type Pinned = (Option<i64>, Vec<Vec<String>>);

/// One dispatch journal, as far as a refill reads it.
#[derive(Clone, Debug, Deserialize)]
pub struct Journal {
    pub plan: Option<String>,
    pub stage: String,
    #[serde(default)]
    held: Value,
    #[serde(default)]
    retry: Value,
    /// Which reservation of the job this is. A page reserved again can get the same job id.
    #[serde(default)]
    stamp: Option<String>,
    pub job: Job,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Job {
    pub id: String,
    #[serde(default)]
    v: Value,
    #[serde(default)]
    retry_of: Value,
    #[serde(default)]
    attempt: Value,
    message: Message,
    #[serde(default)]
    engine: Engine,
}

#[derive(Clone, Debug, Deserialize)]
struct Message {
    page: Option<String>,
    batch: Option<String>,
    reason: Option<String>,
    #[serde(default)]
    language: Value,
    #[serde(default)]
    queued_at: Value,
}

#[derive(Clone, Debug, Default, Deserialize)]
struct Engine {
    image: Option<String>,
    timeout_secs: Option<i64>,
    #[serde(default)]
    column_cut: Value,
}

/// Python's idea of true.
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

impl Journal {
    pub fn page(&self) -> &str {
        self.job.message.page.as_deref().unwrap_or("")
    }

    fn is_retry(&self) -> bool {
        !self.retry.is_null()
    }

    /// Whether `stamp` is of another reservation of the job. Not when either has none.
    fn other_than(&self, stamp: &str) -> bool {
        !stamp.is_empty() && self.stamp.as_deref().is_some_and(|own| own != stamp)
    }

    /// The attempt of a reviewed retry. A first job has none.
    fn attempt(&self) -> Option<i64> {
        match &self.job.attempt {
            Value::Null => Some(0),
            attempt => attempt.as_i64(),
        }
    }

    /// Whether this reviewed retry follows the failed job `parent`, as the tick's owned_records
    /// checks it.
    fn retries(&self, parent: &Journal) -> bool {
        let (job, before) = (&self.job, parent.attempt());
        let image = job.engine.image.as_deref().unwrap_or("");
        parent.stage == "failed"
            && self.retry.get("previous_job").and_then(Value::as_str) == Some(&parent.job.id)
            && job.v.as_i64() == Some(2)
            && job.retry_of.as_str() == Some(&parent.job.id)
            && before.is_some()
            && job.attempt.as_i64() == before.map(|n| n + 1)
            && self.retry.get("previous_attempt").and_then(Value::as_i64) == before
            && (self.retry.get("app_version_num").and_then(Value::as_i64)).is_some_and(|n| n > 0)
            && job.message.language == parent.job.message.language
            && job.message.reason == parent.job.message.reason
            && image.strip_prefix("sha256:").is_some_and(hex64)
    }

    /// Kept unpublished: its scope is held, or its host is held or had no gold report.
    fn kept(&self) -> bool {
        !self.over() && truthy(&self.held)
    }

    /// Kept only until its host has a gold report.
    pub fn waits_for_gold(&self) -> bool {
        self.kept() && self.held.as_str().is_some_and(waits_for_gold)
    }

    /// Kept for a gold report that its host has now.
    fn trusted_now(&self, trust: &TrustList) -> bool {
        let image = self.job.engine.image.as_deref();
        self.waits_for_gold()
            && self
                .held
                .as_str()
                .is_some_and(|why| trust.trusts_now(why, image))
    }

    fn over(&self) -> bool {
        matches!(self.stage.as_str(), "published" | "failed")
    }
}

pub type Journals = BTreeMap<String, Journal>;

/// `{"journals": {"dispatch/jobs/<id>/record.json": {"sha256", "record"}}}`, by job id.
pub fn journals(text: &str) -> anyhow::Result<Journals> {
    #[derive(Deserialize)]
    struct Read {
        journals: BTreeMap<String, One>,
    }
    #[derive(Deserialize)]
    struct One {
        record: Journal,
    }
    let read: Read = serde_json::from_str(text).context("in the journals")?;
    read.journals
        .into_iter()
        .map(|(name, one)| {
            let id = name
                .strip_prefix("dispatch/jobs/")
                .and_then(|rest| rest.strip_suffix("/record.json"))
                .filter(|id| hex64(id));
            ensure!(
                id == Some(one.record.job.id.as_str()),
                "a journal is not under its job's id"
            );
            Ok((one.record.job.id.clone(), one.record))
        })
        .collect()
}

pub fn hex64(id: &str) -> bool {
    id.len() == 64
        && id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `/<path>/results/<path>` in letters that a step's variables may have.
fn result_path(path: &str) -> bool {
    path.starts_with('/')
        && !path.contains("..")
        && path
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_./-".contains(&b))
        && path[1..]
            .find("/results/")
            .is_some_and(|at| at > 0 && !path.ends_with("/results/"))
}

#[derive(Clone, Debug, Deserialize)]
struct Superseded {
    plan: String,
    job: String,
}

/// An operator's retry of a failed first job with a longer deadline: the message it was queued
/// again with.
#[derive(Clone, Debug, Default, Deserialize)]
struct DeadlineRetry {
    #[serde(default)]
    page: Value,
    #[serde(default)]
    queued_at: Value,
    #[serde(default)]
    timeout_secs: Value,
}

/// The tick's state file, as far as a worker reads it.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct State {
    plan: Option<String>,
    config_sha256: Option<String>,
    #[serde(default)]
    claims: BTreeMap<String, Value>,
    #[serde(default)]
    archived_held: BTreeMap<String, Value>,
    /// Jobs whose whole run was archived: job to batch.
    #[serde(default)]
    archived_runs: BTreeMap<String, Value>,
    #[serde(default)]
    journal_soft_cap: Value,
    /// The plan was below its low mark and has not reached its high mark since.
    #[serde(default)]
    refilling: Value,
    /// The tick's `--refill-worker`. Absent while the tick refills by itself.
    refill_worker_file: Option<String>,
    /// The last hand-over entry the tick took. It stays when the refill goes back to the tick.
    refill_worker_seq: Option<i64>,
    /// The tick's `--collect-worker`. Absent while the tick collects by itself.
    #[serde(default)]
    collect_worker: bool,
    /// Other plans' journals that the tick passes over, by page: reservations that those plans
    /// gave up before they reached BOINC. The tick notes them for the collect worker.
    #[serde(default)]
    superseded_reservations: BTreeMap<String, Vec<Superseded>>,
    /// Deadline retries by the failed job.
    #[serde(default)]
    deadline_retries: BTreeMap<String, DeadlineRetry>,
    /// See [`State::mark_elsewhere`].
    #[serde(skip)]
    elsewhere: BTreeSet<String>,
}

impl State {
    pub fn parse(text: &str) -> anyhow::Result<Self> {
        serde_json::from_str(text).context("in the tick's state")
    }

    /// The last entry of this hand-over file that the tick took. An error while the tick still
    /// refills by itself, or reads another file.
    pub fn merged(&self, handover: &Path) -> anyhow::Result<i64> {
        match (&self.refill_worker_file, self.refill_worker_seq) {
            (Some(file), Some(seq)) if Path::new(file) == handover => Ok(seq),
            (Some(_), Some(_)) => stop("the last tick read another --refill-worker file"),
            _ => stop("no tick has run with --refill-worker yet"),
        }
    }

    /// An error while the tick still collects by itself.
    pub fn collection_is_the_workers(&self) -> anyhow::Result<()> {
        if self.collect_worker {
            return Ok(());
        }
        stop("no tick has run with --collect-worker yet")
    }

    /// Notes the plan's reserved jobs whose held result a sibling plan has archived: the page is
    /// done, though this plan's journal does not say so.
    pub fn mark_elsewhere(&mut self, siblings: &[State], journals: &Journals, claims: &Claims) {
        fn text<'v>(held: &'v Value, key: &str) -> Option<&'v str> {
            held.get(key)?.as_str()
        }
        self.elsewhere = journals
            .values()
            .filter(|j| j.plan.is_some() && j.plan == self.plan)
            .filter(|j| j.stage == "reserved" && !j.kept())
            .filter(|j| {
                let message = claims.get(j.page()).and_then(|c| c.message.as_deref());
                message.is_some()
                    && siblings
                        .iter()
                        .filter_map(|s| s.archived_held.get(j.page()))
                        .any(|held| {
                            text(held, "job") == Some(&j.job.id) && text(held, "message") == message
                        })
            })
            .map(|j| j.job.id.clone())
            .collect();
    }

    /// Forgets the reservations whose plan claimed the message again after the tick's look, and
    /// those of plans whose state was not read. `handed_over` gives the claims that a plan's
    /// refill worker made and its state lacks.
    pub fn forget_reclaimed(
        &mut self,
        siblings: &[State],
        handed_over: impl Fn(&State) -> anyhow::Result<Vec<Entry>>,
    ) -> anyhow::Result<()> {
        let plans: BTreeSet<&str> = self
            .superseded_reservations
            .values()
            .flatten()
            .map(|s| s.plan.as_str())
            .collect();
        let mut owners = BTreeMap::new();
        for sibling in siblings {
            if let Some(plan) = sibling.plan.as_deref().filter(|p| plans.contains(p)) {
                owners.insert(plan.to_owned(), (sibling, handed_over(sibling)?));
            }
        }
        for (page, all) in &mut self.superseded_reservations {
            let message = self.claims.get(page).and_then(|c| c.get("message"));
            let message = message.and_then(Value::as_str);
            all.retain(|s| match (message, owners.get(&s.plan)) {
                (Some(message), Some((owner, more))) => !owner.holds(page, message, more),
                _ => false,
            });
        }
        Ok(())
    }

    /// Whether the plan has a live claim of the page's message (sibling_live_claims in the tick).
    /// One that its refill worker made and released since still counts until the next tick.
    fn holds(&self, page: &str, message: &str, handed_over: &[Entry]) -> bool {
        let live = self.claims.get(page).is_some_and(|claim| {
            claim.get("message").and_then(Value::as_str) == Some(message)
                && claim.get("lease_lost").is_none()
                && claim.get("release").and_then(Value::as_bool) != Some(true)
        });
        live || handed_over
            .iter()
            .any(|e| e.page == page && e.item.is_some() && e.message.as_deref() == Some(message))
    }

    /// The plan's refill hand-over file, the plan's name, and the last entry its tick took.
    pub fn handover(&self) -> Option<(&Path, &str, i64)> {
        let file = self.refill_worker_file.as_deref()?;
        let plan = self.plan.as_deref()?;
        Some((Path::new(file), plan, self.refill_worker_seq.unwrap_or(0)))
    }

    pub fn archived(&self) -> impl Iterator<Item = &String> {
        self.archived_held.keys()
    }

    /// The state is this plan's, and of the configuration it began with.
    pub fn check(&self, settings: &Settings) -> anyhow::Result<()> {
        ensure!(
            self.plan.as_deref() == Some(&settings.controller.plan)
                && self.config_sha256.as_deref() == Some(&settings.digest),
            "the tick's state is of another plan or configuration"
        );
        Ok(())
    }
}

/// One entry the worker hands to the tick. With `item` it is a claim as the claim step gave it.
/// Without, it says what became of the claim with this message.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub page: String,
    pub message: Option<String>,
    pub item: Option<Value>,
    pub scan: Option<String>,
    #[serde(default)]
    pub release: bool,
    pub source_truncated: Option<String>,
    /// `in-place:` and the directories' hash when the push may have left the scan where it was: the tick stages it if the
    /// setting is gone or another by the time it exports the page itself. Left out otherwise, so a worker
    /// that doesn't know the field can still read the entries.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pushed_to: Option<String>,
}

impl Entry {
    pub fn claimed(item: Value) -> anyhow::Result<Self> {
        let (page, claim) = checked(&item)?;
        Ok(Self {
            page,
            message: claim.message,
            item: Some(item),
            scan: None,
            release: false,
            source_truncated: None,
            pushed_to: None,
        })
    }
}

/// A claimed page nothing has been exported for, or whose journal says so.
#[derive(Clone, Debug, PartialEq)]
pub struct Claim {
    pub batch: String,
    /// Where the fetcher files the scan, without its extension.
    pub scan_base: String,
    pub message: Option<String>,
    /// In Unix seconds, when it is known.
    lease_until: Option<f64>,
    /// The tick gave the lease up. A new claim of the same message brings it back.
    lease_lost: bool,
    /// The tick settles it; the worker leaves it alone.
    skip: bool,
}

impl Claim {
    /// Whether the worker may export and submit the page. A lease that ends within the hour is
    /// left to the tick, which renews it: the page could be another plan's soon.
    pub fn usable(&self, now: f64) -> bool {
        !self.skip && !self.lease_lost && self.lease_until.is_none_or(|until| until >= now + 3600.0)
    }
}

fn page_key(page: &str) -> Option<(&str, &str, &str, &str)> {
    let mut parts = page.split('/');
    let (lccn, date, edition, seq) = (parts.next()?, parts.next()?, parts.next()?, parts.next()?);
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    let edition = edition.strip_prefix("ed-")?;
    let seq = seq.strip_prefix("seq-")?;
    let day: Vec<&str> = date.split('-').collect();
    (parts.next().is_none()
        && !lccn.is_empty()
        && lccn
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        && day.iter().map(|p| p.len()).eq([4, 2, 2])
        && day.into_iter().all(digits)
        && digits(edition)
        && digits(seq))
    .then_some((lccn, date, edition, seq))
}

fn batch_name(batch: &str) -> bool {
    let unversioned = batch
        .rsplit_once("_ver")
        .is_none_or(|(_, n)| n.is_empty() || !n.bytes().all(|b| b.is_ascii_digit()));
    unversioned
        && batch.split_once('_').is_some_and(|(place, rest)| {
            (2..=10).contains(&place.len())
                && place.bytes().all(|b| b.is_ascii_lowercase())
                && !rest.is_empty()
                && rest.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        })
}

/// A claim as the claim step gave it: its page, batch and scan name one another.
fn checked(item: &Value) -> anyhow::Result<(String, Claim)> {
    let text = |key: &str| item.get(key).and_then(Value::as_str);
    let (Some(page), Some(doc), Some(batch), Some(scan)) =
        (text("page"), text("doc_id"), text("batch"), text("scan"))
    else {
        bail!("invalid claim");
    };
    let (lccn, date, edition, seq) =
        page_key(page).with_context(|| format!("invalid claimed page {page}"))?;
    ensure!(
        batch_name(batch)
            && doc == page.replace('/', "_")
            && scan == format!("keep/{batch}/{lccn}/{date}/{edition}/{seq}"),
        "claim names a different page than its scan"
    );
    Ok((
        page.to_owned(),
        Claim {
            batch: batch.to_owned(),
            scan_base: scan.to_owned(),
            message: text("message_sha256")
                .filter(|m| hex64(m))
                .map(str::to_owned),
            lease_until: text("lease_until")
                .and_then(|t| chrono::DateTime::parse_from_rfc3339(t).ok())
                .map(|t| t.timestamp() as f64),
            lease_lost: false,
            skip: false,
        },
    ))
}

/// The plan's claims: the tick's, and then the worker's entries the tick has not taken yet.
#[derive(Debug, Default)]
pub struct Claims {
    pages: BTreeMap<String, Claim>,
    /// Pages with an archived result, here or in a sibling plan: never new work.
    archived: BTreeSet<String>,
}

impl Claims {
    pub fn new(state: &State, archived: BTreeSet<String>) -> Self {
        const SETTLED_BY_THE_TICK: [&str; 7] = [
            "release",
            "source_truncated",
            "export_truncated",
            "cut_short",
            "retired",
            "supersedes",
            // The hand-off claim file is a newer message's: no export until the held one is back.
            "other_message",
        ];
        let pages = state
            .claims
            .iter()
            .filter_map(|(page, claim)| {
                let text = |key: &str| claim.get(key).and_then(Value::as_str);
                let taken = Claim {
                    batch: text("batch")?.to_owned(),
                    scan_base: text("scan_base")?.to_owned(),
                    message: text("message").map(str::to_owned),
                    lease_until: claim.get("lease_until").and_then(Value::as_f64),
                    lease_lost: claim.get("lease_lost").is_some(),
                    skip: SETTLED_BY_THE_TICK.iter().any(|k| claim.get(*k).is_some()),
                };
                Some((page.clone(), taken))
            })
            .collect();
        Self { pages, archived }
    }

    /// Takes one entry in, in its order. A page the plan claimed before, and one with an archived
    /// result, are the tick's to settle.
    pub fn apply(&mut self, entry: &Entry) -> anyhow::Result<()> {
        if let Some(item) = &entry.item {
            let (page, claim) = checked(item)?;
            match self.pages.get_mut(&page) {
                // The same message again: its lease is the new claim's.
                Some(held) if held.message.is_some() && held.message == claim.message => {
                    held.lease_until = claim.lease_until;
                    held.lease_lost = false;
                }
                Some(held) => held.skip = true,
                None if self.archived.contains(&page) => {}
                None => {
                    self.pages.insert(page, claim);
                }
            }
        } else if let Some(held) = self.pages.get_mut(&entry.page) {
            if held.message == entry.message {
                held.skip |= entry.release || entry.source_truncated.is_some();
            }
        }
        Ok(())
    }

    pub fn get(&self, page: &str) -> Option<&Claim> {
        self.pages.get(page)
    }
}

/// Pages that an export which ended well made no job for.
#[derive(Debug, Default, PartialEq)]
pub struct PassedOver {
    /// Those without any plan's journal.
    pub pages: Vec<String>,
    /// Those whose journal is still `prepared`: the export reserves every one that it doesn't pass
    /// over.
    pub prepared: Vec<String>,
}

/// What the export of the pages `among` passed over, by the journals read after it.
pub fn passed_over(journals: &Journals, among: &BTreeSet<String>) -> PassedOver {
    let journaled: BTreeSet<&str> = journals.values().map(Journal::page).collect();
    let prepared: BTreeSet<&str> = journals
        .values()
        .filter(|j| j.stage == "prepared")
        .map(Journal::page)
        .collect();
    let of = |wanted: &dyn Fn(&str) -> bool| among.iter().filter(|p| wanted(p)).cloned().collect();
    PassedOver {
        pages: of(&|page| !journaled.contains(page)),
        prepared: of(&|page| prepared.contains(page)),
    }
}

/// How much more may be made ready and submitted.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Limits {
    pub hosts: i64,
    pub high: i64,
    pub global_cap: i64,
    pub journals: i64,
    /// Pages of the plan's own share, under every plan's caps, and journals. Below zero past a
    /// limit.
    pub plan_room: i64,
    pub global_room: i64,
    pub journal_room: i64,
    /// Why nothing new is made, by the tick's order of reasons.
    pub closed: Option<&'static str>,
    /// Exported jobs are not submitted either: a reason that does not come from the room.
    pub no_submit: bool,
    /// Below the low mark, or on the way from there to the high mark.
    pub refilling: bool,
}

/// Claimed pages to export.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Waiting {
    /// An export left their journals `prepared`, so the limits count them already.
    pub counted: Vec<String>,
    pub new: Vec<String>,
}

/// The tick refuses a plan with more pages than this whose journals don't name one job
/// (JOURNAL_FAULT_PAGES in batch_scheduler.py, #1698), so the refill stops for it too.
const JOURNAL_FAULT_PAGES: usize = 20;

/// What a refill knows of the server and the journals.
#[derive(Debug)]
pub struct View<'a> {
    pub settings: &'a Settings,
    pub inventory: &'a Inventory,
    pub state: &'a State,
}

impl View<'_> {
    fn plan(&self) -> &str {
        &self.settings.controller.plan
    }

    fn own(&self, journal: &Journal) -> bool {
        journal.plan.as_deref() == Some(self.plan())
    }

    fn settled(&self, journal: &Journal) -> bool {
        journal.kept() || self.finished(journal)
    }

    /// Settled for good: published, failed or archived.
    fn finished(&self, journal: &Journal) -> bool {
        journal.over()
            // The tick notes every plan's archived runs.
            || self.state.archived_runs.contains_key(&journal.job.id)
            || self.state.elsewhere.contains(&journal.job.id)
    }

    /// When the BOINC host's checks last refused the job.
    fn refused_at(&self, journal: &Journal) -> Option<&str> {
        let remote = self.inventory.jobs.get(&journal.job.id)?;
        remote.refused_at.as_deref()
    }

    pub fn refused(&self, journal: &Journal) -> bool {
        self.refused_at(journal).is_some()
    }

    /// The jobs that the host refuses for a reason that trying again can't change. Only those with a
    /// journal of the plan are the plan's for certain: a journal can be archived before the host's.
    pub fn lasting(&self, journals: &Journals) -> Lasting {
        let mut lasting = Lasting::default();
        for (job, remote) in &self.inventory.jobs {
            let (true, Some(at)) = (remote.refused_lasting, &remote.refused_at) else {
                continue;
            };
            let stamp = remote.refused_stamp.clone().unwrap_or_default();
            lasting.reported.push((job.clone(), stamp.clone()));
            if remote.spool_failed {
                lasting.settled.push((job.clone(), stamp.clone()));
            }
            let journal = journals.get(job);
            if journal.is_some_and(|j| self.own(j) && !j.is_retry() && !j.other_than(&stamp)) {
                lasting.found.push(Refusal {
                    job: job.clone(),
                    at: at.clone(),
                    stamp,
                    reason: remote.refused_reason.clone().unwrap_or_default(),
                });
            }
        }
        lasting
    }

    /// The host settled the job as failed without a workunit, and the tick has not collected it.
    fn settled_unsent(&self, job: &str) -> bool {
        let remote = self.inventory.jobs.get(job);
        remote.is_some_and(|r| r.stage.as_deref() == Some("reserved") && r.spool_failed)
    }

    /// The host settled an earlier reservation of the job, and its entry is still there. That
    /// result is not this journal's: the job waits until the archive removes the entry.
    fn settled_before(&self, journal: &Journal) -> bool {
        let id = &journal.job.id;
        let stamp = self
            .inventory
            .jobs
            .get(id)
            .and_then(|r| r.refused_stamp.as_deref());
        self.settled_unsent(id) && stamp.is_some_and(|s| journal.other_than(s))
    }

    /// The BOINC host failed the job's bundle before any of it was submitted.
    pub fn never_submitted(&self, journal: &Journal) -> bool {
        journal.stage == "reserved"
            && !journal.is_retry()
            && self.inventory.jobs.get(&journal.job.id).is_some_and(|r| {
                r.stage.as_deref() == Some("failed")
                    && r.spool_failed
                    && self.inventory.spooled(&journal.job.id)
            })
    }

    /// Refuses to go on while the server and the journals disagree.
    pub fn consistent(&self, journals: &Journals) -> anyhow::Result<()> {
        if let Some((job, _)) = self
            .inventory
            .jobs
            .iter()
            .find(|(_, r)| r.stage.as_deref() == Some("submitting"))
        {
            return stop(format!(
                "job {job} is being submitted, or its submit is uncertain"
            ));
        }
        for journal in journals.values().filter(|j| self.own(j)) {
            let id = &journal.job.id;
            if !self.settled(journal)
                && self.inventory.existing_jobs.contains(id)
                && self.inventory.stage(id) != Some("submitted")
                && !self.never_submitted(journal)
            {
                return stop(format!("BOINC has job {id} and its journals do not say so"));
            }
        }
        Ok(())
    }

    /// Whether the tick's last look found this journal of another plan to be a reservation that
    /// was given up, and it still looks like one.
    fn superseded(&self, journal: &Journal) -> bool {
        let noted = self.state.superseded_reservations.get(journal.page());
        journal.stage == "reserved"
            && !self.inventory.jobs.contains_key(&journal.job.id)
            && noted.is_some_and(|all| {
                all.iter().any(|s| {
                    s.job == journal.job.id && Some(s.plan.as_str()) == journal.plan.as_deref()
                })
            })
    }

    /// Whether the journal is of the allocation that the tick's state has for its page. A page
    /// that only the refill worker's hand-over names so far waits for the next tick. A reviewed
    /// retry may have any image.
    fn allocated(&self, journal: &Journal) -> bool {
        let claim = self.state.claims.get(journal.page());
        let batch = claim.and_then(|c| c.get("batch")).and_then(Value::as_str);
        let image = journal.job.engine.image.as_deref();
        batch.is_some()
            && batch == journal.job.message.batch.as_deref()
            && (journal.is_retry() || self.settings.controller.has_image(image))
    }

    /// The last of a page's first jobs, when each after the first is the deadline retry of the
    /// one before (deadline_retried in the tick). None when they are not one such chain.
    fn last_root<'j>(&self, roots: &[&'j Journal]) -> Option<&'j Journal> {
        if let [only] = roots {
            return Some(only);
        }
        let mut after: BTreeMap<&str, &Journal> = BTreeMap::new();
        for root in roots {
            let id = root.job.id.as_str();
            let Some(entry) = self.state.deadline_retries.get(id) else {
                continue;
            };
            let (queued_at, timeout) = (entry.queued_at.as_str(), entry.timeout_secs.as_i64());
            let named = queued_at.is_some() && timeout.is_some();
            let mut followers = roots.iter().copied().filter(|j| {
                named
                    && j.job.id != id
                    && j.job.message.queued_at.as_str() == queued_at
                    && j.job.engine.timeout_secs == timeout
            });
            let follower = followers.next();
            if entry.page.as_str() != Some(root.page())
                || root.stage != "failed"
                || followers.next().is_some()
            {
                return None;
            }
            after.extend(follower.map(|j| (id, j)));
        }
        let follows = |root: &Journal| after.values().any(|j| j.job.id == root.job.id);
        let mut starts = roots.iter().copied().filter(|root| !follows(root));
        let mut last = starts.next()?;
        if starts.next().is_some() {
            return None;
        }
        let mut seen = BTreeSet::from([last.job.id.as_str()]);
        while let Some(next) = after.get(last.job.id.as_str()) {
            if !seen.insert(next.job.id.as_str()) {
                return None;
            }
            last = next;
        }
        (seen.len() == roots.len()).then_some(last)
    }

    /// A page's current job among the plan's own journals of it: its first job, or the last
    /// reviewed retry of it (owned_records in the tick). None where the tick would stop or pass the
    /// page over.
    fn current<'j>(&self, history: &[&'j Journal]) -> Option<&'j Journal> {
        if !history.iter().all(|j| self.allocated(j)) {
            return None;
        }
        self.one_job(history)
    }

    /// Each page's one job among the plan's own journals of it, or None when they don't name one.
    fn named<'j>(&self, journals: &'j Journals) -> BTreeMap<&'j str, Option<&'j str>> {
        let mut histories: BTreeMap<&str, Vec<&Journal>> = BTreeMap::new();
        for journal in journals.values().filter(|j| self.own(j)) {
            histories.entry(journal.page()).or_default().push(journal);
        }
        histories
            .into_iter()
            .map(|(page, history)| (page, self.one_job(&history).map(|j| j.job.id.as_str())))
            .collect()
    }

    /// The job that a page's journals name (current_journal in the tick), whatever their
    /// allocation. None when they don't name one (#1698).
    fn one_job<'j>(&self, history: &[&'j Journal]) -> Option<&'j Journal> {
        let (mut retries, roots): (Vec<&Journal>, Vec<&Journal>) =
            history.iter().copied().partition(|j| j.is_retry());
        let mut current = self.last_root(&roots)?;
        while !retries.is_empty() {
            let of_current = |j: &&Journal| {
                j.retry.get("previous_job").and_then(Value::as_str) == Some(&current.job.id)
            };
            let (children, others): (Vec<&Journal>, Vec<&Journal>) =
                retries.into_iter().partition(of_current);
            let [child] = children[..] else {
                return None;
            };
            if !child.retries(current) {
                return None;
            }
            (current, retries) = (child, others);
        }
        Some(current)
    }

    /// The plan's jobs with a result on the BOINC host, and where it is there, in job id order.
    /// As the tick, this leaves a page alone that has another plan's journal too, and a job that
    /// is still being submitted. Where the tick would stop, because a journal is not of the
    /// page's allocation or its jobs are not one chain of retries, it leaves the page as well.
    ///
    /// Unlike the tick, it takes a page again that was kept because its host had no gold report,
    /// when `trust` lists the host now.
    pub fn to_collect(
        &self,
        journals: &Journals,
        trust: Option<&TrustList>,
    ) -> anyhow::Result<Vec<(String, String)>> {
        let others: BTreeSet<&str> = journals
            .values()
            .filter(|j| !self.own(j) && !self.superseded(j))
            .map(Journal::page)
            .collect();
        let mut pages: BTreeMap<&str, Vec<&Journal>> = BTreeMap::new();
        for journal in journals.values() {
            if self.own(journal) && !others.contains(journal.page()) {
                pages.entry(journal.page()).or_default().push(journal);
            }
        }
        let mut found = Vec::new();
        for journal in pages.values().filter_map(|history| self.current(history)) {
            let id = &journal.job.id;
            let kept = journal.kept() && !trust.is_some_and(|t| journal.trusted_now(t));
            if kept
                || self.finished(journal)
                || !self.inventory.spooled(id)
                || self.inventory.stage(id) == Some("submitting")
                || self.settled_before(journal)
            {
                continue;
            }
            let spool = self.inventory.jobs.get(id).and_then(|r| r.spool.as_ref());
            let spool = spool.and_then(Value::as_str).unwrap_or("");
            ensure!(result_path(spool), "invalid assimilator spool of job {id}");
            found.push((id.clone(), spool.to_owned()));
        }
        found.sort();
        Ok(found)
    }

    /// Whether BOINC has the job, or took it before.
    pub fn sent(&self, journals: &Journals, job: &str) -> bool {
        self.inventory.existing_jobs.contains(job)
            || self
                .inventory
                .stage(job)
                .is_some_and(|stage| stage != "reserved")
            || journals
                .get(job)
                .is_some_and(|j| !matches!(j.stage.as_str(), "prepared" | "reserved"))
    }

    /// `going_on`: this worker was refilling the plan at its last look.
    pub fn limits(&self, journals: &Journals, app: Option<&AppCounts>, going_on: bool) -> Limits {
        let s = self.settings;
        let i = self.inventory;
        let (hosts, count) = (i.hosts(), journals.len() as i64);
        let high = s.high(hosts);
        let capped = count >= s.journal_high
            || (count >= s.journal_low && truthy(&self.state.journal_soft_cap));

        let bundled = i.pending_jobs.len() as i64 - i.workunits();
        let in_flight = i.pending_workunits.max(i.workunits());
        let ocr = app.map_or(in_flight, |counts| {
            let seen = (counts.unsent + counts.in_progress).min(i64::MAX as u64) as i64;
            in_flight.min(i.workunits().max(seen))
        }) + bundled;
        let uncollected = journals
            .iter()
            .filter(|(id, j)| !self.settled(j) && !i.pending_jobs.contains(*id))
            .count() as i64;
        let all = in_flight + uncollected;
        let counted = match s.other_app_budget {
            Some(budget) => all - (i.others(&s.controller.app) - budget).max(0),
            None => all,
        };
        let global_cap = s.global_cap(high);
        let soft = global_cap - counted;
        let global_room = s.hard_cap.map_or(soft, |hard| soft.min(hard - all)) - s.gold_room();

        // Results that wait for the tick to collect them. Those of a page whose journals don't name
        // one job wait for an operator (#1698), so they don't hold the others back.
        let named = self.named(journals);
        let faulty = named.values().filter(|job| job.is_none()).count() > JOURNAL_FAULT_PAGES;
        let backlog = journals
            .iter()
            .filter(|(id, j)| self.own(j) && !self.settled(j) && i.spooled(id))
            .filter(|(_, j)| named.get(j.page()).is_some_and(Option::is_some))
            .count() as i64;
        let unsent = app.map(|counts| counts.unsent);
        let open = backlog <= s.refill_under
            || (s.refill_when_empty && unsent == Some(0))
            || s.refill_first_under
                .is_some_and(|under| unsent.is_some_and(|n| n < under.unsigned_abs()));
        let journal_room = if capped {
            0
        } else {
            (s.journal_high - count).max(0)
        };
        let pending = ocr + uncollected;
        let plan_room = high - pending;
        let refilling = high > 0
            && (pending <= s.low(high)
                || (pending < high && (going_on || truthy(&self.state.refilling))));
        let closed = if s.drain {
            Some("draining")
        } else if faulty {
            Some("journal_faults")
        } else if capped {
            Some("journal_soft_cap")
        } else if backlog > 0 && !open {
            Some("collection_backlog")
        } else if high == 0 {
            Some("no_active_hosts")
        } else if global_room <= 0 {
            Some("global_cap")
        } else if plan_room <= 0 {
            Some("high_mark")
        } else if !refilling {
            Some("above_low_mark")
        } else {
            None
        };
        Limits {
            hosts,
            high,
            global_cap,
            journals: count,
            plan_room,
            global_room,
            journal_room,
            closed,
            no_submit: s.drain || faulty || (backlog > 0 && !open) || high == 0,
            refilling,
        }
    }

    /// The plan's own first journal of each page. An error when the page's allocation is no
    /// longer this configuration's; None for a page with two.
    fn roots<'j>(
        &self,
        journals: &'j Journals,
        claims: &Claims,
    ) -> anyhow::Result<BTreeMap<&'j str, Option<&'j Journal>>> {
        let mut roots: BTreeMap<&str, Option<&Journal>> = BTreeMap::new();
        for journal in journals
            .values()
            .filter(|j| self.own(j) && !j.is_retry() && !self.settled(j))
        {
            let page = journal.page();
            let batch = claims.get(page).map(|c| c.batch.as_str());
            let image = journal.job.engine.image.as_deref();
            if !self.settings.controller.has_image(image)
                || batch.is_some_and(|b| journal.job.message.batch.as_deref() != Some(b))
            {
                return stop(format!(
                    "{page} has a journal of another image or batch: an operator has to migrate it"
                ));
            }
            roots
                .entry(page)
                .and_modify(|one| *one = None)
                .or_insert(Some(journal));
        }
        Ok(roots)
    }

    /// Claimed pages to export: none has a journal, but for one of this plan that an export left
    /// `prepared`.
    pub fn waiting(
        &self,
        journals: &Journals,
        claims: &Claims,
        now: f64,
    ) -> anyhow::Result<Waiting> {
        let roots = self.roots(journals, claims)?;
        let (mut mine, mut other) = (BTreeSet::new(), BTreeSet::new());
        for journal in journals.values() {
            let prepared = journal.stage == "prepared"
                && !journal.is_retry()
                && matches!(roots.get(journal.page()), Some(Some(root)) if root.job.id == journal.job.id);
            if prepared {
                mine.insert(journal.page());
            } else {
                other.insert(journal.page());
            }
        }
        let mut pages: Vec<(&String, f64)> = claims
            .pages
            .iter()
            .filter(|(page, claim)| {
                claim.usable(now)
                    && claim.message.is_some()
                    && !claims.archived.contains(*page)
                    && !other.contains(page.as_str())
            })
            .map(|(page, claim)| (page, claim.lease_until.unwrap_or(f64::INFINITY)))
            .collect();
        // Those whose lease ends first, so that no page waits behind newer ones until its lease ends.
        pages.sort_by(|a, b| a.1.total_cmp(&b.1));
        let (counted, new) = pages
            .into_iter()
            .map(|(page, _)| page.clone())
            .partition(|page| mine.contains(page.as_str()));
        Ok(Waiting { counted, new })
    }

    /// The plan's exported jobs that BOINC does not have, those its host refused last and the
    /// oldest refusal first. `among` names the pages to look at, or all of them.
    ///
    /// A page that another plan has a journal of is the tick's to settle, and so is one without a
    /// usable claim. A page whose own journals, settled ones too, don't name this one job waits for
    /// an operator (#1698).
    pub fn unsent<'j>(
        &self,
        journals: &'j Journals,
        claims: &Claims,
        now: f64,
        among: Option<&BTreeSet<String>>,
    ) -> anyhow::Result<Vec<&'j Journal>> {
        let others: BTreeSet<&str> = journals
            .values()
            .filter(|j| !self.own(j))
            .map(Journal::page)
            .collect();
        let named = self.named(journals);
        let mut jobs: Vec<&Journal> = self
            .roots(journals, claims)?
            .into_iter()
            .filter_map(|(page, root)| root.map(|journal| (page, journal)))
            .filter(|(page, journal)| {
                journal.stage == "reserved"
                    && among.is_none_or(|pages| pages.contains(*page))
                    && !self.sent(journals, &journal.job.id)
                    && !self.settled_unsent(&journal.job.id)
                    && !self.settled(journal)
                    && !others.contains(page)
                    && named.get(page) == Some(&Some(journal.job.id.as_str()))
                    && claims.get(page).is_some_and(|c| c.usable(now))
            })
            .map(|(_, journal)| journal)
            .collect();
        jobs.sort_by_key(|journal| self.refused_at(journal).unwrap_or(""));
        if self.settings.controller.column_cut
            && jobs
                .iter()
                .any(|j| j.job.engine.column_cut != Value::Bool(true))
        {
            return stop("a job of a column-cut plan was exported without the cut");
        }
        Ok(jobs)
    }

    /// The jobs as units, with the version that they are pinned to: by queue and page deadline, in
    /// their order. Those of an earlier worker go with its version.
    pub fn units(&self, jobs: &[&Journal]) -> anyhow::Result<Vec<Pinned>> {
        let mut pins: Vec<(Option<i64>, Vec<&Journal>)> = Vec::new();
        for job in jobs {
            let pin = self
                .settings
                .controller
                .pin(job.job.engine.image.as_deref());
            match pins.iter_mut().find(|(p, _)| *p == pin) {
                Some((_, of)) => of.push(job),
                None => pins.push((pin, vec![job])),
            }
        }
        pins.into_iter()
            .map(|(pin, jobs)| Ok((pin, self.units_of(pin, &jobs)?)))
            .collect()
    }

    fn units_of(&self, pin: Option<i64>, jobs: &[&Journal]) -> anyhow::Result<Vec<Vec<String>>> {
        let c = &self.settings.controller;
        let queue = |journal: &Journal| match journal.job.message.reason.as_deref() {
            Some("user") => "ocr-priority",
            _ => "ocr-bulk",
        };
        let mut units = Vec::new();
        for name in ["ocr-bulk", "ocr-priority"] {
            let mut deadlines: Vec<(Option<i64>, Vec<String>)> = Vec::new();
            for journal in jobs.iter().filter(|j| queue(j) == name) {
                let deadline = journal.job.engine.timeout_secs;
                let id = journal.job.id.clone();
                match deadlines.iter_mut().find(|(d, _)| *d == deadline) {
                    Some((_, ids)) => ids.push(id),
                    None => deadlines.push((deadline, vec![id])),
                }
            }
            for (_, ids) in deadlines {
                units.extend(
                    ids.chunks(self.settings.unit_pages(name))
                        .map(<[_]>::to_vec),
                );
            }
        }
        // A plan that sends bundles pins its pages alone too.
        if !units.is_empty() && c.sends_bundles() {
            let pin = pin.context("no bundle_app_version")?;
            self.inventory.pinned(pin)?;
        }
        if c.column_cut {
            let minimum = c
                .column_cut_app_version
                .context("no column_cut_app_version")?;
            self.inventory.column_cut(minimum)?;
        }
        Ok(units)
    }
}

/// Units in steps of at most `UNIT_STEP_IDS` jobs, none split. At most `STEP_IDS` of a step's
/// units are pages alone: a step left with only those goes as `JOB_IDS`, which takes no more.
pub fn steps(units: &[Vec<String>]) -> Vec<Vec<&[String]>> {
    let mut steps: Vec<Vec<&[String]>> = Vec::new();
    let (mut ids, mut alone) = (0, 0);
    for unit in units {
        let single = usize::from(unit.len() == 1);
        if steps.is_empty() || ids + unit.len() > UNIT_STEP_IDS || alone + single > STEP_IDS {
            steps.push(Vec::new());
            (ids, alone) = (0, 0);
        }
        ids += unit.len();
        alone += single;
        steps.last_mut().expect("just pushed").push(unit);
    }
    steps
}

/// A page ready to export: its scan is where the export reads it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ready {
    pub page: String,
    pub batch: String,
    /// Under the scans root.
    pub scan: String,
    /// Its journal is there already, so it takes no more room.
    pub counted: bool,
}

/// The export steps' variables: pages in the order of their batches, so many batches a step. A
/// page that an export left `prepared` is exported as the job it was: with its own worker.
pub fn exports(
    settings: &Settings,
    journals: &Journals,
    pages: &[Ready],
) -> Vec<Vec<(&'static str, String)>> {
    let c = &settings.controller;
    let left: BTreeMap<&str, &str> = journals
        .values()
        .filter(|j| j.stage == "prepared" && !j.is_retry() && j.plan.as_deref() == Some(&c.plan))
        .filter_map(|j| Some((j.page(), j.job.engine.image.as_deref()?)))
        .collect();
    let mut images: BTreeMap<&str, Vec<&Ready>> = BTreeMap::new();
    for page in pages {
        let image = left.get(page.page.as_str()).copied().unwrap_or(&c.image);
        images.entry(image).or_default().push(page);
    }
    // The journals of the pages at hand, read out once for all the images.
    let mut known: BTreeMap<&str, Vec<&str>> = pages
        .iter()
        .map(|p| (p.page.as_str(), Vec::new()))
        .collect();
    for (id, journal) in journals {
        if let Some(ids) = known.get_mut(journal.page()) {
            ids.push(id);
        }
    }
    images
        .into_iter()
        .flat_map(|(image, pages)| exports_with(image, settings, &known, &pages))
        .collect()
}

fn exports_with(
    image: &str,
    settings: &Settings,
    known: &BTreeMap<&str, Vec<&str>>,
    pages: &[&Ready],
) -> Vec<Vec<(&'static str, String)>> {
    let c = &settings.controller;
    let mut batches: BTreeMap<&str, Vec<&Ready>> = BTreeMap::new();
    for page in pages {
        batches.entry(&page.batch).or_default().push(page);
    }
    let batches: Vec<Vec<&Ready>> = batches.into_values().collect();
    let most = if settings.export_together {
        EXPORT_TOGETHER_BATCHES
    } else {
        EXPORT_BATCHES
    };
    // What a page adds to the lists, with a comma an item.
    let chars = |p: &Ready| -> usize {
        let jobs = known.get(p.page.as_str()).into_iter().flatten();
        p.page.len()
            + p.scan.len()
            + p.batch.len()
            + 3
            + jobs.map(|id| id.len() + p.page.len() + 2).sum::<usize>()
    };
    // Each batch with its size; one too large for an export goes in parts.
    let mut parts: Vec<(usize, Vec<&Ready>)> = Vec::new();
    for batch in batches {
        parts.push((0, Vec::new()));
        for page in batch {
            let more = chars(page);
            let (used, part) = parts.last().expect("just pushed");
            if !part.is_empty() && used + more > EXPORT_LIST_CHARS {
                parts.push((0, Vec::new()));
            }
            let (used, part) = parts.last_mut().expect("just pushed");
            *used += more;
            part.push(page);
        }
    }
    let mut groups: Vec<Vec<Vec<&Ready>>> = Vec::new();
    let mut used = 0;
    for (more, batch) in parts {
        match groups.last_mut() {
            Some(group) if group.len() < most && used + more <= EXPORT_LIST_CHARS => {
                used += more;
                group.push(batch);
            }
            _ => {
                used = more;
                groups.push(vec![batch]);
            }
        }
    }
    groups
        .iter()
        .map(|group| {
            let pages: Vec<&Ready> = group.iter().flatten().copied().collect();
            let join = |of: &dyn Fn(&Ready) -> String| {
                pages.iter().map(|p| of(p)).collect::<Vec<_>>().join(",")
            };
            let jobs: Vec<(&str, &str)> = pages
                .iter()
                .flat_map(|p| {
                    known
                        .get(p.page.as_str())
                        .into_iter()
                        .flatten()
                        .map(|id| (*id, p.page.as_str()))
                })
                .collect();
            let ids: Vec<&str> = jobs.iter().map(|(id, _)| *id).collect();
            let mut vars = vec![
                ("HANDOFF_PAGES", join(&|p| p.page.clone())),
                ("HANDOFF_PLAN", c.plan.clone()),
                ("HANDOFF_MANIFEST", c.manifest.clone()),
                ("ENGINE_IMAGE", image.to_owned()),
                ("HANDOFF_SCANS", join(&|p| p.scan.clone())),
                ("HANDOFF_JOBS", ids.join(",")),
            ];
            if group.len() > 1 {
                vars.push(("HANDOFF_BATCHES", join(&|p| p.batch.clone())));
                if settings.export_together {
                    vars.push(("EXPORT_TOGETHER", "1".into()));
                }
                if !jobs.is_empty() {
                    let of: Vec<&str> = jobs.iter().map(|(_, page)| *page).collect();
                    vars.push(("HANDOFF_JOB_PAGES", of.join(",")));
                }
            } else {
                vars.push(("HANDOFF_BATCH", pages[0].batch.clone()));
            }
            vars.push(("HANDOFF_CLAIMS", "1".into()));
            if !c.scan_in_place.is_empty() {
                vars.push(("HANDOFF_SCANS_IN_PLACE", "1".into()));
            }
            if let Some(secs) = c.page_deadline_secs {
                vars.push(("HANDOFF_TIMEOUT_SECS", secs.to_string()));
            }
            if c.column_cut {
                vars.push(("HANDOFF_COLUMN_CUT", "1".into()));
            }
            vars
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::tests::{config, main_config, main_settings, settings};
    use serde_json::json;

    fn id(n: u32) -> String {
        format!("{n:064x}")
    }

    fn page(n: u32) -> String {
        format!("sn1/1900-01-01/ed-1/seq-{n}")
    }

    fn inventory(more: Value) -> Inventory {
        let mut all = json!({"schema_version": 1, "nonce": "n", "created_at": 1000.0,
            "pending_workunits": 0, "active_hosts": 5, "pending_jobs": [], "existing_jobs": [],
            "jobs": {}});
        all.as_object_mut()
            .unwrap()
            .extend(more.as_object().unwrap().clone());
        Inventory::parse(&all.to_string(), 1010.0).unwrap()
    }

    fn journal(n: u32, plan: &str, stage: &str, more: Value) -> (String, Journal) {
        let mut all = json!({"plan": plan, "stage": stage, "job": {"id": id(n),
            "message": {"page": page(n), "batch": "dlc_a", "reason": "bulk"},
            "engine": {"image": config()["image"], "timeout_secs": 60}}});
        all.as_object_mut()
            .unwrap()
            .extend(more.as_object().unwrap().clone());
        (id(n), serde_json::from_value(all).unwrap())
    }

    fn item(n: u32, message: u32) -> Value {
        json!({"page": page(n), "doc_id": page(n).replace('/', "_"), "batch": "dlc_a",
            "scan": format!("keep/dlc_a/sn1/1900-01-01/1/{n}"), "message_sha256": id(message)})
    }

    #[test]
    fn a_stale_or_odd_inventory_is_refused() {
        let text = json!({"schema_version": 1, "nonce": "n", "created_at": 1000.0,
            "pending_workunits": 0, "active_hosts": 5, "pending_jobs": ["a"], "existing_jobs": ["a"],
            "jobs": {}})
        .to_string();
        assert!(Inventory::parse(&text, 1000.0).is_ok());
        for (now, from, to) in [
            (5000.0, "", ""),
            (900.0, "", ""),
            (1000.0, "\"existing_jobs\":[\"a\"]", "\"existing_jobs\":[]"),
            (
                1000.0,
                "\"pending_workunits\":0",
                "\"pending_workunits\":-1",
            ),
            (1000.0, "\"schema_version\":1", "\"schema_version\":2"),
            (1000.0, "\"jobs\":{}", "\"other\":{}"),
        ] {
            assert!(Inventory::parse(&text.replace(from, to), now).is_err());
        }
    }

    #[test]
    fn the_rooms_count_what_the_tick_counts() {
        let s = settings(&config(), "--other-app-budget 10").unwrap();
        // Three pages in one unit, 40 units of another app, one result to collect.
        let i = inventory(json!({"pending_workunits": 41, "pending_ocr_workunits": 1,
            "pending_jobs": [id(1), id(2), id(3)], "existing_jobs": [id(1), id(2), id(3), id(4)],
            "pending_workunits_by_app": {"usnm_ocr": 1, "other": 40},
            "jobs": {id(4): {"stage": "submitted", "spool": "x"}}}));
        let state = State::default();
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let journals: Journals = [
            journal(1, "plan-1", "submitted", json!({})),
            journal(4, "plan-1", "submitted", json!({})),
            journal(5, "plan-2", "reserved", json!({})),
            journal(6, "plan-2", "published", json!({})),
            journal(7, "plan-1", "collected", json!({"held": "scope"})),
        ]
        .into();
        let counts = AppCounts {
            unsent: 0,
            in_progress: 1,
        };
        let limits = view.limits(&journals, Some(&counts), false);
        // 41 workunits in flight, one of them with 3 pages. The journals of 4 and 5 are not collected.
        assert_eq!(limits.plan_room, 500 - (1 + 2) - 2);
        // The feeder's slots are fewer than the 5000 without the other app's budget.
        assert_eq!(limits.global_room, 4096 - 43);
        assert_eq!(limits.journal_room, 9000 - 5);
        assert_eq!(limits.closed, Some("collection_backlog"));
        // An empty queue, or a short one, goes before the backlog.
        for more in [
            "--backlog-refill-when-empty",
            "--refill-first-under 5",
            "--backlog-refill-under 1",
        ] {
            let s = settings(&config(), more).unwrap();
            let view = View {
                settings: &s,
                ..view
            };
            assert_eq!(
                view.limits(&journals, Some(&counts), false).closed,
                None,
                "{more}"
            );
        }
        for (more, why) in [
            ("--drain --backlog-refill-under 1", "draining"),
            (
                "--journal-high-mark 5 --journal-low-mark 1",
                "journal_soft_cap",
            ),
            ("--max-global-pending 43", "global_cap"),
            ("--high-watermark 5", "high_mark"),
            ("--high-watermark 9", "above_low_mark"),
        ] {
            let s = settings(&config(), &format!("{more} --backlog-refill-under 1")).unwrap();
            let view = View {
                settings: &s,
                ..view
            };
            assert_eq!(
                view.limits(&journals, Some(&counts), false).closed,
                Some(why)
            );
        }
        let none = inventory(json!({"active_hosts": 9, "cohort_active_hosts": 0}));
        let view = View {
            inventory: &none,
            ..view
        };
        assert_eq!(
            view.limits(&Journals::new(), None, true).closed,
            Some("no_active_hosts")
        );
    }

    /// The tick passes over a page whose journals name no one job, so its results wait for an
    /// operator (#1698) and are no backlog.
    #[test]
    fn a_result_of_a_page_with_faulty_journals_is_no_backlog() {
        let s = settings(&config(), "").unwrap();
        let i = inventory(json!({"pending_workunits": 0, "existing_jobs": [id(1)],
            "jobs": {id(1): {"stage": "submitted", "spool": "x"}}}));
        let state = State::default();
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let mut journals: Journals = [journal(1, "plan-1", "submitted", json!({}))].into();
        let closed = |journals: &Journals| view.limits(journals, None, false).closed;
        assert_eq!(closed(&journals), Some("collection_backlog"));
        let (_, mut twin) = journal(1, "plan-1", "reserved", json!({}));
        twin.job.id = id(2);
        journals.insert(id(2), twin);
        assert_eq!(closed(&journals), None);
    }

    /// The tick refuses the plan past 20 such pages, so the worker makes and submits nothing.
    #[test]
    fn a_plan_with_too_many_faulty_pages_is_neither_refilled_nor_submitted() {
        let s = settings(&config(), "").unwrap();
        let i = inventory(json!({"pending_workunits": 0}));
        let state = State::default();
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let mut journals = Journals::new();
        for (pages, closed) in [(20, None), (21, Some("journal_faults"))] {
            for n in 1..=pages {
                for of in [n, n + 100] {
                    let (_, mut twin) = journal(n, "plan-1", "published", json!({}));
                    twin.job.id = id(of);
                    journals.insert(id(of), twin);
                }
            }
            let limits = view.limits(&journals, None, false);
            assert_eq!(limits.closed, closed, "{pages}");
            assert_eq!(limits.no_submit, closed.is_some(), "{pages}");
        }
        // Another plan's faulty pages are its own.
        for journal in journals.values_mut() {
            journal.plan = Some("plan-2".into());
        }
        assert_eq!(view.limits(&journals, None, false).closed, None);
    }

    /// Main's own marks and caps, with gold units in flight and without.
    #[test]
    fn a_plan_with_gold_onboarding_is_refilled() {
        let s = main_settings(&main_config()).unwrap();
        let state = State::default();
        let limits = |inventory: Value| {
            let inventory = self::inventory(inventory);
            let view = View {
                settings: &s,
                inventory: &inventory,
                state: &state,
            };
            view.limits(&Journals::new(), None, false)
        };
        // Other apps' work takes room up to their budget only.
        for (gold, room) in [(0, 23_990), (2500, 21_490), (2600, 21_490)] {
            let limits = limits(
                json!({"pending_workunits": gold, "pending_ocr_workunits": 0,
                "pending_workunits_by_app": {"usnm_gold": gold}}),
            );
            assert_eq!((limits.closed, limits.refilling), (None, true), "{gold}");
            assert_eq!(limits.global_room, room, "{gold}");
            assert_eq!(limits.journal_room, 135_000);
        }
        // The worker stops while the cap still has room for the next gold run.
        for (own, closed) in [(23_989, None), (23_990, Some("global_cap"))] {
            let jobs: Vec<String> = (0..own).map(id).collect();
            let limits = limits(
                json!({"pending_workunits": own, "pending_ocr_workunits": own,
                "pending_jobs": jobs, "existing_jobs": jobs,
                "pending_workunits_by_app": {"usnm_ocr": own}}),
            );
            assert_eq!(limits.closed, closed);
        }

        let ready = |n: u32| Ready {
            page: page(n),
            batch: "dlc_a".into(),
            scan: format!("keep/{n}.jp2"),
            counted: false,
        };
        let pages: Vec<Ready> = (1..=64).map(ready).collect();
        let steps = exports(&s, &Journals::new(), &pages);
        assert_eq!(steps.len(), 1);
        assert!(steps[0].contains(&("HANDOFF_PLAN", "plan-main".into())));
    }

    #[test]
    fn the_journal_cap_lifts_below_its_low_mark() {
        let s = settings(&config(), "--journal-high-mark 3 --journal-low-mark 2").unwrap();
        let i = inventory(json!({}));
        let capped = State::parse(r#"{"journal_soft_cap": true}"#).unwrap();
        let free = State::default();
        let two: Journals = [1, 2]
            .map(|n| journal(n, "x", "published", json!({})))
            .into();
        let one: Journals = [journal(1, "x", "published", json!({}))].into();
        for (state, journals, closed) in [
            (&capped, &two, true),
            (&free, &two, false),
            (&capped, &one, false),
        ] {
            let view = View {
                settings: &s,
                inventory: &i,
                state,
            };
            assert_eq!(view.limits(journals, None, false).closed.is_some(), closed);
        }
    }

    #[test]
    fn a_refill_begins_at_the_low_mark_and_ends_at_the_high_mark() {
        let i = inventory(json!({}));
        let was = State::parse(r#"{"refilling": true}"#).unwrap();
        let not = State::default();
        for (flags, state, going_on, pending, refilling) in [
            ("--high-watermark 4", &not, false, 2, true),
            ("--high-watermark 4", &not, false, 3, false),
            ("--high-watermark 4", &not, true, 3, true),
            ("--high-watermark 4", &was, false, 3, true),
            ("--high-watermark 4", &was, true, 4, false),
            (
                "--high-watermark 4 --low-watermark 0",
                &not,
                false,
                1,
                false,
            ),
            ("--high-watermark 4 --low-watermark 0", &not, false, 0, true),
        ] {
            let s = settings(&config(), flags).unwrap();
            let view = View {
                settings: &s,
                inventory: &i,
                state,
            };
            let journals: Journals = (1..=pending)
                .map(|n| journal(n, "plan-1", "reserved", json!({})))
                .collect();
            let limits = view.limits(&journals, None, going_on);
            assert_eq!(limits.refilling, refilling, "{flags} {going_on} {pending}");
            assert_eq!(limits.closed.is_none(), refilling);
            assert!(!limits.no_submit);
        }
    }

    #[test]
    fn a_refused_job_goes_after_the_others() {
        let s = settings(&config(), "").unwrap();
        let state = State::default();
        let refused = |at: &str| json!({"stage": "reserved", "refused_at": at});
        let i = inventory(json!({"jobs": {
            id(1): refused("2026-12-25T02:00:00Z"), id(2): refused("2026-12-25T01:00:00Z")}}));
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let journals: Journals = (1..=3)
            .map(|n| journal(n, "plan-1", "reserved", json!({})))
            .collect();
        let mut claims = Claims::default();
        for n in 1..=3 {
            claims.apply(&Entry::claimed(item(n, n)).unwrap()).unwrap();
        }
        let jobs = view.unsent(&journals, &claims, 0.0, None).unwrap();
        let ids: Vec<_> = jobs.iter().map(|j| j.job.id.clone()).collect();
        assert_eq!(ids, [id(3), id(2), id(1)]);
        assert!(!view.refused(jobs[0]) && view.refused(jobs[1]));
        // An older image does not say which refusals last.
        assert_eq!(view.lasting(&journals), Lasting::default());
    }

    #[test]
    fn a_job_refused_for_good_is_told_from_the_others() {
        let s = settings(&config(), "").unwrap();
        let claims: serde_json::Map<String, Value> = (1..=3)
            .map(|n| (page(n), json!({"batch": "dlc_a", "scan_base": "keep/x"})))
            .collect();
        let state = json!({"plan": "plan-1", "claims": claims}).to_string();
        let state = State::parse(&state).unwrap();
        let lasting = |more: Value| {
            let mut remote = json!({"stage": "reserved", "refused_at": "2026-12-25T01:00:00Z",
                "refused_lasting": true, "refused_reason": "worker 9 is unknown",
                "refused_stamp": "s1"});
            let more = more.as_object().unwrap().clone();
            remote.as_object_mut().unwrap().extend(more);
            remote
        };
        let i = inventory(json!({"jobs": {
            id(1): lasting(json!({})),
            id(2): lasting(json!({"spool": "/project/x/results/0", "spool_failed": true})),
            id(3): lasting(json!({"refused_lasting": false}))}}));
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let mut journals: Journals = (1..=3)
            .map(|n| journal(n, "plan-1", "reserved", json!({})))
            .collect();
        let lasting = view.lasting(&journals);
        let jobs: Vec<_> = lasting.found.iter().map(|r| r.job.clone()).collect();
        let of = |n| (id(n), "s1".to_owned());
        assert_eq!((jobs, &lasting.settled), (vec![id(1), id(2)], &vec![of(2)]));
        assert_eq!(lasting.found[0].reason, "worker 9 is unknown");
        assert_eq!(lasting.found[0].stamp, "s1");
        // The host has settled job 2 as failed: the tick collects it, and it is not sent again.
        let mut claims = Claims::default();
        for n in 1..=3 {
            claims.apply(&Entry::claimed(item(n, n)).unwrap()).unwrap();
        }
        let jobs = view.unsent(&journals, &claims, 0.0, None).unwrap();
        assert!(jobs.len() == 2 && jobs.iter().all(|j| j.job.id != id(2)));
        // The journal is of a later reservation of job 2 than the one that the host settled: that
        // refusal is not its own, and it is neither collected nor sent while the entry is there.
        for (stamp, own) in [("s1", true), ("s2", false)] {
            journals.insert(
                id(2),
                journal(2, "plan-1", "reserved", json!({"stamp": stamp})).1,
            );
            let found = view.lasting(&journals).found;
            assert_eq!(found.iter().any(|r| r.job == id(2)), own);
            let spools = view.to_collect(&journals, None).unwrap();
            assert_eq!(spools.iter().any(|(job, _)| *job == id(2)), own);
            let jobs = view.unsent(&journals, &claims, 0.0, None).unwrap();
            assert!(jobs.iter().all(|j| j.job.id != id(2)));
        }
        // Another plan's jobs are not this worker's. One without a journal may be: its journal was
        // archived, and the host still reports it, so its row in the ledger stays.
        journals = [journal(1, "plan-2", "reserved", json!({}))].into();
        let left = Lasting {
            found: vec![],
            ..lasting
        };
        assert_eq!(left.reported, [of(1), of(2)]);
        assert_eq!(view.lasting(&journals), left);
    }

    #[test]
    fn a_claim_that_ends_within_the_hour_is_the_ticks() {
        let now = 1_798_160_400.0; // 2026-12-25T01:00:00Z
        for (until, usable) in [
            (json!("2026-12-25T01:59:00Z"), false),
            (json!("2026-12-25T02:01:00.5+00:00"), true),
            (json!("2026-12-25T02:59:00+01:00"), false),
            (Value::Null, true),
        ] {
            let mut claims = Claims::default();
            let mut item = item(1, 1);
            item["lease_until"] = until.clone();
            claims.apply(&Entry::claimed(item).unwrap()).unwrap();
            let claim = claims.get(&page(1)).unwrap();
            assert_eq!(claim.usable(now), usable, "{until}");
            assert!(claim.usable(now - 7200.0));
        }
    }

    /// The tick lost the lease, and the worker claimed the message again.
    #[test]
    fn a_new_claim_of_the_same_message_brings_the_page_back() {
        for (more, usable) in [("lease_lost", true), ("release", false)] {
            let state = json!({"claims": {page(1): {"batch": "dlc_a", "scan_base": "keep/1",
                "message": id(1), "lease_until": 1000, more: true}}});
            let state = State::parse(&state.to_string()).unwrap();
            let mut claims = Claims::new(&state, BTreeSet::new());
            assert!(!claims.get(&page(1)).unwrap().usable(5000.0));
            let mut item = item(1, 1);
            item["lease_until"] = json!("2026-12-25T01:59:00Z");
            claims.apply(&Entry::claimed(item).unwrap()).unwrap();
            let claim = claims.get(&page(1)).unwrap();
            assert_eq!(claim.usable(5000.0), usable, "{more}");
        }
    }

    #[test]
    fn a_job_that_a_sibling_archived_is_settled() {
        let s = settings(&config(), "").unwrap();
        let i = inventory(json!({"existing_jobs": [id(1)]}));
        let journals: Journals = [journal(1, "plan-1", "reserved", json!({}))].into();
        let mut claims = Claims::default();
        claims.apply(&Entry::claimed(item(1, 5)).unwrap()).unwrap();
        for (job, message, settled) in [(1, 5, true), (2, 5, false), (1, 6, false)] {
            let held = json!({"job": id(job), "message": id(message)});
            let sibling = json!({"archived_held": {page(1): held}});
            let sibling = State::parse(&sibling.to_string()).unwrap();
            let mut own = State::parse(r#"{"plan": "plan-1"}"#).unwrap();
            own.mark_elsewhere(&[sibling], &journals, &claims);
            let view = View {
                settings: &s,
                inventory: &i,
                state: &own,
            };
            assert_eq!(view.consistent(&journals).is_ok(), settled);
        }
    }

    /// Every plan counts against the same caps, and the tick notes every plan's archived runs.
    #[test]
    fn an_archived_run_of_any_plan_takes_no_room() {
        let s = settings(&config(), "").unwrap();
        let i = inventory(json!({"existing_jobs": [id(1), id(2)]}));
        let journals: Journals = [
            journal(1, "plan-1", "reserved", json!({})),
            journal(2, "plan-2", "reserved", json!({})),
        ]
        .into();
        for (archived, room) in [
            (json!({}), 0),
            (json!({id(2): "batch"}), 1),
            (json!({id(1): "batch", id(2): "batch"}), 2),
        ] {
            let state = json!({"plan": "plan-1", "archived_runs": archived});
            let state = State::parse(&state.to_string()).unwrap();
            let view = View {
                settings: &s,
                inventory: &i,
                state: &state,
            };
            let none = view.limits(&Journals::default(), None, false).global_room;
            let found = view.limits(&journals, None, false).global_room;
            assert_eq!(none - found, 2 - room);
        }
    }

    #[test]
    fn the_tick_must_have_read_this_handover_file() {
        let merged = |text: &str| State::parse(text).unwrap().merged(Path::new("/a/b.json"));
        let read = r#"{"refill_worker_file": "/a/b.json", "refill_worker_seq": 4}"#;
        assert_eq!(merged(read).unwrap(), 4);
        assert!(merged(&read.replace("/a/", "/c/")).is_err());
        assert!(merged(r#"{"refill_worker_seq": 4}"#).is_err());
    }

    #[test]
    fn a_finished_page_of_the_plan_is_collected_once() {
        let s = settings(&config(), "").unwrap();
        let spool = "/project/usnmocr/results/batch1";
        let done = json!({"stage": "submitted", "spool": spool});
        let i = inventory(json!({"jobs": {
            id(1): done, id(2): done, id(3): done, id(4): done, id(5): done, id(6): done,
            id(7): {"stage": "submitting", "spool": spool}, id(8): {"stage": "submitted", "spool": null},
            id(9): {"stage": "failed", "spool": spool}, id(11): done}}));
        let mut journals: Journals = [
            journal(1, "plan-1", "reserved", json!({})),
            journal(2, "plan-1", "published", json!({})),
            journal(3, "plan-1", "failed", json!({})),
            journal(4, "plan-1", "reserved", json!({"held": {"scope": "x"}})),
            journal(5, "plan-2", "reserved", json!({})),
            journal(6, "plan-1", "reserved", json!({})),
            journal(7, "plan-1", "reserved", json!({})),
            journal(8, "plan-1", "reserved", json!({})),
            journal(9, "plan-1", "submitted", json!({})),
            journal(11, "plan-1", "reserved", json!({})),
        ]
        .into();
        // Another plan has a journal of page 6 too.
        let (other, mut twin) = journal(10, "plan-2", "published", json!({}));
        twin.job.message.page = Some(page(6));
        journals.insert(other, twin);
        let claims: serde_json::Map<String, Value> = (1..=11)
            .map(|n| (page(n), json!({"batch": "dlc_a", "scan_base": "keep/x"})))
            .collect();
        let state = json!({"plan": "plan-1", "claims": claims, "archived_runs": {id(11): "batch"}});
        let state = State::parse(&state.to_string()).unwrap();
        let found = |inventory: &Inventory| {
            let view = View {
                settings: &s,
                inventory,
                state: &state,
            };
            view.to_collect(&journals, None)
        };
        let expected = [1, 9].map(|n| (id(n), spool.to_owned()));
        assert_eq!(found(&i).unwrap(), expected);
        for odd in [
            "/a/../results/b",
            "/results/b",
            "a/results/b",
            "/a/results/",
            "/a b/results/c",
            "/a/b",
        ] {
            let i = inventory(json!({"jobs": {id(1): {"stage": "submitted", "spool": odd}}}));
            assert!(found(&i).is_err(), "{odd}");
        }
    }

    #[test]
    fn a_page_is_collected_as_the_tick_allocated_it() {
        let s = settings(&config(), "").unwrap();
        let spool = "/project/usnmocr/results/batch1";
        let done = json!({"stage": "submitted", "spool": spool});
        let claim = json!({"batch": "dlc_a", "scan_base": "keep/x"});
        let found = |journals: &Journals, more: Value, jobs: Value| {
            let mut state = json!({"plan": "plan-1", "claims": {page(1): claim}});
            let more = more.as_object().unwrap().clone();
            state.as_object_mut().unwrap().extend(more);
            let view = View {
                settings: &s,
                inventory: &inventory(json!({"jobs": jobs})),
                state: &State::parse(&state.to_string()).unwrap(),
            };
            let found = view.to_collect(journals, None).unwrap();
            found.into_iter().map(|(id, _)| id).collect::<Vec<_>>()
        };
        let of_page_1 = |n: u32, plan: &str, stage: &str, more: Value| {
            let (id, mut journal) = journal(n, plan, stage, more);
            journal.job.message.page = Some(page(1));
            (id, journal)
        };
        let own = journal(1, "plan-1", "reserved", json!({}));
        let jobs = json!({id(1): done, id(2): done});
        let alone: Journals = [own.clone()].into();
        assert_eq!(found(&alone, json!({}), jobs.clone()), [id(1)]);
        // Not in the state yet, or of another batch or image.
        assert!(found(&alone, json!({"claims": {}}), jobs.clone()).is_empty());
        let other = json!({"claims": {page(1): {"batch": "dlc_b", "scan_base": "keep/x"}}});
        assert!(found(&alone, other, jobs.clone()).is_empty());
        let mut odd = own.clone();
        odd.1.job.engine.image = Some("sha256:other".into());
        assert!(found(&[odd].into(), json!({}), jobs.clone()).is_empty());
        // Two first jobs of one page are for an operator, also when the older one failed.
        let second = of_page_1(2, "plan-1", "reserved", json!({}));
        let mut failed = own.clone();
        failed.1.stage = "failed".into();
        for first in [&own, &failed] {
            let two = [first.clone(), second.clone()].into();
            assert!(found(&two, json!({}), jobs.clone()).is_empty());
        }
        // Another plan's reservation that the tick passes over, while it is still only that.
        let both: Journals = [own.clone(), of_page_1(3, "plan-2", "reserved", json!({}))].into();
        let noted = |plan: &str, n: u32| json!({"superseded_reservations": {page(1): [{"plan": plan, "job": id(n)}]}});
        assert_eq!(found(&both, noted("plan-2", 3), jobs.clone()), [id(1)]);
        for more in [json!({}), noted("plan-3", 3), noted("plan-2", 4)] {
            assert!(found(&both, more, jobs.clone()).is_empty());
        }
        let sent = json!({id(1): done, id(3): {"stage": "submitted"}});
        assert!(found(&both, noted("plan-2", 3), sent).is_empty());
        let mut published = both.clone();
        published.get_mut(&id(3)).unwrap().stage = "published".into();
        assert!(found(&published, noted("plan-2", 3), jobs).is_empty());
    }

    #[test]
    fn a_reservation_claimed_again_is_not_passed_over() {
        let (held, other) = ("a".repeat(64), "b".repeat(64));
        let left = |sibling: Value, more: &[Entry]| {
            let mut own = State::parse(
                &json!({"plan": "plan-1", "claims": {page(1): {"message": held}},
                    "superseded_reservations": {page(1): [{"plan": "plan-2", "job": id(3)}]}})
                .to_string(),
            )
            .unwrap();
            let sibling = State::parse(&sibling.to_string()).unwrap();
            own.forget_reclaimed(&[sibling], |_| Ok(more.to_vec()))
                .unwrap();
            own.superseded_reservations[&page(1)].len()
        };
        let state = |claim: Value| json!({"plan": "plan-2", "claims": {page(1): claim}});
        assert_eq!(left(json!({"plan": "plan-2"}), &[]), 1);
        assert_eq!(left(state(json!({"message": other})), &[]), 1);
        for gone in [json!({"lease_lost": "x"}), json!({"release": true})] {
            let mut claim = gone;
            claim["message"] = json!(held);
            assert_eq!(left(state(claim), &[]), 1);
        }
        assert_eq!(left(state(json!({"message": held})), &[]), 0);
        // Nothing is known of a plan whose state was not read.
        assert_eq!(left(json!({"plan": "plan-3"}), &[]), 0);
        // Its refill worker has it, and its tick has not run since.
        let entry = |message: &String, item: Option<Value>| Entry {
            page: page(1),
            message: Some(message.clone()),
            item,
            scan: None,
            release: false,
            source_truncated: None,
            pushed_to: None,
        };
        let lost = state(json!({"message": held, "lease_lost": "x"}));
        assert_eq!(left(lost.clone(), &[entry(&held, Some(json!({})))]), 0);
        assert_eq!(left(lost.clone(), &[entry(&other, Some(json!({})))]), 1);
        assert_eq!(left(lost, &[entry(&held, None)]), 1);
    }

    #[test]
    fn only_a_chain_of_retries_is_collected() {
        let s = settings(&config(), "").unwrap();
        let spool = "/project/usnmocr/results/batch1";
        let jobs: serde_json::Map<String, Value> = (1..=4)
            .map(|n| (id(n), json!({"stage": "submitted", "spool": spool})))
            .collect();
        let i = inventory(json!({ "jobs": jobs }));
        let found = |journals: &[&Journal], deadline_retries: Value| {
            let state = json!({"plan": "plan-1", "deadline_retries": deadline_retries,
                "claims": {page(1): {"batch": "dlc_a", "scan_base": "keep/x"}}});
            let view = View {
                settings: &s,
                inventory: &i,
                state: &State::parse(&state.to_string()).unwrap(),
            };
            let all = journals.iter().map(|j| (j.job.id.clone(), (*j).clone()));
            let found = view.to_collect(&all.collect(), None).unwrap();
            found.into_iter().map(|(id, _)| id).collect::<Vec<_>>()
        };
        let of_page_1 = |n: u32, stage: &str, queued_at: &str, more: Value| {
            let mut journal = journal(n, "plan-1", stage, more).1;
            journal.job.message.page = Some(page(1));
            journal.job.message.queued_at = queued_at.into();
            journal
        };
        let none = json!({});

        // Reviewed retries.
        let retry = |n: u32, stage: &str, of: u32, attempt: i64| {
            let retry = json!({"retry": {"previous_job": id(of), "app_version_num": 7,
                "previous_attempt": attempt - 1}});
            let mut journal = of_page_1(n, stage, "a", retry);
            journal.job.v = 2.into();
            journal.job.retry_of = id(of).into();
            journal.job.attempt = attempt.into();
            journal.job.engine.image = Some(format!("sha256:{}", id(9)));
            journal
        };
        let failed = of_page_1(1, "failed", "a", json!({}));
        let (once, twice) = (retry(2, "failed", 1, 1), retry(3, "reserved", 2, 2));
        let first = retry(2, "reserved", 1, 1);
        assert_eq!(found(&[&failed, &first], none.clone()), [id(2)]);
        assert_eq!(found(&[&failed, &once, &twice], none.clone()), [id(3)]);
        // Branching, of a job that is not there, or of one that did not fail.
        let branch = retry(4, "reserved", 1, 1);
        assert!(found(&[&failed, &once, &twice, &branch], none.clone()).is_empty());
        assert!(found(&[&failed, &twice], none.clone()).is_empty());
        assert!(found(&[&twice], none.clone()).is_empty());
        let going = of_page_1(1, "submitted", "a", json!({}));
        assert!(found(&[&going, &first], none.clone()).is_empty());
        let odd: [fn(&mut Journal); 9] = [
            |j| j.job.v = 1.into(),
            |j| j.job.retry_of = Value::Null,
            |j| j.job.attempt = 2.into(),
            |j| j.job.message.reason = Some("gold".into()),
            |j| j.job.message.language = "deu".into(),
            |j| j.job.message.batch = Some("dlc_b".into()),
            |j| j.job.engine.image = Some("latest".into()),
            |j| j.retry["previous_attempt"] = 1.into(),
            |j| j.retry["app_version_num"] = 0.into(),
        ];
        for (n, change) in odd.into_iter().enumerate() {
            let mut first = first.clone();
            change(&mut first);
            assert!(found(&[&failed, &first], none.clone()).is_empty(), "{n}");
        }

        // Deadline retries: first jobs that the tick's state binds.
        let bound =
            |queued_at: &str| json!({"page": page(1), "queued_at": queued_at, "timeout_secs": 60});
        let second = of_page_1(2, "reserved", "b", json!({}));
        let both = [&failed, &second];
        assert_eq!(found(&both, json!({id(1): bound("b")})), [id(2)]);
        assert!(found(&both, none.clone()).is_empty());
        assert!(found(&both, json!({id(1): bound("c")})).is_empty());
        for (key, other) in [("page", json!(page(2))), ("timeout_secs", json!(61))] {
            let mut entry = bound("b");
            entry[key] = other;
            assert!(found(&both, json!({id(1): entry})).is_empty(), "{key}");
        }
        assert!(found(&[&going, &second], json!({id(1): bound("b")})).is_empty());
        let mut old = failed.clone();
        old.job.engine.image = Some(format!("sha256:{}", id(9)));
        assert!(found(&[&old, &second], json!({id(1): bound("b")})).is_empty());
        let failed_too = of_page_1(2, "failed", "b", json!({}));
        let third = of_page_1(3, "reserved", "c", json!({}));
        let three = [&failed, &failed_too, &third];
        let chain = json!({id(1): bound("b"), id(2): bound("c")});
        assert_eq!(found(&three, chain), [id(3)]);
        assert!(found(&three, json!({id(1): bound("b")})).is_empty());
        // Two jobs of the newer message, and jobs that name each other.
        let twin = of_page_1(3, "reserved", "b", json!({}));
        assert!(found(&[&failed, &second, &twin], json!({id(1): bound("b")})).is_empty());
        let circle = json!({id(1): bound("b"), id(2): bound("a")});
        assert!(found(&[&failed, &failed_too], circle).is_empty());
        // A reviewed retry of the last one.
        let retried = retry(4, "reserved", 2, 1);
        let all = [&failed, &failed_too, &retried];
        assert_eq!(found(&all, json!({id(1): bound("b")})), [id(4)]);
    }

    #[test]
    fn an_uncertain_submit_or_a_mismatch_stops_the_refill() {
        let s = settings(&config(), "").unwrap();
        let state = State::default();
        let journals: Journals = [journal(1, "plan-1", "reserved", json!({}))].into();
        for (remote, stops) in [
            (json!({"stage": "submitting"}), true),
            (json!({"stage": "reserved"}), true),
            (json!({"stage": "submitted"}), false),
            (
                json!({"stage": "failed", "spool": "x", "spool_failed": true}),
                false,
            ),
            (json!({"stage": "failed", "spool": "x"}), true),
        ] {
            let i = inventory(json!({"existing_jobs": [id(1)], "jobs": {id(1): remote}}));
            let view = View {
                settings: &s,
                inventory: &i,
                state: &state,
            };
            let found = view.consistent(&journals);
            assert_eq!(found.is_err_and(|e| e.is::<Stopped>()), stops, "{i:?}");
        }
        // Another plan's uncertain submit too: its room is not known.
        let i = inventory(json!({"jobs": {id(9): {"stage": "submitting"}}}));
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        assert!(view.consistent(&Journals::new()).is_err());
    }

    #[test]
    fn a_page_is_exported_once_whichever_plan_has_it() {
        let s = settings(&config(), "").unwrap();
        let i =
            inventory(json!({"existing_jobs": [id(4)], "jobs": {id(4): {"stage": "submitted"}}}));
        let state = State::parse(
            &json!({"claims": {
                page(1): {"batch": "dlc_a", "scan_base": "keep/1", "message": id(1)},
                page(6): {"batch": "dlc_a", "scan_base": "keep/6", "message": id(6), "lease_until": 1000},
                page(7): {"batch": "dlc_a", "scan_base": "keep/7", "message": id(7), "release": true},
                page(8): {"batch": "dlc_a", "scan_base": "keep/8", "message": id(8)},
                page(14): {"batch": "dlc_a", "scan_base": "keep/14", "message": id(14), "other_message": true},
            }})
            .to_string(),
        )
        .unwrap();
        let mut claims = Claims::new(&state, BTreeSet::from([page(9)]));
        for n in [2, 3, 4, 5, 9, 10, 11, 12] {
            claims.apply(&Entry::claimed(item(n, n)).unwrap()).unwrap();
        }
        // Another message for a page the plan has is the tick's to settle, and so is a page
        // without a scan.
        claims.apply(&Entry::claimed(item(8, 80)).unwrap()).unwrap();
        let mut gone = Entry {
            item: None,
            release: true,
            ..Entry::claimed(item(10, 10)).unwrap()
        };
        claims.apply(&gone).unwrap();
        gone.page = page(11);
        claims.apply(&gone).unwrap(); // Of another claim.
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let journals: Journals = [
            journal(2, "plan-1", "prepared", json!({})),
            journal(3, "plan-1", "reserved", json!({})),
            journal(4, "plan-1", "reserved", json!({})),
            journal(5, "plan-2", "published", json!({})),
            // Another plan gave page 12 up, and page 13 has no claim here: the tick's.
            journal(12, "plan-1", "reserved", json!({})),
            (
                id(112),
                journal(12, "plan-2", "reserved", json!({"abandoned": true})).1,
            ),
            journal(13, "plan-1", "reserved", json!({})),
        ]
        .into();
        assert_eq!(
            view.waiting(&journals, &claims, 1000.0).unwrap(),
            Waiting {
                counted: vec![page(2)],
                new: vec![page(1), page(11)],
            }
        );
        let unsent = view.unsent(&journals, &claims, 1000.0, None).unwrap();
        assert_eq!(
            unsent.iter().map(|j| &j.job.id).collect::<Vec<_>>(),
            [&id(3)]
        );
        assert!(view.sent(&journals, &id(4)) && !view.sent(&journals, &id(3)));

        let moved: Journals =
            [journal(3, "plan-1", "reserved", json!({"job": {"id": id(3),
                "message": {"page": page(3), "batch": "dlc_b"}, "engine": {"image": config()["image"]}}}))].into();
        assert!(view
            .waiting(&moved, &claims, 0.0)
            .unwrap_err()
            .is::<Stopped>());
    }

    #[test]
    fn a_page_whose_own_journals_name_no_one_job_is_not_sent() {
        let s = settings(&config(), "").unwrap();
        let i = inventory(json!({}));
        let bound = json!({"page": page(1), "queued_at": "b", "timeout_secs": 60});
        let sent = |others: &[(&str, Value)], retries: Value| {
            let state = State::parse(&json!({"deadline_retries": retries}).to_string()).unwrap();
            let mut claims = Claims::new(&state, BTreeSet::new());
            claims.apply(&Entry::claimed(item(1, 1)).unwrap()).unwrap();
            let view = View {
                settings: &s,
                inventory: &i,
                state: &state,
            };
            let mut last = journal(9, "plan-1", "reserved", json!({})).1;
            last.job.message.page = Some(page(1));
            last.job.message.queued_at = "b".into();
            let mut journals: Journals = [(id(9), last)].into();
            for (n, (stage, more)) in (1..).zip(others) {
                let mut other = journal(n, "plan-1", stage, more.clone()).1;
                other.job.message.page = Some(page(1));
                other.job.message.queued_at = "a".into();
                journals.insert(id(n), other);
            }
            let unsent = view.unsent(&journals, &claims, 1000.0, None).unwrap();
            unsent.iter().map(|j| j.job.id.clone()).collect::<Vec<_>>()
        };
        let none = json!({});
        assert_eq!(sent(&[], none.clone()), [id(9)]);
        // A first job that is settled is one all the same (#1698).
        assert!(sent(&[("published", json!({}))], none.clone()).is_empty());
        assert!(sent(&[("reserved", json!({"held": "scope held"}))], none.clone()).is_empty());
        assert!(sent(&[("failed", json!({}))], none.clone()).is_empty());
        // Unless it failed and this job is the deadline retry of it.
        assert_eq!(
            sent(&[("failed", json!({}))], json!({ id(1): bound })),
            [id(9)]
        );
        // A retry of a job that is not there.
        let stray =
            json!({"retry": {"previous_job": id(7), "app_version_num": 7, "previous_attempt": 0}});
        assert!(sent(&[("failed", stray)], none).is_empty());
    }

    #[test]
    fn a_claim_names_its_own_scan() {
        assert!(Entry::claimed(item(1, 1)).is_ok());
        for (key, value) in [
            ("page", "sn1/1900-01-01/ed-1/seq-x"),
            ("page", "sn1/1900-01-01/ed-1/seq-2"),
            ("batch", "dlc_a_ver01"),
            ("scan", "keep/dlc_a/sn1/1900-01-01/1/2"),
            ("doc_id", "x"),
        ] {
            let mut item = item(1, 1);
            item[key] = json!(value);
            assert!(Entry::claimed(item).is_err(), "{key} {value}");
        }
    }

    #[test]
    fn only_checks_that_refuse_count_as_on() {
        let off = |kinds: &str, pairings: &str| {
            let gates = json!({"untested_kinds": kinds, "pairings": pairings});
            inventory(json!({"job_gates": gates})).gates_off()
        };
        assert_eq!(off("1", "1"), None);
        assert_eq!(
            off("preview", "1").unwrap(),
            "USNM_REFUSE_UNTESTED_KINDS is preview"
        );
        assert_eq!(off("1", "0").unwrap(), "USNM_PAIRING_GATE is 0");
        assert!(inventory(json!({})).gates_off().is_some());
    }

    #[test]
    fn units_hold_one_queue_and_deadline_and_no_step_splits_one() {
        let s = settings(&config(), "").unwrap();
        let state = State::default();
        let served = json!({"min_version": 0, "versions": [
            {"platform": "l", "plan_class": "", "version_num": 7}]});
        let i = inventory(json!({"ocr_app_versions": served}));
        let view = View {
            settings: &s,
            inventory: &i,
            state: &state,
        };
        let mut all: Vec<Journal> = (1..=5)
            .map(|n| journal(n, "plan-1", "reserved", json!({})).1)
            .collect();
        all[1].job.engine.timeout_secs = Some(90);
        all[2].job.message.reason = Some("user".into());
        let jobs: Vec<&Journal> = all.iter().collect();
        assert_eq!(
            view.units(&jobs).unwrap(),
            [(
                Some(7),
                vec![vec![id(1), id(4), id(5)], vec![id(2)], vec![id(3)]]
            )]
        );
        for versions in [
            json!({"min_version": 8, "versions": [{"platform": "l", "plan_class": "", "version_num": 7}]}),
            json!({"min_version": 0, "versions": [{"platform": "l", "plan_class": "", "version_num": 7},
                {"platform": "l", "plan_class": "", "version_num": 8}]}),
            json!({"min_version": 0, "versions": []}),
        ] {
            let i = inventory(json!({"ocr_app_versions": versions}));
            assert!(View {
                inventory: &i,
                ..view
            }
            .units(&jobs)
            .is_err());
            // A page alone is pinned like the bundles, so its version is checked as well.
            let alone = View {
                inventory: &i,
                ..view
            };
            assert!(alone.units(&jobs[..1]).is_err());
            assert!(alone.units(&[]).unwrap().is_empty());
        }

        // Nothing is submitted on a pin that could not be checked.
        let i = inventory(json!({}));
        let unknown = View {
            inventory: &i,
            ..view
        };
        assert!(unknown.units(&jobs).is_err());

        let units: Vec<Vec<String>> = (0..7).map(|n| vec![id(n); 32]).collect();
        let sizes: Vec<usize> = steps(&units).iter().map(Vec::len).collect();
        assert_eq!(sizes, [7]);
        let sizes = |units: &[(usize, usize)]| -> Vec<usize> {
            let units: Vec<Vec<String>> = units
                .iter()
                .flat_map(|&(count, pages)| vec![vec![id(1); pages]; count])
                .collect();
            steps(&units).iter().map(Vec::len).collect()
        };
        assert_eq!(sizes(&[(9, 32)]), [8, 1]);
        assert_eq!(sizes(&[(50, 10)]), [25, 25]);
        // Pages alone keep the smaller step, also behind a bundle.
        assert_eq!(sizes(&[(201, 1)]), [100, 100, 1]);
        assert_eq!(sizes(&[(1, 32), (101, 1)]), [101, 1]);
        assert!(steps(&[]).is_empty());
    }

    #[test]
    fn an_export_names_each_page_its_batch_and_its_journals() {
        let s = settings(&config(), "--export-together").unwrap();
        let ready = |n: u32, batch: &str| Ready {
            page: page(n),
            batch: batch.into(),
            scan: format!("keep/{n}.jp2"),
            counted: false,
        };
        let journals: Journals = [journal(1, "plan-1", "prepared", json!({}))].into();
        let vars = exports(&s, &journals, &[ready(2, "dlc_b"), ready(1, "dlc_a")]);
        assert_eq!(vars.len(), 1);
        let get = |key| {
            vars[0]
                .iter()
                .find(|(k, _)| *k == key)
                .map(|(_, v)| v.as_str())
        };
        assert_eq!(
            get("HANDOFF_PAGES").unwrap(),
            format!("{},{}", page(1), page(2))
        );
        assert_eq!(get("HANDOFF_BATCHES"), Some("dlc_a,dlc_b"));
        assert_eq!(get("HANDOFF_SCANS"), Some("keep/1.jp2,keep/2.jp2"));
        assert_eq!(get("HANDOFF_JOBS"), Some(id(1).as_str()));
        assert_eq!(get("HANDOFF_JOB_PAGES"), Some(page(1).as_str()));
        assert_eq!(get("EXPORT_TOGETHER"), Some("1"));
        let one = exports(&s, &Journals::new(), &[ready(2, "dlc_b")]);
        assert!(one[0].contains(&("HANDOFF_BATCH", "dlc_b".into())));
        assert!(!one[0].iter().any(|(k, _)| *k == "HANDOFF_BATCHES"));
        let s = settings(&config(), "").unwrap();
        let many: Vec<Ready> = (0..45).map(|n| ready(n, &format!("dlc_b{n}"))).collect();
        assert_eq!(exports(&s, &journals, &many).len(), 3);
    }

    #[test]
    fn a_plan_goes_on_with_the_jobs_of_its_earlier_worker() {
        let old = config()["image"].clone();
        let new = format!("sha256:{}", "b".repeat(64));
        let mut config = config();
        config["image"] = json!(new);
        config["bundle_app_version"] = json!(8);
        config["earlier_workers"] = json!([{"image": old, "bundle_app_version": 7}]);
        let s = settings(&config, "").unwrap();
        let served = |minimum: i64| {
            json!({"ocr_app_versions": {"min_version": minimum, "versions": [
                {"platform": "l", "plan_class": "", "version_num": 7},
                {"platform": "l", "plan_class": "", "version_num": 8}]}})
        };
        let mut all: Vec<(String, Journal)> = (1..=4)
            .map(|n| journal(n, "plan-1", "reserved", json!({})))
            .collect();
        for n in [1, 3] {
            all[n].1.job.engine.image = Some(new.clone());
        }
        let state = json!({"plan": "plan-1", "claims": {page(1): {"batch": "dlc_a", "scan_base": "keep/x"}}});
        let state = State::parse(&state.to_string()).unwrap();
        let jobs: Vec<&Journal> = all.iter().map(|(_, j)| j).collect();
        // Each job goes with its own worker's version, and only while BOINC still sends that.
        for (minimum, sent) in [(7, true), (8, false)] {
            let view = View {
                settings: &s,
                inventory: &inventory(served(minimum)),
                state: &state,
            };
            let units = view.units(&jobs);
            if !sent {
                assert!(units.is_err());
                continue;
            }
            assert_eq!(
                units.unwrap(),
                [
                    (Some(7), vec![vec![id(1), id(3)]]),
                    (Some(8), vec![vec![id(2), id(4)]])
                ]
            );
        }
        // The earlier worker's jobs are collected, those of an image the plan never had are not.
        let done = json!({"jobs": {id(1): {"stage": "submitted", "spool": "/project/usnmocr/results/batch1"}}});
        let view = View {
            settings: &s,
            inventory: &inventory(done),
            state: &state,
        };
        let mut own: Journals = [all[0].clone()].into();
        assert_eq!(view.to_collect(&own, None).unwrap().len(), 1);
        own.get_mut(&id(1)).unwrap().job.engine.image = Some("sha256:other".into());
        assert!(view.to_collect(&own, None).unwrap().is_empty());
        // A page left prepared is exported again with its own worker.
        let ready = |n: u32| Ready {
            page: page(n),
            batch: "dlc_a".into(),
            scan: format!("keep/{n}.jp2"),
            counted: n == 1,
        };
        let journals: Journals = [journal(1, "plan-1", "prepared", json!({}))].into();
        let steps = exports(&s, &journals, &[ready(1), ready(2)]);
        let asked: BTreeMap<String, String> = steps
            .iter()
            .map(|vars| {
                let get = |key| vars.iter().find(|(k, _)| *k == key).unwrap().1.clone();
                (get("HANDOFF_PAGES"), get("ENGINE_IMAGE"))
            })
            .collect();
        let old = old.as_str().unwrap().to_owned();
        assert_eq!(asked, [(page(1), old), (page(2), new)].into());
    }

    #[test]
    fn an_exports_lists_stay_under_the_command_limit() {
        let settings = settings(&config(), "--export-together").unwrap();
        let pages: Vec<Ready> = (0..290)
            .map(|n| Ready {
                page: page(n),
                batch: format!("dlc_{n:03}{}", "x".repeat(200)),
                scan: format!("keep/{}", "y".repeat(200)),
                counted: true,
            })
            .collect();
        let journals: Journals = (0..290)
            .map(|n| journal(n, "plan-1", "prepared", json!({})))
            .collect();
        let steps = exports(&settings, &journals, &pages);
        assert_eq!(steps.len(), 2);
        let mut named = 0;
        for step in &steps {
            let lists = [
                "HANDOFF_PAGES",
                "HANDOFF_SCANS",
                "HANDOFF_BATCHES",
                "HANDOFF_JOBS",
                "HANDOFF_JOB_PAGES",
            ];
            let of = |name: &str| step.iter().find(|(n, _)| *n == name).unwrap().1.as_str();
            assert!(lists.iter().map(|n| of(n).len()).sum::<usize>() <= EXPORT_LIST_CHARS);
            named += of("HANDOFF_PAGES").split(',').count();
        }
        assert_eq!(named, 290);
        // One batch too large for an export goes in parts.
        let one: Vec<Ready> = pages
            .iter()
            .map(|p| Ready {
                batch: pages[0].batch.clone(),
                ..p.clone()
            })
            .collect();
        let steps = exports(&settings, &journals, &one);
        assert_eq!(steps.len(), 2);
        assert!(steps
            .iter()
            .all(|s| s.iter().any(|(n, _)| *n == "HANDOFF_BATCH")));
        let named = steps.iter().map(|s| s[0].1.split(',').count());
        assert_eq!(named.sum::<usize>(), 290);
    }

    #[test]
    fn an_export_reads_scans_in_place_only_when_the_plan_says_so() {
        let ready = [Ready {
            page: page(1),
            batch: "dlc_a".into(),
            scan: "keep/1.jp2".into(),
            counted: false,
        }];
        let mut c = config();
        for (roots, set) in [(json!(null), false), (json!(["/scans"]), true)] {
            if set {
                c["scan_in_place"] = roots;
            }
            let s = settings(&c, "").unwrap();
            let vars = exports(&s, &Journals::new(), &ready);
            let var = ("HANDOFF_SCANS_IN_PLACE", "1".to_string());
            assert_eq!(vars[0].contains(&var), set);
            assert_eq!(s.controller.pushed_to().is_some(), set);
        }
        let many: Vec<String> = (0..9).map(|n| format!("/scans-{n}")).collect();
        for bad in [
            json!([]),
            json!(many),
            json!(["scans"]),
            json!(["/"]),
            json!(["/a/../b"]),
            json!(["/a b"]),
            json!("/scans"),
        ] {
            c["scan_in_place"] = bad;
            assert!(settings(&c, "").is_err(), "{}", c["scan_in_place"]);
        }
        c["scan_in_place"] = json!(many[..8]);
        assert!(settings(&c, "").is_ok());
        c["scan_stage"] = json!(null);
        assert!(settings(&c, "").is_err());
        // An entry names the place only then, so a worker without the field reads the others.
        let mut entry = Entry::claimed(item(1, 1)).unwrap();
        assert!(!serde_json::to_string(&entry).unwrap().contains("pushed_to"));
        entry.pushed_to = Some("in-place:0a1b2c3d".into());
        let line = serde_json::to_value(&entry).unwrap();
        assert_eq!(line["pushed_to"], "in-place:0a1b2c3d");
        assert_eq!(serde_json::from_value::<Entry>(line).unwrap(), entry);
    }
}
