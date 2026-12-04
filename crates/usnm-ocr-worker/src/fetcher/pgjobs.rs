//! Jobs and per-file state in PostgreSQL (#1413): [`PgJobs`] is a
//! [`JobStore`] over `usnm_fetch.jobs`, so jobs outlive the process that
//! asked for them, any host can add to the queue or see where it stands, and
//! several fetchers can work through one queue.
//!
//! A job is `queued`, then `claimed` by one fetcher, then `done`; a failed try
//! puts it back in the queue after a wait, and its last allowed try leaves it
//! `exhausted` for an operator. A claim lasts for its fetcher's lease from
//! the last time the fetcher renewed it; one not renewed in that time (its
//! fetcher died) may be taken by another fetcher.
//!
//! Whoever may add jobs names each one's destination, so a fetcher writes
//! only under the destination roots it was started with: a job for anywhere
//! else is left `exhausted`, unfetched.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::Context;
use async_trait::async_trait;
use tokio::sync::watch;

use super::job::{Attempt, HeldBack, Job, JobStore, Status};
use super::pg::{signed, unsigned, Db};

/// A job to add, and who wants it.
#[derive(Debug, Clone, PartialEq)]
pub struct NewJob {
    pub job: Job,
    /// Higher goes first; equal priorities go in the order they were added.
    pub priority: i32,
    pub requested_by: String,
    /// What the job belongs to (a manifest, a set of archives), for progress by batch.
    pub batch: Option<String>,
    /// Failed tries before the job is left for an operator.
    pub max_attempts: u32,
}

/// What may not be a job, whatever the database would accept.
pub fn check(job: &Job) -> anyhow::Result<()> {
    let name = &job.name;
    anyhow::ensure!(
        !name.is_empty() && !name.starts_with('.') && !name.contains(['/', '\\']),
        "{name:?}: a job's name is a plain file name"
    );
    anyhow::ensure!(
        job.dest.is_absolute(),
        "{name}: the destination has to be an absolute path"
    );
    let dest = job.dest.to_str();
    anyhow::ensure!(dest.is_some(), "{name}: the destination isn't UTF-8");
    anyhow::ensure!(
        dest.is_some_and(direct),
        "{name}: the destination has `.`, `..` or an empty part in it"
    );
    anyhow::ensure!(!job.sources.is_empty(), "{name}: no source");
    for s in &job.sources {
        reqwest::Url::parse(s).with_context(|| format!("{name}: a source isn't a URL"))?;
    }
    if let Some(sha) = &job.sha256 {
        anyhow::ensure!(
            sha.len() == 64 && sha.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
            "{name}: the SHA-256 is 64 lower-case hex digits"
        );
    }
    anyhow::ensure!(
        i64::try_from(job.size).is_ok(),
        "{name}: the size is too large"
    );
    Ok(())
}

/// Whether a destination names its file without `.`, `..`, a doubled `/` or a `/` at its end,
/// so that the directories in its text are the ones it is under and one file has one text.
fn direct(dest: &str) -> bool {
    dest.strip_prefix('/').is_some_and(|rest| {
        !rest
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
    })
}

/// `path` with every link in the directories that exist followed. A directory that is not
/// there yet is kept as written: it will be made where its parent really is.
async fn resolved(path: &Path) -> std::io::Result<PathBuf> {
    for above in path.ancestors() {
        match tokio::fs::canonicalize(above).await {
            Ok(real) => {
                let rest = path.strip_prefix(above).expect("an ancestor is a prefix");
                return Ok(real.join(rest));
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                // A link to nothing is not a directory to be made.
                if tokio::fs::symlink_metadata(above).await.is_ok() {
                    return Err(e);
                }
            }
            Err(e) => return Err(e),
        }
    }
    Err(std::io::Error::other("no part of the path exists"))
}

/// How [`PgJobs`] treats claims and failures.
#[derive(Debug, Clone)]
pub struct QueueOptions {
    /// How long a claim of this fetcher's lasts from when it was made or last
    /// renewed by [`PgJobs::heartbeat`]. After that another fetcher may take it.
    pub lease: Duration,
    /// How long a failed job waits before its next try.
    pub retry_after: Duration,
    /// The directories this fetcher may write under. A job whose destination
    /// is under none of them is not fetched; with none, no job is.
    pub dest_roots: Vec<PathBuf>,
    /// Directories no job may write in or under, though a destination root holds them: the
    /// fetcher's own, such as the one its partial downloads are in.
    pub reserved: Vec<PathBuf>,
}

impl Default for QueueOptions {
    fn default() -> Self {
        Self {
            lease: Duration::from_secs(15 * 60),
            retry_after: Duration::from_secs(60 * 60),
            dest_roots: Vec::new(),
            reserved: Vec::new(),
        }
    }
}

impl QueueOptions {
    /// Whether this fetcher may write `dest`.
    fn allows(&self, dest: &Path) -> bool {
        dest.is_absolute()
            && dest.to_str().is_some_and(direct)
            && self
                .dest_roots
                .iter()
                .any(|root| dest != root && dest.starts_with(root))
            && !self.reserved.iter().any(|kept| dest.starts_with(kept))
    }

    /// Whether the directory `dest` would be written in is really under a destination root,
    /// with links followed: a link under a root may not lead a download out of every root,
    /// or into a reserved directory.
    /// This is checked when the job is claimed; a directory swapped for a link after that is
    /// not caught here.
    async fn really_allows(&self, dest: &Path) -> bool {
        if !self.allows(dest) {
            return false;
        }
        let Some(dir) = dest.parent() else {
            return false;
        };
        let Ok(dir) = resolved(dir).await else {
            return false;
        };
        for kept in &self.reserved {
            // A reserved directory that can't be resolved can't be told from `dir`.
            if !resolved(kept)
                .await
                .is_ok_and(|kept| !dir.starts_with(kept))
            {
                return false;
            }
        }
        for root in &self.dest_roots {
            if resolved(root).await.is_ok_and(|root| dir.starts_with(root)) {
                return true;
            }
        }
        false
    }
}

/// One claim of one job: the job's id and the number the claim gave it. Each claim of a job
/// has a new number, so a pass can tell its own claim from a later one, whoever made it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Claim {
    id: i64,
    no: i64,
}

/// One fetcher's pass through one queue. A job it put down or failed isn't
/// offered to it again: that waits for the next pass.
#[derive(Debug)]
pub struct PgJobs {
    db: Arc<Db>,
    queue: String,
    /// Names this fetcher in its claims.
    owner: String,
    opts: QueueOptions,
    /// Claimed jobs by destination, and the ids this pass is finished with.
    held: Mutex<(HashMap<PathBuf, Claim>, Vec<i64>)>,
    /// Held by a claim and by a settlement while its statement runs.
    turn: tokio::sync::Mutex<()>,
}

impl PgJobs {
    pub fn new(db: Arc<Db>, queue: &str, owner: &str, opts: QueueOptions) -> Self {
        Self {
            db,
            queue: queue.to_owned(),
            owner: owner.to_owned(),
            opts,
            held: Mutex::new((HashMap::new(), Vec::new())),
            turn: tokio::sync::Mutex::new(()),
        }
    }

    /// Add jobs to `queue`; returns how many were new. A destination or name
    /// the queue already has is left as it is, whatever its state.
    pub async fn add(db: &Db, queue: &str, jobs: &[NewJob]) -> anyhow::Result<usize> {
        for j in jobs {
            check(&j.job)?;
            anyhow::ensure!(
                !j.requested_by.is_empty(),
                "{}: who asked for it?",
                j.job.name
            );
            anyhow::ensure!(j.max_attempts > 0, "{}: no tries allowed", j.job.name);
        }
        let client = db.client().await?;
        let mut added = 0;
        for j in jobs {
            let dest = j.job.dest.to_str().context("destination")?;
            let n = client
                .execute(
                    "INSERT INTO usnm_fetch.jobs(queue, name, size, sha256, dest, sources, priority, requested_by, batch, max_attempts)
                     VALUES($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                     ON CONFLICT DO NOTHING",
                    &[
                        &queue,
                        &j.job.name,
                        &signed(j.job.size),
                        &j.job.sha256,
                        &dest,
                        &serde_json::to_value(&j.job.sources)?,
                        &j.priority,
                        &j.requested_by,
                        &j.batch,
                        &i32::try_from(j.max_attempts).unwrap_or(i32::MAX),
                    ],
                )
                .await?;
            added += usize::try_from(n).unwrap_or(0);
        }
        Ok(added)
    }

    /// Put an exhausted job back in the queue, with its tries to spend again;
    /// false if `queue` has no exhausted job of that name. For the producer's
    /// role: it is the one change to a job's state that role may make.
    pub async fn requeue(db: &Db, queue: &str, name: &str) -> anyhow::Result<bool> {
        let row = db
            .client()
            .await?
            .query_one("SELECT usnm_fetch.requeue($1, $2)", &[&queue, &name])
            .await?;
        Ok(row.get(0))
    }

    /// Jobs this pass could claim now.
    pub async fn waiting(&self) -> anyhow::Result<u64> {
        let row = self
            .db
            .client()
            .await?
            .query_one(
                "SELECT count(*) FROM usnm_fetch.jobs
                 WHERE queue=$1 AND ((state='queued' AND not_before <= now())
                   OR (state='claimed' AND claim_expires < now()))",
                &[&self.queue],
            )
            .await?;
        Ok(unsigned(row.get(0)))
    }

    /// The jobs this pass could claim now and their listed sizes together (a cap, for a
    /// file no catalogue lists).
    pub async fn claimable(&self) -> anyhow::Result<(u64, u64)> {
        let row = self
            .db
            .client()
            .await?
            .query_one(
                "SELECT count(*), coalesce(sum(size), 0)::bigint FROM usnm_fetch.jobs
                 WHERE queue=$1 AND ((state='queued' AND not_before <= now())
                   OR (state='claimed' AND claim_expires < now()))",
                &[&self.queue],
            )
            .await?;
        Ok((unsigned(row.get(0)), unsigned(row.get(1))))
    }

    /// Renew the claims this pass holds for another lease. Call it more often
    /// than the lease. Returns the destinations of jobs whose claim is no
    /// longer this pass's (it ran out and the job was claimed again, by another
    /// fetcher or by a later pass under this one's name): whatever is still
    /// writing one of those has to stop.
    pub async fn heartbeat(&self) -> anyhow::Result<Vec<PathBuf>> {
        let held = self.held.lock().expect("jobs lock").0.clone();
        if held.is_empty() {
            return Ok(Vec::new());
        }
        let ids: Vec<i64> = held.values().map(|c| c.id).collect();
        let nos: Vec<i64> = held.values().map(|c| c.no).collect();
        let kept: Vec<i64> = self
            .db
            .client()
            .await?
            .query(
                "UPDATE usnm_fetch.jobs j SET claim_expires = now() + make_interval(secs => $3)
                 FROM unnest($1::bigint[], $2::bigint[]) AS mine(id, claim_no)
                 WHERE j.id = mine.id AND j.claim_no = mine.claim_no AND j.state='claimed'
                 RETURNING j.id",
                &[&ids, &nos, &self.opts.lease.as_secs_f64()],
            )
            .await?
            .iter()
            .map(|row| row.get(0))
            .collect();
        // A job this pass settled while the renewal ran is no longer claimed and no longer
        // held: it was put down before it was settled, so it is not a lost claim.
        let still = self.held.lock().expect("jobs lock").0.clone();
        let mut lost: Vec<PathBuf> = held
            .into_iter()
            .filter(|(dest, claim)| !kept.contains(&claim.id) && still.get(dest) == Some(claim))
            .map(|(dest, _)| dest)
            .collect();
        lost.sort();
        Ok(lost)
    }

    /// The claim this pass holds on a job; the pass is finished with it either way.
    fn put_down(&self, job: &Job) -> anyhow::Result<Claim> {
        let mut held = self.held.lock().expect("jobs lock");
        let claim = held
            .0
            .remove(&job.dest)
            .with_context(|| format!("{}: not a job this pass claimed", job.name))?;
        held.1.push(claim.id);
        Ok(claim)
    }

    /// Settle a claim, if it is still this pass's. The job is in the pass's skip list before
    /// the statement runs, and no claim is made while it does, so a job put back is never
    /// claimed again by this pass. `ended` says the statement leaves the job in a state no
    /// claim takes it from: once that is confirmed the job leaves the skip list, which is
    /// sent with every claim and so grows with the jobs put back and not with the jobs done.
    async fn settle(
        &self,
        job: &Job,
        ended: bool,
        sql: &str,
        more: &[&(dyn tokio_postgres::types::ToSql + Sync)],
    ) -> anyhow::Result<()> {
        let _turn = self.turn.lock().await;
        let claim = self.put_down(job)?;
        let settled = self.settle_claim(job, claim, sql, more).await;
        if ended && matches!(settled, Ok(true)) {
            let skip = &mut self.held.lock().expect("jobs lock").1;
            if let Some(at) = skip.iter().rposition(|id| *id == claim.id) {
                skip.swap_remove(at);
            }
        }
        settled.map(|_| ())
    }

    /// Whether the statement settled the claim: false if the claim was no longer this pass's.
    async fn settle_claim(
        &self,
        job: &Job,
        claim: Claim,
        sql: &str,
        more: &[&(dyn tokio_postgres::types::ToSql + Sync)],
    ) -> anyhow::Result<bool> {
        let mut params: Vec<&(dyn tokio_postgres::types::ToSql + Sync)> =
            vec![&claim.id, &claim.no];
        params.extend_from_slice(more);
        let n = self.db.client().await?.execute(sql, &params).await?;
        if n == 0 {
            tracing::warn!(file = %job.name, "the claim on this job was lost before it was settled; it has been claimed again");
        }
        Ok(n > 0)
    }
}

#[async_trait]
impl JobStore for PgJobs {
    async fn claim(&self) -> anyhow::Result<Option<Job>> {
        let client = self.db.client().await?;
        loop {
            // One at a time with the settlements: a claim never runs with a skip list read
            // before a job was put back.
            let turn = self.turn.lock().await;
            let skip = self.held.lock().expect("jobs lock").1.clone();
            let row = client
                .query_opt(
                    "UPDATE usnm_fetch.jobs SET state='claimed', claimed_by=$2, claimed_at=now(),
                       claim_expires = now() + make_interval(secs => $4),
                       claim_no = claim_no + 1, updated_at=now()
                     WHERE id = (
                       SELECT id FROM usnm_fetch.jobs
                       WHERE queue=$1 AND id <> ALL($3)
                         AND ((state='queued' AND not_before <= now())
                           OR (state='claimed' AND claim_expires < now()))
                       ORDER BY priority DESC, id
                       FOR UPDATE SKIP LOCKED LIMIT 1)
                     RETURNING id, name, size, sha256, dest, sources, claim_no",
                    &[
                        &self.queue,
                        &self.owner,
                        &skip,
                        &self.opts.lease.as_secs_f64(),
                    ],
                )
                .await?;
            drop(turn);
            let Some(row) = row else {
                return Ok(None);
            };
            let claim = Claim {
                id: row.get(0),
                no: row.get(6),
            };
            let name: String = row.get(1);
            let dest = PathBuf::from(row.get::<_, String>(4));
            let sources: Option<Vec<String>> = serde_json::from_value(row.get(5)).ok();
            // Whoever may add jobs doesn't decide where this fetcher writes. And a job whose
            // sources can't be read is no reason to end the pass, now or at each later claim.
            let why = if !self.opts.really_allows(&dest).await {
                Some(format!(
                    "{name}: the destination {} is outside this fetcher's destination roots or inside a directory it reserves",
                    dest.display()
                ))
            } else if sources.is_none() {
                Some(format!("{name}: the sources are not a list of URLs"))
            } else {
                // The check above found where this directory really is, so it is made under
                // a root. Nothing later makes it, and a download with nowhere to go is wasted.
                let dir = dest.parent().expect("an allowed destination has a parent");
                tokio::fs::create_dir_all(dir).await.err().map(|e| {
                    format!(
                        "{name}: can't create the destination directory {}: {e}",
                        dir.display()
                    )
                })
            };
            if let Some(why) = why {
                tracing::error!(file = %name, dest = %dest.display(), why, "a job this fetcher can't take; left exhausted");
                client
                    .execute(
                        "UPDATE usnm_fetch.jobs SET state='exhausted', last_error=$3,
                           claimed_by=NULL, claimed_at=NULL, claim_expires=NULL, updated_at=now()
                         WHERE id=$1 AND claim_no=$2 AND state='claimed'",
                        &[&claim.id, &claim.no, &why],
                    )
                    .await?;
                self.held.lock().expect("jobs lock").1.push(claim.id);
                continue;
            }
            let job = Job {
                name,
                size: unsigned(row.get(2)),
                sha256: row.get(3),
                dest,
                sources: sources.unwrap_or_default(),
            };
            self.held
                .lock()
                .expect("jobs lock")
                .0
                .insert(job.dest.clone(), claim);
            return Ok(Some(job));
        }
    }

    async fn release(&self, job: &Job) -> anyhow::Result<()> {
        self.settle(
            job,
            false,
            "UPDATE usnm_fetch.jobs SET state='queued', claimed_by=NULL, claimed_at=NULL, claim_expires=NULL, updated_at=now()
             WHERE id=$1 AND claim_no=$2 AND state='claimed'",
            &[],
        )
        .await
    }

    async fn finished(&self, job: &Job, how: &Attempt) -> anyhow::Result<()> {
        match how {
            Attempt::Fetched {
                source,
                bytes,
                size,
                sha256,
            } => {
                // No query in what's kept: on a CDN redirect it holds a signature.
                let source = reqwest::Url::parse(source)
                    .map_or_else(|_| source.clone(), |u| super::plain(&u));
                self.settle(
                    job,
                    true,
                    "UPDATE usnm_fetch.jobs SET state='done', source=$3, bytes=$4, got_size=$5, got_sha256=$6,
                       last_error=NULL, claimed_by=NULL, claimed_at=NULL, claim_expires=NULL, updated_at=now()
                     WHERE id=$1 AND claim_no=$2 AND state='claimed'",
                    &[&source, &signed(*bytes), &signed(*size), sha256],
                )
                .await
            }
            Attempt::Failed { message } => {
                self.settle(
                    job,
                    false,
                    "UPDATE usnm_fetch.jobs SET attempts=attempts+1, last_error=$3,
                       state=CASE WHEN attempts+1 >= max_attempts THEN 'exhausted' ELSE 'queued' END,
                       not_before=now() + make_interval(secs => $4),
                       claimed_by=NULL, claimed_at=NULL, claim_expires=NULL, updated_at=now()
                     WHERE id=$1 AND claim_no=$2 AND state='claimed'",
                    &[message, &self.opts.retry_after.as_secs_f64()],
                )
                .await
            }
        }
    }

    async fn held_back(&self, rows: &[HeldBack]) -> anyhow::Result<()> {
        let client = self.db.client().await?;
        let names: Vec<&str> = rows.iter().map(|r| r.name.as_str()).collect();
        client
            .execute(
                "DELETE FROM usnm_fetch.held_back WHERE queue=$1 AND name <> ALL($2)",
                &[&self.queue, &names],
            )
            .await?;
        for r in rows {
            client
                .execute(
                    "INSERT INTO usnm_fetch.held_back(queue, name, reason, size, sha256, page_count)
                     VALUES($1, $2, $3, $4, $5, $6)
                     ON CONFLICT(queue, name) DO UPDATE SET reason=EXCLUDED.reason, size=EXCLUDED.size,
                       sha256=EXCLUDED.sha256, page_count=EXCLUDED.page_count",
                    &[
                        &self.queue,
                        &r.name,
                        &r.reason,
                        &signed(r.size),
                        &r.sha256,
                        &signed(r.page_count),
                    ],
                )
                .await?;
        }
        Ok(())
    }

    async fn checksum_failures(&self) -> anyhow::Result<u64> {
        let row = self
            .db
            .client()
            .await?
            .query_one(
                "SELECT count(*) FROM usnm_fetch.checksum_failures WHERE queue=$1 AND cleared_at IS NULL",
                &[&self.queue],
            )
            .await?;
        Ok(unsigned(row.get(0)))
    }

    async fn checksum_failed(&self, job: &Job, detail: &str) -> anyhow::Result<u64> {
        self.db
            .client()
            .await?
            .execute(
                "INSERT INTO usnm_fetch.checksum_failures(queue, name, detail) VALUES($1, $2, $3)",
                &[&self.queue, &job.name, &detail],
            )
            .await?;
        self.checksum_failures().await
    }

    async fn status(&self, status: &Status) -> anyhow::Result<()> {
        self.db
            .client()
            .await?
            .execute(
                "INSERT INTO usnm_fetch.runs(queue, owner, status) VALUES($1, $2, $3)
                 ON CONFLICT(queue) DO UPDATE
                   SET owner=EXCLUDED.owner, status=EXCLUDED.status, updated_at=now()",
                &[&self.queue, &self.owner, &serde_json::to_value(status)?],
            )
            .await?;
        Ok(())
    }
}

/// Why a pass has to stop after a renewal, if it has to. A claim that is no longer the
/// pass's is reason at once: two passes may not write one file. A renewal that failed is
/// reason once the next try, `retry` later, would come when claims last confirmed
/// `since_confirmed` ago have less than `margin` of their lease left: the pass stops while
/// every claim is still its own, with `margin` for its transfers to end in.
fn must_stop(
    renewal: &anyhow::Result<Vec<PathBuf>>,
    since_confirmed: Duration,
    lease: Duration,
    margin: Duration,
    retry: Duration,
) -> Option<String> {
    match renewal {
        Ok(lost) if lost.is_empty() => None,
        Ok(lost) => Some(format!(
            "{} of this pass's claims were lost and the jobs claimed again: {}",
            lost.len(),
            lost.iter()
                .map(|d| d.display().to_string())
                .collect::<Vec<_>>()
                .join(", ")
        )),
        Err(e) if since_confirmed + retry + margin >= lease => Some(format!(
            "claims not renewed for {} s of a {} s lease: {e:#}",
            since_confirmed.as_secs(),
            lease.as_secs()
        )),
        Err(_) => None,
    }
}

/// A pass's claims being renewed, until this is dropped.
pub struct KeptClaims {
    /// True once the caller's stop signal is, or once the pass may no longer write: give this
    /// to the runner in place of the caller's signal.
    pub stop: watch::Receiver<bool>,
    why: Arc<Mutex<Option<String>>>,
    task: tokio::task::JoinHandle<()>,
}

impl KeptClaims {
    /// Why the renewals stopped the pass, if they did.
    pub fn gave_up(&self) -> Option<String> {
        self.why.lock().expect("claims lock").clone()
    }
}

impl Drop for KeptClaims {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl PgJobs {
    /// Renew this pass's claims every third of its lease, so a download can outlast the
    /// lease. The returned signal stops the runner when `stop` does, when one of the pass's
    /// claims is no longer its own, and when renewals have failed until the claims last
    /// confirmed have a third of their lease left. A renewal is never waited for past that
    /// point, and never past `stop`.
    pub fn keep_claims(self: &Arc<Self>, stop: watch::Receiver<bool>) -> KeptClaims {
        let store = Arc::clone(self);
        let lease = store.opts.lease;
        let renew = (lease / 3).max(Duration::from_millis(100));
        // After a failed renewal the next try comes sooner than the next renewal would.
        let retry = (renew / 5).max(Duration::from_millis(20));
        let (halt, halted) = watch::channel(*stop.borrow());
        let why = Arc::new(Mutex::new(None));
        let said = Arc::clone(&why);
        let task = tokio::spawn(async move {
            let mut outside = stop;
            let mut outside_open = true;
            let mut confirmed = Instant::now();
            let mut next = confirmed;
            loop {
                // Claims confirmed at `confirmed` are this pass's for `lease` from then. The
                // last `renew` of that is kept for the transfers to stop in.
                let deadline = confirmed + lease.saturating_sub(renew);
                let (asked, renewal) = tokio::select! {
                    answer = async {
                        tokio::time::sleep_until(next.into()).await;
                        let asked = Instant::now();
                        let wait = renew.min(deadline.saturating_duration_since(asked));
                        match tokio::time::timeout(wait, store.heartbeat()).await {
                            Ok(renewal) => (asked, renewal),
                            Err(_) => (asked, Err(anyhow::anyhow!("no answer in {} ms", wait.as_millis()))),
                        }
                    } => answer,
                    stopped = async { outside.wait_for(|s| *s).await.is_ok() }, if outside_open => {
                        if stopped {
                            halt.send_replace(true);
                            return;
                        }
                        // The caller's signal is gone and can no longer stop the pass.
                        outside_open = false;
                        continue;
                    }
                };
                if matches!(&renewal, Ok(lost) if lost.is_empty()) {
                    confirmed = asked;
                    next = asked + renew;
                    continue;
                }
                match must_stop(&renewal, confirmed.elapsed(), lease, renew, retry) {
                    Some(reason) => {
                        tracing::error!(reason, "stopping the pass");
                        *said.lock().expect("claims lock") = Some(reason);
                        halt.send_replace(true);
                        return;
                    }
                    None => {
                        if let Err(e) = &renewal {
                            tracing::warn!(error = format!("{e:#}"), "claims not renewed");
                        }
                        next = Instant::now() + retry;
                    }
                }
            }
        });
        KeptClaims {
            stop: halted,
            why,
            task,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pass_stops_for_a_lost_claim_or_before_an_unrenewed_one_runs_out() {
        let lease = Duration::from_secs(900);
        let (margin, retry) = (lease / 3, lease / 15);
        let secs = Duration::from_secs;
        let stop = |renewal: &anyhow::Result<Vec<PathBuf>>, since: u64| {
            must_stop(renewal, secs(since), lease, margin, retry)
        };
        assert_eq!(stop(&Ok(Vec::new()), 0), None);
        // A claim that is no longer the pass's stops it at once.
        let lost = stop(&Ok(vec![PathBuf::from("/data/in/a.bin")]), 0);
        assert!(lost.unwrap().contains("/data/in/a.bin"));
        // A failed renewal is tried again while the next try leaves a third of the lease.
        let failed = Err(anyhow::anyhow!("no database"));
        assert_eq!(stop(&failed, 300), None);
        assert_eq!(stop(&failed, 539), None);
        let late = stop(&failed, 540).unwrap();
        assert!(
            late.contains("540 s of a 900 s lease") && late.contains("no database"),
            "{late}"
        );
        // A renewal that stalled is given up at 600 s, the latest a pass may wait: the
        // lease the review named, 3 s with a failure at 1 s and a stall from 1.2 s, stops
        // at 2 s with 1 s of the lease left.
        let short = must_stop(
            &failed,
            secs(2),
            secs(3),
            secs(1),
            Duration::from_millis(200),
        );
        assert!(short.is_some());
    }

    #[tokio::test]
    async fn a_link_under_a_root_does_not_lead_a_download_out_of_it() {
        let dir = tempfile::tempdir().unwrap();
        let top = dir.path().canonicalize().unwrap();
        let (root, outside) = (top.join("in"), top.join("outside"));
        std::fs::create_dir_all(root.join("sub")).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        std::os::unix::fs::symlink(&outside, root.join("out-link")).unwrap();
        std::os::unix::fs::symlink(root.join("sub"), root.join("in-link")).unwrap();
        std::os::unix::fs::symlink(top.join("nothing"), root.join("dead-link")).unwrap();
        // A root that is itself a link is the directory it leads to.
        std::os::unix::fs::symlink(&root, top.join("root-link")).unwrap();
        let opts = QueueOptions {
            dest_roots: vec![
                root.clone(),
                top.join("root-link"),
                top.join("not-made-yet"),
            ],
            ..QueueOptions::default()
        };
        for dest in [
            root.join("a.bin"),
            root.join("sub/a.bin"),
            root.join("new/deeper/a.bin"),
            root.join("in-link/a.bin"),
            top.join("root-link/sub/a.bin"),
            top.join("not-made-yet/a.bin"),
        ] {
            assert!(opts.really_allows(&dest).await, "{}", dest.display());
        }
        for dest in [
            root.join("out-link/a.bin"),
            root.join("out-link/new/a.bin"),
            root.join("dead-link/a.bin"),
            outside.join("a.bin"),
        ] {
            assert!(!opts.really_allows(&dest).await, "{}", dest.display());
        }
    }

    #[tokio::test]
    async fn no_job_writes_in_a_reserved_directory_under_a_root() {
        let dir = tempfile::tempdir().unwrap();
        let top = dir.path().canonicalize().unwrap();
        let root = top.join("in");
        std::fs::create_dir_all(root.join(".part/queue-a")).unwrap();
        std::fs::create_dir_all(root.join("sub")).unwrap();
        std::os::unix::fs::symlink(root.join(".part"), root.join("part-link")).unwrap();
        let opts = QueueOptions {
            dest_roots: vec![root.clone()],
            reserved: vec![root.join(".part")],
            ..QueueOptions::default()
        };
        for dest in [root.join("a.bin"), root.join("sub/a.bin")] {
            assert!(opts.really_allows(&dest).await, "{}", dest.display());
        }
        for dest in [
            root.join(".part"),
            root.join(".part/a.bin"),
            root.join(".part/queue-a/a.bin"),
            root.join(".part/new/a.bin"),
            root.join("part-link/a.bin"),
            root.join("part-link/queue-a/a.bin"),
        ] {
            assert!(!opts.really_allows(&dest).await, "{}", dest.display());
        }
    }

    #[test]
    fn a_fetcher_writes_only_under_its_destination_roots() {
        let opts = QueueOptions {
            dest_roots: vec![PathBuf::from("/data/in"), PathBuf::from("/data/else")],
            ..QueueOptions::default()
        };
        for dest in ["/data/in/a.bin", "/data/in/sub/a.bin", "/data/else/a.bin"] {
            assert!(opts.allows(Path::new(dest)), "{dest}");
        }
        for dest in [
            "/data/in",
            "/data/inside/a.bin",
            "/data/a.bin",
            "/data/in/../a.bin",
            "/data/in/./../../etc/a.bin",
            "/data/in//a.bin",
            "/data/in/a.bin/",
            "/etc/a.bin",
            "data/in/a.bin",
            "",
        ] {
            assert!(!opts.allows(Path::new(dest)), "{dest}");
        }
        assert!(!QueueOptions::default().allows(Path::new("/data/in/a.bin")));
    }

    #[test]
    fn a_destination_with_dots_in_its_path_is_not_a_job() {
        let job = |dest: &str| Job {
            name: "a.bin".into(),
            size: 1,
            sha256: None,
            dest: PathBuf::from(dest),
            sources: vec!["https://example.org/a.bin".into()],
        };
        assert!(check(&job("/data/in/a.bin")).is_ok());
        assert!(check(&job("/data/in/a..b.bin")).is_ok());
        for dest in [
            "/data/in/../a.bin",
            "/data/./a.bin",
            "/data/in/..",
            "/data/in//a.bin",
            "//data/in/a.bin",
            "/data/in/a.bin/",
            "/",
            "in/a.bin",
        ] {
            assert!(check(&job(dest)).is_err(), "{dest}");
        }
    }
}
