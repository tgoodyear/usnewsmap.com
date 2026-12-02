//! Jobs and per-file state in PostgreSQL (#1413): [`PgJobs`] is a
//! [`JobStore`] over `usnm_fetch.jobs`, so jobs outlive the process that
//! asked for them, any host can add to the queue or see where it stands, and
//! several fetchers can work through one queue.
//!
//! A job is `queued`, then `claimed` by one fetcher, then `done`; a failed try
//! puts it back in the queue after a wait, and its last allowed try leaves it
//! `exhausted` for an operator. A claim not renewed within the lease (its
//! fetcher died) may be taken by another fetcher.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::Context;
use async_trait::async_trait;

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
    anyhow::ensure!(
        job.dest.to_str().is_some(),
        "{name}: the destination isn't UTF-8"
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

/// How [`PgJobs`] treats claims and failures.
#[derive(Debug, Clone)]
pub struct QueueOptions {
    /// A claim older than this, not renewed by [`PgJobs::heartbeat`], may be
    /// taken by another fetcher.
    pub lease: Duration,
    /// How long a failed job waits before its next try.
    pub retry_after: Duration,
}

impl Default for QueueOptions {
    fn default() -> Self {
        Self {
            lease: Duration::from_secs(15 * 60),
            retry_after: Duration::from_secs(60 * 60),
        }
    }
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
    /// Claimed jobs' ids by destination, and the ids this pass is finished with.
    held: Mutex<(HashMap<PathBuf, i64>, Vec<i64>)>,
}

impl PgJobs {
    pub fn new(db: Arc<Db>, queue: &str, owner: &str, opts: QueueOptions) -> Self {
        Self {
            db,
            queue: queue.to_owned(),
            owner: owner.to_owned(),
            opts,
            held: Mutex::new((HashMap::new(), Vec::new())),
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

    /// Jobs this pass could claim now.
    pub async fn waiting(&self) -> anyhow::Result<u64> {
        let row = self
            .db
            .client()
            .await?
            .query_one(
                "SELECT count(*) FROM usnm_fetch.jobs
                 WHERE queue=$1 AND ((state='queued' AND not_before <= now())
                   OR (state='claimed' AND claimed_at < now() - make_interval(secs => $2)))",
                &[&self.queue, &self.opts.lease.as_secs_f64()],
            )
            .await?;
        Ok(unsigned(row.get(0)))
    }

    /// Renew this fetcher's claims. Call it more often than the lease.
    pub async fn heartbeat(&self) -> anyhow::Result<()> {
        self.db
            .client()
            .await?
            .execute(
                "UPDATE usnm_fetch.jobs SET claimed_at=now()
                 WHERE queue=$1 AND claimed_by=$2 AND state='claimed'",
                &[&self.queue, &self.owner],
            )
            .await?;
        Ok(())
    }

    /// The id of a job this pass holds; the pass is finished with it either way.
    fn put_down(&self, job: &Job) -> anyhow::Result<i64> {
        let mut held = self.held.lock().expect("jobs lock");
        let id = held
            .0
            .remove(&job.dest)
            .with_context(|| format!("{}: not a job this pass claimed", job.name))?;
        held.1.push(id);
        Ok(id)
    }

    /// Settle a claim, if it is still this fetcher's.
    async fn settle(
        &self,
        job: &Job,
        sql: &str,
        more: &[&(dyn tokio_postgres::types::ToSql + Sync)],
    ) -> anyhow::Result<()> {
        let id = self.put_down(job)?;
        let mut params: Vec<&(dyn tokio_postgres::types::ToSql + Sync)> = vec![&id, &self.owner];
        params.extend_from_slice(more);
        let n = self.db.client().await?.execute(sql, &params).await?;
        if n == 0 {
            tracing::warn!(file = %job.name, "the claim on this job was lost before it was settled; another fetcher has it");
        }
        Ok(())
    }
}

#[async_trait]
impl JobStore for PgJobs {
    async fn claim(&self) -> anyhow::Result<Option<Job>> {
        let skip = self.held.lock().expect("jobs lock").1.clone();
        let row = self
            .db
            .client()
            .await?
            .query_opt(
                "UPDATE usnm_fetch.jobs SET state='claimed', claimed_by=$2, claimed_at=now(), updated_at=now()
                 WHERE id = (
                   SELECT id FROM usnm_fetch.jobs
                   WHERE queue=$1 AND id <> ALL($3)
                     AND ((state='queued' AND not_before <= now())
                       OR (state='claimed' AND claimed_at < now() - make_interval(secs => $4)))
                   ORDER BY priority DESC, id
                   FOR UPDATE SKIP LOCKED LIMIT 1)
                 RETURNING id, name, size, sha256, dest, sources",
                &[&self.queue, &self.owner, &skip, &self.opts.lease.as_secs_f64()],
            )
            .await?;
        let Some(row) = row else {
            return Ok(None);
        };
        let id: i64 = row.get(0);
        let job = Job {
            name: row.get(1),
            size: unsigned(row.get(2)),
            sha256: row.get(3),
            dest: PathBuf::from(row.get::<_, String>(4)),
            sources: serde_json::from_value(row.get(5)).context("a job's sources")?,
        };
        self.held
            .lock()
            .expect("jobs lock")
            .0
            .insert(job.dest.clone(), id);
        Ok(Some(job))
    }

    async fn release(&self, job: &Job) -> anyhow::Result<()> {
        self.settle(
            job,
            "UPDATE usnm_fetch.jobs SET state='queued', claimed_by=NULL, claimed_at=NULL, updated_at=now()
             WHERE id=$1 AND claimed_by=$2 AND state='claimed'",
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
                    "UPDATE usnm_fetch.jobs SET state='done', source=$3, bytes=$4, got_size=$5, got_sha256=$6,
                       last_error=NULL, claimed_by=NULL, claimed_at=NULL, updated_at=now()
                     WHERE id=$1 AND claimed_by=$2 AND state='claimed'",
                    &[&source, &signed(*bytes), &signed(*size), sha256],
                )
                .await
            }
            Attempt::Failed { message } => {
                self.settle(
                    job,
                    "UPDATE usnm_fetch.jobs SET attempts=attempts+1, last_error=$3,
                       state=CASE WHEN attempts+1 >= max_attempts THEN 'exhausted' ELSE 'queued' END,
                       not_before=now() + make_interval(secs => $4),
                       claimed_by=NULL, claimed_at=NULL, updated_at=now()
                     WHERE id=$1 AND claimed_by=$2 AND state='claimed'",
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
