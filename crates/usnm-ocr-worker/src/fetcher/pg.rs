//! Budgets and byte counts in PostgreSQL (#1413), so every host that fetches
//! shares them and a lost container loses nothing.
//!
//! [`PgBudget`] keeps the same state the pacer's file holds
//! ([`State`]) in one row per egress address and policy,
//! and changes it with the same steps. A change is written only if the row is
//! still the one it was computed from, and is computed again otherwise, so
//! processes on any host take slots one after another without a lock held
//! across a round trip. Slots are times on each host's own clock, as they are
//! in the file: hosts sharing a budget need their clocks in step.
//!
//! The schema is `scripts/onprem/fetch/setup.sql`.

use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::{mpsc, Arc, Mutex, OnceLock};
use std::time::Duration;

use anyhow::Context;
use async_trait::async_trait;
use tokio_postgres::{Client, Config};
use tokio_postgres_rustls::MakeRustlsConnect;

use super::budget::{Budget, Budgets};
use super::daily::ByteLedger;
use super::policy::Policy;
use crate::loc::global::{epoch_ms_in, State};

/// How often a change is computed again before giving up, when other
/// processes keep changing the row first.
const TRIES: usize = 50;
/// How long a caller waits for the byte count's thread before it withdraws
/// a question the thread hasn't started on.
const LEDGER_WAIT: Duration = Duration::from_secs(90);
/// How long the byte count's thread gives the database for one question.
const LEDGER_TRY: Duration = Duration::from_secs(60);

/// Where a question for the byte count's thread stands. The thread starts on
/// a question only if it is still waiting, and its caller withdraws it only
/// if it is still waiting, so an addition is never both given up on and made.
const WAITING: u8 = 0;
const STARTED: u8 = 1;
const WITHDRAWN: u8 = 2;

fn now_ms() -> u64 {
    epoch_ms_in(Duration::ZERO)
}

pub(super) fn signed(n: u64) -> i64 {
    i64::try_from(n).unwrap_or(i64::MAX)
}

pub(super) fn unsigned(n: i64) -> u64 {
    u64::try_from(n).unwrap_or(0)
}

struct Session {
    client: Arc<Client>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Session {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// The fetch database: one connection, made on first use and again after it drops.
pub struct Db {
    config: Config,
    tls: MakeRustlsConnect,
    location: String,
    what: String,
    session: tokio::sync::Mutex<Option<Session>>,
}

impl std::fmt::Debug for Db {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.what)
    }
}

impl Db {
    /// `location` is a `postgres://` location as the queue database takes it:
    /// `?user=`, `sslcert=`, `sslkey=` and `sslrootcert=`, and no password.
    pub fn new(location: &str) -> anyhow::Result<Self> {
        let (mut config, tls, what) = usnm_store::pgmq::connection_options(location)?;
        config
            .application_name("usnm-fetch")
            .options("-c statement_timeout=30000 -c lock_timeout=15000 -c synchronous_commit=on");
        Ok(Self {
            config,
            tls,
            location: location.to_owned(),
            what,
            session: tokio::sync::Mutex::new(None),
        })
    }

    pub(crate) async fn client(&self) -> anyhow::Result<Arc<Client>> {
        let mut session = self.session.lock().await;
        if let Some(s) = session.as_ref() {
            if !s.client.is_closed() {
                return Ok(Arc::clone(&s.client));
            }
        }
        let (client, connection) = self
            .config
            .connect(self.tls.clone())
            .await
            .with_context(|| format!("connecting to the fetch database ({})", self.what))?;
        let task = tokio::spawn(async move {
            if let Err(error) = connection.await {
                tracing::warn!(%error, "fetch database connection closed");
            }
        });
        let client = Arc::new(client);
        *session = Some(Session {
            client: Arc::clone(&client),
            task,
        });
        Ok(client)
    }

    /// Drop the session, so the next call connects anew: for one that stopped
    /// answering without closing.
    pub(crate) async fn discard(&self) {
        *self.session.lock().await = None;
    }
}

/// One policy's request budget for one egress address, in the database.
#[derive(Debug)]
pub struct PgBudget {
    db: Arc<Db>,
    egress: String,
    policy: String,
    label: String,
    normal: Duration,
    slow: Duration,
    slow_for: Option<Duration>,
    /// Names this user of the budget, to keep the time of its last request.
    who: Option<String>,
}

impl PgBudget {
    /// Runs `f` on the state and writes the result back, unless another
    /// process changed the row meanwhile: then `f` runs again on the new
    /// state. A slow-down whose time is up is lifted first.
    async fn with_state<T>(&self, f: impl Fn(&mut State) -> T) -> anyhow::Result<T> {
        let client = self.db.client().await?;
        let key: [&(dyn tokio_postgres::types::ToSql + Sync); 2] = [&self.egress, &self.policy];
        for _ in 0..TRIES {
            let row = client
                .query_opt(
                    "SELECT state, version FROM usnm_fetch.budgets WHERE egress=$1 AND policy=$2",
                    &key,
                )
                .await?;
            let Some(row) = row else {
                // A new budget starts from now, as an empty state file does.
                client
                    .execute(
                        "INSERT INTO usnm_fetch.budgets(egress, policy, state) VALUES($1, $2, $3)
                         ON CONFLICT(egress, policy) DO NOTHING",
                        &[
                            &self.egress,
                            &self.policy,
                            &serde_json::to_value(State::default())?,
                        ],
                    )
                    .await?;
                continue;
            };
            let (stored, version): (serde_json::Value, i64) = (row.get(0), row.get(1));
            // A state that can't be read never undoes a hold or a slow-down.
            let was: Option<State> = serde_json::from_value(stored).ok();
            let mut state = was.clone().unwrap_or_else(|| {
                State::unreadable(now_ms(), "the budget's stored state couldn't be read")
            });
            let lifted = state.lift(now_ms());
            let out = f(&mut state);
            if was.as_ref() != Some(&state) {
                let changed = client
                    .execute(
                        "UPDATE usnm_fetch.budgets SET state=$3, version=version+1, updated_at=now()
                         WHERE egress=$1 AND policy=$2 AND version=$4",
                        &[
                            &self.egress,
                            &self.policy,
                            &serde_json::to_value(&state)?,
                            &version,
                        ],
                    )
                    .await?;
                if changed == 0 {
                    continue;
                }
            }
            if let Some(s) = lifted {
                tracing::warn!(
                    since = %s.at,
                    why = %s.why,
                    egress = %self.egress,
                    "{}'s slow rate after a push-back is over: its budget is back to {} requests a minute",
                    self.label,
                    60_000 / self.normal.as_millis().max(1)
                );
            }
            return Ok(out);
        }
        anyhow::bail!(
            "{}'s budget kept changing under {TRIES} tries to update it",
            self.label
        )
    }
}

#[async_trait]
impl Budget for PgBudget {
    async fn reserve(&self, not_before_ms: u64) -> std::io::Result<(u64, u64)> {
        let (normal, slow) = (self.normal, self.slow);
        self.with_state(|s| s.reserve(now_ms(), not_before_ms, normal, slow))
            .await
            .map_err(std::io::Error::other)
    }

    async fn still_good(&self, generation: u64) -> bool {
        self.with_state(|s| s.still_good(now_ms(), generation))
            .await
            .unwrap_or(false)
    }

    async fn hold(&self, d: Duration) {
        let until = epoch_ms_in(d);
        if let Err(e) = self.with_state(|s| s.hold_until(until)).await {
            tracing::warn!(error = %e, "can't record a hold in {}'s budget", self.label);
        }
    }

    async fn slow_down(&self, why: &str) {
        let at = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let until = self.slow_for.map(epoch_ms_in);
        let rate = 60_000 / self.slow.as_millis().max(1);
        match self.with_state(|s| s.slow_down(&at, why, until)).await {
            Ok((new, until)) => {
                let until = until
                    .and_then(|ms| chrono::DateTime::from_timestamp_millis(i64::try_from(ms).ok()?))
                    .map_or_else(
                        || "until reset".to_owned(),
                        |t| {
                            format!(
                                "until {}",
                                t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
                            )
                        },
                    );
                let again = if new { "" } else { " again" };
                let verb = if new { "drops to" } else { "stays at" };
                tracing::error!(
                    why,
                    egress = %self.egress,
                    "{} pushed back{again}: its budget {verb} {rate} requests a minute {until}",
                    self.label
                );
            }
            Err(e) => {
                tracing::warn!(error = %e, "can't record the slow-down in {}'s budget", self.label);
            }
        }
    }

    async fn state(&self) -> std::io::Result<State> {
        self.with_state(|s| s.clone())
            .await
            .map_err(std::io::Error::other)
    }

    async fn reset(&self) -> std::io::Result<()> {
        self.with_state(|s| s.slowed = None)
            .await
            .map_err(std::io::Error::other)
    }

    fn retry_gap(&self) -> Duration {
        self.slow
    }

    async fn last_sent_ms(&self) -> Option<u64> {
        let who = self.who.as_ref()?;
        let client = self.db.client().await.ok()?;
        let row = client
            .query_opt(
                "SELECT sent_ms FROM usnm_fetch.budget_stamps WHERE egress=$1 AND policy=$2 AND who=$3",
                &[&self.egress, &self.policy, who],
            )
            .await
            .ok()??;
        Some(unsigned(row.get(0)))
    }

    async fn mark_sent(&self) {
        let Some(who) = &self.who else {
            return;
        };
        let res = async {
            self.db
                .client()
                .await?
                .execute(
                    "INSERT INTO usnm_fetch.budget_stamps(egress, policy, who, sent_ms) VALUES($1, $2, $3, $4)
                     ON CONFLICT(egress, policy, who) DO UPDATE SET sent_ms = EXCLUDED.sent_ms",
                    &[&self.egress, &self.policy, who, &signed(now_ms())],
                )
                .await?;
            anyhow::Ok(())
        }
        .await;
        if let Err(e) = res {
            tracing::warn!(error = %e, "can't record the request's time");
        }
    }
}

/// One question for the byte count's thread; `add` of zero only reads.
struct Ask {
    policy: String,
    day: String,
    add: u64,
    stands: Arc<AtomicU8>,
    reply: mpsc::Sender<std::io::Result<u64>>,
}

impl Ask {
    /// The thread's side: false if the caller has withdrawn the question.
    fn start(&self) -> bool {
        self.stands
            .compare_exchange(WAITING, STARTED, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
    }
}

/// A policy's daily byte count in the database. [`ByteLedger`] is called
/// without `await`, so the count is kept by a thread with a connection of its
/// own, which a caller waits on as it would on the file's lock.
#[derive(Debug)]
struct PgLedger {
    asks: Mutex<mpsc::Sender<Ask>>,
    policy: String,
    wait: Duration,
}

impl PgLedger {
    fn ask(&self, day: &str, add: u64) -> std::io::Result<u64> {
        let (reply, answer) = mpsc::channel();
        let stands = Arc::new(AtomicU8::new(WAITING));
        let stopped = || std::io::Error::other("the byte count's thread has stopped");
        self.asks
            .lock()
            .expect("ledger lock")
            .send(Ask {
                policy: self.policy.clone(),
                day: day.to_owned(),
                add,
                stands: Arc::clone(&stands),
                reply,
            })
            .map_err(|_| stopped())?;
        let wait = || match answer.recv_timeout(self.wait) {
            Ok(res) => res,
            Err(mpsc::RecvTimeoutError::Disconnected) => Err(stopped()),
            Err(mpsc::RecvTimeoutError::Timeout) => {
                let withdrawn = stands
                    .compare_exchange(WAITING, WITHDRAWN, Ordering::SeqCst, Ordering::SeqCst)
                    .is_ok();
                if withdrawn {
                    // The thread will pass over it: an addition given up on here is never made.
                    return Err(std::io::Error::other(format!(
                        "no answer from the byte count in {} s; the question was withdrawn",
                        self.wait.as_secs()
                    )));
                }
                // The thread has it, and answers within its own limit; only
                // that answer says whether an addition was made.
                answer.recv().map_err(|_| stopped())?
            }
        };
        // The wait blocks its thread. On the fetcher's runtime that thread is one of the
        // workers, so the runtime is told and moves its other tasks, the claims' renewals
        // among them, to another thread for as long as the wait lasts.
        match tokio::runtime::Handle::try_current() {
            Ok(runtime)
                if runtime.runtime_flavor() == tokio::runtime::RuntimeFlavor::MultiThread =>
            {
                tokio::task::block_in_place(wait)
            }
            _ => wait(),
        }
    }
}

impl ByteLedger for PgLedger {
    fn used(&self, day: &str) -> std::io::Result<u64> {
        self.ask(day, 0)
    }

    fn add(&self, day: &str, n: u64) -> std::io::Result<u64> {
        self.ask(day, n)
    }
}

async fn answer(db: &Db, egress: &str, ask: &Ask) -> anyhow::Result<u64> {
    let client = db.client().await?;
    if ask.add == 0 {
        let row = client
            .query_opt(
                "SELECT bytes FROM usnm_fetch.daily_bytes WHERE egress=$1 AND policy=$2 AND day=$3",
                &[&egress, &ask.policy, &ask.day],
            )
            .await?;
        return Ok(row.map_or(0, |r| unsigned(r.get(0))));
    }
    // One statement, so counts from any process add up. A late count for an
    // earlier day goes on that day's row and leaves today's alone.
    let row = client
        .query_one(
            "INSERT INTO usnm_fetch.daily_bytes(egress, policy, day, bytes) VALUES($1, $2, $3, $4)
             ON CONFLICT(egress, policy, day) DO UPDATE
               SET bytes = CASE WHEN usnm_fetch.daily_bytes.bytes > 9223372036854775807 - EXCLUDED.bytes
                                THEN 9223372036854775807
                                ELSE usnm_fetch.daily_bytes.bytes + EXCLUDED.bytes END
             RETURNING bytes",
            &[&egress, &ask.policy, &ask.day, &signed(ask.add)],
        )
        .await?;
    Ok(unsigned(row.get(0)))
}

fn ledger_thread(location: String, egress: String) -> std::io::Result<mpsc::Sender<Ask>> {
    let (asks, inbox) = mpsc::channel::<Ask>();
    std::thread::Builder::new()
        .name("fetch-byte-count".into())
        .spawn(move || {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build();
            let db = Db::new(&location);
            // Ends when every sender is gone.
            for ask in inbox {
                if !ask.start() {
                    continue;
                }
                // An error here does not always mean the addition was not made: if the
                // connection fails, or the wait below ends, while the statement is in
                // flight, the database may still have committed it, and the caller's retry
                // then counts those bytes twice. That errs toward fetching less under the
                // daily budget, never more.
                let res = match (&rt, &db) {
                    (Ok(rt), Ok(db)) => rt
                        .block_on(async {
                            tokio::time::timeout(LEDGER_TRY, answer(db, &egress, &ask))
                                .await
                                .unwrap_or_else(|_| {
                                    Err(anyhow::anyhow!(
                                        "the fetch database gave no answer in {} s",
                                        LEDGER_TRY.as_secs()
                                    ))
                                })
                        })
                        .map_err(std::io::Error::other),
                    (Err(e), _) => Err(std::io::Error::other(e.to_string())),
                    (_, Err(e)) => Err(std::io::Error::other(e.to_string())),
                };
                let _ = ask.reply.send(res);
            }
        })?;
    Ok(asks)
}

/// Budgets and daily byte counts in the database, for one egress address.
pub struct PgBudgets {
    db: Arc<Db>,
    egress: String,
    who: Option<String>,
    ledger: OnceLock<mpsc::Sender<Ask>>,
}

impl PgBudgets {
    /// `egress` names the address requests leave from: a host limits each
    /// address, so every fetcher behind one address shares one budget, and
    /// fetchers behind another have their own.
    pub fn new(db: Arc<Db>, egress: &str) -> Self {
        Self {
            db,
            egress: egress.to_owned(),
            who: None,
            ledger: OnceLock::new(),
        }
    }

    /// Keep the time of this user's last request under `who`, so a restart
    /// keeps its own gap from it.
    #[must_use]
    pub fn stamped_as(mut self, who: &str) -> Self {
        self.who = Some(who.to_owned());
        self
    }

    /// `policy`'s budget, for an operator's look or reset as well as the fetcher.
    pub fn of(&self, policy: &Policy) -> PgBudget {
        PgBudget {
            db: Arc::clone(&self.db),
            egress: self.egress.clone(),
            policy: policy.name.clone(),
            label: policy.label.clone(),
            normal: policy.normal_gap(),
            slow: policy.slow_gap(),
            slow_for: policy.slow_for(),
            who: self.who.clone(),
        }
    }
}

impl Budgets for PgBudgets {
    fn budget(&self, policy: &Policy) -> anyhow::Result<Arc<dyn Budget>> {
        Ok(Arc::new(self.of(policy)))
    }

    fn ledger(&self, policy: &Policy) -> anyhow::Result<Arc<dyn ByteLedger>> {
        let asks = match self.ledger.get() {
            Some(a) => a.clone(),
            None => {
                let a = ledger_thread(self.db.location.clone(), self.egress.clone())
                    .context("starting the byte count's thread")?;
                self.ledger.get_or_init(|| a).clone()
            }
        };
        Ok(Arc::new(PgLedger {
            asks: Mutex::new(asks),
            policy: policy.name.clone(),
            wait: LEDGER_WAIT,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ledger(wait: Duration) -> (PgLedger, mpsc::Receiver<Ask>) {
        let (asks, inbox) = mpsc::channel();
        let ledger = PgLedger {
            asks: Mutex::new(asks),
            policy: "test".into(),
            wait,
        };
        (ledger, inbox)
    }

    #[test]
    fn an_addition_given_up_on_is_never_made() {
        let (ledger, inbox) = ledger(Duration::from_millis(50));
        // The thread is busy with something else: nothing takes the question in time.
        let err = ledger.add("2026-12-03", 7).unwrap_err();
        assert!(err.to_string().contains("withdrawn"), "{err}");
        // When the thread gets to it, it passes over it.
        let late = inbox.recv().unwrap();
        assert_eq!((late.add, late.start()), (7, false));
    }

    #[test]
    fn an_addition_the_thread_has_started_is_waited_for() {
        let (ledger, inbox) = ledger(Duration::from_millis(50));
        let thread = std::thread::spawn(move || {
            // On a busy machine the thread may reach a question only after it was withdrawn.
            // It passes over that one, and the caller asks again.
            let ask = inbox.iter().find(Ask::start).unwrap();
            // Slower than the caller's wait: the caller must not report a failure and add again.
            std::thread::sleep(Duration::from_millis(400));
            ask.reply.send(Ok(ask.add + 100)).unwrap();
        });
        let count = loop {
            match ledger.add("2026-12-03", 7) {
                Err(e) if e.to_string().contains("withdrawn") => {}
                answer => break answer.unwrap(),
            }
        };
        assert_eq!(count, 107);
        thread.join().unwrap();
    }

    /// A slow answer holds the caller's thread, not the runtime's other tasks: with one
    /// worker thread, a task that renews claims still runs while the count is waited for.
    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn a_slow_count_does_not_stop_the_runtime_s_other_tasks() {
        let (ledger, inbox) = ledger(Duration::from_secs(30));
        let ticks = Arc::new(std::sync::atomic::AtomicU32::new(0));
        let counted = Arc::clone(&ticks);
        let ticker = tokio::spawn(async move {
            loop {
                tokio::time::sleep(Duration::from_millis(10)).await;
                counted.fetch_add(1, Ordering::SeqCst);
            }
        });
        let seen = Arc::clone(&ticks);
        let thread = std::thread::spawn(move || {
            let ask = inbox.recv().unwrap();
            assert!(ask.start());
            // Answer only once the other task has run several times during the wait.
            let waited = std::time::Instant::now();
            while seen.load(Ordering::SeqCst) < 5 && waited.elapsed() < Duration::from_secs(20) {
                std::thread::sleep(Duration::from_millis(5));
            }
            ask.reply.send(Ok(107)).unwrap();
            seen.load(Ordering::SeqCst)
        });
        let asked = tokio::spawn(async move { ledger.add("2026-12-03", 7) });
        assert_eq!(asked.await.unwrap().unwrap(), 107);
        assert!(thread.join().unwrap() >= 5);
        ticker.abort();
    }

    #[test]
    fn a_stopped_thread_is_an_error_not_a_wait() {
        let (ledger, inbox) = ledger(Duration::from_secs(30));
        drop(inbox);
        assert!(ledger.used("2026-12-03").is_err());
        let (ledger, thread) = ledger_started_then_dropped();
        assert!(ledger.add("2026-12-03", 1).is_err());
        thread.join().unwrap();
    }

    /// A ledger whose thread starts on a question and then dies.
    fn ledger_started_then_dropped() -> (PgLedger, std::thread::JoinHandle<()>) {
        let (ledger, inbox) = ledger(Duration::from_millis(50));
        let thread = std::thread::spawn(move || {
            let ask = inbox.recv().unwrap();
            assert!(ask.start());
            std::thread::sleep(Duration::from_millis(200));
            drop(ask);
        });
        (ledger, thread)
    }
}
