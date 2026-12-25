//! The refill worker for a plan it owns: it claims, exports and submits
//! (`docs/boinc/server/controller-workers-design.md`, stage 4).
//!
//! One job is a run of *holds*. A hold takes the locks, reads the inventory and the journals once,
//! settles what earlier work left, and then makes a few slices ready, exports and submits them:
//! while one slice is exported and submitted, the next one is claimed and its scans are put in
//! place. The locks are given back between holds, so ticks and other workers get their turn. The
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
use std::io::Write;
use std::path::Path;
use std::time::{Duration, Instant};

use anyhow::{bail, ensure, Context};
use serde::{Deserialize, Serialize};

use crate::admission::Admission;
use crate::config::{Plan, Refill};
use crate::db::Db;
use crate::host::{self, Host, Runner, RENEW};
use crate::jobs::{self, Claimed};
use crate::ledger::{self, Amounts, Fence, Mode, Resource};
use crate::rules::{self, stop, Claims, Entry, Journal, Journals, Limits, Ready, View};
use crate::scans::{Pushed, Scan, ScanStore};
use crate::settings::Settings;
use crate::status::StatusPage;
use crate::store::{self, Numbered, Waits};

/// How long the job and the place under the plan's lease last without a renewal.
pub(crate) const STAY: Duration = Duration::from_secs(120);
/// The longest wait for the tick lock, and then for the admission lock.
const LOCK_WAIT: Duration = Duration::from_secs(900);
/// Between two holds, for a tick that waits for the same locks.
const BETWEEN: Duration = if cfg!(test) {
    Duration::from_millis(5)
} else {
    Duration::from_secs(5)
};
/// Why a hold did nothing: the ledger holds nothing in its shadow mode.
pub(crate) const IN_SHADOW: &str = "ledger_in_shadow";
/// The host's claim step takes no more.
const CLAIM_MOST: usize = 500;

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
    /// Why the last hold did nothing.
    pub ended: &'static str,
}

/// Ends [`Runner::keep`].
struct Kept<'a, R: Runner>(&'a R);

impl<R: Runner> Drop for Kept<'_, R> {
    fn drop(&mut self) {
        self.0.keep(None);
    }
}

enum Hold {
    /// It got on, and there may be more: this many pages submitted.
    Done(usize),
    Nothing(&'static str),
}

pub struct Worker<'a, R> {
    pub db: &'a Db,
    pub page: &'a StatusPage,
    pub runner: &'a R,
    pub job: &'a Claimed,
    pub plan: &'a Plan,
    pub who: &'a str,
    /// Set from outside to stop the worker after its running steps.
    pub stopping: &'a Cell<bool>,
    lost: Cell<bool>,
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
fn read_handover(path: &Path, plan: &str) -> anyhow::Result<Vec<Numbered>> {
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
async fn tick_lock(path: &Path, at_most: Duration) -> anyhow::Result<Option<File>> {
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
    host: &'w Host<'w, R>,
    settings: &'w Settings,
    fence: &'w Fence,
    hold: i64,
    view: View<'w>,
    journals: &'w Journals,
    room: ledger::Inventory,
    claims: RefCell<Claims>,
    /// Not taken by the tick yet: what the hand-over file has.
    entries: RefCell<Vec<Numbered>>,
    /// Claimed pages of earlier holds and of the tick, to be exported first.
    waiting: RefCell<VecDeque<String>>,
}

#[derive(Default)]
struct Prepared {
    ready: Vec<Ready>,
    /// Pages looked at, ready or not.
    taken: usize,
    /// Of those, the ones without a scan to read: they are not asked for again.
    gone: usize,
    /// The fetcher had its lock, so the claim took nothing.
    busy: bool,
}

/// What goes out while the next slice is prepared.
enum Out<'j> {
    /// Jobs exported earlier that BOINC does not have.
    Exported(Vec<&'j Journal>),
    Ready(Vec<Ready>),
}

impl Out<'_> {
    fn is_empty(&self) -> bool {
        match self {
            Self::Exported(jobs) => jobs.is_empty(),
            Self::Ready(pages) => pages.is_empty(),
        }
    }
}

struct Sent {
    pages: usize,
    /// Not every page fitted under the caps.
    full: bool,
}

impl<'a, R: Runner> Worker<'a, R> {
    pub fn new(
        db: &'a Db,
        page: &'a StatusPage,
        runner: &'a R,
        job: &'a Claimed,
        plan: &'a Plan,
        who: &'a str,
        stopping: &'a Cell<bool>,
    ) -> Self {
        Self {
            db,
            page,
            runner,
            job,
            plan,
            who,
            stopping,
            lost: Cell::new(false),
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
                ended: "",
            };
            loop {
                self.go()?;
                done.holds += 1;
                match self.hold(refill).await? {
                    Hold::Done(pages) => done.submitted += pages,
                    Hold::Nothing(why) => {
                        done.ended = why;
                        return Ok(done);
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
            let fence = self.fence.borrow().clone();
            let kept = async {
                Ok::<_, anyhow::Error>(
                    jobs::heartbeat(self.db, self.job, STAY).await?
                        && match &fence {
                            Some(fence) => ledger::stay(self.db, fence, STAY).await?,
                            None => true,
                        },
                )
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
        Ok(settings)
    }

    /// Why no hold may start.
    fn paused(refill: &Refill, settings: &Settings) -> anyhow::Result<Option<&'static str>> {
        if settings.drain {
            return Ok(Some("draining"));
        }
        if refill.paused.try_exists()? {
            return Ok(Some("timers_paused"));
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

    async fn hold(&self, refill: &Refill) -> anyhow::Result<Hold> {
        ensure!(refill.live, "the plan is not live");
        if !refill.bad_job_gate_live {
            return Ok(Hold::Nothing("no_bad_job_gate"));
        }
        let settings = self.settings(refill)?;
        if let Some(why) = Self::paused(refill, &settings)? {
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
            let hold = store::start_hold(self.db, &fence, self.job.low_period).await?;
            let mut waits = Waits::default();
            let done = self
                .locked(refill, &settings, &fence, hold, &mut waits)
                .await;
            let outcome = match &done {
                Ok(Hold::Done(_)) => "done".to_owned(),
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
        let ticks = tick_lock(&refill.tick_lock, LOCK_WAIT).await?;
        waits.tick_lock = Some(from.elapsed().as_secs_f64());
        let _ticks = ticks.context("the tick lock stayed taken")?;
        self.go()?;
        let from = Instant::now();
        let admission =
            Admission::acquire(&refill.admission_lock, refill.priority, LOCK_WAIT).await?;
        waits.admission = Some(from.elapsed().as_secs_f64());
        let admission = admission.context("the admission lock stayed taken")?;
        self.runner.keep(Some(admission.share()?));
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
        let from = Instant::now();
        // Another holder of the locks may have paused the timers meanwhile.
        if let Some(why) = Self::paused(refill, settings)? {
            return Ok(Hold::Nothing(why));
        }
        let ticket = ledger::ticket(self.db).await?;
        let (inventory, journals, apps) =
            tokio::join!(host.inventory(), host.journals(), self.page.read());
        let (inventory, journals) = (inventory?, journals?);
        let counts = apps?;
        let counts = counts.get(&self.plan.app);
        // After the journals: a job whose journal is gone is in the state by then.
        let state = |dir: &Path| {
            let path = dir.join("state.json");
            let text = std::fs::read_to_string(&path)
                .with_context(|| format!("reading {}", path.display()))?;
            rules::State::parse(&text).with_context(|| format!("in {}", path.display()))
        };
        let own = state(&refill.state_dir)?;
        own.check(settings)?;
        let mut archived: BTreeSet<String> = own.archived().cloned().collect();
        for sibling in &settings.siblings {
            archived.extend(state(sibling)?.archived().cloned());
        }
        let taken = own.merged()?;
        let left = store::sync(
            self.db,
            fence,
            &read_handover(&refill.handover, &fence.plan)?,
            taken,
        )
        .await?;
        let mut claims = Claims::new(&own, archived, host::now());
        for (_, entry) in &left.entries {
            claims.apply(entry)?;
        }
        let view = View {
            settings,
            inventory: &inventory,
            state: &own,
        };
        let mut work = Work {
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
            entries: RefCell::new(left.entries),
            waiting: RefCell::default(),
        };
        if let Some(nonce) = left.claim {
            self.claimed(&work, &nonce).await?;
        }
        write_handover(&refill.handover, &fence.plan, &work.entries.borrow())?;
        waits.reading = Some(from.elapsed().as_secs_f64());

        work.view.consistent(&journals)?;
        self.reconcile(&work).await?;
        let limits = work.view.limits(&journals, counts);
        let settled = self.settle(&work).await?;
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
        self.slices(refill, &work, &limits).await
    }

    /// Looks up how the submits that an earlier worker or hold did not see the end of ended. The
    /// locks are held and every older step has ended, so nothing changes under it.
    async fn reconcile(&self, work: &Work<'_, R>) -> anyhow::Result<()> {
        for slice in store::open_slices(self.db, &work.fence.plan).await? {
            let sent = slice
                .jobs
                .iter()
                .flatten()
                .filter(|job| work.view.sent(work.journals, job))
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
                    store::settled(t, slice.id, sent, true).await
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
        let cap = work.settings.refill_cap;
        // Their journals are counted already, so past a cap only the excess has to wait.
        let mut exported = if limits.no_submit {
            Vec::new()
        } else {
            work.view
                .unsent(work.journals, &work.claims.borrow(), None)?
        };
        let fit = exported.len() as i64 + limits.plan_room.min(limits.global_room);
        exported.truncate(fit.clamp(0, cap) as usize);
        let left = limits
            .plan_room
            .min(limits.global_room)
            .min(limits.journal_room)
            .min(cap - exported.len() as i64)
            .min((refill.hold_slices * refill.slice_pages) as i64);
        let mut left = if limits.closed.is_some() {
            0
        } else {
            left.max(0) as usize
        };
        let mut why = limits.closed.unwrap_or("dry");
        if left > 0 {
            *work.waiting.borrow_mut() = work
                .view
                .waiting(work.journals, &work.claims.borrow())?
                .into();
        }
        let (mut pages, mut settled) = (0, 0);
        let mut out = Out::Exported(exported);
        loop {
            let beside = !out.is_empty();
            let (next, sent) = tokio::join!(
                self.prepare(refill, work, left.min(refill.slice_pages)),
                self.send(work, out)
            );
            // Both ended, so neither error leaves a step running.
            let sent = sent?;
            let next = next?;
            pages += sent.pages;
            settled += next.gone;
            left = if sent.full { 0 } else { left };
            // One more look at the queues, when only the lock kept the claim from them.
            let again = next.busy && beside && !sent.full;
            if next.busy && !again {
                why = "claims_locked";
            }
            if sent.full {
                why = "ledger_full";
                break;
            }
            if next.taken == 0 && !again {
                break;
            }
            left = left.saturating_sub(next.taken);
            out = Out::Ready(next.ready);
        }
        if pages == 0 && settled == 0 {
            return Ok(Hold::Nothing(why));
        }
        Ok(Hold::Done(pages))
    }

    /// Records the entries, and takes them into the claims.
    async fn record(
        &self,
        work: &Work<'_, R>,
        entries: Vec<Entry>,
        claimed: bool,
    ) -> anyhow::Result<()> {
        let entries = store::append(self.db, work.fence, entries, claimed).await?;
        for (_, entry) in &entries {
            work.claims.borrow_mut().apply(entry)?;
        }
        work.entries.borrow_mut().extend(entries);
        Ok(())
    }

    /// Records what the claim step of `nonce` took. None when its summary is gone: the leases of
    /// what it may have taken run out by themselves.
    async fn claimed(
        &self,
        work: &Work<'_, R>,
        nonce: &str,
    ) -> anyhow::Result<Option<(Vec<String>, bool)>> {
        let found = work.host.claimed(nonce).await?;
        let (entries, busy) = match found {
            Some(found) => (
                found
                    .claims
                    .into_iter()
                    .map(Entry::claimed)
                    .collect::<anyhow::Result<Vec<_>>>()?,
                Some(found.sync_lock_busy),
            ),
            None => (Vec::new(), None),
        };
        let pages = entries.iter().map(|e| e.page.clone()).collect();
        self.record(work, entries, true).await?;
        Ok(busy.map(|busy| (pages, busy)))
    }

    /// Claims pages and puts their scans in place, up to `want` with those that wait already.
    async fn prepare(
        &self,
        refill: &Refill,
        work: &Work<'_, R>,
        want: usize,
    ) -> anyhow::Result<Prepared> {
        let mut pages: Vec<String> = {
            let mut waiting = work.waiting.borrow_mut();
            let most = want.min(waiting.len());
            waiting.drain(..most).collect()
        };
        let mut made = Prepared {
            taken: pages.len(),
            ..Prepared::default()
        };
        let more = (want - pages.len()).min(CLAIM_MOST);
        if more > 0 {
            self.go()?;
            let nonce = host::nonce()?;
            store::claiming(self.db, work.fence, &nonce).await?;
            let ran = work.host.claim(&nonce, more).await;
            // A failed step may have taken pages: they are recorded first.
            let claimed = self.claimed(work, &nonce).await;
            write_handover(&refill.handover, &work.fence.plan, &work.entries.borrow())?;
            ran?;
            let (new, busy) = claimed?.context("the claim left no summary")?;
            made.busy = busy && new.is_empty();
            made.taken += new.len();
            let new: BTreeSet<String> = new.into_iter().collect();
            pages.extend(
                work.view
                    .waiting(work.journals, &work.claims.borrow())?
                    .into_iter()
                    .filter(|page| new.contains(page)),
            );
        }
        if pages.is_empty() {
            return Ok(made);
        }
        self.go()?;
        let asked: Vec<(String, rules::Claim)> = {
            let claims = work.claims.borrow();
            let mut asked = Vec::new();
            for page in pages {
                let claim = claims.get(&page).context("a page without its claim")?;
                asked.push((page, claim.clone()));
            }
            asked
        };
        let bases: Vec<String> = asked.iter().map(|(_, c)| c.scan_base.clone()).collect();
        let store = Pushed {
            runner: work.host.runner,
            settings: work.settings,
        };
        let mut scans = store.ready(&bases).await?;
        let mut entries = Vec::new();
        for (page, claim) in asked {
            let mut entry = Entry {
                page: page.clone(),
                message: claim.message,
                item: None,
                scan: None,
                release: false,
                source_truncated: None,
            };
            match scans
                .remove(&claim.scan_base)
                .context("a scan is unaccounted for")?
            {
                Scan::Found(scan) => {
                    entry.scan = Some(scan.clone());
                    made.ready.push(Ready {
                        page,
                        batch: claim.batch,
                        scan,
                    });
                }
                Scan::Missing => {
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
        self.record(work, entries, false).await?;
        // Before the export: a tick that finds the new journals finds their claims too.
        write_handover(&refill.handover, &work.fence.plan, &work.entries.borrow())?;
        Ok(made)
    }

    async fn send(&self, work: &Work<'_, R>, out: Out<'_>) -> anyhow::Result<Sent> {
        if out.is_empty() {
            return Ok(Sent {
                pages: 0,
                full: false,
            });
        }
        self.go()?;
        match out {
            Out::Exported(jobs) => {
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
                self.submit(work, slice, &jobs)
                    .await
                    .map(|pages| Sent { pages, full: false })
            }
            Out::Ready(ready) => self.export(work, ready).await,
        }
    }

    /// Reserves room for the pages, exports them, and submits the jobs the journals then have.
    async fn export(&self, work: &Work<'_, R>, mut ready: Vec<Ready>) -> anyhow::Result<Sent> {
        let all = ready.len();
        let pages: Vec<String> = ready.iter().map(|r| r.page.clone()).collect();
        let (slice, mine) = self
            .db
            .transaction(async |t| {
                // The room's lock goes before the pages', as the ledger has it.
                let mut room = ledger::open_room(t, work.fence, &work.room).await?;
                let others = ledger::take_pages(t, work.fence, &pages).await?;
                let mut mine: Vec<String> = pages
                    .iter()
                    .filter(|p| !others.contains(p))
                    .cloned()
                    .collect();
                let fit = room
                    .left(Resource::Workunits)
                    .min(room.left(Resource::Journals));
                let over = mine.split_off(mine.len().min(fit as usize));
                ledger::give_pages(t, work.fence, &over).await?;
                if mine.is_empty() {
                    return Ok((None, (mine, !over.is_empty())));
                }
                let units = mine.len() as i64;
                let want =
                    Amounts::from([(Resource::Workunits, units), (Resource::Journals, units)]);
                let reservation = room
                    .reserve(t, &want, "refill")
                    .await?
                    .context("the room was there a moment ago")?;
                let slice = store::add_slice(t, work.hold, Some(reservation), &mine).await?;
                Ok((Some(slice), (mine, !over.is_empty())))
            })
            .await?;
        let (mine, full) = mine;
        let Some(slice) = slice else {
            return Ok(Sent { pages: 0, full });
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
        // A failed export may have made some of its jobs, and those are as good as any.
        let journals = work.host.journals().await?;
        let jobs = work
            .view
            .unsent(&journals, &work.claims.borrow(), Some(&among))?;
        tracing::info!(slice, asked = all, exported = jobs.len(), "exported");
        let pages = self.submit(work, slice, &jobs).await?;
        exported?;
        if pages == 0 {
            return stop("an export made no job");
        }
        Ok(Sent { pages, full })
    }

    /// Submits the slice's jobs. After an error its end is looked up by the next hold.
    async fn submit(
        &self,
        work: &Work<'_, R>,
        slice: i64,
        jobs: &[&Journal],
    ) -> anyhow::Result<usize> {
        let units = work.view.units(jobs)?;
        if !units.is_empty() {
            self.go()?;
            store::submitting(self.db, work.fence, slice, &units.concat()).await?;
            for step in rules::steps(&units) {
                self.go()?;
                work.host.submit(&step).await?;
            }
        }
        let pages: Vec<String> = jobs.iter().map(|j| j.page().to_owned()).collect();
        self.db
            .transaction(async |t| {
                ledger::give_pages(t, work.fence, &pages).await?;
                store::settled(t, slice, jobs.len(), units.is_empty()).await
            })
            .await?;
        Ok(jobs.len())
    }
}
