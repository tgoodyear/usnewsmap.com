//! The controller's job table (`scripts/onprem/queue/controller.sql`). A row is a hint that a
//! plan may need something. Whoever claims it reads the current state and decides.

use std::time::Duration;

use tokio_postgres::Transaction;

use crate::db::{Db, CHANNEL};

/// A job that failed this many times is left for an operator. The scheduler adds a new one if
/// the plan still needs it.
const MAX_FAILURES: i32 = 5;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Refill,
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Refill => "refill",
        }
    }
}

/// A claimed job. `claim_no` names this claim: once another worker has claimed the row, this
/// one's heartbeat and ending change nothing.
#[derive(Clone, Debug)]
pub struct Claimed {
    pub id: i64,
    pub claim_no: i64,
    pub plan: String,
}

/// Adds a job, or raises the priority of the plan's queued one. True when either happened: then
/// the workers are woken as the transaction commits. No job is added within `again_after` of the
/// end of the last one that ended since `since`.
pub async fn add(
    t: &Transaction<'_>,
    kind: Kind,
    plan: &str,
    priority: i32,
    since: std::time::SystemTime,
    again_after: Duration,
) -> anyhow::Result<bool> {
    let changed = t
        .execute(
            "INSERT INTO usnm_controller.jobs(kind, plan, priority)
             SELECT $1, $2, $3 WHERE NOT EXISTS (
               SELECT FROM usnm_controller.jobs WHERE kind=$1 AND plan=$2
                 AND state IN ('done', 'exhausted') AND updated_at >= $4
                 AND updated_at > now() - make_interval(secs => $5))
             ON CONFLICT (kind, plan) WHERE state IN ('queued', 'claimed')
             DO UPDATE SET priority = excluded.priority, updated_at = now()
               WHERE jobs.state = 'queued' AND jobs.priority < excluded.priority",
            &[
                &kind.name(),
                &plan,
                &priority,
                &since,
                &again_after.as_secs_f64(),
            ],
        )
        .await?;
    if changed > 0 {
        t.execute("SELECT pg_notify($1, $2)", &[&CHANNEL, &kind.name()])
            .await?;
    }
    Ok(changed > 0)
}

/// The next job of a kind, highest priority first, for `lease`. A row whose lease ran out is
/// taken again.
pub async fn claim(
    db: &Db,
    kind: Kind,
    who: &str,
    lease: Duration,
) -> anyhow::Result<Option<Claimed>> {
    db.transaction(async |t| {
        let row = t
            .query_opt(
                "UPDATE usnm_controller.jobs SET state='claimed', claimed_by=$2,
                   claim_expires = now() + make_interval(secs => $3), claim_no = claim_no + 1,
                   updated_at = now()
                 WHERE id = (SELECT id FROM usnm_controller.jobs
                   WHERE kind=$1 AND ((state='queued' AND not_before <= now())
                                      OR (state='claimed' AND claim_expires < now()))
                   ORDER BY priority DESC, id FOR UPDATE SKIP LOCKED LIMIT 1)
                 RETURNING id, claim_no, plan",
                &[&kind.name(), &who, &lease.as_secs_f64()],
            )
            .await?;
        Ok(row.map(|r| Claimed {
            id: r.get(0),
            claim_no: r.get(1),
            plan: r.get(2),
        }))
    })
    .await
}

/// Keeps a claim for `lease` from now. False when it was lost.
pub async fn heartbeat(db: &Db, job: &Claimed, lease: Duration) -> anyhow::Result<bool> {
    db.transaction(async |t| {
        let n = t
            .execute(
                "UPDATE usnm_controller.jobs SET updated_at = now(),
                   claim_expires = now() + make_interval(secs => $3)
                 WHERE id=$1 AND claim_no=$2 AND state='claimed'",
                &[&job.id, &job.claim_no, &lease.as_secs_f64()],
            )
            .await?;
        Ok(n == 1)
    })
    .await
}

/// Ends a claimed job with what was decided, in the caller's transaction. False when the claim
/// was lost: the caller then writes nothing else.
pub async fn finish(
    t: &Transaction<'_>,
    job: &Claimed,
    result: &serde_json::Value,
) -> anyhow::Result<bool> {
    let n = t
        .execute(
            "UPDATE usnm_controller.jobs SET state='done', claim_expires=NULL, result=$3,
               last_error=NULL, updated_at=now()
             WHERE id=$1 AND claim_no=$2 AND state='claimed'",
            &[&job.id, &job.claim_no, result],
        )
        .await?;
    Ok(n == 1)
}

/// Puts a claimed job back for later, waiting longer each time, or leaves it for an operator
/// after its last failure. False when the claim was lost.
pub async fn fail(db: &Db, job: &Claimed, error: &str) -> anyhow::Result<bool> {
    let error: String = error.chars().take(500).collect();
    db.transaction(async |t| {
        let n = t
            .execute(
                "UPDATE usnm_controller.jobs SET failures = failures + 1, claim_expires = NULL,
                   state = CASE WHEN failures + 1 >= $3 THEN 'exhausted' ELSE 'queued' END,
                   not_before = now() + make_interval(secs => 15 * 2 ^ failures),
                   last_error = $4, updated_at = now()
                 WHERE id=$1 AND claim_no=$2 AND state='claimed'",
                &[&job.id, &job.claim_no, &MAX_FAILURES, &error],
            )
            .await?;
        Ok(n == 1)
    })
    .await
}
