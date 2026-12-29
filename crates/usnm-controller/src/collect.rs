//! The collect worker: it publishes the finished pages of a plan that is handed to it, beside the
//! plan's tick (`docs/boinc/server/controller-collect-worker.md`).
//!
//! Its work is a run of *holds*. A hold takes the locks, reads the inventory and the journals once,
//! and then brings one group of jobs after another to the hand-off store and publishes it, with the
//! same two steps as the tick, in one or more lanes side by side. The locks are given back between holds, so that whoever needs the
//! tick lock alone gets it.
//!
//! The worker keeps no state. A step that was cut off left the journals of what it did not finish
//! as they were, and the next hold finds those jobs again.

use std::cell::{Cell, RefCell};
use std::collections::BTreeSet;
use std::path::Path;
use std::time::{Duration, Instant};

use anyhow::{ensure, Context};

use crate::config::{most_lanes, Collect, Plan};
use crate::host::{Host, Runner, RENEW};
use crate::live::{read_handover, tick_lock, Kept, BETWEEN, LOOK, TICK_LOCK_WAIT};
use crate::rules::{Claims, Entry, Journal, State, View, STEP_IDS};
use crate::settings::Settings;

/// A hold begins no further group after this, unless it has done none: a slow reading does not
/// keep the worker from collecting. The next hold has a new inventory.
const HOLD_MOST: Duration = Duration::from_secs(20 * 60);

/// The wait after a hold with a failed step, unless other results wait: a job that fails every
/// time is not tried at every look.
const AFTER_FAILURE: Duration = Duration::from_secs(5 * 60);

/// A look reads the inventory and every plan's journals. After one that leaves nothing to go on
/// with, the plan rests for this many times what the reading took, so that the worker spends at
/// most about a tenth of its time reading.
const REST: u32 = 10;
/// The longest such rest.
const REST_MOST: Duration = Duration::from_secs(15 * 60);

/// What a hold did.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Collected {
    pub groups: usize,
    /// Groups of which a step failed. Some of their jobs may be published all the same.
    pub failed: usize,
    /// Jobs in all those groups.
    pub tried: usize,
    /// Jobs with a result that no group of this hold had.
    pub left: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Hold {
    Done(Collected),
    /// Why it did nothing.
    Nothing(&'static str),
}

impl Hold {
    /// Whether the next hold need not wait for new results.
    fn goes_on(self) -> bool {
        matches!(self, Self::Done(c) if c.left > 0 && c.failed < c.groups)
    }
}

pub struct Worker<'a, R> {
    runner: &'a R,
    plan: &'a Plan,
    collect: &'a Collect,
    /// Set from outside to stop the worker after its running step.
    stopping: &'a Cell<bool>,
    /// The last job tried. The next group begins after it, so jobs that fail every time do not
    /// keep the others waiting.
    after: RefCell<String>,
    /// How long the last hold read for.
    reading: Cell<Duration>,
    /// Whether no step of an earlier worker is left in any lane.
    drained: Cell<bool>,
}

impl<'a, R: Runner> Worker<'a, R> {
    pub fn new(
        runner: &'a R,
        plan: &'a Plan,
        collect: &'a Collect,
        stopping: &'a Cell<bool>,
    ) -> Self {
        Self {
            runner,
            plan,
            collect,
            stopping,
            after: RefCell::default(),
            reading: Cell::default(),
            drained: Cell::default(),
        }
    }

    /// Gives the plan one hold after another, with a wait between them.
    async fn run(&self, poll: Duration, once: bool) -> anyhow::Result<()> {
        let plan = &self.plan.plan;
        // Why the last hold did nothing: said once and not at every look.
        let mut said = "";
        loop {
            let held = self.hold().await;
            let until = Instant::now() + self.wait(held.as_ref().ok().copied(), poll);
            let mut failed = None;
            match held {
                Ok(Hold::Nothing(why)) => {
                    if why != said {
                        tracing::info!(plan, why, "nothing collected");
                    }
                    said = why;
                }
                Ok(Hold::Done(done)) => {
                    said = "";
                    if done.failed > 0 {
                        failed = Some(anyhow::anyhow!("a step of {plan} failed"));
                    }
                }
                Err(error) => {
                    said = "";
                    tracing::warn!(
                        plan,
                        error = format!("{error:#}"),
                        "the hold failed; trying again"
                    );
                    failed = Some(error.context(format!("collecting {plan}")));
                }
            }
            if once {
                return failed.map_or(Ok(()), Err);
            }
            loop {
                if self.stopping.get() {
                    return Ok(());
                }
                let left = until.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    break;
                }
                tokio::time::sleep(LOOK.min(left)).await;
            }
        }
    }

    /// How long the plan waits for its next hold.
    fn wait(&self, hold: Option<Hold>, poll: Duration) -> Duration {
        if hold.is_some_and(Hold::goes_on) {
            return BETWEEN;
        }
        let failed = match hold {
            Some(Hold::Done(done)) => done.failed > 0,
            Some(Hold::Nothing(_)) => false,
            None => true,
        };
        let least = if failed {
            AFTER_FAILURE
        } else {
            Duration::ZERO
        };
        let rest = (self.reading.get() * REST).min(REST_MOST);
        poll.max(least).max(rest)
    }

    /// Why the worker may not work now.
    fn idle(&self) -> anyhow::Result<Option<&'static str>> {
        if self.stopping.get() {
            return Ok(Some("stopping"));
        }
        if self.collect.paused.try_exists()? {
            return Ok(Some("timers_paused"));
        }
        // Several plans' holds could keep the shared tick lock taken for as long as the archive
        // waits for it. As the tick's wrapper, none begins or goes on while the archive is there.
        if archive_waits(&self.collect.archive_lock)? {
            return Ok(Some("archive_running"));
        }
        // A symlink is not the operator's file, as the tick's wrapper has it.
        match self.collect.side_by_side.symlink_metadata() {
            Ok(found) if found.is_file() => Ok(None),
            Ok(_) => Ok(Some("not_side_by_side")),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                Ok(Some("not_side_by_side"))
            }
            Err(error) => Err(error).context("the side-by-side file"),
        }
    }

    /// Takes the locks, outermost first, collects, and gives them back in the other order.
    pub async fn hold(&self) -> anyhow::Result<Hold> {
        self.reading.set(Duration::ZERO);
        if let Some(why) = self.idle()? {
            return Ok(Hold::Nothing(why));
        }
        let settings = Settings::collecting(
            &self.plan.plan,
            &self.plan.app,
            &read(&self.collect.controller_config)?,
            &read(&self.collect.flags)?,
        )?;
        // Without a wait, lanes that ask for the hand-off lock's gate at once refuse each other.
        ensure!(
            self.collect.lanes == 1 || settings.step_lock_wait_secs.is_some_and(|secs| secs > 0),
            "more than one lane needs --step-lock-wait-secs above 0"
        );
        let told = async {
            while !self.stopping.get() {
                tokio::time::sleep(LOOK).await;
            }
        };
        let ticks = tokio::select! {
            biased;
            () = told => return Ok(Hold::Nothing("stopping")),
            ticks = tick_lock(&self.collect.tick_lock, TICK_LOCK_WAIT) => ticks?,
        };
        let Some(ticks) = ticks else {
            return Ok(Hold::Nothing("tick_lock_busy"));
        };
        // A step that outlives a killed worker keeps the tick lock.
        self.runner
            .keep(Some([ticks.try_clone()?, ticks.try_clone()?]));
        let _kept = Kept(self.runner);
        // A worker that was cut off may have had more lanes. Taking a record over waits for the
        // step that its last holder left, so the first hold takes every lane's.
        let lanes = match self.drained.get() {
            true => self.collect.lanes,
            false => most_lanes(&self.plan.plan),
        };
        let host = Host::collecting(self.runner, &settings, lanes);
        host.acquire().await?;
        self.drained.set(true);
        let work = async {
            let done = self.locked(&host, &settings).await;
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

    async fn locked(&self, host: &Host<'_, R>, settings: &Settings) -> anyhow::Result<Hold> {
        // Another holder of the locks may have paused the timers meanwhile.
        if let Some(why) = self.idle()? {
            return Ok(Hold::Nothing(why));
        }
        let from = Instant::now();
        let (inventory, journals) = tokio::join!(host.inventory(), host.journals());
        self.reading.set(from.elapsed());
        let (inventory, journals) = (inventory?, journals?);
        // After the journals: a job whose journal is gone is in the state by then.
        let mut own = state(&self.collect.state_dir)?;
        own.check(settings)?;
        own.collection_is_the_workers()?;
        let siblings = settings
            .siblings
            .iter()
            .map(|dir| state(dir))
            .collect::<anyhow::Result<Vec<_>>>()?;
        let mut archived: BTreeSet<String> = own.archived().cloned().collect();
        archived.extend(siblings.iter().flat_map(|s| s.archived().cloned()));
        let claims = Claims::new(&own, archived);
        own.mark_elsewhere(&siblings, &journals, &claims);
        own.forget_reclaimed(&siblings, handed_over)?;
        let view = View {
            settings,
            inventory: &inventory,
            state: &own,
        };
        // Without the list, the results that need it wait for the next hold, and the others do not.
        let trust = match journals.values().any(Journal::waits_for_gold) {
            true => host.trust_list().await.unwrap_or_else(|error| {
                tracing::warn!(
                    plan = self.plan.plan,
                    error = format!("{error:#}"),
                    "no trust list: results kept for a gold report are left"
                );
                None
            }),
            false => None,
        };
        // Read or not, the list is part of the look that the next one waits for.
        self.reading.set(from.elapsed());
        let mut jobs = view.to_collect(&journals, trust.as_ref())?;
        if jobs.is_empty() {
            return Ok(Hold::Nothing("nothing_finished"));
        }
        let next = jobs.partition_point(|(id, _)| *id <= *self.after.borrow());
        let first = next % jobs.len();
        jobs.rotate_left(first);
        let reading_secs = from.elapsed().as_secs();
        let groups: Vec<_> = jobs
            .chunks(STEP_IDS)
            .take(self.collect.hold_groups)
            .collect();
        let turn = Turn {
            next: Cell::new(0),
            ended: RefCell::new(vec![false; groups.len()]),
            done: Cell::new(Collected {
                left: jobs.len(),
                ..Collected::default()
            }),
        };
        // Every lane ends by itself, also when another one failed: its step is not cut off.
        let lanes = (0..self.collect.lanes).map(|lane| self.lane(lane, host, &groups, &turn, from));
        let ended = futures::future::join_all(lanes).await;
        // Up to the first group that did not end. A later one that did is not brought again when its
        // jobs are published.
        let in_a_row = turn.ended.borrow().iter().take_while(|e| **e).count();
        if let Some((last, _)) = groups[..in_a_row].last().and_then(|g| g.last()) {
            self.after.borrow_mut().clone_from(last);
        }
        ended.into_iter().collect::<anyhow::Result<()>>()?;
        let done = turn.done.get();
        tracing::info!(
            plan = self.plan.plan,
            groups = done.groups,
            failed = done.failed,
            tried = done.tried,
            left = done.left,
            reading_secs,
            secs = from.elapsed().as_secs(),
            "collected"
        );
        Ok(Hold::Done(done))
    }

    /// Brings and publishes one group after another that no other lane has, until none is left or
    /// the hold is to end.
    async fn lane(
        &self,
        lane: usize,
        host: &Host<'_, R>,
        groups: &[&[(String, String)]],
        turn: &Turn,
        from: Instant,
    ) -> anyhow::Result<()> {
        loop {
            let n = turn.next.get();
            let Some(group) = groups.get(n) else {
                return Ok(());
            };
            // However long the reading took, every lane has a group.
            let late = turn.done.get().groups > 0 && from.elapsed() >= HOLD_MOST;
            if late || self.idle()?.is_some() {
                return Ok(());
            }
            host.check()?;
            turn.next.set(n + 1);
            // As in the tick, the jobs that did arrive are published although others did not, and
            // a failed group does not keep the next one waiting. A group whose trust list did not
            // go up after its results is not published: a host may be held since the last list.
            let (brought, fresh) = host.spool_out(lane, group).await;
            host.check()?;
            // The service's stop time and the archive's wait have room for one long step. The next
            // hold brings the group again.
            if self.idle()?.is_some() {
                return Ok(());
            }
            let published = match fresh {
                true => host.collect(lane, group).await,
                false => Ok(()),
            };
            for (step, said) in [("spool-out", &brought), ("collect", &published)] {
                if let Err(error) = said {
                    tracing::warn!(
                        plan = self.plan.plan,
                        step,
                        first = group[0].0,
                        jobs = group.len(),
                        error = format!("{error:#}"),
                        "the step failed; its jobs are tried again"
                    );
                }
            }
            // A refused collect published nothing, so the next hold brings the group again.
            if published.is_err() {
                host.check()?;
            }
            let mut done = turn.done.get();
            done.groups += 1;
            done.failed += usize::from(brought.is_err() || published.is_err());
            done.tried += group.len();
            done.left -= group.len();
            turn.done.set(done);
            turn.ended.borrow_mut()[n] = true;
        }
    }
}

/// What the lanes of a hold share.
struct Turn {
    /// The group that is taken next.
    next: Cell<usize>,
    /// The groups that were tried to their end.
    ended: RefCell<Vec<bool>>,
    done: Cell<Collected>,
}

fn read(path: &Path) -> anyhow::Result<String> {
    std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))
}

/// Whether the archive has its lock. It lets go of it between batches. A missing file is no
/// archive, and the look is a shared one, so two workers do not see each other.
fn archive_waits(path: &Path) -> anyhow::Result<bool> {
    let lock = match std::fs::File::open(path) {
        Ok(lock) => lock,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error).context("the archive's lock"),
    };
    match lock.try_lock_shared() {
        Ok(()) => Ok(false),
        Err(std::fs::TryLockError::WouldBlock) => Ok(true),
        Err(std::fs::TryLockError::Error(error)) => Err(error).context("the archive's lock"),
    }
}

fn state(dir: &Path) -> anyhow::Result<State> {
    let path = dir.join("state.json");
    State::parse(&read(&path)?).with_context(|| format!("in {}", path.display()))
}

/// The claims that a plan's refill worker made and its tick has not taken yet.
fn handed_over(state: &State) -> anyhow::Result<Vec<Entry>> {
    let Some((path, plan, taken)) = state.handover() else {
        return Ok(Vec::new());
    };
    let entries = read_handover(path, plan)?.into_iter();
    Ok(entries
        .filter(|(n, _)| *n > taken)
        .map(|(_, e)| e)
        .collect())
}

/// Collects every plan until the worker is told to stop. The plans do not wait for each other: a
/// long or failing step of one delays no other. With `once`, each has one hold, and the first
/// failure is the result.
pub async fn run<R: Runner>(
    workers: &[Worker<'_, R>],
    poll: Duration,
    once: bool,
) -> anyhow::Result<()> {
    let all = futures::future::join_all(workers.iter().map(|w| w.run(poll, once))).await;
    all.into_iter().collect()
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU32, Ordering};

    use serde_json::{json, Value};

    use super::*;
    use crate::host::{self, Output};
    use crate::settings::tests::{collecting, config, COLLECT_FLAGS};

    fn id(n: usize) -> String {
        format!("{n:064x}")
    }

    /// A BOINC host with finished jobs, by number.
    #[derive(Default)]
    struct Fake {
        /// Each job's plan and stage.
        journals: RefCell<BTreeMap<usize, (&'static str, &'static str)>>,
        /// Jobs whose collection fails.
        bad: BTreeSet<usize>,
        /// Why jobs are kept unpublished.
        kept: BTreeMap<usize, String>,
        /// The hand-off store's trust list, or why it can't be read.
        trust: Option<Result<Value, String>>,
        trust_reads: Cell<usize>,
        /// How long a read of the list takes.
        trust_takes: Duration,
        /// Jobs whose results do not arrive.
        lost: BTreeSet<usize>,
        /// The trust list does not go up after these jobs' results. What the step says instead.
        stale: BTreeMap<usize, String>,
        /// Steps that ran, with their jobs.
        ran: RefCell<Vec<(String, Vec<usize>)>>,
        /// The lock records that are held.
        locked: RefCell<BTreeSet<String>>,
        /// Every scope that brought or published results, and the most steps of these at once.
        scopes: RefCell<BTreeSet<String>>,
        at_once: Cell<usize>,
        most: Cell<usize>,
        /// How long each of these steps takes.
        takes: Duration,
        /// A step with this job goes on until the file is there.
        until: RefCell<Option<(usize, PathBuf)>>,
        /// The step and the lane whose record another holder took before it.
        taken_over: Option<(&'static str, &'static str)>,
        /// The lock records of each hold.
        acquired: RefCell<Vec<String>>,
        nonce: RefCell<String>,
        /// Done at the first collect.
        at_collect: RefCell<Option<Box<dyn Fn()>>>,
        /// Done at the first spool-out.
        at_spool_out: RefCell<Option<Box<dyn Fn()>>>,
    }

    impl Fake {
        fn answer(&self, argv: &[String]) -> Result<Value, String> {
            let after = |key: &str| {
                let at = argv.iter().position(|a| a == key).unwrap();
                argv[at + 1].clone()
            };
            let vars: BTreeMap<&str, &str> = argv
                .windows(2)
                .filter(|w| w[0] == "--var")
                .map(|w| w[1].split_once('=').unwrap())
                .collect();
            let step = after("--step");
            let scopes: BTreeSet<&str> = ["PLAN_SCOPE", "LOCK_PLAN"]
                .iter()
                .filter_map(|s| vars.get(s).copied())
                .collect();
            assert!(scopes.len() < 2);
            let scope = scopes.first().copied().unwrap_or_default().to_owned();
            let numbers = |list: &str| -> Vec<usize> {
                list.split(',')
                    .map(|j| usize::from_str_radix(&j[..64], 16).unwrap())
                    .collect()
            };
            if self.taken_over == Some((step.as_str(), scope.as_str())) {
                return Err(format!(
                    "error: the controller lock is not this controller's; {step} not run"
                ));
            }
            let mut jobs = Vec::new();
            let said = match step.as_str() {
                "lock-acquire" => {
                    assert!(self.locked.borrow_mut().insert(scope.clone()));
                    self.acquired.borrow_mut().push(scope.clone());
                    Ok(json!({"generation": 1}))
                }
                "lock-release" => {
                    assert!(self.locked.borrow_mut().remove(&scope));
                    Ok(json!(""))
                }
                "lock-renew" => Ok(json!("")),
                "batch-inventory" => {
                    *self.nonce.borrow_mut() = vars["BATCH_NONCE"].into();
                    Ok(json!(""))
                }
                "read-object" if vars["OBJECT"] == crate::trusted::OBJECT => {
                    self.trust_reads.set(self.trust_reads.get() + 1);
                    std::thread::sleep(self.trust_takes);
                    self.trust.clone().unwrap_or(Ok(Value::Null))
                }
                "read-object" => {
                    let all: Vec<String> = self.journals.borrow().keys().map(|n| id(*n)).collect();
                    let stage = |id: &String| {
                        let spool = format!("/project/usnmocr/results/{}", &id[60..]);
                        (id.clone(), json!({"stage": "submitted", "spool": spool}))
                    };
                    let jobs: serde_json::Map<String, Value> = all.iter().map(stage).collect();
                    Ok(json!({"schema_version": 1, "nonce": *self.nonce.borrow(),
                        "created_at": host::now(), "pending_workunits": 0, "active_hosts": 5,
                        "pending_ocr_workunits": 0, "pending_jobs": [], "existing_jobs": all,
                        "jobs": jobs}))
                }
                "read-journals" => {
                    let record = |(n, (plan, stage)): (&usize, &(&str, &str))| {
                        let job = json!({"id": id(*n), "engine": {"image": config()["image"], "timeout_secs": 60},
                            "message": {"page": format!("sn1/1900-01-01/ed-1/seq-{n}"),
                                "batch": "dlc_a", "reason": "bulk"}});
                        (
                            format!("dispatch/jobs/{}/record.json", id(*n)),
                            json!({"sha256": "x",
                                "record": {"plan": plan, "stage": stage, "job": job,
                                    "held": self.kept.get(n)}}),
                        )
                    };
                    let all: serde_json::Map<String, Value> =
                        self.journals.borrow().iter().map(record).collect();
                    Ok(json!({"journals": all}))
                }
                "spool-out" => {
                    jobs = numbers(vars["HANDOFF_SPOOLS"]);
                    if let Some(then) = self.at_spool_out.borrow_mut().take() {
                        then();
                    }
                    let nonce = vars["BATCH_NONCE"];
                    assert_eq!(nonce.len(), 32);
                    if let Some(said) = jobs.iter().find_map(|n| self.stale.get(n)) {
                        return Err(said.clone());
                    }
                    match jobs.iter().any(|n| self.lost.contains(n)) {
                        true => Err(format!(
                            "usnm-boinc: trust list current {nonce}\nnot all arrived"
                        )),
                        false => Ok(json!("")),
                    }
                }
                "collect" => {
                    jobs = numbers(vars["JOB_IDS"]);
                    if let Some(then) = self.at_collect.borrow_mut().take() {
                        then();
                    }
                    let mut journals = self.journals.borrow_mut();
                    for n in jobs.iter().filter(|n| !self.bad.contains(n)) {
                        journals.get_mut(n).unwrap().1 = "published";
                    }
                    match jobs.iter().any(|n| self.bad.contains(n)) {
                        true => Err("a page failed".into()),
                        false => Ok(json!("")),
                    }
                }
                other => panic!("{other}"),
            };
            if !step.starts_with("lock-") && !step.starts_with("read-") {
                assert!(self.locked.borrow().contains(&scope));
                self.ran.borrow_mut().push((step, jobs));
            }
            said
        }

        /// The jobs of each collect step.
        fn collected(&self) -> Vec<Vec<usize>> {
            let ran = self.ran.borrow();
            let steps = ran.iter().filter(|(step, _)| step == "collect");
            steps.map(|(_, jobs)| jobs.clone()).collect()
        }
    }

    impl Runner for Fake {
        async fn run(&self, argv: &[String], _: Duration) -> anyhow::Result<Output> {
            if argv.iter().any(|a| a == "spool-out" || a == "collect") {
                let scope = argv.iter().find_map(|a| a.strip_prefix("PLAN_SCOPE="));
                self.scopes.borrow_mut().insert(scope.unwrap().to_owned());
                self.at_once.set(self.at_once.get() + 1);
                self.most.set(self.most.get().max(self.at_once.get()));
                tokio::time::sleep(self.takes).await;
                let until = self.until.borrow().clone();
                if let Some((job, file)) = until {
                    let has = argv.iter().any(|a| a.contains(&id(job)));
                    while has && !file.exists() {
                        tokio::time::sleep(Duration::from_millis(1)).await;
                    }
                }
                self.at_once.set(self.at_once.get() - 1);
            }
            Ok(match self.answer(argv) {
                Ok(said) => Output {
                    code: Some(0),
                    stdout: said.to_string(),
                    stderr: String::new(),
                },
                Err(why) => Output {
                    code: Some(1),
                    stdout: String::new(),
                    stderr: why,
                },
            })
        }
    }

    struct Bench {
        dir: PathBuf,
        plan: Plan,
        fake: Fake,
        stopping: std::rc::Rc<Cell<bool>>,
    }

    impl Bench {
        fn new(jobs: impl IntoIterator<Item = usize>) -> Self {
            static N: AtomicU32 = AtomicU32::new(0);
            let n = N.fetch_add(1, Ordering::Relaxed);
            let ms = std::time::UNIX_EPOCH.elapsed().unwrap().as_millis();
            let name = format!("usnm-collect-{}-{ms}-{n}", std::process::id());
            let dir = std::env::temp_dir().join(name);
            std::fs::create_dir(&dir).unwrap();
            std::fs::write(dir.join("tick.json"), config().to_string()).unwrap();
            std::fs::write(dir.join("tick.flags"), COLLECT_FLAGS).unwrap();
            std::fs::write(dir.join("side-by-side"), "").unwrap();
            let collect = json!({"live": true, "controller_config": dir.join("tick.json"),
                "flags": dir.join("tick.flags"), "state_dir": dir, "repo": "/", "hold_groups": 2,
                "tick_lock": dir.join("tick.lock"), "side_by_side": dir.join("side-by-side"),
                "paused": dir.join("paused"), "archive_lock": dir.join("archive.lock")});
            let plan = json!({"plan": "plan-1", "app": "usnm_ocr", "low_unsent": 1,
                "collect": collect});
            let fake = Fake::default();
            let own = jobs.into_iter().map(|n| (n, ("plan-1", "reserved")));
            fake.journals.borrow_mut().extend(own);
            let bench = Self {
                dir,
                plan: serde_json::from_value(plan).unwrap(),
                fake,
                stopping: std::rc::Rc::default(),
            };
            bench.state(json!({"collect_worker": true}));
            bench
        }

        fn state(&self, more: Value) {
            let digest = collecting(&config(), COLLECT_FLAGS).unwrap().digest;
            let claim = |n| {
                let page = format!("sn1/1900-01-01/ed-1/seq-{n}");
                (page, json!({"batch": "dlc_a", "scan_base": "keep/x"}))
            };
            let claims: serde_json::Map<String, Value> = (1..=300).map(claim).collect();
            let mut state = json!({"plan": "plan-1", "config_sha256": digest, "claims": claims});
            let more = more.as_object().unwrap().clone();
            state.as_object_mut().unwrap().extend(more);
            std::fs::write(self.dir.join("state.json"), state.to_string()).unwrap();
        }

        fn lanes(&mut self, lanes: usize, hold_groups: usize) {
            let collect = self.plan.collect.as_mut().unwrap();
            (collect.lanes, collect.hold_groups) = (lanes, hold_groups);
            let flags = format!("{COLLECT_FLAGS} --step-lock-wait-secs 1200");
            std::fs::write(self.dir.join("tick.flags"), flags).unwrap();
        }

        fn worker(&self) -> Worker<'_, Fake> {
            let collect = self.plan.collect.as_ref().unwrap();
            Worker::new(&self.fake, &self.plan, collect, &self.stopping)
        }
    }

    impl Drop for Bench {
        fn drop(&mut self) {
            assert!(std::thread::panicking() || self.fake.locked.borrow().is_empty());
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn done(groups: usize, failed: usize, tried: usize, left: usize) -> Hold {
        Hold::Done(Collected {
            groups,
            failed,
            tried,
            left,
        })
    }

    #[tokio::test]
    async fn a_hold_publishes_the_plans_own_finished_pages() {
        let bench = Bench::new(1..=250);
        let others = [
            (251, ("plan-2", "reserved")),
            (252, ("plan-1", "published")),
        ];
        bench.fake.journals.borrow_mut().extend(others);
        bench.state(json!({"collect_worker": true, "archived_runs": {id(250): "b"}}));
        let worker = bench.worker();
        assert_eq!(worker.hold().await.unwrap(), done(2, 0, 200, 49));
        assert_eq!(worker.hold().await.unwrap(), done(1, 0, 49, 0));
        let nothing = Hold::Nothing("nothing_finished");
        assert_eq!(worker.hold().await.unwrap(), nothing);
        let all: Vec<usize> = bench.fake.collected().concat();
        assert_eq!(all, (1..=249).collect::<Vec<_>>());
    }

    #[tokio::test]
    async fn lanes_share_the_groups_and_each_has_its_own_lock() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(3, 4);
        bench.fake.takes = Duration::from_millis(20);
        assert_eq!(bench.worker().hold().await.unwrap(), done(3, 0, 300, 0));
        assert_eq!(bench.fake.most.get(), 3);
        let scopes = ["plan-1-collect", "plan-1-collect-2", "plan-1-collect-3"];
        assert!(bench.fake.scopes.borrow().iter().eq(scopes));
        // No job is in two groups.
        let mut all: Vec<usize> = bench.fake.collected().concat();
        all.sort_unstable();
        assert_eq!(all, (1..=300).collect::<Vec<_>>());
    }

    #[tokio::test]
    async fn the_next_hold_begins_after_the_groups_that_ended_in_a_row() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(2, 2);
        bench.fake.bad = (1..=200).collect();
        let worker = bench.worker();
        assert_eq!(worker.hold().await.unwrap(), done(2, 2, 200, 100));
        assert_eq!(worker.hold().await.unwrap(), done(2, 1, 200, 100));
        assert!(bench.fake.collected()[2..]
            .iter()
            .any(|jobs| jobs[0] == 201));
    }

    #[tokio::test]
    async fn a_pause_ends_every_lane_after_its_step() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(2, 3);
        bench.fake.takes = Duration::from_millis(20);
        let paused = bench.dir.join("paused");
        let pause = paused.clone();
        let then = move || std::fs::write(&pause, "").unwrap();
        *bench.fake.at_spool_out.borrow_mut() = Some(Box::new(then));
        let worker = bench.worker();
        assert_eq!(worker.hold().await.unwrap(), done(0, 0, 0, 300));
        assert!(bench.fake.collected().is_empty());
        std::fs::remove_file(paused).unwrap();
        assert_eq!(worker.hold().await.unwrap(), done(3, 0, 300, 0));
    }

    #[tokio::test]
    async fn a_group_that_was_cut_off_comes_first_and_a_later_published_one_not_again() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(2, 3);
        let paused = bench.dir.join("paused");
        // The first group's results arrive only after the second group was published.
        *bench.fake.until.borrow_mut() = Some((1, paused.clone()));
        let pause = paused.clone();
        let then = move || std::fs::write(&pause, "").unwrap();
        *bench.fake.at_collect.borrow_mut() = Some(Box::new(then));
        let worker = bench.worker();
        assert_eq!(worker.hold().await.unwrap(), done(1, 0, 100, 200));
        assert_eq!(bench.fake.collected(), [(101..=200).collect::<Vec<_>>()]);
        std::fs::remove_file(&paused).unwrap();
        bench.fake.until.take();
        bench.fake.ran.take();
        assert_eq!(worker.hold().await.unwrap(), done(2, 0, 200, 0));
        let ran = bench.fake.ran.borrow();
        let brought = ran.iter().filter(|(step, _)| step == "spool-out");
        let first: Vec<usize> = brought.map(|(_, jobs)| jobs[0]).collect();
        assert_eq!(first, [1, 201]);
    }

    #[tokio::test]
    async fn a_lane_whose_record_is_gone_stops_the_others() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(2, 3);
        bench.fake.taken_over = Some(("spool-out", "plan-1-collect-2"));
        bench.fake.takes = Duration::from_millis(20);
        let error = bench.worker().hold().await.unwrap_err();
        assert!(error.to_string().contains("was lost"), "{error:#}");
        // The other lane's group may go on, and no other group begins.
        let ran = bench.fake.ran.borrow();
        assert!(ran
            .iter()
            .all(|(_, jobs)| jobs.first().is_none_or(|n| *n == 1)));
    }

    #[tokio::test]
    async fn a_group_whose_collect_was_refused_for_its_record_is_brought_again() {
        let mut bench = Bench::new(1..=300);
        bench.lanes(1, 3);
        bench.fake.taken_over = Some(("collect", "plan-1-collect"));
        let mut worker = bench.worker();
        let error = worker.hold().await.unwrap_err();
        assert!(error.to_string().contains("was lost"), "{error:#}");
        let after = std::mem::take(&mut worker.after);
        assert_eq!(*after.borrow(), "");
    }

    #[tokio::test]
    async fn the_first_hold_takes_every_lanes_record_and_later_ones_their_own() {
        let bench = Bench::new(1..=200);
        let worker = bench.worker();
        let all = ["", "-2", "-3", "-4"].map(|n| format!("plan-1-collect{n}"));
        worker.hold().await.unwrap();
        assert_eq!(bench.fake.acquired.take(), all);
        worker.hold().await.unwrap();
        assert_eq!(bench.fake.acquired.take(), all[..1]);
    }

    #[tokio::test]
    async fn several_lanes_need_a_wait_for_the_step_lock() {
        let mut bench = Bench::new(1..=100);
        bench.lanes(2, 2);
        for flags in ["", "--step-lock-wait-secs 0"] {
            let flags = format!("{COLLECT_FLAGS} {flags}");
            std::fs::write(bench.dir.join("tick.flags"), flags).unwrap();
            let error = bench.worker().hold().await.unwrap_err();
            assert!(error.to_string().contains("--step-lock-wait-secs"));
        }
        assert!(bench.fake.acquired.borrow().is_empty());
    }

    #[tokio::test]
    async fn a_result_kept_for_a_gold_report_is_collected_once_its_host_has_one() {
        let mut bench = Bench::new(1..=5);
        let image = config()["image"].as_str().unwrap().to_owned();
        let waits = |host: u64| {
            format!("host {host} has no gold report for {image} with CER <= 0.05 in scope eng/eng")
        };
        let hold = "scope eng/eng is held from publication: no calibration".to_owned();
        bench.fake.kept = [(1, waits(41)), (2, waits(42)), (3, hold)].into();
        let trust = |hosts: &[u64]| {
            json!({"v": 1, "max_cer": 0.05, "manifest_sha256": "m", "hosts": {&image: hosts},
                "scope": {"language": "eng", "profile": "eng", "psm": 3, "dpi": 300}})
        };
        // Without a list the other results are collected all the same.
        bench.fake.trust = Some(Err("no route".into()));
        assert_eq!(bench.worker().hold().await.unwrap(), done(1, 0, 2, 0));
        assert_eq!(bench.fake.collected(), [[4, 5]]);
        let nothing = Hold::Nothing("nothing_finished");
        for none in [None, Some(Ok(trust(&[7])))] {
            bench.fake.trust = none;
            assert_eq!(bench.worker().hold().await.unwrap(), nothing);
        }
        bench.fake.trust = Some(Ok(trust(&[7, 42])));
        assert_eq!(bench.worker().hold().await.unwrap(), done(1, 0, 1, 0));
        assert_eq!(bench.fake.collected()[1..], [[2]]);
        // Published, it is not tried again.
        assert_eq!(bench.worker().hold().await.unwrap(), nothing);
        // Nothing else waits for a gold report, so the list is not read.
        let published = (1, ("plan-1", "published"));
        bench.fake.journals.borrow_mut().extend([published]);
        let reads = bench.fake.trust_reads.get();
        assert_eq!(bench.worker().hold().await.unwrap(), nothing);
        assert_eq!(bench.fake.trust_reads.get(), reads);
    }

    #[tokio::test]
    async fn a_slow_trust_list_delays_the_next_look_read_or_not() {
        let mut bench = Bench::new([1]);
        let waits = "host 41 has no gold report for i with CER <= 0.05 in scope eng/eng";
        bench.fake.kept = [(1, waits.to_owned())].into();
        bench.fake.trust_takes = Duration::from_millis(300);
        for answer in [Err("no route".to_owned()), Ok(Value::Null)] {
            bench.fake.trust = Some(answer);
            let worker = bench.worker();
            let looked = worker.hold().await.unwrap();
            assert_eq!(looked, Hold::Nothing("nothing_finished"));
            let rest = worker.wait(Some(looked), Duration::ZERO);
            assert!(rest >= bench.fake.trust_takes * REST);
        }
        assert_eq!(bench.fake.trust_reads.get(), 2);
    }

    #[tokio::test]
    async fn nothing_is_collected_until_the_tick_leaves_it() {
        let bench = Bench::new([1]);
        bench.state(json!({}));
        assert!(bench.worker().hold().await.is_err());
        assert!(bench.fake.collected().is_empty());
    }

    #[test]
    fn a_plans_hand_over_is_read_from_where_its_tick_left_it() {
        let bench = Bench::new([]);
        let file = bench.dir.join("handover.json");
        let state = |more: Value| State::parse(&more.to_string()).unwrap();
        assert!(handed_over(&state(json!({"plan": "plan-2"})))
            .unwrap()
            .is_empty());
        let taken = state(json!({"plan": "plan-2", "refill_worker_file": file,
            "refill_worker_seq": 4}));
        assert!(handed_over(&taken).unwrap().is_empty());
        let entry = |n: i64| json!({"seq": n, "entry": {"page": format!("p{n}")}});
        let all = json!({"schema_version": 1, "plan": "plan-2", "entries": [entry(4), entry(5)]});
        std::fs::write(&file, all.to_string()).unwrap();
        let left = handed_over(&taken).unwrap();
        assert_eq!(
            left.iter().map(|e| e.page.as_str()).collect::<Vec<_>>(),
            ["p5"]
        );
        let of_another = state(json!({"plan": "plan-3", "refill_worker_file": file}));
        assert!(handed_over(&of_another).is_err());
    }

    #[tokio::test]
    async fn a_pause_keeps_the_worker_from_the_locks() {
        let bench = Bench::new([1]);
        let worker = bench.worker();
        std::fs::write(bench.dir.join("paused"), "").unwrap();
        let paused = Hold::Nothing("timers_paused");
        assert_eq!(worker.hold().await.unwrap(), paused);
        std::fs::remove_file(bench.dir.join("paused")).unwrap();
        std::fs::remove_file(bench.dir.join("side-by-side")).unwrap();
        let alone = Hold::Nothing("not_side_by_side");
        assert_eq!(worker.hold().await.unwrap(), alone);
        bench.stopping.set(true);
        let stopping = Hold::Nothing("stopping");
        assert_eq!(worker.hold().await.unwrap(), stopping);
        assert!(bench.fake.ran.borrow().is_empty());
    }

    #[tokio::test]
    async fn a_pause_or_a_stop_ends_the_hold_after_its_group() {
        let bench = Bench::new(1..=250);
        let paused = bench.dir.join("paused");
        let pause = paused.clone();
        let then = move || std::fs::write(&pause, "").unwrap();
        *bench.fake.at_collect.borrow_mut() = Some(Box::new(then));
        let worker = bench.worker();
        assert_eq!(worker.hold().await.unwrap(), done(1, 0, 100, 150));
        std::fs::remove_file(paused).unwrap();
        assert_eq!(worker.hold().await.unwrap(), done(2, 0, 150, 0));
    }

    #[tokio::test]
    async fn the_archive_goes_first() {
        let bench = Bench::new(1..=250);
        let worker = bench.worker();
        let lock = std::fs::File::create(bench.dir.join("archive.lock")).unwrap();
        lock.lock().unwrap();
        let archive = Hold::Nothing("archive_running");
        assert_eq!(worker.hold().await.unwrap(), archive);
        assert!(bench.fake.ran.borrow().is_empty());
        // One that comes during a hold waits for the running group alone.
        lock.unlock().unwrap();
        let lock = std::rc::Rc::new(lock);
        let taken = lock.clone();
        let then = move || taken.lock().unwrap();
        *bench.fake.at_collect.borrow_mut() = Some(Box::new(then));
        assert_eq!(worker.hold().await.unwrap(), done(1, 0, 100, 150));
        assert_eq!(worker.hold().await.unwrap(), archive);
        // One that comes while results are brought does not wait for their collection.
        lock.unlock().unwrap();
        let taken = lock.clone();
        let then = move || taken.lock().unwrap();
        *bench.fake.at_spool_out.borrow_mut() = Some(Box::new(then));
        assert_eq!(worker.hold().await.unwrap(), done(0, 0, 0, 150));
        // The file stays between batches, with the lock free.
        lock.unlock().unwrap();
        assert_eq!(worker.hold().await.unwrap(), done(2, 0, 150, 0));
        lock.try_lock().unwrap();
    }

    #[tokio::test]
    async fn a_page_that_fails_every_time_does_not_hold_up_the_others() {
        let mut bench = Bench::new(1..=300);
        bench.fake.bad = (1..=100).collect();
        bench.fake.lost = [150].into();
        let worker = bench.worker();
        // The group without all its results is collected all the same.
        assert_eq!(worker.hold().await.unwrap(), done(2, 2, 200, 100));
        // The third hundred comes before the first is tried again.
        assert_eq!(worker.hold().await.unwrap(), done(2, 1, 200, 0));
        let steps = bench.fake.collected();
        let first: Vec<usize> = steps.iter().map(|jobs| jobs[0]).collect();
        assert_eq!(first, [1, 101, 201, 1]);
        assert_eq!(worker.hold().await.unwrap(), done(1, 1, 100, 0));
    }

    #[tokio::test]
    async fn a_group_without_a_new_trust_list_is_not_published() {
        // The second says it with a nonce that is not this call's.
        let forged = format!("usnm-boinc: trust list current {}", "0".repeat(32));
        for said in ["the trust list did not go up".to_owned(), forged] {
            let mut bench = Bench::new(1..=200);
            bench.fake.stale = [(50, said)].into();
            let worker = bench.worker();
            assert_eq!(worker.hold().await.unwrap(), done(2, 1, 200, 0));
            let firsts: Vec<usize> = bench.fake.collected().iter().map(|j| j[0]).collect();
            assert_eq!(firsts, [101]);
            // The next hold brings it again, with a list that does go up.
            bench.fake.stale.clear();
            assert_eq!(bench.worker().hold().await.unwrap(), done(1, 0, 100, 0));
            assert_eq!(bench.fake.collected().len(), 2);
        }
    }

    #[tokio::test]
    async fn a_holder_of_the_tick_lock_alone_is_waited_for() {
        let bench = Bench::new([1]);
        let lock = std::fs::File::create(bench.dir.join("tick.lock")).unwrap();
        lock.lock().unwrap();
        let worker = bench.worker();
        let stop = async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            assert!(bench.fake.ran.borrow().is_empty());
            bench.stopping.set(true);
        };
        let (held, ()) = tokio::join!(worker.hold(), stop);
        assert_eq!(held.unwrap(), Hold::Nothing("stopping"));
        assert!(bench.fake.ran.borrow().is_empty());
        bench.stopping.set(false);
        drop(lock);
        assert_eq!(worker.hold().await.unwrap(), done(1, 0, 1, 0));
        // The hold gave it back.
        let lock = std::fs::File::create(bench.dir.join("tick.lock")).unwrap();
        lock.try_lock().unwrap();
    }

    #[tokio::test]
    async fn a_stop_while_results_are_brought_begins_no_other_step() {
        let bench = Bench::new([1]);
        let stopping = bench.stopping.clone();
        *bench.fake.at_spool_out.borrow_mut() = Some(Box::new(move || stopping.set(true)));
        assert_eq!(bench.worker().hold().await.unwrap(), done(0, 0, 0, 1));
        assert!(bench.fake.collected().is_empty());
        bench.stopping.set(false);
        assert_eq!(bench.worker().hold().await.unwrap(), done(1, 0, 1, 0));
    }

    #[test]
    fn each_plan_waits_for_its_own_reasons() {
        let bench = Bench::new([1]);
        let worker = bench.worker();
        let poll = Duration::from_secs(30);
        let wait = |hold| worker.wait(hold, poll);
        assert_eq!(wait(Some(done(2, 0, 200, 1))), BETWEEN);
        assert_eq!(wait(Some(done(2, 1, 200, 1))), BETWEEN);
        assert_eq!(wait(Some(done(2, 0, 200, 0))), poll);
        assert_eq!(wait(Some(Hold::Nothing("nothing_finished"))), poll);
        for failed in [Some(done(2, 2, 200, 1)), Some(done(2, 1, 200, 0)), None] {
            assert_eq!(wait(failed), AFTER_FAILURE);
        }
        // A look that reads for long is not repeated soon.
        worker.reading.set(Duration::from_secs(40));
        assert_eq!(wait(Some(Hold::Nothing(""))), Duration::from_secs(400));
        assert_eq!(wait(None), Duration::from_secs(400));
        assert_eq!(wait(Some(done(2, 0, 200, 1))), BETWEEN);
        worker.reading.set(Duration::from_secs(600));
        assert_eq!(wait(None), REST_MOST);
    }

    #[tokio::test]
    async fn a_plan_that_fails_does_not_slow_another_one() {
        let (mut bad, good) = (Bench::new([1]), Bench::new([1]));
        bad.fake.bad = [1].into();
        let workers = [
            bad.worker(),
            Worker {
                stopping: &bad.stopping,
                ..good.worker()
            },
        ];
        let more = async {
            for n in 2..=3 {
                while good.fake.collected().len() < n - 1 {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
                let new = (n, ("plan-1", "reserved"));
                good.fake.journals.borrow_mut().extend([new]);
            }
            while good.fake.collected().len() < 3 {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            bad.stopping.set(true);
        };
        let poll = Duration::from_millis(5);
        let both = async { tokio::join!(run(&workers, poll, false), more) };
        let (ran, ()) = tokio::time::timeout(Duration::from_secs(60), both)
            .await
            .unwrap();
        ran.unwrap();
        assert_eq!(bad.fake.collected().len(), 1);
    }

    #[tokio::test]
    async fn a_plan_that_waits_does_not_hold_another_one_up() {
        let (slow, good) = (Bench::new([1]), Bench::new([1]));
        let lock = std::fs::File::create(slow.dir.join("tick.lock")).unwrap();
        lock.lock().unwrap();
        let workers = [
            slow.worker(),
            Worker {
                stopping: &slow.stopping,
                ..good.worker()
            },
        ];
        let more = async {
            while good.fake.collected().is_empty() {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            slow.stopping.set(true);
        };
        let poll = Duration::from_millis(5);
        let both = async { tokio::join!(run(&workers, poll, false), more) };
        let (ran, ()) = tokio::time::timeout(Duration::from_secs(60), both)
            .await
            .unwrap();
        ran.unwrap();
        assert!(slow.fake.collected().is_empty());
    }

    #[tokio::test]
    async fn one_turn_says_whether_it_failed() {
        let mut bench = Bench::new([1, 2]);
        let poll = Duration::from_millis(5);
        let workers = [bench.worker()];
        run(&workers, poll, true).await.unwrap();
        bench.fake.bad = [3].into();
        bench
            .fake
            .journals
            .borrow_mut()
            .insert(3, ("plan-1", "reserved"));
        let workers = [bench.worker()];
        assert!(run(&workers, poll, true).await.is_err());
        bench.stopping.set(true);
        run(&workers, poll, false).await.unwrap();
    }
}
