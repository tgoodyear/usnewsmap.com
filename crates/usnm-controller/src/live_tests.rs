//! The live refill against a live PostgreSQL (set up as in [`crate::pgtests`]) and a made-up BOINC
//! host. The host can stop answering for ever before or after any step: the test then drops the
//! worker, as a kill would, and lets the next one go on.

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::admission::Admission;
use crate::config::{Config, Plan, Refill};
use crate::db::Db;
use crate::host::{self, Output, Runner};
use crate::ledger::{self, Mode};
use crate::ledger_pgtests::{opened, sql};
use crate::pgtests::{page_of, ONE_AT_A_TIME};
use crate::refill::{settle_plans, step_with, Decision, Live, Refusals, Step};
use crate::report;
use crate::scheduler::observe;
use crate::settings::{self, hex, Settings, Status};
use crate::status::{AppCounts, Apps, StatusPage};
use crate::store;

const APP: &str = "usnm_ocr";

fn page(n: usize) -> String {
    format!("sn1/1900-01-01/ed-1/seq-{n}")
}

fn id(n: usize) -> String {
    format!("{n:064x}")
}

fn seq(page: &str) -> usize {
    page.rsplit(['-', '/']).next().unwrap().parse().unwrap()
}

fn item(n: usize) -> Value {
    json!({"page": page(n), "doc_id": page(n).replace('/', "_"), "batch": "dlc_a",
        "scan": format!("keep/dlc_a/sn1/1900-01-01/1/{n}"), "message_sha256": id(n)})
}

/// Which run of which step, and whether what the step does is done.
type At = (&'static str, usize, bool);

#[derive(Default)]
struct World {
    plan: String,
    image: String,
    /// Pages in the queue, and what the last claim took.
    queue: Vec<usize>,
    claims: Value,
    inventory: Value,
    /// Exported pages, by number.
    journals: BTreeSet<usize>,
    /// What the last read of all journals gave, and how many such reads there were.
    read: serde_json::Map<String, Value>,
    whole_reads: usize,
    /// The host's clock was set forward, so a read of the new journals finds none.
    clock_jumped: bool,
    /// Jobs BOINC has, and how often each was submitted.
    submitted: BTreeMap<String, usize>,
    /// Those of them that are done and published. BOINC still knows them.
    finished: BTreeSet<String>,
    /// Jobs whose submit has no known end.
    submitting: BTreeSet<String>,
    no_scan: BTreeSet<usize>,
    /// Pages whose scan is another than their journals have.
    changed_scan: BTreeSet<usize>,
    cut_short: BTreeSet<usize>,
    /// The generation of each lock record that is held.
    locked: BTreeMap<String, i64>,
    generation: i64,
    /// Steps begun, and each step's begin and end.
    ran: BTreeMap<String, usize>,
    log: Vec<(String, bool)>,
    hang: Option<At>,
    /// How long an export takes, and a claim.
    slow_export: Duration,
    slow_claim: Duration,
    /// The status page's count, which goes away when the worker takes its lock on the host.
    page_fails: Option<Arc<StdMutex<Option<u64>>>>,
    /// The export that fails after its first pages.
    fail_export: Option<usize>,
    /// Pages answered since their claim, which an export passes over.
    answered: BTreeSet<usize>,
    /// Journals that an export left unfinished.
    prepared: BTreeSet<usize>,
    /// Pages whose jobs the host's checks refuse, and the refused jobs.
    refuse: BTreeSet<usize>,
    refused: BTreeSet<String>,
    /// Those refusals are for this reason, which lasts, and how many there were of each job.
    lasting: Option<&'static str>,
    refusals: BTreeMap<String, usize>,
    /// How often the jobs were reserved again under the same ids.
    reserved_again: usize,
    /// The host's jobs that were given up, unless its `onprem-step.sh` can't yet.
    given_up: BTreeSet<String>,
    no_give_up: bool,
    /// The host's setting of its kind check, when it is not `1`.
    kind_gate: Option<&'static str>,
    /// Pages whose jobs the host settles as failed, and those jobs.
    exact_only: BTreeSet<usize>,
    failed: BTreeSet<String>,
    /// The tick collected the failed jobs.
    collected: bool,
    /// Claims that end at their time limit after so many pages.
    spent: Option<usize>,
    /// Claims that find the fetcher at work, after so many that don't.
    busy: usize,
    free: usize,
    /// What this claim took cannot be read the first time.
    unread_claim: Option<usize>,
    /// The second claim goes on once an export runs, so it hangs if they do not overlap.
    overlap: bool,
    /// This run of a step goes on once so many exports have begun, or fails the test.
    beside: Option<(&'static str, usize, usize)>,
    /// This submit tells the test, and goes on when the test says so.
    submit_waits: Option<usize>,
    /// Pages of all exports.
    exported: Vec<usize>,
}

#[derive(Clone, Default)]
struct Fake {
    world: Rc<RefCell<World>>,
    hung: Rc<tokio::sync::Notify>,
    go_on: Rc<tokio::sync::Notify>,
}

impl Fake {
    async fn at(&self, step: &str, nth: usize, done: bool) {
        let hang = self.world.borrow().hang;
        if hang.is_some_and(|at| at == (known(step), nth, done)) {
            self.hung.notify_one();
            std::future::pending::<()>().await;
        }
    }
}

const STEPS: [&str; 10] = [
    "lock-acquire",
    "lock-release",
    "lock-renew",
    "batch-inventory",
    "read-object",
    "read-journals",
    "claim",
    "push",
    "export",
    "submit-remote",
];

fn known(step: &str) -> &'static str {
    STEPS.into_iter().find(|s| *s == step).expect(step)
}

fn ok(stdout: impl ToString) -> Output {
    Output {
        code: Some(0),
        stdout: stdout.to_string(),
        stderr: String::new(),
    }
}

fn failed(why: &str) -> Output {
    Output {
        code: Some(1),
        stdout: String::new(),
        stderr: why.into(),
    }
}

impl World {
    fn push(&self, argv: &[String]) -> Output {
        let mut out = String::new();
        let mut code = 0;
        let jobs = argv.windows(2).filter(|w| w[0] == "--journaled-scan");
        let jobs: BTreeMap<&str, &str> = jobs.map(|w| w[1].split_once('=').unwrap()).collect();
        let there = |n: usize| {
            let bytes = if self.changed_scan.contains(&n) { 5 } else { 4 };
            hex(&Sha256::digest(format!("u{n}\ni\ns\n{bytes}\n\n")))
        };
        for words in argv.windows(2).filter(|w| w[0] == "--keep-page") {
            let n = seq(&words[1]);
            if self.no_scan.contains(&n) {
                out += &format!("missing {}\n", words[1]);
                code = 3;
            } else if jobs
                .get(words[1].as_str())
                .is_some_and(|digest| *digest != there(n))
            {
                out += &format!("changed {}\n", words[1]);
                code = 3;
            } else if self.cut_short.contains(&n) {
                out += &format!("truncated {} no end\n", words[1]);
            } else {
                out += &format!("pushed keep/{}.jp2\n", words[1]);
            }
        }
        Output {
            code: Some(code),
            ..ok(out)
        }
    }

    /// The host's time of the job's last refusal.
    fn at(&self, job: &str) -> String {
        let n = self.refusals.get(job).copied().unwrap_or(0);
        format!("2026-12-25T01:00:{n:02}Z")
    }

    fn stamp(&self) -> String {
        format!("s{}", self.reserved_again)
    }

    fn step(&mut self, step: &str, nth: usize, vars: &BTreeMap<String, String>) -> Output {
        let var = |key: &str| vars.get(key).cloned().unwrap_or_default();
        let fenced = !step.starts_with("lock-") && !step.starts_with("read-");
        let record = var("LOCK_PLAN");
        let held = self.locked.get(&record).copied();
        if fenced && held.map(|g| g.to_string()) != Some(var("LOCK_GENERATION")) {
            return failed(&format!(
                "error: the controller lock is not this controller's; {step} not run"
            ));
        }
        match step {
            "lock-acquire" => {
                if held.is_some() {
                    return failed("another holder");
                }
                self.generation += 1;
                self.locked.insert(record, self.generation);
                ok(json!({"generation": self.generation}))
            }
            "lock-renew" => ok(""),
            "lock-release" => {
                self.locked.remove(&record);
                ok("")
            }
            "batch-inventory" => {
                let jobs: Vec<&String> = self.submitted.keys().collect();
                let pending: Vec<&String> = jobs
                    .iter()
                    .copied()
                    .filter(|job| !self.finished.contains(*job))
                    .collect();
                let existing: Vec<&String> = jobs.iter().copied().chain(&self.failed).collect();
                let mut stages: BTreeMap<&String, Value> = jobs
                    .iter()
                    .map(|job| (*job, json!({"stage": "submitted"})))
                    .collect();
                for job in &self.submitting {
                    stages.insert(job, json!({"stage": "submitting"}));
                }
                for job in &self.failed {
                    stages.insert(
                        job,
                        json!({"stage": "failed", "spool": "failed", "spool_failed": true}),
                    );
                }
                for job in &self.refused {
                    let mut remote = json!({"stage": "reserved", "refused_at": self.at(job)});
                    if let Some(reason) = self.lasting {
                        remote["refused_lasting"] = json!(true);
                        remote["refused_reason"] = json!(reason);
                        remote["refused_stamp"] = json!(self.stamp());
                    }
                    if self.given_up.contains(job) {
                        remote["spool"] = json!("results/0");
                        remote["spool_failed"] = json!(true);
                    }
                    stages.insert(job, remote);
                }
                self.inventory = json!({"schema_version": 1, "nonce": var("BATCH_NONCE"),
                    "created_at": host::now(), "pending_workunits": pending.len(), "active_hosts": 5,
                    "pending_ocr_workunits": pending.len(), "pending_jobs": pending,
                    "existing_jobs": existing, "jobs": stages,
                    "ocr_app_versions": {"min_version": 0, "versions": [
                        {"platform": "l", "plan_class": "", "version_num": 7}]},
                    "job_gates": {"untested_kinds": self.kind_gate.unwrap_or("1"),
                        "pairings": "1"}});
                ok("")
            }
            "read-object" if var("OBJECT").ends_with("claims.json") => {
                if self.unread_claim.is_some()
                    && self.unread_claim == self.ran.get("claim").copied()
                {
                    self.unread_claim = None;
                    return failed("not readable just now");
                }
                ok(&self.claims)
            }
            "read-object" => ok(&self.inventory),
            "read-journals" => {
                let mut all: serde_json::Map<String, Value> = self
                    .journals
                    .iter()
                    .map(|n| {
                        let stage = if self.prepared.contains(n) {
                            "prepared"
                        } else if self.collected && self.failed.contains(&id(*n)) {
                            "failed"
                        } else if self.finished.contains(&id(*n)) {
                            "published"
                        } else {
                            "reserved"
                        };
                        let record = json!({"plan": self.plan, "stage": stage, "job": {
                            "id": id(*n), "engine": {"image": self.image, "timeout_secs": 60},
                            "scan": {"url": format!("u{n}"), "iiif_base": "i", "sha256": "s",
                                "bytes": 4, "md5": null},
                            "message": {"page": page(*n), "batch": "dlc_a", "reason": "bulk"}}});
                        (
                            format!("dispatch/jobs/{}/record.json", id(*n)),
                            json!({"sha256": "x", "record": record}),
                        )
                    })
                    .collect();
                if var("CHANGED_WITHIN").is_empty() {
                    self.whole_reads += 1;
                    self.read = all.clone();
                } else if self.clock_jumped {
                    all.clear();
                } else {
                    // Only what was written since.
                    all.retain(|name, journal| self.read.get(name) != Some(journal));
                }
                ok(json!({"journals": all}))
            }
            "claim" => {
                let busy = self.busy > 0 && self.free == 0;
                self.busy -= usize::from(busy);
                self.free = self.free.saturating_sub(1);
                let most = if busy {
                    0
                } else {
                    let most: usize = var("CLAIM_MAX").parse().unwrap();
                    most.min(self.queue.len())
                };
                let spent = self.spent.is_some_and(|n| n < most);
                let most = self.spent.map_or(most, |n| n.min(most));
                let took: Vec<Value> = self.queue.drain(..most).map(item).collect();
                self.claims = json!({"schema_version": 1, "nonce": var("CLAIM_NONCE"),
                    "claims": took, "sync_lock_busy": busy, "budget_spent": spent});
                ok("")
            }
            "export" => {
                let mut pages: Vec<usize> = var("HANDOFF_PAGES").split(',').map(seq).collect();
                let fails = self.fail_export == Some(nth);
                if fails {
                    pages.truncate(3);
                }
                pages.retain(|page| !self.answered.contains(page));
                self.exported.extend(&pages);
                for page in pages {
                    self.prepared.remove(&page);
                    self.journals.insert(page);
                }
                if fails {
                    failed("some pages failed")
                } else {
                    ok("")
                }
            }
            "submit-remote" => {
                let give_up = vars.contains_key("GIVE_UP_REFUSED");
                if give_up && self.no_give_up {
                    return failed(
                        "error: GIVE_UP_REFUSED is not a controller bridge-step input; nothing run",
                    );
                }
                let jobs = var("JOB_UNITS") + &var("JOB_IDS");
                let mut said = String::new();
                for job in jobs.split([',', '+']) {
                    let known = self.journals.iter().find(|n| id(**n) == job);
                    let page = known.expect("a job without a journal was submitted");
                    assert!(!self.prepared.contains(page));
                    if self.refuse.contains(page) {
                        self.refused.insert(job.to_owned());
                        said += &format!("refused {job}\n");
                        *self.refusals.entry(job.to_owned()).or_default() += 1;
                        if let Some(reason) = self.lasting {
                            let (at, stamp) = (self.at(job), self.stamp());
                            said += &format!("refused-lasting {job} {at} {stamp} {reason}\n");
                            if give_up {
                                self.given_up.insert(job.to_owned());
                                said += &format!("given-up {job}\n");
                            }
                        }
                        continue;
                    }
                    if self.exact_only.contains(page) {
                        self.failed.insert(job.to_owned());
                        said += &format!("exact-only {job}\n");
                        continue;
                    }
                    self.refused.remove(job);
                    *self.submitted.entry(job.to_owned()).or_default() += 1;
                    said += &format!("taken {job}\n");
                }
                ok(said)
            }
            other => panic!("unknown step {other}"),
        }
    }
}

impl Runner for Fake {
    async fn run(&self, argv: &[String], _: Duration) -> anyhow::Result<Output> {
        let after = |flag: &str| argv.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
        let step = after("--step").unwrap_or_else(|| "push".into());
        let nth = {
            let mut world = self.world.borrow_mut();
            world.log.push((step.clone(), true));
            let n = world.ran.entry(step.clone()).or_default();
            *n += 1;
            *n
        };
        self.at(&step, nth, false).await;
        tokio::time::sleep(Duration::from_millis(2)).await;
        if step == "lock-acquire" {
            if let Some(unsent) = &self.world.borrow().page_fails {
                *unsent.lock().unwrap() = None;
            }
        }
        let slow = self.world.borrow().slow_export;
        if step == "export" {
            tokio::time::sleep(slow).await;
        }
        let slow = self.world.borrow().slow_claim;
        if step == "claim" {
            tokio::time::sleep(slow).await;
        }
        if self.world.borrow().overlap && (step.as_str(), nth) == ("claim", 2) {
            while !self.world.borrow().ran.contains_key("export") {
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
        }
        let waits = self.world.borrow().submit_waits;
        if step == "submit-remote" && waits == Some(nth) {
            self.hung.notify_one();
            self.go_on.notified().await;
        }
        let beside = self.world.borrow().beside;
        if let Some((_, _, exports)) = beside.filter(|(s, n, _)| step == *s && nth == *n) {
            let begun = async {
                while self.world.borrow().ran.get("export").copied() < Some(exports) {
                    tokio::time::sleep(Duration::from_millis(1)).await;
                }
            };
            let begun = tokio::time::timeout(Duration::from_secs(20), begun).await;
            begun.expect("no export ran beside the step");
        }
        let out = if step == "push" {
            self.world.borrow().push(argv)
        } else {
            let vars = argv
                .windows(2)
                .filter(|w| w[0] == "--var")
                .filter_map(|w| w[1].split_once('='))
                .map(|(key, value)| (key.to_owned(), value.to_owned()))
                .collect();
            self.world.borrow_mut().step(&step, nth, &vars)
        };
        self.at(&step, nth, true).await;
        self.world.borrow_mut().log.push((step, false));
        Ok(out)
    }
}

struct Bench {
    db: Db,
    config: Config,
    page: StatusPage,
    /// What the page says is unsent. It fails without one.
    unsent: Arc<StdMutex<Option<u64>>>,
    fake: Fake,
    dir: PathBuf,
    digest: String,
    stopping: Cell<bool>,
    refusals: Refusals,
}

impl Drop for Bench {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Bench {
    /// A live plan with this many pages in its queue, and a refill job.
    async fn new(pages: usize, mode: Mode, flags: &str) -> Option<Self> {
        static N: AtomicU32 = AtomicU32::new(0);
        let db = opened(mode).await?;
        sql(&db, "DELETE FROM usnm_controller.jobs").await;
        let ms = std::time::UNIX_EPOCH.elapsed().unwrap().as_millis();
        let n = N.fetch_add(1, Ordering::Relaxed);
        let plan = format!("live-{}-{ms}-{n}", std::process::id());
        let dir = std::env::temp_dir().join(&plan);
        std::fs::create_dir(&dir).unwrap();
        let handover = dir.join("handover.json");
        let mut tick = settings::tests::config();
        tick["plan"] = json!(plan);
        tick["batch_size"] = json!(40);
        let unsent = Arc::new(StdMutex::new(Some(0)));
        let status = page_of(APP, unsent.clone()).await;
        tick["server_status_url"] = json!(status.url());
        let flags = settings::tests::FLAGS
            .replace("/var/lib/handover/plan-1.json", handover.to_str().unwrap())
            + " "
            + flags;
        let settings = Settings::parse(&plan, APP, &tick.to_string(), &flags).unwrap();
        std::fs::write(dir.join("tick.json"), tick.to_string()).unwrap();
        std::fs::write(dir.join("tick.flags"), flags).unwrap();
        std::fs::write(dir.join("side-by-side"), "").unwrap();
        let refill = json!({"live": true, "bad_job_gate_live": true,
            "controller_config": dir.join("tick.json"), "flags": dir.join("tick.flags"),
            "state_dir": dir, "handover": handover, "repo": "/", "slice_pages": 10,
            "hold_slices": 2, "admission_lock": dir.join("admission.lock"),
            "tick_lock": dir.join("tick.lock"), "side_by_side": dir.join("side-by-side"),
            "paused": dir.join("paused")});
        let config = Config {
            server_status_url: "https://unused.invalid/".into(),
            plans: vec![Plan {
                plan: plan.clone(),
                app: APP.into(),
                low_unsent: 100,
                refill: Some(serde_json::from_value::<Refill>(refill).unwrap()),
                collect: None,
            }],
        };
        let fake = Fake::default();
        *fake.world.borrow_mut() = World {
            plan,
            image: tick["image"].as_str().unwrap().into(),
            queue: (1..=pages).collect(),
            claims: json!({"schema_version": 1, "nonce": "other", "claims": []}),
            ..World::default()
        };
        let bench = Self {
            db,
            config,
            page: status,
            unsent,
            fake,
            dir,
            digest: settings.digest,
            stopping: Cell::new(false),
            refusals: Refusals::default(),
        };
        bench.tick(0);
        let ttl = Duration::from_secs(600);
        let taken = crate::lease::acquire(&bench.db, bench.plan(), "holder", ttl).await;
        assert!(matches!(taken.unwrap(), crate::lease::Taken::Held(_)));
        bench.job().await;
        Some(bench)
    }

    fn plan(&self) -> &str {
        &self.config.plans[0].plan
    }

    fn refill(&mut self) -> &mut Refill {
        self.config.plans[0].refill.as_mut().unwrap()
    }

    /// The tick's state, once it took the hand-over up to `seq`.
    fn tick(&self, seq: i64) {
        let state = json!({"plan": self.plan(), "config_sha256": self.digest, "claims": {},
            "refill_worker_file": self.dir.join("handover.json"), "refill_worker_seq": seq});
        std::fs::write(self.dir.join("state.json"), state.to_string()).unwrap();
    }

    async fn job(&self) {
        let counts = Apps::from([(
            APP.to_owned(),
            AppCounts {
                unsent: 0,
                in_progress: 0,
            },
        )]);
        observe(&self.db, &self.config, &counts, Duration::ZERO)
            .await
            .unwrap();
    }

    async fn step(&self, who: &str) -> Step {
        let runner = |_: &Refill| self.fake.clone();
        let live = Live {
            runner: &runner,
            stopping: &self.stopping,
            refusals: &self.refusals,
        };
        let step = step_with(&self.db, &self.config, &self.page, who, Some(&live));
        tokio::time::timeout(Duration::from_secs(60), step)
            .await
            .expect("the worker did not end")
            .unwrap()
    }

    /// Settles without a job: the plans that are due, or all.
    async fn settle(&self, all: bool) -> anyhow::Result<()> {
        let runner = |_: &Refill| self.fake.clone();
        let live = Live {
            runner: &runner,
            stopping: &self.stopping,
            refusals: &self.refusals,
        };
        settle_plans(&self.db, &self.config, &self.page, "s", &live, all).await
    }

    fn ran(&self, step: &str) -> usize {
        let world = self.fake.world.borrow();
        world.ran.get(step).copied().unwrap_or(0)
    }

    /// Runs a worker until its host hangs there, and kills it. False when it ended before.
    async fn killed(&self, at: At) -> bool {
        self.fake.world.borrow_mut().hang = Some(at);
        let hung = tokio::select! {
            _ = self.step("w1") => false,
            () = self.fake.hung.notified() => true,
        };
        self.fake.world.borrow_mut().hang = None;
        self.expire().await;
        hung
    }

    /// The killed worker's claim and its lock record on the host have run out.
    async fn expire(&self) {
        self.fake.world.borrow_mut().locked.clear();
        sql(
            &self.db,
            "UPDATE usnm_controller.jobs SET claim_expires = now() - interval '1 s'
             WHERE state = 'claimed';
             UPDATE usnm_controller.jobs SET not_before = now() WHERE state = 'queued'",
        )
        .await;
    }

    /// The result the last job ended with.
    async fn result(&self) -> Value {
        self.one(
            "SELECT result FROM usnm_controller.jobs WHERE plan=$1 AND state='done'
             ORDER BY id DESC LIMIT 1",
        )
        .await
    }

    async fn one<T: for<'a> tokio_postgres::types::FromSql<'a>>(&self, query: &str) -> T {
        self.db
            .transaction(async |t| Ok(t.query_one(query, &[&self.plan()]).await?.get(0)))
            .await
            .unwrap()
    }

    fn handover(&self) -> Vec<Value> {
        let text = std::fs::read_to_string(self.dir.join("handover.json")).unwrap();
        let file: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(file["plan"], self.plan());
        file["entries"].as_array().unwrap().clone()
    }

    fn submitted(&self) -> BTreeMap<String, usize> {
        self.fake.world.borrow().submitted.clone()
    }

    /// The plan's line of `usnm-controller report`.
    async fn report(&self) -> Value {
        let lines = report::lines(&self.db, 1).await.unwrap();
        let line = lines.iter().find(|l| l.contains(self.plan())).unwrap();
        serde_json::from_str(line).unwrap()
    }

    /// Every page went out once, and nothing is left open.
    async fn all_done(&self, pages: impl Iterator<Item = usize>, note: &str) {
        let expected: BTreeMap<String, usize> = pages.map(|n| (id(n), 1)).collect();
        assert_eq!(self.submitted(), expected, "{note}");
        let charges = ledger::open_charges(&self.db, self.plan()).await.unwrap();
        assert_eq!(charges.len(), 0, "{note}");
        let slices = store::open_slices(&self.db, self.plan()).await.unwrap();
        assert_eq!(slices.len(), 0, "{note}");
        assert!(self.fake.world.borrow().locked.is_empty(), "{note}");
    }
}

const PAGES: usize = 25;

/// Two pages have no usable scan. The others go out.
fn without_scans(bench: &Bench) -> impl Iterator<Item = usize> {
    let mut world = bench.fake.world.borrow_mut();
    world.no_scan = [7].into();
    world.cut_short = [8].into();
    (1..=PAGES).filter(|n| ![7, 8].contains(n))
}

#[tokio::test]
async fn pg_controller_a_live_plan_is_refilled_to_the_end() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    let pages = without_scans(&bench);
    bench.fake.world.borrow_mut().overlap = true;
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    bench.all_done(pages, "").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["submitted"], 23);
    assert_eq!(result["refill"]["scans_missing"], 1);
    assert_eq!(result["refill"]["ended"], "dry");
    assert_eq!(result["shadow"], false);
    // Each hold reads all journals once, and each export only those written since.
    {
        let world = bench.fake.world.borrow();
        let count = |step: &str| world.ran[step];
        assert_eq!(count("read-journals") - world.whole_reads, count("export"));
        assert_eq!(world.whole_reads, count("batch-inventory"));
    }

    // Every claim is handed over, and what became of it.
    let entries = bench.handover();
    let count = |key: &str| {
        entries
            .iter()
            .filter(|e| !e["entry"][key].is_null())
            .count()
    };
    assert_eq!((count("item"), count("scan")), (25, 23));
    let scan = entries.iter().find_map(|e| e["entry"]["scan"].as_str());
    assert!(scan.unwrap().starts_with("/scans/keep/dlc_a/"));
    let released = entries.iter().filter(|e| e["entry"]["release"] == true);
    assert_eq!(released.count(), 1);
    let last = entries.last().unwrap()["seq"].as_i64().unwrap();

    // Once the tick took them, the file holds only what came after.
    bench.tick(last);
    bench.fake.world.borrow_mut().queue = vec![90];
    bench.job().await;
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    let later = bench.handover();
    assert_eq!(later.len(), 2);
    assert!(later.iter().all(|e| e["seq"].as_i64().unwrap() > last));

    let line = bench.report().await;
    assert_eq!(line["refilled_pages"], 24);
    assert_eq!(line["scans_missing"], 1);
    for key in [
        "submit_secs_p50",
        "submit_secs_p90",
        "pages_per_hour",
        "lock_wait_secs_p90",
    ] {
        assert!(
            line[key].as_f64().is_some_and(|n| n >= 0.0),
            "{key}: {line}"
        );
    }
    assert_eq!(line["open_slices"], 0);
}

/// The third slice is exported while the second is submitted. The first goes out alone, as BOINC may
/// refuse all of it.
#[tokio::test]
async fn pg_controller_a_slice_is_exported_beside_a_submit() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    bench.fake.world.borrow_mut().beside = Some(("submit-remote", 2, 3));
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=PAGES, "").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["submitted"], PAGES);
    assert_eq!(result["refill"]["ended"], "dry");
    let log = bench.fake.world.borrow().log.clone();
    let nth = |step: &str, begins: bool, n: usize| {
        log.iter()
            .enumerate()
            .filter(|(_, (s, b))| s == step && *b == begins)
            .nth(n - 1)
            .unwrap()
            .0
    };
    assert!(nth("submit-remote", false, 1) < nth("export", true, 2));
    assert!(nth("export", true, 3) < nth("submit-remote", false, 2));
}

/// BOINC refuses a slice while the next is exported. That one waits for the next hold, and none of
/// its jobs is lost or sent twice.
#[tokio::test]
async fn pg_controller_a_slice_exported_beside_a_refused_one_goes_out_later() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    bench.fake.world.borrow_mut().refuse = (11..=20).collect();
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "jobs_refused");
    assert_eq!(result["refill"]["submitted"], 10);
    assert_eq!(bench.ran("export"), 3);
    assert_eq!(bench.submitted().len(), 10);
    bench.fake.world.borrow_mut().refuse.clear();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

/// The fetcher has its lock beside an export. Nothing is claimed beside the submit of that slice, as
/// BOINC refuses it.
#[tokio::test]
async fn pg_controller_a_busy_claim_is_tried_again_after_the_submit_only() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    {
        let mut world = bench.fake.world.borrow_mut();
        (world.free, world.busy) = (2, 1);
        world.refuse = (11..=20).collect();
    }
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "jobs_refused");
    assert_eq!(bench.fake.world.borrow().busy, 0);
    assert_eq!(bench.ran("claim"), 3);
    assert_eq!(bench.submitted().len(), 10);
    bench.fake.world.borrow_mut().refuse.clear();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

/// A message that the queue has twice gives a page to one slice of the hold only.
#[tokio::test]
async fn pg_controller_a_page_claimed_twice_in_a_hold_is_exported_once() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    // Page 15 is on its way out as the third slice is claimed, and page 5 was submitted.
    bench.fake.world.borrow_mut().queue = (1..=20).chain([15, 5]).chain(21..=25).collect();
    bench.step("w1").await;
    bench.all_done(1..=25, "").await;
    let mut exported = bench.fake.world.borrow().exported.clone();
    exported.sort_unstable();
    assert_eq!(exported, (1..=25).collect::<Vec<_>>());
}

/// Another plan takes room while a slice goes out. What fits of the next slice is submitted, and the
/// other pages, also those claimed meanwhile, keep their claims for a later hold.
#[tokio::test]
async fn pg_controller_a_ledger_that_fills_up_in_a_hold_loses_no_page() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "--max-global-pending 30").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    bench.fake.world.borrow_mut().submit_waits = Some(1);
    let plan = format!("{}-other", bench.plan());
    let ttl = Duration::from_secs(60);
    crate::lease::acquire(&bench.db, &plan, "h", ttl)
        .await
        .unwrap();
    let other = ledger::join(&bench.db, &plan, "o", ttl)
        .await
        .unwrap()
        .unwrap();
    let units = ledger::Amounts::from([(ledger::Resource::Workunits, 15)]);
    let take = async {
        bench.fake.hung.notified().await;
        let ticket = ledger::ticket(&bench.db).await.unwrap();
        let room = ledger::Inventory {
            ticket,
            room: ledger::Amounts::from([(ledger::Resource::Workunits, 30)]),
            plan_workunits: None,
        };
        let id = bench
            .db
            .transaction(async |t| {
                let mut room = ledger::open_room(t, &other, &room).await?;
                room.reserve(t, &units, "test").await
            })
            .await
            .unwrap()
            .unwrap();
        bench.fake.go_on.notify_one();
        id
    };
    let (_, reservation) = tokio::join!(bench.step("w1"), take);
    assert_eq!(bench.result().await["refill"]["ended"], "ledger_full");
    let sent: BTreeMap<String, usize> = (1..=15).map(|n| (id(n), 1)).collect();
    assert_eq!(bench.submitted(), sent);
    let claimed = bench.handover();
    let kept = |n: usize| {
        let mut of = claimed.iter().filter(|e| e["entry"]["page"] == page(n));
        of.clone().count() > 0 && of.all(|e| e["entry"]["release"] != true)
    };
    assert!((1..=PAGES).all(kept));

    bench
        .db
        .transaction(async |t| ledger::unused(t, &other, reservation, &units).await)
        .await
        .unwrap();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

/// Kills the worker before and after each step that a whole refill takes, also where a slice is
/// exported beside a submit.
#[tokio::test]
async fn pg_controller_a_worker_killed_anywhere_submits_no_job_twice() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().hold_slices = 4;
    without_scans(&bench).for_each(drop);
    bench.step("w1").await;
    let ran = bench.fake.world.borrow().ran.clone();
    assert!(ran["export"] >= 3 && ran["submit-remote"] >= 3, "{ran:?}");
    for (step, times) in ran {
        for nth in 1..=times {
            for done in [false, true] {
                let at = (known(&step), nth, done);
                let mut bench = Bench::new(PAGES, Mode::Live, "").await.unwrap();
                bench.refill().hold_slices = 4;
                let pages = without_scans(&bench);
                let note = format!("{at:?}");
                assert!(bench.killed(at).await, "{note} was not reached");
                let after = bench.step("w2").await;
                assert_eq!(after, Step::Decided(Decision::Refilled), "{note}");
                bench.all_done(pages, &note).await;
            }
        }
    }
}

/// The host was cut off while it submitted: nobody knows whether BOINC has the jobs.
#[tokio::test]
async fn pg_controller_an_uncertain_submit_waits_for_the_host() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(10, Mode::Live, "").await else {
        return;
    };
    assert!(bench.killed(("submit-remote", 1, false)).await);
    bench.fake.world.borrow_mut().submitting = (1..=10).map(id).collect();
    for _ in 0..2 {
        bench.step("w2").await;
        assert!(bench.submitted().is_empty());
        let open = store::open_slices(&bench.db, bench.plan()).await.unwrap();
        assert_eq!(open.len(), 1);
        bench.expire().await;
        bench.job().await;
    }
    // The host found that BOINC has them.
    {
        let mut world = bench.fake.world.borrow_mut();
        world.submitting.clear();
        world.submitted = (1..=10).map(|n| (id(n), 1)).collect();
    }
    assert_eq!(bench.step("w2").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=10, "").await;
}

#[tokio::test]
async fn pg_controller_a_plan_that_may_not_refill_runs_no_step() {
    let _one = ONE_AT_A_TIME.lock().await;
    type Change = fn(&mut Bench);
    let cases: [(&str, Mode, &str, Change); 7] = [
        ("", Mode::Live, "", |b| b.refill().live = false),
        ("no_bad_job_gate", Mode::Live, "", |b| {
            b.refill().bad_job_gate_live = false;
        }),
        ("host_gate_off", Mode::Live, "", |b| {
            b.fake.world.borrow_mut().kind_gate = Some("preview");
        }),
        ("draining", Mode::Live, "--drain", |_| ()),
        ("timers_paused", Mode::Live, "", |b| {
            std::fs::write(b.dir.join("paused"), "").unwrap();
        }),
        ("not_side_by_side", Mode::Live, "", |b| {
            std::fs::remove_file(b.dir.join("side-by-side")).unwrap();
        }),
        ("ledger_in_shadow", Mode::Shadow, "", |_| ()),
    ];
    for (ended, mode, flags, change) in cases {
        let Some(mut bench) = Bench::new(5, mode, flags).await else {
            return;
        };
        change(&mut bench);
        bench.step("w1").await;
        let result = bench.result().await;
        if ended.is_empty() {
            assert_eq!(result["shadow"], true);
        } else {
            assert_eq!(result["refill"]["ended"], ended, "{result}");
            assert_eq!(result["refill"]["submitted"], 0, "{ended}");
        }
        let world = bench.fake.world.borrow();
        for step in ["claim", "push", "export", "submit-remote"] {
            assert!(!world.ran.contains_key(step), "{step} ran: {ended}");
        }
    }
}

#[tokio::test]
async fn pg_controller_a_refill_stops_at_the_cap_for_every_plan() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "--max-global-pending 12").await else {
        return;
    };
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    let result = bench.result().await;
    assert_eq!(bench.submitted().len(), 12, "{result}");
    bench.all_done(1..=12, "").await;
}

#[tokio::test]
async fn pg_controller_a_page_of_another_plan_is_left_alone() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    let plan = format!("{}-other", bench.plan());
    let ttl = Duration::from_secs(60);
    crate::lease::acquire(&bench.db, &plan, "h", ttl)
        .await
        .unwrap();
    let other = ledger::join(&bench.db, &plan, "o", ttl)
        .await
        .unwrap()
        .unwrap();
    bench
        .db
        .transaction(async |t| ledger::take_pages(t, &other, &[page(3)]).await)
        .await
        .unwrap();
    bench.step("w1").await;
    bench.all_done([1, 2, 4, 5].into_iter(), "").await;
}

#[tokio::test]
async fn pg_controller_a_failed_export_loses_nothing() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().fail_export = Some(1);
    bench.fake.world.borrow_mut().no_scan = [3].into();
    bench.step("w1").await;
    bench.expire().await;
    bench.job().await;
    bench.step("w1").await;
    bench.all_done((1..=PAGES).filter(|n| *n != 3), "").await;
    // The first worker gave the page back and then failed. The report has it from the hold (#1698).
    assert_eq!(bench.result().await["refill"]["scans_missing"], 0);
    assert_eq!(bench.report().await["scans_missing"], 1);
}

/// The tick's state with these pages claimed.
fn claimed_by_the_tick(bench: &Bench, pages: &[usize]) {
    let path = bench.dir.join("state.json");
    let mut state: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    for n in pages {
        state["claims"][page(*n)] =
            json!({"batch": "dlc_a", "scan_base": item(*n)["scan"], "message": id(*n)});
    }
    std::fs::write(path, state.to_string()).unwrap();
}

/// A journal counts from the moment it is there, so its page needs no more room.
#[tokio::test]
async fn pg_controller_an_unfinished_export_ends_at_a_full_cap() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "--max-global-pending 3").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1, 2, 3, 4]);
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals = [1, 2, 3].into();
        world.prepared = [1, 2, 3].into();
    }
    bench.step("w1").await;
    bench.all_done(1..=3, "").await;
    assert_eq!(bench.result().await["refill"]["ended"], "global_cap");
}

#[tokio::test]
async fn pg_controller_a_journal_without_a_scan_keeps_its_claim() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1, 2]);
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals = [1].into();
        world.prepared = [1].into();
        world.no_scan = [1].into();
    }
    bench.step("w1").await;
    // The other page goes on (#1698).
    bench.all_done(2..=2, "").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["scans_missing"], 1, "{result}");
    let entries = bench.handover();
    assert_eq!(entries.len(), 1, "{entries:?}");
    assert_eq!(entries[0]["entry"]["page"], page(2));

    // With its scan there again it goes out, by a new worker too.
    bench.fake.world.borrow_mut().no_scan.clear();
    bench.job().await;
    bench.step("w2").await;
    bench.all_done(1..=2, "").await;
    assert_eq!(bench.result().await["refill"]["scans_missing"], 0);
}

#[tokio::test]
async fn pg_controller_a_journal_goes_out_only_with_the_scan_it_was_made_from() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1, 2, 3]);
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals = [1, 2].into();
        world.prepared = [1, 2].into();
        // Page 3 has no journal, so any scan will do for it.
        world.changed_scan = [1, 3].into();
    }
    bench.step("w1").await;
    // Another scan would give page 1 a second job (#1698). The others go on.
    bench.all_done(2..=3, "").await;
    assert!(!bench.fake.world.borrow().exported.contains(&1));
    let result = bench.result().await;
    assert_eq!(result["refill"]["scans_missing"], 1, "{result}");
    assert_eq!(given_back(&bench), BTreeSet::new());

    // With the job's scan there again it goes out.
    bench.fake.world.borrow_mut().changed_scan.clear();
    bench.job().await;
    bench.step("w2").await;
    bench.all_done(1..=3, "").await;
    assert_eq!(bench.result().await["refill"]["scans_missing"], 0);
}

/// The pages whose claims the worker gave back.
fn given_back(bench: &Bench) -> BTreeSet<String> {
    let entries = bench.handover();
    let released = entries.iter().filter(|e| e["entry"]["release"] == true);
    released
        .map(|e| e["entry"]["page"].as_str().unwrap().to_owned())
        .collect()
}

/// The jobs whose room was given back unused.
async fn unused(bench: &Bench) -> i64 {
    bench
        .one(
            "SELECT coalesce(sum(c.units), 0)::int8 FROM usnm_controller.room_charges c
             JOIN usnm_controller.reservations r ON r.id = c.reservation
             WHERE r.plan=$1 AND c.state='unused' AND c.resource='workunits'",
        )
        .await
}

/// The same hold fills the cap: it uses the room of the pages that got no job for others.
#[tokio::test]
async fn pg_controller_room_of_pages_given_back_is_used_again() {
    let _one = ONE_AT_A_TIME.lock().await;
    // Slices of 10, 2 and 4 pages: one hold has room for them, or it ends after the second.
    for (slices, holds) in [(3, vec![12]), (2, vec![8, 4])] {
        let Some(mut bench) = Bench::new(PAGES, Mode::Live, "--max-global-pending 12").await else {
            return;
        };
        bench.config.plans[0].refill.as_mut().unwrap().hold_slices = slices;
        bench.fake.world.borrow_mut().answered = (1..=4).collect();
        bench.step("w1").await;
        assert_eq!(given_back(&bench), (1..=4).map(page).collect());
        assert_eq!(unused(&bench).await, 4);
        let submitted: Vec<i64> = bench
            .one(
                "SELECT array_agg(n ORDER BY hold) FROM (
                     SELECT s.hold, sum(s.submitted)::int8 AS n
                     FROM usnm_controller.refill_slices s
                     JOIN usnm_controller.refill_holds h ON h.id = s.hold
                     WHERE h.plan = $1 GROUP BY s.hold HAVING sum(s.submitted) > 0) x",
            )
            .await;
        assert_eq!(submitted, holds, "hold_slices {slices}");
        bench.all_done(5..=16, "").await;
    }
}

/// `hold_pages` lets a hold go past the tick's own `--refill-cap`.
#[tokio::test]
async fn pg_controller_a_hold_can_be_longer_than_a_tick() {
    let _one = ONE_AT_A_TIME.lock().await;
    for (pages, holds) in [(None, vec![10, 10, 10, 10]), (Some(30), vec![30, 10])] {
        let Some(mut bench) = Bench::new(40, Mode::Live, "--refill-cap 10").await else {
            return;
        };
        bench.refill().hold_slices = 4;
        bench.refill().hold_pages = pages;
        bench.step("w1").await;
        let submitted: Vec<i64> = bench
            .one(
                "SELECT array_agg(n ORDER BY hold) FROM (
                     SELECT s.hold, sum(s.submitted)::int8 AS n
                     FROM usnm_controller.refill_slices s
                     JOIN usnm_controller.refill_holds h ON h.id = s.hold
                     WHERE h.plan = $1 GROUP BY s.hold HAVING sum(s.submitted) > 0) x",
            )
            .await;
        assert_eq!(submitted, holds, "hold_pages {pages:?}");
        bench.all_done(1..=40, "").await;
    }
}

#[tokio::test]
async fn pg_controller_pages_answered_since_their_claim_are_given_back() {
    let _one = ONE_AT_A_TIME.lock().await;
    // Some of the pages, and all of them.
    for answered in [vec![4, 9], (1..=PAGES).collect()] {
        let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
            return;
        };
        bench.fake.world.borrow_mut().answered = answered.iter().copied().collect();
        assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
        let others = || (1..=PAGES).filter(|n| !answered.contains(n));
        bench.all_done(others(), "").await;
        let pages: BTreeSet<String> = answered.iter().map(|n| page(*n)).collect();
        assert_eq!(given_back(&bench), pages);
        let result = bench.result().await;
        assert_eq!(result["refill"]["submitted"], others().count());
        assert_eq!(result["refill"]["ended"], "dry");
        let owned: i64 = bench
            .one("SELECT count(*) FROM usnm_controller.page_owners WHERE plan=$1")
            .await;
        assert_eq!(owned, 0);
        assert_eq!(unused(&bench).await, answered.len() as i64);

        // The next hold leaves them alone.
        let exports = bench.fake.world.borrow().ran["export"];
        bench.job().await;
        bench.step("w1").await;
        assert_eq!(bench.fake.world.borrow().ran["export"], exports);
    }
}

#[tokio::test]
async fn pg_controller_a_clock_set_forward_hides_no_job() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().clock_jumped = true;
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=PAGES, "").await;
    assert_eq!(given_back(&bench), BTreeSet::new());
    let world = bench.fake.world.borrow();
    let count = |step: &str| world.ran[step];
    assert_eq!(
        world.whole_reads,
        count("batch-inventory") + count("export")
    );
}

/// The first read has the page's journal as prepared, and the export finishes it.
#[tokio::test]
async fn pg_controller_a_clock_set_forward_hides_no_finished_journal() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1]);
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals = [1].into();
        world.prepared = [1].into();
        world.clock_jumped = true;
    }
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=1, "").await;
    assert_eq!(given_back(&bench), BTreeSet::new());
}

#[tokio::test]
async fn pg_controller_a_prepared_journal_that_was_passed_over_stops_the_worker() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1, 2, 3]);
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals = [1].into();
        world.prepared = [1].into();
        world.answered = [1, 2].into();
    }
    bench.step("w1").await;
    assert_eq!(bench.submitted(), BTreeMap::from([(id(3), 1)]));
    assert_eq!(given_back(&bench), [page(2)].into());
    let error: String = bench
        .one("SELECT coalesce(last_error, '') FROM usnm_controller.jobs WHERE plan=$1 ORDER BY id DESC LIMIT 1")
        .await;
    assert!(error.contains("has a prepared journal"), "{error}");
}

#[tokio::test]
async fn pg_controller_a_refused_job_waits_and_holds_nothing_up() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().refuse = [3].into();
    bench.step("w1").await;
    assert_eq!(bench.result().await["refill"]["submitted"], PAGES - 1);
    let others = || (1..=PAGES).filter(|n| *n != 3);
    bench.all_done(others(), "").await;
    // Once it passes, it goes out as any other.
    bench.fake.world.borrow_mut().refuse.clear();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

#[tokio::test]
async fn pg_controller_a_host_that_refuses_all_gets_no_further_slice() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().refuse = (1..=PAGES).collect();
    bench.step("w1").await;
    assert_eq!(bench.result().await["refill"]["ended"], "jobs_refused");
    assert_eq!(bench.fake.world.borrow().ran["export"], 1);
    assert!(bench.submitted().is_empty());
    // The next hold settles the slice, and offers its jobs again.
    bench.fake.world.borrow_mut().refuse.clear();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

#[tokio::test]
async fn pg_controller_a_refused_slice_ends_the_job() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().refuse = (11..=PAGES).collect();
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "jobs_refused");
    assert_eq!(result["refill"]["submitted"], 10);
    assert_eq!(bench.ran("export"), 2);
}

const REASON: &str = "worker 999 is unknown";

impl Bench {
    /// The waits of the refused jobs are over, and there is a new refill job.
    async fn waited(&self) {
        sql(
            &self.db,
            "UPDATE usnm_controller.refill_refusals SET next_try = now()",
        )
        .await;
        self.job().await;
    }

    /// The refused jobs in the ledger: how many, their most tries, and how many ended so.
    async fn refusals(&self, ended: &str) -> (i64, i32, i64) {
        let query = "SELECT count(*), coalesce(max(tries), 0), count(*) FILTER (WHERE ended = $2)
             FROM usnm_controller.refill_refusals WHERE plan=$1";
        self.db
            .transaction(async |t| {
                let row = t.query_one(query, &[&self.plan(), &ended]).await?;
                Ok((row.get(0), row.get(1), row.get(2)))
            })
            .await
            .unwrap()
    }
}

#[tokio::test]
async fn pg_controller_a_job_refused_for_good_is_given_up() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.lasting = Some(REASON);
    }
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 1, 0));
    // Not before its time.
    let submits = bench.ran("submit-remote");
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.ran("submit-remote"), submits);
    // An older `onprem-step.sh` can't give it up: that is no try, and nothing fails.
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 2, 0));
    bench.fake.world.borrow_mut().no_give_up = true;
    bench.waited().await;
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    assert_eq!(bench.refusals("given_up").await, (1, 2, 0));
    assert!(bench.fake.world.borrow().given_up.is_empty());
    // The third refusal is the last.
    bench.fake.world.borrow_mut().no_give_up = false;
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 3, 1));
    let line = report::lines(&bench.db, 1).await.unwrap().join("");
    assert!(
        line.contains(r#""given_up_jobs":1"#) && line.contains(REASON),
        "{line}"
    );
    // It stays so for as long as the host reports the job.
    sql(
        &bench.db,
        "UPDATE usnm_controller.refill_refusals SET last_at = now() - interval '91 days'",
    )
    .await;
    let submits = bench.ran("submit-remote");
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 3, 1));
    assert_eq!(bench.ran("submit-remote"), submits);
    bench.all_done((1..=PAGES).filter(|n| *n != 3), "").await;
}

/// The plan's journals are archived before the host's records of the same jobs.
#[tokio::test]
async fn pg_controller_a_refusal_stays_while_the_host_reports_it() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3, 4].into();
        world.lasting = Some(REASON);
    }
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (2, 1, 0));
    {
        let mut world = bench.fake.world.borrow_mut();
        world.journals.remove(&3);
        world.journals.remove(&4);
        world.given_up.insert(id(4));
    }
    // The tick is through with their claims.
    bench.tick(bench.handover().last().unwrap()["seq"].as_i64().unwrap());
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (2, 1, 1));
    // Once the host has none either, only what it gave up is history.
    bench.fake.world.borrow_mut().refused.clear();
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 1, 1));
}

/// A job that was given up and archived can be reserved again under the same id.
#[tokio::test]
async fn pg_controller_a_job_reserved_again_starts_afresh() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.lasting = Some(REASON);
    }
    for _ in 0..3 {
        bench.waited().await;
        bench.step("w1").await;
    }
    assert_eq!(bench.refusals("given_up").await, (1, 3, 1));
    {
        let mut world = bench.fake.world.borrow_mut();
        world.given_up.clear();
        world.reserved_again += 1;
        *world.refusals.get_mut(&id(3)).unwrap() += 1;
    }
    let submits = bench.ran("submit-remote");
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 0, 0));
    assert_eq!(bench.ran("submit-remote"), submits);
    bench.fake.world.borrow_mut().refuse.clear();
    bench.waited().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

/// The archive can take a job that the worker kept, or one with tries left, and the page be reserved
/// and refused again before an inventory is read.
#[tokio::test]
async fn pg_controller_another_reservation_does_not_get_the_last_ones_tries() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.lasting = Some(REASON);
    }
    let again = || {
        let mut world = bench.fake.world.borrow_mut();
        world.reserved_again += 1;
        *world.refusals.get_mut(&id(3)).unwrap() += 1;
    };
    bench.step("w1").await;
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("kept").await, (1, 2, 0));
    again();
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("kept").await, (1, 0, 0));
    sql(
        &bench.db,
        "UPDATE usnm_controller.refill_refusals SET ended = 'kept'",
    )
    .await;
    // The same reservation stays kept.
    *bench
        .fake
        .world
        .borrow_mut()
        .refusals
        .get_mut(&id(3))
        .unwrap() += 1;
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("kept").await, (1, 0, 1));
    again();
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("kept").await, (1, 0, 0));
}

/// What the ledger keeps of a job that was given up is history once the host has no refusal of it.
#[tokio::test]
async fn pg_controller_a_job_given_up_before_goes_out_when_reserved_again() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.lasting = Some(REASON);
    }
    for _ in 0..3 {
        bench.waited().await;
        bench.step("w1").await;
    }
    assert_eq!(bench.refusals("given_up").await, (1, 3, 1));
    {
        let mut world = bench.fake.world.borrow_mut();
        world.given_up.clear();
        world.refused.clear();
        world.refuse.clear();
        world.reserved_again += 1;
    }
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.refusals("given_up").await, (1, 3, 1));
    bench.all_done(1..=PAGES, "").await;
}

/// The worker died before it saw the submit step's end: only the inventory tells of the refusal, so
/// it is written down as no try. That the host gave the job up counts all the same.
#[tokio::test]
async fn pg_controller_a_death_amid_a_refusal_counts_no_try() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.lasting = Some(REASON);
    }
    assert!(bench.killed(("submit-remote", 1, true)).await);
    assert_eq!(bench.refusals("given_up").await, (0, 0, 0));
    for _ in 0..2 {
        bench.step("w2").await;
        assert_eq!(bench.refusals("given_up").await, (1, 0, 0));
        bench.job().await;
    }
    for tries in 1..=2 {
        bench.waited().await;
        bench.step("w2").await;
        assert_eq!(bench.refusals("given_up").await, (1, tries, 0));
    }
    // Now as the host has given it up.
    bench.waited().await;
    let next = bench.ran("submit-remote") + 1;
    assert!(bench.killed(("submit-remote", next, true)).await);
    assert_eq!(bench.refusals("given_up").await, (1, 2, 0));
    bench.step("w3").await;
    assert_eq!(bench.refusals("given_up").await, (1, 2, 1));
    assert_eq!(bench.ran("submit-remote"), next);
    bench.all_done([1, 2, 4, 5].into_iter(), "").await;
}

#[tokio::test]
async fn pg_controller_refusals_in_a_row_stop_the_worker() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().refusals_pause = 10;
    // One job in the first slice goes out, so the row begins after it.
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = (2..=PAGES).collect();
        world.lasting = Some(REASON);
    }
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "refusals_paused", "{result}");
    assert_eq!(bench.ran("export"), 2);
    let line = report::lines(&bench.db, 1).await.unwrap().join("");
    assert!(line.contains(r#""refusals_paused":true"#), "{line}");
    // The report says so too when the plan has no rows of refusals.
    for (from, to) in [(bench.plan(), "elsewhere"), ("elsewhere", bench.plan())] {
        let sql =
            format!("UPDATE usnm_controller.refill_refusals SET plan='{to}' WHERE plan='{from}'");
        bench
            .db
            .transaction(async |t| Ok(t.batch_execute(&sql).await?))
            .await
            .unwrap();
        let line = report::lines(&bench.db, 1).await.unwrap().join("");
        assert!(line.contains(r#""refusals_paused":true"#), "{line}");
    }
    // It stays so, though the host would take them now.
    bench.fake.world.borrow_mut().refuse.clear();
    let submits = bench.ran("submit-remote");
    bench.waited().await;
    bench.step("w1").await;
    assert_eq!(bench.result().await["refill"]["ended"], "refusals_paused");
    assert_eq!(bench.ran("submit-remote"), submits);
    bench.settle(true).await.unwrap();
    // Until a new start.
    bench.refusals.borrow_mut().clear();
    bench.waited().await;
    bench.step("w2").await;
    bench.all_done(1..=PAGES, "").await;
}

#[tokio::test]
async fn pg_controller_refusals_count_when_the_ledger_fails() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = (1..=5).collect();
        // PostgreSQL takes no such text.
        world.lasting = Some("a \0 reason");
    }
    bench.step("w1").await;
    assert_eq!(bench.ran("submit-remote"), 1);
    assert_eq!(bench.refusals("given_up").await, (0, 0, 0));
    assert_eq!(bench.refusals.borrow()[bench.plan()].len(), 5);
}

/// A refusal that can change, a lock that is held and a failed step are no refusals for good.
#[tokio::test]
async fn pg_controller_what_can_change_is_no_refusal_for_good() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().refusals_pause = 1;
    {
        let mut world = bench.fake.world.borrow_mut();
        world.refuse = [3].into();
        world.fail_export = Some(1);
    }
    for _ in 0..5 {
        bench.expire().await;
        bench.step("w1").await;
        bench.job().await;
    }
    assert_eq!(bench.refusals("given_up").await, (0, 0, 0));
    assert!(bench.refusals.borrow().is_empty());
    bench.fake.world.borrow_mut().refuse.clear();
    bench.expire().await;
    bench.step("w1").await;
    bench.all_done(1..=PAGES, "").await;
}

/// Such a job has no workunit, and is not to be submitted again.
#[tokio::test]
async fn pg_controller_a_job_the_host_settled_is_not_counted() {
    let _one = ONE_AT_A_TIME.lock().await;
    // The settled jobs have a result to collect, which alone would stop the refill.
    let more = "--backlog-refill-under 5";
    let Some(bench) = Bench::new(PAGES, Mode::Live, more).await else {
        return;
    };
    bench.fake.world.borrow_mut().exact_only = (1..=3).collect();
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["submitted"], PAGES - 3, "{result}");
    bench.all_done(4..=PAGES, "").await;
}

#[tokio::test]
async fn pg_controller_a_lookup_does_not_count_a_job_the_host_settled() {
    let _one = ONE_AT_A_TIME.lock().await;
    for collected in [false, true] {
        let Some(bench) = Bench::new(10, Mode::Live, "").await else {
            return;
        };
        bench.fake.world.borrow_mut().exact_only = (1..=3).collect();
        assert!(bench.killed(("submit-remote", 1, true)).await);
        bench.fake.world.borrow_mut().collected = collected;
        bench.settle(true).await.unwrap();
        let slices = "SELECT coalesce(sum(submitted), 0)::bigint
             FROM usnm_controller.refill_slices s JOIN usnm_controller.refill_holds h ON h.id = s.hold
             WHERE h.plan = $1";
        assert_eq!(bench.one::<i64>(slices).await, 7, "collected: {collected}");
    }
}

/// The plan may have no refill job for long, or go back to the tick.
#[tokio::test]
async fn pg_controller_a_killed_hold_is_settled_without_a_job() {
    let _one = ONE_AT_A_TIME.lock().await;
    for all in [false, true] {
        // Draining, and without the gate: nothing is submitted.
        let Some(mut bench) = Bench::new(PAGES, Mode::Live, "--drain").await else {
            return;
        };
        let flags = bench.dir.join("tick.flags");
        let draining = std::fs::read_to_string(&flags).unwrap();
        std::fs::write(&flags, draining.replace("--drain", "")).unwrap();
        assert!(bench.killed(("submit-remote", 1, true)).await);
        std::fs::write(&flags, draining).unwrap();
        bench.refill().bad_job_gate_live = false;
        let open = async || {
            let slices = store::open_slices(&bench.db, bench.plan()).await.unwrap();
            slices.len()
        };
        assert_eq!(open().await, 1);
        let claims = bench.ran("claim");
        if !all {
            // Its hold may still run.
            bench.settle(false).await.unwrap();
            assert_eq!(open().await, 1);
            sql(
                &bench.db,
                "UPDATE usnm_controller.refill_holds SET started_at = now() - interval '2 hours'
                 WHERE ended_at IS NULL",
            )
            .await;
        }
        // Settling adds nothing, so it does not wait for the counts.
        bench.unsent.lock().unwrap().take();
        bench.settle(all).await.unwrap();
        bench.all_done(1..=10, "").await;
        assert_eq!(bench.ran("claim"), claims);
        // Nothing is left, so the locks are left alone.
        let locks = bench.ran("lock-acquire");
        bench.settle(false).await.unwrap();
        assert_eq!(bench.ran("lock-acquire"), locks);
        // The operator is told when it could not be done.
        std::fs::write(bench.dir.join("paused"), "").unwrap();
        assert!(bench.settle(true).await.is_err());
    }
}

/// An hour before its end a lease is the tick's to renew, however long the hold has run.
#[tokio::test]
async fn pg_controller_a_lease_about_to_end_is_left_to_the_tick() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[1, 2, 3]);
    let path = bench.dir.join("state.json");
    let mut state: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    state["claims"][page(2)]["lease_until"] = json!(host::now() + 3000.0);
    state["claims"][page(3)]["lease_until"] = json!(host::now() + 7200.0);
    std::fs::write(path, state.to_string()).unwrap();
    bench.step("w1").await;
    bench.all_done([1, 3].into_iter(), "").await;
}

/// A claim may come too near its end while its page is exported. Its job waits for the tick to
/// renew the claim, and that is no refusal.
#[tokio::test]
async fn pg_controller_a_lease_that_runs_down_in_the_export_holds_its_job_back() {
    let _one = ONE_AT_A_TIME.lock().await;
    // The first three pages make a unit of their own.
    for others in [vec![1, 2, 3], vec![]] {
        let Some(bench) = Bench::new(0, Mode::Live, "").await else {
            return;
        };
        let pages: Vec<usize> = others.iter().copied().chain([4]).collect();
        claimed_by_the_tick(&bench, &pages);
        bench.fake.world.borrow_mut().slow_export = Duration::from_millis(3200);
        let path = bench.dir.join("state.json");
        let lease = |until: f64| {
            let mut state: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
            state["claims"][page(4)]["lease_until"] = json!(until);
            std::fs::write(&path, state.to_string()).unwrap();
        };
        lease(host::now() + 3603.0);
        bench.step("w1").await;
        assert!(bench.fake.world.borrow().journals.contains(&4));
        let sent: BTreeMap<String, usize> = others.iter().map(|n| (id(*n), 1)).collect();
        assert_eq!(bench.submitted(), sent);
        let result = bench.result().await;
        assert_eq!(result["refill"]["submitted"], others.len());
        assert_ne!(result["refill"]["ended"], "jobs_refused");
        lease(host::now() + 7200.0);
        bench.job().await;
        bench.step("w1").await;
        bench.all_done(pages.into_iter(), "").await;
    }
}

/// A tick without a status page counts nothing there, so the page may fail
/// once the hold has begun.
#[tokio::test]
async fn pg_controller_a_plan_without_a_status_page_does_not_need_one() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    let path = bench.dir.join("tick.json");
    let mut tick: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    tick.as_object_mut().unwrap().remove("server_status_url");
    std::fs::write(&path, tick.to_string()).unwrap();
    let flags = std::fs::read_to_string(bench.dir.join("tick.flags")).unwrap();
    let settings = Settings::parse(bench.plan(), APP, &tick.to_string(), &flags).unwrap();
    assert_eq!(settings.status, Status::Unread);
    bench.digest = settings.digest;
    bench.tick(0);
    bench.fake.world.borrow_mut().page_fails = Some(bench.unsent.clone());
    bench.step("w1").await;
    assert!(bench.unsent.lock().unwrap().is_none());
    bench.all_done(1..=PAGES, "").await;
}

/// The tick learns which scans were left in place (#2653), and the plan stays the same plan.
#[tokio::test]
async fn pg_controller_a_scan_read_in_place_is_handed_over_as_such() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    let path = bench.dir.join("tick.json");
    let mut tick: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    tick["scan_in_place"] = json!(["/scans"]);
    std::fs::write(&path, tick.to_string()).unwrap();
    let pages = without_scans(&bench);
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    bench.all_done(pages, "").await;
    for e in bench.handover() {
        let in_place = e["entry"]["pushed_to"]
            .as_str()
            .is_some_and(|to| to.starts_with("in-place:"));
        assert_eq!(in_place, !e["entry"]["scan"].is_null(), "{e}");
    }
}

/// The smallest hold still has room for a refused job and for another.
#[tokio::test]
async fn pg_controller_the_smallest_hold_tries_a_refused_job_again() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(3, Mode::Live, "--refill-cap 2").await else {
        return;
    };
    bench.fake.world.borrow_mut().refuse = [1].into();
    bench.step("w1").await;
    bench.fake.world.borrow_mut().refuse.clear();
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=3, "").await;
}

#[tokio::test]
async fn pg_controller_a_claim_out_of_time_goes_on() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(10, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().spent = Some(4);
    bench.step("w1").await;
    bench.all_done(1..=10, "").await;
    assert_eq!(bench.fake.world.borrow().ran["export"], 1);
}

#[tokio::test]
async fn pg_controller_a_claim_waits_for_the_fetcher() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().busy = usize::MAX;
    let lock = bench.config.plans[0]
        .refill
        .as_ref()
        .unwrap()
        .admission_lock
        .clone();
    // A tick gets its turn while the worker waits.
    let tick = async {
        while bench.ran("claim") == 0 {
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        let turn = loop {
            let turn = Admission::acquire(&lock, false, Duration::ZERO).await;
            if let Some(turn) = turn.unwrap() {
                break turn;
            }
            tokio::time::sleep(Duration::from_millis(1)).await;
        };
        assert!(bench.fake.world.borrow().locked.is_empty());
        let charges = ledger::open_charges(&bench.db, bench.plan()).await;
        assert_eq!(charges.unwrap().len(), 0);
        let tries = bench.ran("claim");
        bench.fake.world.borrow_mut().busy = 0;
        drop(turn);
        tries
    };
    // The same job goes on.
    let (step, tries) = tokio::join!(bench.step("w1"), tick);
    assert_ne!(step, Step::PutBack);
    let result = bench.result().await;
    assert_eq!(result["refill"]["submitted"], 5);
    assert_eq!(result["refill"]["ended"], "dry");
    assert!(bench.ran("claim") > tries);
    bench.all_done(1..=5, "").await;
}

/// A short run of the fetcher does not cost another reading of all journals.
#[tokio::test]
async fn pg_controller_a_hold_waits_out_a_short_run_of_the_fetcher() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().busy = 1;
    bench.step("w1").await;
    bench.all_done(1..=5, "").await;
    // The second hold finds the queue empty.
    assert_eq!(bench.result().await["refill"]["holds"], 2);
    assert_eq!(bench.ran("batch-inventory"), 2);
}

/// The tick keeps the lock for a whole gold run.
#[tokio::test]
async fn pg_controller_a_tick_that_keeps_the_admission_lock_is_no_failure() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    let lock = bench.config.plans[0]
        .refill
        .as_ref()
        .unwrap()
        .admission_lock
        .clone();
    let gold = Admission::acquire(&lock, false, Duration::ZERO).await;
    let gold = gold.unwrap().unwrap();
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    assert_eq!(bench.result().await["refill"]["ended"], "admission_busy");
    assert_eq!(bench.ran("batch-inventory"), 0);
    let settled = bench.settle(true).await.unwrap_err().to_string();
    assert!(settled.contains("admission_busy"), "{settled}");
    drop(gold);
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=5, "").await;
}

/// Pages claimed before the fetcher took its lock still go out: only a claim needs that lock.
#[tokio::test]
async fn pg_controller_claimed_pages_go_out_under_the_fetchers_lock() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(3, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[11, 12]);
    bench.fake.world.borrow_mut().busy = usize::MAX;
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "claims_locked");
    assert_eq!(result["refill"]["submitted"], 2);
    bench.fake.world.borrow_mut().busy = 0;
    bench.job().await;
    bench.step("w1").await;
    bench.all_done([1, 2, 3, 11, 12].into_iter(), "").await;
}

/// The queue may give a page again that is already part of the slice. It goes out once.
#[tokio::test]
async fn pg_controller_a_page_claimed_again_is_in_the_slice_once() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(3, Mode::Live, "").await else {
        return;
    };
    claimed_by_the_tick(&bench, &[2, 11]);
    bench.step("w1").await;
    bench.all_done([1, 2, 3, 11].into_iter(), "").await;
    assert!(bench.submitted().values().all(|times| *times == 1));
}

/// Pages claimed ahead take no room, and later holds export them.
#[tokio::test]
async fn pg_controller_pages_are_claimed_ahead_of_the_room() {
    let _one = ONE_AT_A_TIME.lock().await;
    let flags = "--max-global-pending 4";
    let Some(mut bench) = Bench::new(30, Mode::Live, flags).await else {
        return;
    };
    bench.refill().claim_ahead = 8;
    bench.step("w1").await;
    assert_eq!(bench.submitted().len(), 4);
    assert_eq!(bench.fake.world.borrow().queue.len(), 30 - 4 - 8);
    // BOINC is done with those jobs, and the fetcher is at work: two more holds' worth is there.
    for sent in [8, 12, 12] {
        {
            let mut world = bench.fake.world.borrow_mut();
            world.busy = usize::MAX;
            world.finished = world.submitted.keys().cloned().collect();
        }
        bench.job().await;
        bench.step("w1").await;
        assert_eq!(bench.submitted().len(), sent);
        assert!(bench.submitted().values().all(|times| *times == 1));
    }
}

/// The third claim step ends only once the third slice is exported, from the stock.
#[tokio::test]
async fn pg_controller_a_slice_with_enough_pages_waits_for_no_claim() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(60, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    bench.refill().hold_slices = 4;
    bench.fake.world.borrow_mut().beside = Some(("claim", 3, 3));
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    assert!(bench.ran("claim") >= 3);
    bench.all_done(1..=60, "").await;
}

/// The second slice waits while pages are claimed ahead. What that step took is not known, so the
/// slice claims nothing: another step would write over its nonce.
#[tokio::test]
async fn pg_controller_a_claim_with_an_unknown_end_is_the_last_of_its_hold() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(60, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    bench.refill().hold_slices = 4;
    bench.fake.world.borrow_mut().unread_claim = Some(2);
    bench.step("w1").await;
    assert_eq!(bench.ran("claim"), 2);
    assert_eq!(bench.fake.world.borrow().unread_claim, None);
    // The next hold finds those pages.
    bench.refill().hold_slices = 20;
    bench.expire().await;
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=60, "").await;
}

/// The second step of a claim ahead ends only once the second slice, made of what the first step
/// claimed, is exported.
#[tokio::test]
async fn pg_controller_a_slice_has_its_turn_after_each_claim_step() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(600, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 1000;
    bench.refill().hold_slices = 2;
    bench.fake.world.borrow_mut().beside = Some(("claim", 3, 2));
    assert_eq!(bench.step("w1").await, Step::Decided(Decision::Refilled));
    assert!(bench.ran("claim") >= 3);
    assert!(bench.submitted().values().all(|times| *times == 1));
}

/// The third slice has pages 21 to 24 and waits for more. The step that claims those gets page 22
/// again.
#[tokio::test]
async fn pg_controller_a_page_claimed_again_beside_its_slice_goes_out_once() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(0, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 14;
    bench.refill().hold_slices = 4;
    {
        let mut world = bench.fake.world.borrow_mut();
        world.queue = (1..=24).chain([22]).chain(25..=34).collect();
        world.beside = Some(("claim", 3, 2));
    }
    bench.step("w1").await;
    bench.all_done(1..=34, "").await;
    let mut exported = bench.fake.world.borrow().exported.clone();
    exported.sort_unstable();
    assert_eq!(exported, (1..=34).collect::<Vec<_>>());
}

/// The claim ahead found the fetcher at work beside the first export. The third slice, which has no
/// page, claims nothing until the second is submitted, and BOINC refuses that one.
#[tokio::test]
async fn pg_controller_a_busy_claim_ahead_is_tried_again_after_the_submit_only() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 10;
    bench.refill().hold_slices = 4;
    {
        let mut world = bench.fake.world.borrow_mut();
        (world.free, world.busy) = (2, 1);
        world.refuse = (11..=20).collect();
        world.slow_export = Duration::from_millis(100);
    }
    bench.step("w1").await;
    assert_eq!(bench.result().await["refill"]["ended"], "jobs_refused");
    assert_eq!(bench.fake.world.borrow().busy, 0);
    assert_eq!(bench.ran("claim"), 3);
}

/// With one slice to a hold, a claim never writes a page's claim file while an export reads it.
#[tokio::test]
async fn pg_controller_nothing_is_claimed_beside_the_export_of_a_holds_only_slice() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(60, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    bench.refill().hold_slices = 1;
    bench.fake.world.borrow_mut().slow_claim = Duration::from_millis(100);
    bench.step("w1").await;
    let log = bench.fake.world.borrow().log.clone();
    let mut open = BTreeSet::new();
    for (step, begins) in log {
        if begins {
            open.insert(step);
        } else {
            open.remove(&step);
        }
        assert!(!(open.contains("claim") && open.contains("export")));
    }
    assert!(bench.ran("claim") >= 2 && bench.ran("export") >= 1);
}

/// The claim ahead found the fetcher at work, and the slice after it did not: pages are claimed
/// ahead again.
#[tokio::test]
async fn pg_controller_pages_are_claimed_ahead_again_once_the_fetcher_is_done() {
    let _one = ONE_AT_A_TIME.lock().await;
    let flags = "--max-global-pending 20";
    let Some(mut bench) = Bench::new(60, Mode::Live, flags).await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    {
        let mut world = bench.fake.world.borrow_mut();
        (world.free, world.busy) = (1, 1);
    }
    bench.step("w1").await;
    assert_eq!(bench.fake.world.borrow().busy, 0);
    assert_eq!(bench.submitted().len(), 20);
    assert!(bench.fake.world.borrow().queue.len() < 60 - 20);
}

/// The second slice finds five pages and then an empty queue. Only the third looks once more.
#[tokio::test]
async fn pg_controller_nothing_is_claimed_ahead_from_an_empty_queue() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(mut bench) = Bench::new(15, Mode::Live, "").await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    bench.step("w1").await;
    bench.all_done(1..=15, "").await;
    assert_eq!(bench.ran("claim"), 4);
}

/// Each claim waits for the fetcher's lock, so a hold with pages left does not try at every slice.
#[tokio::test]
async fn pg_controller_a_busy_fetcher_holds_up_one_slice_only() {
    let _one = ONE_AT_A_TIME.lock().await;
    let flags = "--max-global-pending 10";
    let Some(mut bench) = Bench::new(60, Mode::Live, flags).await else {
        return;
    };
    bench.refill().claim_ahead = 20;
    bench.refill().slice_pages = 2;
    bench.refill().hold_slices = 20;
    bench.step("w1").await;
    assert_eq!(bench.submitted().len(), 10);
    let claims = {
        let mut world = bench.fake.world.borrow_mut();
        world.busy = usize::MAX;
        world.finished = world.submitted.keys().cloned().collect();
        world.ran["claim"]
    };
    bench.job().await;
    bench.step("w1").await;
    assert_eq!(bench.submitted().len(), 20);
    assert_eq!(bench.ran("claim"), claims + 1);
}

/// The claims beside the last claimed slice find the lock busy: the hold sends that slice and goes on.
#[tokio::test]
async fn pg_controller_a_hold_goes_on_after_a_busy_claim_beside_its_last_slice() {
    let _one = ONE_AT_A_TIME.lock().await;
    let flags = "--max-global-pending 10";
    for busy in 1..=3 {
        let Some(mut bench) = Bench::new(60, Mode::Live, flags).await else {
            return;
        };
        bench.refill().claim_ahead = 2;
        bench.refill().slice_pages = 2;
        bench.refill().hold_slices = 20;
        bench.step("w1").await;
        assert_eq!(bench.submitted().len(), 10);
        let before = bench.ran("batch-inventory");
        {
            let mut world = bench.fake.world.borrow_mut();
            world.busy = busy;
            world.finished = world.submitted.keys().cloned().collect();
        }
        bench.job().await;
        bench.step("w1").await;
        assert_eq!(bench.submitted().len(), 20, "{busy}");
        assert_eq!(bench.fake.world.borrow().busy, 0);
        // The second hold finds no room left.
        assert_eq!(bench.ran("batch-inventory"), before + 2, "{busy}");
    }
}

#[test]
fn the_stock_of_claimed_pages_grows_while_slices_use_it() {
    assert_eq!(crate::live::ahead(4000, 0, 0), 500);
    // A full slice was drawn from 500: those, and a step more.
    assert_eq!(crate::live::ahead(4000, 0, 500), 1000);
    assert_eq!(crate::live::ahead(4000, 3500, 500), 500);
    assert_eq!(crate::live::ahead(4000, 4000, 0), 0);
    assert_eq!(crate::live::ahead(0, 0, 500), 0);
}

/// The job does not wait for good, and does not call the queues empty.
#[tokio::test]
async fn pg_controller_a_fetcher_that_never_ends_is_not_an_empty_queue() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    bench.fake.world.borrow_mut().busy = usize::MAX;
    bench.step("w1").await;
    let result = bench.result().await;
    assert_eq!(result["refill"]["ended"], "claims_locked");
    assert!(result["refill"]["holds"].as_i64().unwrap() > 2, "{result}");
    assert!(bench.submitted().is_empty());
    // The next job begins anew.
    bench.fake.world.borrow_mut().busy = 0;
    bench.job().await;
    bench.step("w1").await;
    bench.all_done(1..=5, "").await;
}

/// A stop does not wait until the held archive or a gold run gives its lock back.
#[tokio::test]
async fn pg_controller_a_stop_ends_the_wait_for_a_lock() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(5, Mode::Live, "").await else {
        return;
    };
    let refill = bench.config.plans[0].refill.as_ref().unwrap();
    for (path, column) in [
        (&refill.tick_lock, "tick_lock_secs"),
        (&refill.admission_lock, "admission_secs"),
    ] {
        let open = || {
            let mut open = std::fs::OpenOptions::new();
            open.append(true).create(true).open(path).unwrap()
        };
        let held = open();
        held.try_lock().unwrap();
        let stop = async {
            tokio::time::sleep(Duration::from_millis(300)).await;
            bench.stopping.set(true);
        };
        let from = std::time::Instant::now();
        let (step, ()) = tokio::join!(bench.step("w1"), stop);
        assert_eq!(step, Step::PutBack, "{}", path.display());
        assert!(from.elapsed() < Duration::from_secs(5));
        assert_eq!(bench.ran("batch-inventory"), 0);
        drop(held);
        // The ended wait keeps nothing.
        open().try_lock().unwrap();
        // How long it lasted is kept, and the job has not failed and may be taken at once.
        let waited: f64 = bench
            .one(&format!(
                "SELECT {column}::float8 FROM usnm_controller.refill_holds WHERE plan=$1
                 ORDER BY id DESC LIMIT 1"
            ))
            .await;
        assert!(waited >= 0.2, "{column}: {waited}");
        let left: bool = bench
            .one(
                "SELECT state = 'queued' AND failures = 0 AND not_before <= now()
                 FROM usnm_controller.jobs WHERE plan=$1",
            )
            .await;
        assert!(left);
        bench.stopping.set(false);
    }
    assert_eq!(bench.step("w2").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=5, "").await;
}

#[tokio::test]
async fn pg_controller_a_stopped_worker_ends_after_its_step() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(bench) = Bench::new(PAGES, Mode::Live, "").await else {
        return;
    };
    let stop = async {
        while !bench.fake.world.borrow().ran.contains_key("export") {
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        bench.stopping.set(true);
    };
    let (step, ()) = tokio::join!(bench.step("w1"), stop);
    assert_eq!(step, Step::PutBack);
    {
        let world = bench.fake.world.borrow();
        assert!(world.locked.is_empty());
        let ends = |begin| world.log.iter().filter(|(_, b)| *b == begin).count();
        assert_eq!(ends(true), ends(false));
    }
    bench.stopping.set(false);
    bench.expire().await;
    assert_eq!(bench.step("w2").await, Step::Decided(Decision::Refilled));
    bench.all_done(1..=PAGES, "").await;
}
