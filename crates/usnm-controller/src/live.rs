//! The refill worker for a plan it owns: it claims, exports and submits
//! (`docs/boinc/server/controller-workers-design.md`, stage 4).
//!
//! One job is a run of *holds*. A hold takes the locks, reads the inventory and the journals,
//! settles what earlier work left, and then makes a few slices ready, exports and submits them:
//! while one slice is exported and submitted, the next one is claimed and its scans are put in
//! place. After each export the journals written since the hold began are read again, because only
//! they say which jobs it made. The locks are given back between holds, so ticks and other workers get their turn. The
//! job ends with the first hold that finds nothing to do.
//!
//! What may be killed at any point, and what the next hold then does:
//! - a claim step: its nonce was written before, and the step's summary has what it took;
//! - an export: the journals say which jobs it made, and those that BOINC lacks are submitted;
//! - a submit: the slice's jobs were written before. The inventory and the journals say which of
//!   them BOINC has. A job that is still `submitting` there stops the worker until the BOINC host
//!   knows its end.

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::fs::{File, OpenOptions, TryLockError};
use std::future::Future;
use std::io::Write;
use std::path::Path;
use std::time::{Duration, Instant};

use anyhow::{bail, ensure, Context};
use serde::{Deserialize, Serialize};
use tokio::sync::{Mutex, Notify};

use crate::admission::Admission;
use crate::config::{Plan, Refill};
use crate::db::Db;
use crate::host::{self, Host, NotSent, Runner, RENEW};
use crate::jobs::{self, Claimed};
use crate::ledger::{self, Amounts, Fence, Mode, Resource};
use crate::refill::{Live, Refusals};
use crate::rules::{self, stop, Claims, Entry, Journal, Journals, Limits, Ready, View, Waiting};
use crate::scans::{Pushed, Scan, ScanStore};
use crate::settings::{Settings, Status};
use crate::status::StatusPage;
use crate::store::{self, Numbered, Tried, Waits};

/// How long the job and the place under the plan's lease last without a renewal.
pub(crate) const STAY: Duration = Duration::from_secs(120);
/// The longest wait for the tick lock, and then for the admission lock.
pub(crate) const TICK_LOCK_WAIT: Duration = Duration::from_secs(900);
/// A tick keeps the admission lock for a whole gold run or refill. Shorter than the service's
/// stop time.
const ADMISSION_WAIT: Duration = if cfg!(test) {
    Duration::from_secs(2)
} else {
    Duration::from_secs(1800)
};
/// While waiting for one of those two locks: how often the worker looks whether to stop.
pub(crate) const LOOK: Duration = Duration::from_secs(1);
/// Between two holds, for a tick that waits for the same locks.
pub(crate) const BETWEEN: Duration = if cfg!(test) {
    Duration::from_millis(5)
} else {
    Duration::from_secs(5)
};
/// While the fetcher keeps the queues from the claim step: the first wait between two holds, the
/// longest, and how long the job goes on so. Each wait is twice the one before.
const LOCKED_WAITS: (Duration, Duration) = if cfg!(test) {
    (Duration::from_millis(20), Duration::from_millis(80))
} else {
    (Duration::from_secs(15), Duration::from_secs(120))
};
const LOCKED_MOST: Duration = if cfg!(test) {
    Duration::from_millis(2500)
} else {
    Duration::from_secs(30 * 60)
};
/// How long a hold without a claimed page tries again itself, and the pause after each busy try.
/// The next hold would first read every journal once more, which takes minutes, and the fetcher
/// may have its lock again by then.
const LOCKED_HERE: (Duration, Duration) = if cfg!(test) {
    (Duration::from_millis(600), Duration::from_millis(1))
} else {
    (Duration::from_secs(5 * 60), Duration::from_secs(15))
};
/// Why a hold did nothing: the fetcher held its lock, so nobody knows what the queues have.
const CLAIMS_LOCKED: &str = "claims_locked";
/// Why a hold did nothing: the ledger holds nothing in its shadow mode.
pub(crate) const IN_SHADOW: &str = "ledger_in_shadow";
/// Why a hold without a job ends when all went well.
pub(crate) const SETTLED: &str = "settled";
/// The ledger had no room for all of a slice's pages.
const LEDGER_FULL: &str = "ledger_full";
/// The host refused every job of a new slice.
const JOBS_REFUSED: &str = "jobs_refused";
/// The host refused so many jobs in a row (`refusals_pause`) that the worker leaves the plan alone.
const REFUSALS_PAUSED: &str = "refusals_paused";
/// Why a page is set aside for its scan, in the log.
const MISSING: &str = "the scan store has no scan for it";
const CHANGED: &str = "its scan is not the one that its prepared job was made from";
/// The host's claim step takes no more.
const CLAIM_MOST: usize = 500;
/// How long the claims for one slice may go on, as the tick has it.
const CLAIM_SECS: Duration = Duration::from_secs(1200);
/// How long pages go out without another try to claim, after the fetcher was found at work: each
/// try waits for its lock, and holds the slice up.
const LOCKED_SECS: Duration = Duration::from_secs(120);
/// A hold begins no further slice after this. The ledger takes a ticket for an hour.
const HOLD_MOST: Duration = Duration::from_secs(50 * 60);
/// After this even a slice that is ready waits for the next hold, and its own ticket.
const TICKET_MOST: Duration = Duration::from_secs(58 * 60);

/// The worker was told to stop, and stops between two steps.
#[derive(Debug)]
pub struct Stopping;

impl std::fmt::Display for Stopping {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("stopping")
    }
}

impl std::error::Error for Stopping {}

/// How a job ended.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Done {
    pub submitted: usize,
    pub holds: u32,
    /// Pages set aside because the scan store no longer has their scans, or has others than their
    /// jobs were made from (#1698).
    pub scans_missing: usize,
    /// Why there is no further hold.
    pub ended: &'static str,
}

/// Ends [`Runner::keep`].
pub(crate) struct Kept<'a, R: Runner>(pub(crate) &'a R);

impl<R: Runner> Drop for Kept<'_, R> {
    fn drop(&mut self) {
        self.0.keep(None);
    }
}

enum Hold {
    /// It got on, and there may be more: this many pages submitted.
    /// With a reason, the job ends here all the same.
    Done(usize, Option<&'static str>),
    /// As `Done`, until the fetcher's lock kept the queues from the claim step.
    Locked(usize),
    Nothing(&'static str),
}

pub struct Worker<'a, R> {
    pub db: &'a Db,
    pub page: &'a StatusPage,
    pub runner: &'a R,
    /// Without a job the worker only settles what earlier holds left.
    pub job: Option<&'a Claimed>,
    pub plan: &'a Plan,
    pub who: &'a str,
    /// Set from outside to stop the worker after its running steps.
    pub stopping: &'a Cell<bool>,
    refusals: &'a Refusals,
    lost: Cell<bool>,
    /// The plan was on its way to its high mark at the last look.
    refilling: Cell<bool>,
    /// The pages without a scan: one with a prepared journal is looked at in every hold.
    missing: RefCell<BTreeSet<String>>,
    fence: RefCell<Option<Fence>>,
}

#[derive(Serialize, Deserialize)]
struct Handover {
    schema_version: u32,
    plan: String,
    entries: Vec<HandoverEntry>,
}

#[derive(Serialize, Deserialize)]
struct HandoverEntry {
    seq: i64,
    entry: Entry,
}

/// The hand-over file's entries; none when there is no file yet.
pub(crate) fn read_handover(path: &Path, plan: &str) -> anyhow::Result<Vec<Numbered>> {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(error).with_context(|| format!("reading {}", path.display())),
    };
    let file: Handover =
        serde_json::from_str(&text).with_context(|| format!("in {}", path.display()))?;
    ensure!(
        file.schema_version == 1 && file.plan == plan,
        "{} is another plan's",
        path.display()
    );
    Ok(file.entries.into_iter().map(|e| (e.seq, e.entry)).collect())
}

/// Replaces the file whole: a reader sees the old one or the new one.
fn write_handover(path: &Path, plan: &str, entries: &[Numbered]) -> anyhow::Result<()> {
    let file = Handover {
        schema_version: 1,
        plan: plan.to_owned(),
        entries: entries
            .iter()
            .map(|(seq, entry)| HandoverEntry {
                seq: *seq,
                entry: entry.clone(),
            })
            .collect(),
    };
    let mut next = path.as_os_str().to_owned();
    next.push(".next");
    let next = Path::new(&next);
    let write = || -> anyhow::Result<()> {
        let mut out = File::create(next)?;
        out.write_all(&serde_json::to_vec(&file)?)?;
        out.sync_all()?;
        std::fs::rename(next, path)?;
        File::open(path.parent().context("no directory")?)?.sync_all()?;
        Ok(())
    };
    write().with_context(|| format!("writing {}", path.display()))
}

/// The tick lock, shared with ticks that run side by side. The held archive takes it alone.
pub(crate) async fn tick_lock(path: &Path, at_most: Duration) -> anyhow::Result<Option<File>> {
    let lock = OpenOptions::new()
        .append(true)
        .create(true)
        .open(path)
        .with_context(|| format!("opening {}", path.display()))?;
    let from = Instant::now();
    loop {
        match lock.try_lock_shared() {
            Ok(()) => return Ok(Some(lock)),
            Err(TryLockError::WouldBlock) if from.elapsed() < at_most => {
                tokio::time::sleep(Duration::from_secs(1)).await
            }
            Err(TryLockError::WouldBlock) => return Ok(None),
            Err(TryLockError::Error(error)) => return Err(error).context("the tick lock"),
        }
    }
}

/// What one hold works with, from its first reading.
struct Work<'w, R> {
    from: Instant,
    host: &'w Host<'w, R>,
    settings: &'w Settings,
    fence: &'w Fence,
    hold: i64,
    view: View<'w>,
    journals: &'w Journals,
    room: ledger::Inventory,
    claims: RefCell<Claims>,
    /// Jobs refused for a lasting reason.
    refused: BTreeMap<String, Tried>,
    /// Not taken by the tick yet: what the hand-over file has.
    entries: RefCell<Vec<Numbered>>,
    /// Claimed pages of earlier holds and of the tick, to be exported first.
    waiting: RefCell<Waiting>,
    /// Pages made ready in this hold. The journals above are older than their jobs.
    prepared: RefCell<BTreeSet<String>>,
    /// When a claim last found the fetcher at work.
    locked: Cell<Option<Instant>>,
    /// Kept during a claim step: the plan has one claim nonce.
    claiming: Mutex<()>,
    /// A claim step failed. Its nonce stays written until the next hold has looked for what it
    /// took, so no other step may begin.
    unclaimed: Cell<bool>,
    /// Kept while entries are recorded. The hand-over file never has one without those before it.
    recording: Mutex<()>,
    ahead: Ahead,
}

impl<R> Work<'_, R> {
    /// The fetcher had its lock a moment ago, so another claim would only wait for it.
    fn fetching(&self) -> bool {
        let recent = |at: Instant| at.elapsed() < LOCKED_SECS;
        self.locked.get().is_some_and(recent)
    }
}

/// What the slices tell `claim_ahead`, which claims beside them.
#[derive(Default)]
struct Ahead {
    wake: Notify,
    /// Pages drawn from the stock since its last look; none when nothing is to be claimed.
    drawn: Cell<Option<usize>>,
    /// The hold takes no further pages.
    ended: Cell<bool>,
    /// Its last claim found the fetcher at work, and no slice has heard of it yet.
    busy: Cell<bool>,
    /// It has ended with an error, so the slices end too.
    failed: Cell<bool>,
}

/// Takes up to `most` waiting pages, of which `room` may be new, and says which have a journal.
fn draw(waiting: &mut Waiting, room: usize, most: usize) -> Vec<(String, bool)> {
    let counted = most.min(waiting.counted.len());
    let new = room.min(most - counted).min(waiting.new.len());
    let counted = waiting.counted.drain(..counted).map(|page| (page, true));
    let new = waiting.new.drain(..new).map(|page| (page, false));
    counted.chain(new).collect()
}

/// How many pages to claim beyond the slice, with `waiting` left and `drawn` just taken from them:
/// what was drawn, and up to a step more, so that the stock grows and no slice waits long for it.
pub(crate) fn ahead(most: usize, waiting: usize, drawn: usize) -> usize {
    most.saturating_sub(waiting).min(drawn + CLAIM_MOST)
}

#[derive(Default)]
struct Prepared {
    ready: Vec<Ready>,
    /// Pages looked at, ready or not.
    taken: usize,
    /// Of those, the ones that no limit counts yet.
    new: usize,
    /// Of the pages looked at, the ones without a scan to read: they are not asked for again.
    gone: usize,
    /// The fetcher had its lock, so the claim took nothing.
    busy: bool,
}

/// What goes out while the next slice is prepared.
enum Out<'j> {
    /// Jobs exported earlier that BOINC does not have.
    Exported(Vec<&'j Journal>),
    /// Of those, the ones that the host refused too often: it settles them if it does so again.
    LastTry(Vec<&'j Journal>),
    /// A slice that this hold exported.
    Made(Slice),
}

/// Jobs exported by this hold, for BOINC to take.
struct Slice {
    slice: i64,
    jobs: Vec<Journal>,
    /// Each of its pages has a job here, or was passed over.
    whole: bool,
}

/// What an export came to.
#[derive(Default)]
struct Made {
    slice: Option<Slice>,
    /// Pages that it passed over.
    settled: usize,
    /// Of those, the new ones: the room reserved for them is free again.
    unused: usize,
    /// The ledger had no room for all of the pages.
    full: bool,
    /// Why the hold fails, once the jobs that were made are submitted.
    error: Option<anyhow::Error>,
}

#[derive(Default)]
struct Sent {
    /// Jobs that BOINC took.
    pages: usize,
    /// Jobs that its host settled as failed, without a workunit.
    settled: usize,
    /// Jobs left out, as their claims came too near their end.
    left: usize,
    /// BOINC took none of a new slice's jobs: more of the same would only fill the journals.
    refused: bool,
}

impl<'a, R: Runner> Worker<'a, R> {
    pub fn new<M>(
        db: &'a Db,
        page: &'a StatusPage,
        runner: &'a R,
        job: Option<&'a Claimed>,
        plan: &'a Plan,
        who: &'a str,
        live: &Live<'a, M>,
    ) -> Self {
        Self {
            db,
            page,
            runner,
            job,
            plan,
            who,
            stopping: live.stopping,
            refusals: live.refusals,
            lost: Cell::new(false),
            refilling: Cell::new(false),
            missing: RefCell::default(),
            fence: RefCell::new(None),
        }
    }

    /// Before each step: whether the worker may go on.
    fn go(&self) -> anyhow::Result<()> {
        if self.stopping.get() {
            bail!(Stopping);
        }
        if self.lost.get() {
            return stop("the job or the plan's lease was lost");
        }
        Ok(())
    }

    /// Waits, and ends the wait early with the worker.
    async fn rest(&self, wait: Duration) -> anyhow::Result<()> {
        let from = Instant::now();
        loop {
            self.go()?;
            let left = wait.saturating_sub(from.elapsed());
            if left.is_zero() {
                return Ok(());
            }
            tokio::time::sleep(left.min(BETWEEN)).await;
        }
    }

    /// Refills until there is nothing to do.
    pub async fn run(&self) -> anyhow::Result<Done> {
        let refill = self
            .plan
            .refill
            .as_ref()
            .context("the plan has no refill")?;
        let work = async {
            let mut done = Done {
                submitted: 0,
                holds: 0,
                scans_missing: 0,
                ended: "",
            };
            // Since when the fetcher's lock is all that stops the refill, and the next wait.
            let mut locked: Option<(Instant, Duration)> = None;
            loop {
                self.go()?;
                done.holds += 1;
                let held = self.hold(refill).await?;
                done.scans_missing = self.missing.borrow().len();
                if !matches!(held, Hold::Nothing(_)) {
                    locked = None;
                }
                match held {
                    Hold::Done(pages, ends) => {
                        done.submitted += pages;
                        if let Some(why) = ends {
                            done.ended = why;
                            return Ok(done);
                        }
                    }
                    Hold::Nothing(why)
                        if why != CLAIMS_LOCKED
                            || locked.is_some_and(|(since, _)| since.elapsed() >= LOCKED_MOST) =>
                    {
                        done.ended = why;
                        return Ok(done);
                    }
                    held @ (Hold::Locked(_) | Hold::Nothing(_)) => {
                        if let Hold::Locked(pages) = held {
                            done.submitted += pages;
                        }
                        // The hold gave every lock back, and had reserved nothing.
                        let (since, wait) = locked.unwrap_or((Instant::now(), LOCKED_WAITS.0));
                        locked = Some((since, (wait * 2).min(LOCKED_WAITS.1)));
                        tracing::info!(
                            plan = self.plan.plan,
                            wait_secs = wait.as_secs(),
                            "the fetcher holds its lock: claiming again later"
                        );
                        self.rest(wait).await?;
                        continue;
                    }
                }
                tokio::time::sleep(BETWEEN).await;
            }
        };
        tokio::select! {
            biased;
            done = work => done,
            () = self.stay() => unreachable!("it has no end"),
        }
    }

    /// Keeps the job and the place under the plan's lease while they are this worker's.
    async fn stay(&self) {
        loop {
            tokio::time::sleep(RENEW).await;
            let kept = async {
                if let Some(job) = self.job {
                    if !jobs::heartbeat(self.db, job, STAY).await? {
                        return Ok(false);
                    }
                }
                // Only now: the hold may have left the lease during the heartbeat.
                let fence = self.fence.borrow().clone();
                match &fence {
                    Some(fence) => ledger::stay(self.db, fence, STAY).await,
                    None => Ok(true),
                }
            };
            match kept.await {
                Ok(true) => {}
                Ok(false) => self.lost.set(true),
                // The writes of a worker that lost its place are refused by the database.
                Err(error) => tracing::warn!(
                    error = format!("{error:#}"),
                    "the job was not renewed; trying again"
                ),
            }
        }
    }

    fn settings(&self, refill: &Refill) -> anyhow::Result<Settings> {
        let read = |path: &Path| {
            std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))
        };
        let settings = Settings::parse(
            &self.plan.plan,
            &self.plan.app,
            &read(&refill.controller_config)?,
            &read(&refill.flags)?,
        )?;
        ensure!(
            settings.handover == refill.handover,
            "the tick's --refill-worker is another file than the worker's handover"
        );
        if let Status::Url(url) = &settings.status {
            ensure!(
                url == self.page.url(),
                "the tick reads another status page than the worker's server_status_url"
            );
        }
        Ok(settings)
    }

    /// Why no hold may start.
    fn paused(&self, refill: &Refill, settings: &Settings) -> anyhow::Result<Option<&'static str>> {
        if settings.drain && self.job.is_some() {
            return Ok(Some("draining"));
        }
        if refill.paused.try_exists()? {
            return Ok(Some("timers_paused"));
        }
        if self.job.is_some() && self.all_refused(refill) {
            return Ok(Some(REFUSALS_PAUSED));
        }
        // A symlink is not the operator's file, as the tick's wrapper has it.
        match refill.side_by_side.symlink_metadata() {
            Ok(found) if found.is_file() => Ok(None),
            Ok(_) => Ok(Some("not_side_by_side")),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                Ok(Some("not_side_by_side"))
            }
            Err(error) => Err(error).context("the side-by-side file"),
        }
    }

    /// Whether the host refused `refusals_pause` jobs in a row.
    fn all_refused(&self, refill: &Refill) -> bool {
        let refusals = self.refusals.borrow();
        let row = refusals.get(&self.plan.plan);
        row.is_some_and(|jobs| jobs.len() >= refill.refusals_pause)
    }

    /// Notes what became of the jobs a step was `asked` for.
    async fn note(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        not_sent: &NotSent,
        asked: &[String],
    ) -> anyhow::Result<()> {
        // First, as the ledger can fail and the host has refused the jobs all the same.
        let before = self.all_refused(refill);
        let (taken, in_a_row) = not_sent.in_a_row(asked);
        if taken {
            self.refusals.borrow_mut().remove(&self.plan.plan);
        }
        if !in_a_row.is_empty() {
            let mut refusals = self.refusals.borrow_mut();
            let row = refusals.entry(self.plan.plan.clone()).or_default();
            row.extend(in_a_row.iter().map(|r| r.job.clone()));
        }
        if let (true, Some(last)) = (!before && self.all_refused(refill), not_sent.lasting.last()) {
            tracing::warn!(
                event = "boinc_refill_paused",
                plan = self.plan.plan,
                reason = last.reason,
                count = self.refusals.borrow()[&self.plan.plan].len(),
                "the BOINC host refused every job in a row: no refill until the worker is started again"
            );
        }
        store::refused(self.db, work.fence, &not_sent.lasting).await
    }

    async fn hold(&self, refill: &Refill) -> anyhow::Result<Hold> {
        ensure!(refill.live, "the plan is not live");
        if !refill.bad_job_gate_live && self.job.is_some() {
            return Ok(Hold::Nothing("no_bad_job_gate"));
        }
        let settings = self.settings(refill)?;
        if let Some(why) = self.paused(refill, &settings)? {
            return Ok(Hold::Nothing(why));
        }
        let Some(fence) = ledger::join(self.db, &self.plan.plan, self.who, STAY).await? else {
            bail!("nobody holds the plan's lease, or the ledger is closed");
        };
        if fence.mode == Mode::Shadow {
            ledger::leave(self.db, &fence).await?;
            return Ok(Hold::Nothing(IN_SHADOW));
        }
        *self.fence.borrow_mut() = Some(fence.clone());
        let done = async {
            let period = self.job.and_then(|job| job.low_period);
            let hold = store::start_hold(self.db, &fence, period).await?;
            let mut waits = Waits::default();
            let done = self
                .locked(refill, &settings, &fence, hold, &mut waits)
                .await;
            let outcome = match &done {
                Ok(Hold::Done(..) | Hold::Locked(_)) => "done".to_owned(),
                Ok(Hold::Nothing(why)) => (*why).to_owned(),
                Err(error) => format!("{error:#}"),
            };
            store::end_hold(self.db, hold, &outcome, waits).await?;
            done
        }
        .await;
        *self.fence.borrow_mut() = None;
        if let Err(error) = ledger::leave(self.db, &fence).await {
            tracing::warn!(
                error = format!("{error:#}"),
                "the plan's lease was not left"
            );
        }
        done
    }

    /// Waits for a lock of this host, but only while the worker may go on: a stop is not held up
    /// for as long as another holder works. Only for waits that may be dropped at any point.
    async fn while_going<T>(
        &self,
        wait: impl Future<Output = anyhow::Result<T>>,
    ) -> anyhow::Result<T> {
        let told = async {
            loop {
                if let Err(why) = self.go() {
                    return why;
                }
                tokio::time::sleep(LOOK).await;
            }
        };
        tokio::select! {
            biased;
            why = told => Err(why),
            done = wait => done,
        }
    }

    /// Takes the locks, outermost first, and gives them back in the other order.
    async fn locked(
        &self,
        refill: &Refill,
        settings: &Settings,
        fence: &Fence,
        hold: i64,
        waits: &mut Waits,
    ) -> anyhow::Result<Hold> {
        let from = Instant::now();
        let ticks = self
            .while_going(tick_lock(&refill.tick_lock, TICK_LOCK_WAIT))
            .await;
        // Also when the wait was ended.
        waits.tick_lock = Some(from.elapsed().as_secs_f64());
        // Another holder at work is no failure, and nothing was begun: the next job tries again.
        let Some(ticks) = ticks? else {
            return Ok(Hold::Nothing("tick_lock_busy"));
        };
        self.go()?;
        let from = Instant::now();
        let wait = Admission::acquire(&refill.admission_lock, refill.priority, ADMISSION_WAIT);
        let admission = self.while_going(wait).await;
        waits.admission = Some(from.elapsed().as_secs_f64());
        let Some(admission) = admission? else {
            return Ok(Hold::Nothing("admission_busy"));
        };
        self.runner
            .keep(Some([admission.share()?, ticks.try_clone()?]));
        let _kept = Kept(self.runner);
        self.go()?;
        let host = Host::new(self.runner, settings);
        let from = Instant::now();
        host.acquire().await?;
        waits.host_lock = Some(from.elapsed().as_secs_f64());
        let work = async {
            let done = self
                .refill(refill, &host, settings, fence, hold, waits)
                .await;
            host.release().await;
            done
        };
        tokio::select! {
            biased;
            done = work => done,
            () = async {
                loop {
                    tokio::time::sleep(RENEW).await;
                    host.renew().await;
                }
            } => unreachable!("it has no end"),
        }
    }

    async fn refill(
        &self,
        refill: &Refill,
        host: &Host<'_, R>,
        settings: &Settings,
        fence: &Fence,
        hold: i64,
        waits: &mut Waits,
    ) -> anyhow::Result<Hold> {
        // Before the ticket.
        let from = Instant::now();
        // Another holder of the locks may have paused the timers meanwhile.
        if let Some(why) = self.paused(refill, settings)? {
            return Ok(Hold::Nothing(why));
        }
        let ticket = ledger::ticket(self.db).await?;
        let (inventory, journals, apps) =
            tokio::join!(host.inventory(), host.journals(), self.page.read());
        let (inventory, journals) = (inventory?, journals?);
        // Settling adds nothing, and a tick without a status page has no counts either.
        let counts = if self.job.is_none() || settings.status == Status::Unread {
            apps.unwrap_or_default()
        } else {
            apps?
        };
        let counts = match settings.status {
            Status::Unread => None,
            Status::Url(_) | Status::File => counts.get(&self.plan.app),
        };
        // After the journals: a job whose journal is gone is in the state by then.
        let state = |dir: &Path| {
            let path = dir.join("state.json");
            let text = std::fs::read_to_string(&path)
                .with_context(|| format!("reading {}", path.display()))?;
            rules::State::parse(&text).with_context(|| format!("in {}", path.display()))
        };
        let mut own = state(&refill.state_dir)?;
        own.check(settings)?;
        let mut archived: BTreeSet<String> = own.archived().cloned().collect();
        let siblings = settings
            .siblings
            .iter()
            .map(|dir| state(dir))
            .collect::<anyhow::Result<Vec<_>>>()?;
        archived.extend(siblings.iter().flat_map(|s| s.archived().cloned()));
        let taken = own.merged(&refill.handover)?;
        let left = store::sync(
            self.db,
            fence,
            &read_handover(&refill.handover, &fence.plan)?,
            taken,
        )
        .await?;
        let mut claims = Claims::new(&own, archived);
        for (_, entry) in &left.entries {
            claims.apply(entry)?;
        }
        own.mark_elsewhere(&siblings, &journals, &claims);
        let view = View {
            settings,
            inventory: &inventory,
            state: &own,
        };
        let mut work = Work {
            from,
            host,
            settings,
            fence,
            hold,
            view,
            journals: &journals,
            room: ledger::Inventory {
                ticket,
                room: Amounts::new(),
                plan_workunits: None,
            },
            claims: RefCell::new(claims),
            refused: BTreeMap::new(),
            entries: RefCell::new(left.entries),
            waiting: RefCell::default(),
            prepared: RefCell::default(),
            locked: Cell::default(),
            claiming: Mutex::default(),
            unclaimed: Cell::default(),
            recording: Mutex::default(),
            ahead: Ahead::default(),
        };
        if let Some(nonce) = left.claim {
            // An earlier worker's claim step. Its end is known now, so without its summary it took
            // nothing, or the leases of what it took run out by themselves.
            match host.claimed(&nonce).await? {
                Some(found) => drop(self.took(&work, found).await?),
                None => self.record(&work, Vec::new(), true).await?,
            }
        }
        write_handover(&refill.handover, &fence.plan, &work.entries.borrow())?;
        waits.reading = Some(from.elapsed().as_secs_f64());

        work.view.consistent(&journals)?;
        self.reconcile(&work).await?;
        // Also those of a step that failed, or whose worker did not come to write them down. They
        // count as no try.
        let lasting = work.view.lasting(&journals);
        work.refused = store::refusals(self.db, fence, &lasting).await?;
        let limits = work.view.limits(&journals, counts, self.refilling.get());
        self.refilling.set(limits.refilling);
        let settled = self.settle(&work).await?;
        if self.job.is_none() {
            return Ok(Hold::Nothing(SETTLED));
        }
        // `bad_job_gate_live` is an operator's word. The host says how its checks are set.
        if let Some(off) = inventory.gates_off() {
            tracing::warn!(plan = fence.plan, off, "nothing is refilled");
            return Ok(Hold::Nothing("host_gate_off"));
        }
        tracing::info!(plan = fence.plan, ?limits, "refill");
        // The ledger takes what was settled under this ticket off once more, though this
        // inventory counts it.
        let back = |resource| settled.get(&resource).copied().unwrap_or(0);
        work.room.room = Amounts::from([
            (
                Resource::Workunits,
                limits.global_room + back(Resource::Workunits),
            ),
            (
                Resource::Journals,
                limits.journal_room + back(Resource::Journals),
            ),
        ]);
        work.room.plan_workunits = Some(limits.plan_room + back(Resource::Workunits));
        let (done, claimed) = tokio::join!(
            async {
                let done = self.slices(refill, &work, &limits).await;
                work.ahead.ended.set(true);
                work.ahead.wake.notify_one();
                done
            },
            self.claim_ahead(refill, &work)
        );
        let done = done?;
        claimed?;
        Ok(done)
    }

    /// Claims pages for later slices, beside the export and the submit of this one. A slice that
    /// finds enough of them does not wait for a claim step, which takes about as long as an export.
    async fn claim_ahead(&self, refill: &Refill, work: &Work<'_, R>) -> anyhow::Result<()> {
        let done = async {
            let mut want = 0;
            loop {
                if want == 0 {
                    work.ahead.wake.notified().await;
                }
                // One step at a time: a slice that waits has its turn after each, with what the
                // step claimed.
                let _one = work.claiming.lock().await;
                // The hold keeps its locks until this ends, so none begins once it closes.
                if work.ahead.ended.get() || work.from.elapsed() >= HOLD_MOST {
                    return Ok(());
                }
                if let Some(drawn) = work.ahead.drawn.take() {
                    let waiting = work.waiting.borrow().new.len();
                    want = ahead(refill.claim_ahead, waiting, drawn);
                }
                if want == 0 || work.fetching() {
                    want = 0;
                    continue;
                }
                let step = want.min(CLAIM_MOST);
                let (claimed, busy) = self.claim(refill, work, 0, step).await?;
                work.ahead.busy.set(busy);
                self.stock(work, &claimed)?;
                want = if claimed.len() < step { 0 } else { want - step };
            }
        }
        .await;
        work.ahead.failed.set(done.is_err());
        done
    }

    /// Puts claimed pages with the waiting ones, and says how many of them can be exported.
    fn stock(&self, work: &Work<'_, R>, claimed: &BTreeSet<String>) -> anyhow::Result<usize> {
        if claimed.is_empty() {
            return Ok(0);
        }
        // It reads through all journals, and only the pages just claimed are taken from it.
        let found = {
            let claims = work.claims.borrow();
            work.view.waiting(work.journals, &claims, host::now())?
        };
        let mut waiting = work.waiting.borrow_mut();
        let mut kept = 0;
        let mut keep = |found: Vec<String>, waiting: &mut Vec<String>| {
            let known: BTreeSet<String> = waiting.iter().cloned().collect();
            for page in found.into_iter().filter(|page| claimed.contains(page)) {
                kept += 1;
                // The queue may have a page twice.
                if !known.contains(&page) {
                    waiting.push(page);
                }
            }
        };
        keep(found.counted, &mut waiting.counted);
        keep(found.new, &mut waiting.new);
        Ok(kept)
    }

    /// Looks up how the submits that an earlier worker or hold did not see the end of ended. The
    /// locks are held and every older step has ended, so nothing changes under it.
    async fn reconcile(&self, work: &Work<'_, R>) -> anyhow::Result<()> {
        for slice in store::open_slices(self.db, &work.fence.plan).await? {
            let sent = slice
                .jobs
                .iter()
                .flatten()
                .filter(|job| {
                    // The host settled some without a workunit. Once the tick collected such a
                    // job it looks like any that failed, so no failed job counts.
                    let never = |j: &Journal| j.stage == "failed" || work.view.never_submitted(j);
                    work.view.sent(work.journals, job)
                        && !work.journals.get(*job).is_some_and(never)
                })
                .count();
            tracing::info!(
                slice = slice.id,
                jobs = slice.jobs.as_ref().map(Vec::len),
                sent,
                "looked up an earlier slice"
            );
            self.db
                .transaction(async |t| {
                    ledger::give_pages(t, work.fence, &slice.pages).await?;
                    store::looked_up(t, slice.id, sent).await
                })
                .await?;
        }
        Ok(())
    }

    /// Ends every charge of the plan. The work it was for is in this inventory and these journals
    /// or was never done: nothing else runs for the plan now.
    async fn settle(&self, work: &Work<'_, R>) -> anyhow::Result<Amounts> {
        let mut by: BTreeMap<i64, Amounts> = BTreeMap::new();
        let mut all = Amounts::new();
        for open in ledger::open_charges(self.db, &work.fence.plan).await? {
            *all.entry(open.resource).or_default() += open.units;
            by.entry(open.reservation)
                .or_default()
                .insert(open.resource, open.units);
        }
        if !by.is_empty() {
            self.db
                .transaction(async |t| {
                    for (reservation, units) in &by {
                        ledger::counted(t, work.fence, *reservation, work.room.ticket, units)
                            .await?;
                    }
                    Ok(())
                })
                .await?;
        }
        Ok(all)
    }

    async fn slices(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        limits: &Limits,
    ) -> anyhow::Result<Hold> {
        let whole = |n: i64| n.max(0) as usize;
        let cap = refill.hold_pages.unwrap_or(whole(work.settings.refill_cap));
        let (mut exported, mut waiting) = (Vec::new(), Waiting::default());
        if !limits.no_submit {
            let claims = work.claims.borrow();
            let now = host::now();
            exported = work.view.unsent(work.journals, &claims, now, None)?;
            waiting = work.view.waiting(work.journals, &claims, now)?;
        }
        let (mut refused, mut exported): (Vec<_>, Vec<_>) =
            exported.into_iter().partition(|j| work.view.refused(j));
        let tried = |j: &Journal| work.refused.get(&j.job.id);
        // The journals of all these are counted already, so past a cap only the excess waits.
        let room = limits.plan_room.min(limits.global_room);
        let counted = exported.len() + waiting.counted.len() + refused.len();
        refused.retain(|j| tried(j).is_none_or(|t| t.due));
        let mut fit = whole(counted as i64 + room);
        let mut most = cap.min(refill.hold_slices * refill.slice_pages);
        exported.truncate(fit.min(most));
        fit -= exported.len();
        most -= exported.len();
        waiting.counted.truncate(fit.min(most));
        fit -= waiting.counted.len();
        // One more try for a few, which must not keep the others from their turn.
        let others = most - waiting.counted.len();
        refused.truncate(fit.min(others / 2).min(refill.slice_pages));
        most -= refused.len();
        let (last_tries, refused): (Vec<_>, Vec<_>) = refused
            .into_iter()
            .partition(|j| tried(j).is_some_and(|t| t.tries + 1 >= refill.refused_tries));
        let mut room = if limits.closed.is_some() {
            0
        } else {
            whole(room.min(limits.journal_room))
        };
        let mut why = limits.closed.unwrap_or("dry");
        *work.waiting.borrow_mut() = waiting;
        let mut submits: VecDeque<Out> = exported
            .chunks(refill.slice_pages)
            .chain(refused.chunks(refill.slice_pages))
            .map(|jobs| Out::Exported(jobs.to_vec()))
            .chain((!last_tries.is_empty()).then_some(Out::LastTry(last_tries)))
            .collect();
        let mut ready: Option<Vec<Ready>> = None;
        let (mut pages, mut settled) = (0, 0);
        // Nothing more is prepared, and what is under way still goes out.
        let mut closing = false;
        // Room that is given back makes for smaller slices, not for more of them. Jobs that wait for
        // another try must not keep new pages out of every hold, so there is always one slice.
        let mut slices = refill.hold_slices.saturating_sub(submits.len()).max(1);
        // Since when the fetcher's lock is all that stops this hold.
        let mut locked: Option<Instant> = None;
        loop {
            // Three slices at a time: one is submitted while the next is exported and the one after
            // it is claimed. The host's submit and export take different locks. Until BOINC took
            // jobs in this hold, none is exported beside a submit: a host that refuses all gets no
            // further slice.
            let submit = submits.pop_front();
            let export = match submit {
                Some(_) if pages == 0 => None,
                _ => ready.take(),
            };
            // The try after a busy claim waits until the host has answered this submit: it may
            // refuse, and then nothing more is claimed.
            let draining = locked.is_some() && submit.is_some() && !closing;
            let more = submits.is_empty() && ready.is_none() && !closing && !draining && slices > 0;
            let (next, made, sent) = tokio::join!(
                async {
                    if more {
                        let most = most.min(refill.slice_pages);
                        self.prepare(refill, work, room, most).await
                    } else {
                        Ok(Prepared::default())
                    }
                },
                async {
                    match export {
                        Some(ready) => {
                            // A queue may have a page twice, and a claim writes its file again.
                            // With one slice to a hold no claim ever ran beside its export.
                            let _one = match refill.hold_slices {
                                1 => Some(work.claiming.lock().await),
                                _ => None,
                            };
                            self.export(refill, work, ready).await
                        }
                        None => Ok(Made::default()),
                    }
                },
                async {
                    match submit {
                        Some(out) => self.send(refill, work, out).await,
                        None => Ok(Sent::default()),
                    }
                }
            );
            // All ended, so no error leaves a step running. The next hold looks up an exported
            // slice that is not submitted here.
            let sent = sent?;
            let mut made = made?;
            if let Some(error) = made.error.take() {
                // A failed export may have made some of its jobs, and those are as good as any.
                if let Some(slice) = made.slice {
                    self.send(refill, work, Out::Made(slice)).await?;
                }
                return Err(error);
            }
            let next = next?;
            // Its error is the hold's.
            closing |= work.ahead.failed.get();
            pages += sent.pages;
            settled += next.gone + made.settled + sent.settled;
            if self.all_refused(refill) {
                why = REFUSALS_PAUSED;
                break;
            }
            if sent.refused {
                why = JOBS_REFUSED;
                break;
            }
            if next.taken > 0 {
                locked = None;
            }
            // The fetcher has its lock for minutes, and the next hold would first read all journals
            // again: this one tries on for a while. What is under way goes out before that, as the
            // next claim waits for it.
            let mut again = false;
            if next.busy || draining {
                // The time counts from the busy claim, not from the end of the work beside it.
                let busy = || work.locked.get().unwrap_or_else(Instant::now);
                let since = *locked.get_or_insert_with(busy);
                let left = || {
                    let hold = HOLD_MOST.saturating_sub(work.from.elapsed());
                    hold.min(LOCKED_HERE.0.saturating_sub(since.elapsed()))
                };
                if next.busy && made.slice.is_none() && !made.full {
                    self.rest(LOCKED_HERE.1.min(left())).await?;
                }
                // No try begins after either time is up.
                again = !left().is_zero();
                if !again {
                    why = CLAIMS_LOCKED;
                    closing = true;
                }
            }
            // Without room nothing was claimed, and this slice may have given some back.
            if more && next.taken == 0 && made.unused == 0 && !again {
                closing = true;
            }
            slices = slices.saturating_sub(usize::from(next.taken > 0));
            submits.extend(made.slice.map(Out::Made));
            if made.full {
                why = LEDGER_FULL;
                closing = true;
            } else if !next.ready.is_empty() {
                ready = Some(next.ready);
            }
            if submits.is_empty() && ready.is_none() && (closing || slices == 0) {
                break;
            }
            // A room is only as good as its ticket, and the locks have others waiting. A slice
            // that is ready still goes out, if the ledger still takes the ticket.
            let elapsed = work.from.elapsed();
            if elapsed >= HOLD_MOST && !closing {
                why = "too_slow";
                closing = true;
            }
            if elapsed >= TICKET_MOST {
                break;
            }
            if closing {
                work.ahead.ended.set(true);
                work.ahead.wake.notify_one();
            }
            most = most.saturating_sub(next.taken);
            room = room.saturating_sub(next.new) + made.unused;
        }
        if pages == 0 && settled == 0 {
            return Ok(Hold::Nothing(why));
        }
        // Another hold would export more pages for the host to refuse.
        Ok(match why {
            JOBS_REFUSED | REFUSALS_PAUSED => Hold::Done(pages, Some(why)),
            CLAIMS_LOCKED => Hold::Locked(pages),
            _ => Hold::Done(pages, None),
        })
    }

    /// Records the entries, and takes them into the claims.
    async fn record(
        &self,
        work: &Work<'_, R>,
        entries: Vec<Entry>,
        claimed: bool,
    ) -> anyhow::Result<()> {
        let _one = work.recording.lock().await;
        let entries = store::append(self.db, work.fence, entries, claimed).await?;
        for (_, entry) in &entries {
            work.claims.borrow_mut().apply(entry)?;
        }
        work.entries.borrow_mut().extend(entries);
        Ok(())
    }

    /// Records what a claim step took, and returns its pages.
    async fn took(
        &self,
        work: &Work<'_, R>,
        found: host::Claimed,
    ) -> anyhow::Result<BTreeSet<String>> {
        let entries = found
            .claims
            .into_iter()
            .map(Entry::claimed)
            .collect::<anyhow::Result<Vec<_>>>()?;
        let pages = entries.iter().map(|e| e.page.clone()).collect();
        self.record(work, entries, true).await?;
        Ok(pages)
    }

    /// Claims up to `want` pages. The host's step ends early when its time is spent; it is asked
    /// again then, as the tick does.
    async fn claim(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        needed: usize,
        ahead: usize,
    ) -> anyhow::Result<(BTreeSet<String>, bool)> {
        let want = needed + ahead;
        let from = Instant::now();
        let mut pages = BTreeSet::new();
        while pages.len() < want && !work.unclaimed.get() {
            self.go()?;
            let pull = (want - pages.len()).min(CLAIM_MOST);
            let nonce = host::nonce()?;
            // Until all it took is recorded.
            work.unclaimed.set(true);
            store::claiming(self.db, work.fence, &nonce).await?;
            let ran = work.host.claim(&nonce, pull).await;
            // A failed step may have taken pages: they are recorded first. Without its summary the
            // nonce stays written, and the next hold looks for it again.
            let found = work.host.claimed(&nonce).await;
            let (mut busy, mut spent, mut got) = (false, false, 0);
            let known = match found {
                Ok(Some(found)) => {
                    (busy, spent) = (found.sync_lock_busy, found.budget_spent);
                    let new = self.took(work, found).await?;
                    got = new.len();
                    pages.extend(new);
                    Ok(())
                }
                Ok(None) => Err(anyhow::anyhow!("the claim left no summary")),
                Err(error) => Err(error),
            };
            write_handover(&refill.handover, &work.fence.plan, &work.entries.borrow())?;
            ran?;
            known?;
            work.unclaimed.set(false);
            if busy {
                work.locked.set(Some(Instant::now()));
                return Ok((pages, true));
            }
            // The fetcher is done.
            work.locked.set(None);
            // Only what the slice needs is worth another try after a short step.
            if (got < pull && (!spent || pages.len() >= needed)) || from.elapsed() > CLAIM_SECS {
                break;
            }
        }
        Ok((pages, false))
    }

    /// Makes up to `most` pages ready, of which `room` may be new: those that wait already, and
    /// then claimed ones. What is claimed ahead waits for the next slices, or the next hold.
    async fn prepare(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        room: usize,
        most: usize,
    ) -> anyhow::Result<Prepared> {
        let new = |pages: &[(String, bool)]| pages.iter().filter(|(_, counted)| !counted).count();
        let short = |pages: &[(String, bool)]| (room - new(pages)).min(most - pages.len());
        let fill = |pages: &mut Vec<(String, bool)>| {
            let (room, most) = (room - new(pages), most - pages.len());
            let mut waiting = work.waiting.borrow_mut();
            // The queue may have a page twice, and it may have been claimed again meanwhile.
            let held: BTreeSet<&String> = pages.iter().map(|(page, _)| page).collect();
            waiting.counted.retain(|page| !held.contains(page));
            waiting.new.retain(|page| !held.contains(page));
            pages.extend(draw(&mut waiting, room, most));
        };
        let mut pages = Vec::new();
        fill(&mut pages);
        let mut made = Prepared::default();
        // The fetcher keeps its lock for minutes at a time, and nothing can be claimed meanwhile.
        // Pages claimed before that keep the exports going, and do not wait for its lock.
        let locked = |pages: &[(String, bool)]| work.fetching() && !pages.is_empty();
        let (mut busy, mut dry) = (false, false);
        if short(&pages) > 0 && !locked(&pages) {
            let _one = work.claiming.lock().await;
            // Pages may have been claimed ahead meanwhile, or the lock found busy.
            fill(&mut pages);
            // An export may outlast the fetcher's two minutes, and the answer still counts.
            busy = work.ahead.busy.get();
            if pages.is_empty() {
                // It is for the slice that has nothing to send.
                work.ahead.busy.set(false);
            }
            let short = short(&pages);
            // An error of the claims ahead ends this hold.
            if short > 0 && !busy && !work.ahead.failed.get() {
                let claimed;
                (claimed, busy) = self.claim(refill, work, short, 0).await?;
                dry = !busy && claimed.len() < short;
                // Claims without a page to export are no sign of an empty queue.
                made.taken = claimed.len() - self.stock(work, &claimed)?;
                fill(&mut pages);
            }
        }
        // A queue that had too little for this slice has nothing for the next ones.
        if room > 0 && refill.claim_ahead > 0 && !dry && !locked(&pages) {
            let drawn = work.ahead.drawn.take().unwrap_or(0) + new(&pages);
            work.ahead.drawn.set(Some(drawn));
            work.ahead.wake.notify_one();
        }
        made.taken += pages.len();
        made.new = new(&pages);
        // The queue may have a page twice. The slice that has it may be on its way out, and
        // another export would write over its files.
        pages.retain(|(page, _)| !work.prepared.borrow().contains(page));
        let asked: Vec<(String, bool, rules::Claim)> = {
            let claims = work.claims.borrow();
            let now = host::now();
            let mut asked = Vec::new();
            for (page, counted) in pages {
                let claim = claims.get(&page).context("a page without its claim")?;
                // The hold may have begun long ago.
                if claim.usable(now) {
                    asked.push((page, counted, claim.clone()));
                }
            }
            asked
        };
        // Nothing goes out, and nothing else waits.
        let locked =
            |ready: &[Ready]| busy && ready.is_empty() && work.waiting.borrow().new.is_empty();
        if asked.is_empty() {
            made.busy = locked(&made.ready);
            return Ok(made);
        }
        self.go()?;
        let bases: Vec<String> = asked.iter().map(|(_, _, c)| c.scan_base.clone()).collect();
        let store = Pushed {
            runner: work.host.runner,
            settings: work.settings,
            go: &|| {
                self.go()?;
                work.host.check()
            },
        };
        // A page that has a job must go out with the scan that its job was made from (#1698).
        let made_from = work.view.journaled_scans(work.journals);
        let counted = asked.iter().filter(|(_, counted, _)| *counted);
        let journaled = counted
            .filter_map(|(page, _, c)| {
                let digest = made_from.get(page.as_str())?;
                Some((c.scan_base.clone(), digest.clone()))
            })
            .collect();
        let mut scans = store.ready(&bases, &journaled).await?;
        let root = work.settings.controller.scans_root.trim_end_matches('/');
        let mut entries = Vec::new();
        let mut lost = None;
        let mut missing = 0;
        for (page, counted, claim) in asked {
            let mut entry = Entry {
                page: page.clone(),
                message: claim.message,
                item: None,
                scan: None,
                release: false,
                source_truncated: None,
                pushed_to: None,
            };
            let scan = scans
                .remove(&claim.scan_base)
                .context("a scan is unaccounted for")?;
            match scan {
                Scan::Found(scan) => {
                    // As the tick's own claims have it.
                    entry.scan = Some(format!("{root}/{scan}"));
                    entry.pushed_to = work.settings.controller.pushed_to();
                    work.prepared.borrow_mut().insert(page.clone());
                    made.ready.push(Ready {
                        page,
                        batch: claim.batch,
                        scan,
                        counted,
                    });
                }
                // The page has a journal, so its claim must not be given up. Without its scan it
                // waits for a later hold, which looks again, and the others go on (#1698).
                Scan::Missing if counted => {
                    missing +=
                        self.scan_missing(&page, MISSING, "its journal and its claim are kept");
                    continue;
                }
                // So it does with another scan than its job was made from.
                Scan::Changed if counted => {
                    missing +=
                        self.scan_missing(&page, CHANGED, "its journal and its claim are kept");
                    continue;
                }
                _ if counted => {
                    lost = Some(page);
                    continue;
                }
                Scan::Changed => bail!("the scan push compared a page that has no job"),
                Scan::Missing => {
                    missing += self.scan_missing(&page, MISSING, "its claim is given back");
                    entry.release = true;
                    made.gone += 1;
                }
                Scan::Truncated(why) => {
                    entry.source_truncated = Some(why);
                    made.gone += 1;
                }
            }
            entries.push(entry);
        }
        if missing > 0 {
            store::scans_missing(self.db, work.hold, missing).await?;
        }
        self.record(work, entries, false).await?;
        // Before the export: a tick that finds the new journals finds their claims too.
        write_handover(&refill.handover, &work.fence.plan, &work.entries.borrow())?;
        if let Some(page) = lost {
            return stop(format!(
                "{page} has a prepared journal and a scan that was cut short"
            ));
        }
        made.busy = locked(&made.ready);
        Ok(made)
    }

    /// Nothing is fetched again for it: the page goes out once the scan store has the scan.
    /// Returns how many pages to add to the count: none if this worker has it already.
    fn scan_missing(&self, page: &str, why: &str, kept: &str) -> i32 {
        let new = self.missing.borrow_mut().insert(page.to_owned());
        if new {
            let plan = self.plan.plan.as_str();
            tracing::warn!(plan, page, why, kept, "the page is set aside for its scan");
        }
        new.into()
    }

    async fn send(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        out: Out<'_>,
    ) -> anyhow::Result<Sent> {
        self.go()?;
        let last_try = matches!(out, Out::LastTry(_));
        match out {
            Out::Exported(mut jobs) | Out::LastTry(mut jobs) => {
                let now = host::now();
                jobs.retain(|j| Self::usable(work, j.page(), now));
                if jobs.is_empty() {
                    return Ok(Sent::default());
                }
                let pages: Vec<String> = jobs.iter().map(|j| j.page().to_owned()).collect();
                let (slice, others) = self
                    .db
                    .transaction(async |t| {
                        let others = ledger::take_pages(t, work.fence, &pages).await?;
                        let mine: Vec<String> = pages
                            .iter()
                            .filter(|p| !others.contains(p))
                            .cloned()
                            .collect();
                        Ok((store::add_slice(t, work.hold, None, &mine).await?, others))
                    })
                    .await?;
                let jobs: Vec<&Journal> = jobs
                    .into_iter()
                    .filter(|j| !others.iter().any(|page| page == j.page()))
                    .collect();
                self.submit(refill, work, slice, &jobs, true, last_try)
                    .await
            }
            Out::Made(Slice { slice, jobs, whole }) => {
                let none = jobs.is_empty();
                let jobs: Vec<&Journal> = jobs.iter().collect();
                let sent = self
                    .submit(refill, work, slice, &jobs, whole, false)
                    .await?;
                Ok(Sent {
                    refused: !none && sent.pages + sent.settled + sent.left == 0,
                    ..sent
                })
            }
        }
    }

    fn usable(work: &Work<'_, R>, page: &str, now: f64) -> bool {
        work.claims
            .borrow()
            .get(page)
            .is_some_and(|claim| claim.usable(now))
    }

    /// Reserves room for the new pages, exports all, and says which jobs the journals then have.
    /// `send` submits them.
    async fn export(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        mut ready: Vec<Ready>,
    ) -> anyhow::Result<Made> {
        let now = host::now();
        ready.retain(|r| Self::usable(work, &r.page, now));
        if ready.is_empty() {
            return Ok(Made::default());
        }
        let all = ready.len();
        let pages: Vec<String> = ready.iter().map(|r| r.page.clone()).collect();
        let new: BTreeSet<String> = ready
            .iter()
            .filter(|r| !r.counted)
            .map(|r| r.page.clone())
            .collect();
        let (slice, mine, reservation, full) = self
            .db
            .transaction(async |t| {
                // The room's lock goes before the pages', as the ledger has it.
                let mut room = if new.is_empty() {
                    None
                } else {
                    Some(ledger::open_room(t, work.fence, &work.room).await?)
                };
                let others = ledger::take_pages(t, work.fence, &pages).await?;
                let (mut fresh, mut mine): (Vec<String>, Vec<String>) = pages
                    .iter()
                    .filter(|p| !others.contains(p))
                    .cloned()
                    .partition(|p| new.contains(p));
                let mut reservation = None;
                let mut over = Vec::new();
                if let Some(room) = &mut room {
                    let fit = room
                        .left(Resource::Workunits)
                        .min(room.left(Resource::Journals));
                    over = fresh.split_off(fresh.len().min(fit.max(0) as usize));
                    ledger::give_pages(t, work.fence, &over).await?;
                    let units = fresh.len() as i64;
                    if units > 0 {
                        let want = Amounts::from([
                            (Resource::Workunits, units),
                            (Resource::Journals, units),
                        ]);
                        reservation = Some(
                            room.reserve(t, &want, "refill")
                                .await?
                                .context("the room was there a moment ago")?,
                        );
                    }
                }
                mine.extend(fresh);
                let slice = if mine.is_empty() {
                    None
                } else {
                    Some(store::add_slice(t, work.hold, reservation, &mine).await?)
                };
                Ok((slice, mine, reservation, !over.is_empty()))
            })
            .await?;
        let Some(slice) = slice else {
            return Ok(Made {
                full,
                ..Made::default()
            });
        };
        let among: BTreeSet<String> = mine.into_iter().collect();
        ready.retain(|r| among.contains(&r.page));
        let mut exported = Ok(());
        for vars in rules::exports(work.settings, work.journals, &ready) {
            exported = match self.go() {
                Ok(()) => work.host.export(&vars).await,
                stopped => stopped,
            };
            if exported.is_err() {
                break;
            }
        }
        self.go()?;
        // With those of the hold's first read, of which `from` is before the start. One that the
        // archive took since is still among them, as finished as it was.
        let mut journals = work.journals.clone();
        journals.extend(work.host.journals_within(work.from.elapsed()).await?);
        // A page given back on a journal that was missed would be read again, as a second job. So a
        // read of all of them decides.
        if exported.is_ok() && rules::passed_over(&journals, &among) != rules::PassedOver::default()
        {
            journals = work.host.journals().await?;
        }
        let jobs = work
            .view
            .unsent(&journals, &work.claims.borrow(), now, Some(&among))?;
        tracing::info!(slice, asked = all, exported = jobs.len(), "exported");
        // After a failed export a page without a job may still get its journal: the next hold looks
        // it up.
        let passed = match exported {
            Ok(()) => rules::passed_over(&journals, &among),
            Err(_) => rules::PassedOver::default(),
        };
        let unused = passed.pages.iter().filter(|p| new.contains(*p)).count();
        self.give_back(refill, work, &passed.pages, reservation, unused)
            .await?;
        let whole = exported.is_ok() && jobs.len() + passed.pages.len() == among.len();
        let error = match exported {
            Err(error) => Some(error),
            // The tick stops for these too: such a journal would count as backlog for good.
            Ok(()) if !passed.prepared.is_empty() => Some(anyhow::anyhow!(
                "the export passed over {}, which has a prepared journal: reconcile the journal",
                passed.prepared.join(", ")
            )),
            // When all were passed over, the next pages may well have jobs.
            Ok(()) if jobs.is_empty() && passed.pages.len() != among.len() => {
                Some(anyhow::anyhow!("an export made no job"))
            }
            Ok(()) => None,
        };
        Ok(Made {
            slice: Some(Slice {
                slice,
                jobs: jobs.into_iter().cloned().collect(),
                whole,
            }),
            settled: passed.pages.len(),
            unused,
            full,
            error,
        })
    }

    /// Gives back pages that the export passed over, as `prepare` does those without a scan: each was
    /// answered in the ledger after its claim, or is a column-cut re-read that is not this plan's.
    /// The tick no longer renews their leases. The next claim deletes the message of an answered
    /// page, and a plan that may read the other claims it. `unused` of them are new, with room in
    /// the `reservation`: the export has ended, so no job can use it any more.
    async fn give_back(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        pages: &[String],
        reservation: Option<i64>,
        unused: usize,
    ) -> anyhow::Result<()> {
        if pages.is_empty() {
            return Ok(());
        }
        tracing::info!(
            ?pages,
            "the export made no job for them, its log says why: given back"
        );
        let entries = {
            let claims = work.claims.borrow();
            pages
                .iter()
                .map(|page| {
                    let claim = claims.get(page).context("a page without its claim")?;
                    Ok(Entry {
                        page: page.clone(),
                        message: claim.message.clone(),
                        item: None,
                        scan: None,
                        release: true,
                        source_truncated: None,
                        pushed_to: None,
                    })
                })
                .collect::<anyhow::Result<Vec<_>>>()?
        };
        self.record(work, entries, false).await?;
        write_handover(&refill.handover, &work.fence.plan, &work.entries.borrow())?;
        self.db
            .transaction(async |t| {
                if let Some(reservation) = reservation.filter(|_| unused > 0) {
                    let units = unused as i64;
                    let units =
                        Amounts::from([(Resource::Workunits, units), (Resource::Journals, units)]);
                    ledger::unused(t, work.fence, reservation, &units).await?;
                }
                ledger::give_pages(t, work.fence, pages).await
            })
            .await?;
        Ok(())
    }

    /// Submits the slice's jobs, and says what became of them. After an error, and when the slice
    /// is not `whole`, its end is looked up by the next hold. On their `last_try` the host settles
    /// the jobs that it refuses again.
    async fn submit(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        slice: i64,
        jobs: &[&Journal],
        whole: bool,
        last_try: bool,
    ) -> anyhow::Result<Sent> {
        let mut refused = BTreeSet::new();
        let mut settled = BTreeSet::new();
        let mut left = BTreeSet::new();
        let mut units = work.view.units(jobs)?;
        if last_try {
            // Each alone: one job's reason must not end another.
            for (_, units) in &mut units {
                *units = units.concat().into_iter().map(|id| vec![id]).collect();
            }
        }
        if !units.is_empty() {
            self.go()?;
            let ids: Vec<String> = units.iter().flat_map(|(_, units)| units.concat()).collect();
            store::submitting(self.db, work.fence, slice, &ids).await?;
            let pages: BTreeMap<&str, &str> =
                jobs.iter().map(|j| (j.job.id.as_str(), j.page())).collect();
            let steps = units
                .iter()
                .flat_map(|(pin, units)| rules::steps(units).into_iter().map(|step| (*pin, step)));
            for (pin, mut step) in steps {
                self.go()?;
                // The export and the steps before took their time. The tick renews these claims,
                // and a later hold submits the jobs.
                let now = host::now();
                step.retain(|unit| {
                    let usable = unit
                        .iter()
                        .all(|id| Self::usable(work, pages[id.as_str()], now));
                    if !usable {
                        left.extend(unit.iter().cloned());
                    }
                    usable
                });
                if self.all_refused(refill) {
                    left.extend(step.drain(..).flatten().cloned());
                }
                if step.is_empty() {
                    continue;
                }
                let ids = step.concat();
                let not_sent = if last_try {
                    match work.host.submit_or_give_up(pin, &ids).await? {
                        Some(not_sent) => not_sent,
                        None => {
                            store::put_off(self.db, work.fence, &ids).await?;
                            left.extend(ids);
                            continue;
                        }
                    }
                } else {
                    work.host.submit(pin, &step).await?
                };
                self.note(refill, work, &not_sent, &ids).await?;
                if last_try {
                    let given_up = &not_sent.given_up;
                    store::end_refusals(self.db, work.fence, given_up, "given_up").await?;
                    let kept = not_sent.lasting.iter().map(|r| r.job.clone());
                    let kept: Vec<_> = kept.filter(|id| !given_up.contains(id)).collect();
                    store::end_refusals(self.db, work.fence, &kept, "kept").await?;
                }
                settled.extend(not_sent.given_up);
                refused.extend(not_sent.refused);
                settled.extend(not_sent.settled);
            }
        }
        if !refused.is_empty() || !settled.is_empty() {
            tracing::warn!(
                slice,
                ?refused,
                ?settled,
                "the BOINC host submitted not every job"
            );
        }
        if !left.is_empty() {
            tracing::info!(slice, jobs = left.len(), "left to a later hold");
        }
        let among =
            |ids: &BTreeSet<String>| jobs.iter().filter(|j| ids.contains(&j.job.id)).count();
        let settled_now = among(&settled);
        let taken = jobs.len() - left.len() - among(&refused.union(&settled).cloned().collect());
        let pages: Vec<String> = jobs.iter().map(|j| j.page().to_owned()).collect();
        self.db
            .transaction(async |t| {
                ledger::give_pages(t, work.fence, &pages).await?;
                store::sent(t, slice, taken, whole).await
            })
            .await?;
        Ok(Sent {
            pages: taken,
            settled: settled_now,
            left: left.len(),
            refused: false,
        })
    }
}
