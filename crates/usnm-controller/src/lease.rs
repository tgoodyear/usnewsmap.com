//! The holder of the plans' leases, a service of its own that outlives a tick and a worker
//! (`docs/boinc/server/controller-workers-design.md`, section 5). Workers join its leases with
//! [`crate::ledger::join`]. The lease fences what is written in PostgreSQL. It is not the plan's
//! lease on the BOINC host, which fences the steps there.

use std::time::Duration;

use tokio_postgres::Transaction;

use crate::db::Db;
use crate::ledger::{event, gate};

/// What an attempt at a lease found.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Taken {
    /// Held under this generation until the lease runs out.
    Held(i64),
    /// Another holder has it.
    Busy,
    /// The ledger is closed: `usnm-controller restore` opens it.
    Closed,
}

/// Locks the plan's row for the holder: waits for every open transaction of a worker.
async fn lock(t: &Transaction<'_>, plan: &str) -> anyhow::Result<Option<tokio_postgres::Row>> {
    Ok(t.query_opt(
        "SELECT holder, expires_at > clock_timestamp() FROM usnm_controller.plan_leases
         WHERE plan=$1 FOR UPDATE",
        &[&plan],
    )
    .await?)
}

/// Takes the plan's lease, or takes it over when it ran out. A holder that comes back under its
/// own name before anyone took over goes on with the same generation, so its restart stops no
/// worker. Otherwise the generation rises, and every write under the old one is refused. The
/// charges stay: see [`crate::ledger::OpenCharge::generation`].
pub async fn acquire(db: &Db, plan: &str, holder: &str, ttl: Duration) -> anyhow::Result<Taken> {
    let secs = ttl.as_secs_f64();
    db.transaction(async |t| {
        let Some((_, restore_no)) = gate(t).await? else {
            return Ok(Taken::Closed);
        };
        // The row is there to lock from here on, so two first holders cannot both take it.
        t.execute(
            "INSERT INTO usnm_controller.plan_leases(plan, generation) VALUES ($1, 1)
             ON CONFLICT DO NOTHING",
            &[&plan],
        )
        .await?;
        let row = lock(t, plan).await?;
        let had = row.as_ref().and_then(|r| r.get::<_, Option<&str>>(0));
        let unexpired = row.as_ref().and_then(|r| r.get(1)).unwrap_or(false);
        let same = had == Some(holder);
        if unexpired && !same {
            return Ok(Taken::Busy);
        }
        if !same {
            event(t).await?;
            t.execute(
                "DELETE FROM usnm_controller.lease_workers WHERE plan=$1",
                &[&plan],
            )
            .await?;
        }
        let row = t
            .query_one(
                "UPDATE usnm_controller.plan_leases SET holder=$2,
                   expires_at = clock_timestamp() + $3::float8 * interval '1 second',
                   generation = CASE WHEN $4 THEN generation
                                     ELSE greatest(generation, $5) + 1 END,
                   taken_at = CASE WHEN $4 THEN taken_at ELSE now() END
                 WHERE plan=$1 RETURNING generation",
                &[&plan, &holder, &secs, &same, &restore_no],
            )
            .await?;
        Ok(Taken::Held(row.get(0)))
    })
    .await
}

/// Holds the lease for `ttl` from now. False when it was lost.
pub async fn renew(
    db: &Db,
    plan: &str,
    holder: &str,
    generation: i64,
    ttl: Duration,
) -> anyhow::Result<bool> {
    let secs = ttl.as_secs_f64();
    db.transaction(async |t| {
        if gate(t).await?.is_none() {
            return Ok(false);
        }
        Ok(t.execute(
            "UPDATE usnm_controller.plan_leases
             SET expires_at = clock_timestamp() + $4::float8 * interval '1 second'
             WHERE plan=$1 AND holder=$2 AND generation=$3",
            &[&plan, &holder, &generation, &secs],
        )
        .await?
            == 1)
    })
    .await
}

/// Gives the lease back, unless a worker still works under it (false). Nobody can join it then.
pub async fn release(db: &Db, plan: &str, holder: &str, generation: i64) -> anyhow::Result<bool> {
    db.transaction(async |t| {
        gate(t).await?;
        lock(t, plan).await?;
        Ok(t.execute(
            "UPDATE usnm_controller.plan_leases l SET holder=NULL, expires_at=NULL
             WHERE plan=$1 AND holder=$2 AND generation=$3 AND NOT EXISTS (
               SELECT FROM usnm_controller.lease_workers w
               WHERE w.plan=l.plan AND w.generation=l.generation
                 AND w.expires_at > clock_timestamp())",
            &[&plan, &holder, &generation],
        )
        .await?
            == 1)
    })
    .await
}
