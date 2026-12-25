//! The scheduler: reads BOINC's counts, and adds a job for each plan that needs something. It
//! does no plan's work itself, so nothing it does can hold up the next look.

use std::time::{Duration, SystemTime};

use tokio_postgres::Transaction;

use crate::config::{Config, Plan};
use crate::db::Db;
use crate::jobs::{self, Kind};
use crate::status::{AppCounts, Apps};

/// Above any other refill: volunteers have nothing to fetch.
const EMPTY: i32 = 100;

/// Records one plan's counts. True when a refill job was added or raised.
async fn observe_plan(
    t: &Transaction<'_>,
    plan: &Plan,
    counts: AppCounts,
    again_after: Duration,
) -> anyhow::Result<bool> {
    let unsent = i64::try_from(counts.unsent)?;
    let low_mark = i64::from(plan.low_unsent);
    if unsent > low_mark {
        t.execute(
            "UPDATE usnm_controller.low_periods SET ended_at=now() WHERE plan=$1 AND ended_at IS NULL",
            &[&plan.plan],
        )
        .await?;
        return Ok(false);
    }
    let since: SystemTime = t
        .query_one(
            "INSERT INTO usnm_controller.low_periods(plan, app, low_mark, unsent, min_unsent)
             VALUES($1, $2, $3, $4, $4)
             ON CONFLICT (plan) WHERE ended_at IS NULL
             DO UPDATE SET min_unsent = least(low_periods.min_unsent, excluded.min_unsent)
             RETURNING started_at",
            &[&plan.plan, &plan.app, &low_mark, &unsent],
        )
        .await?
        .get(0);
    let priority = if unsent == 0 { EMPTY } else { 0 };
    jobs::add(t, Kind::Refill, &plan.plan, priority, since, again_after).await
}

/// One look at every plan. A plan whose app the page doesn't list is reported and left alone: a
/// missing count is not an empty queue.
pub async fn observe(
    db: &Db,
    config: &Config,
    apps: &Apps,
    again_after: Duration,
) -> anyhow::Result<usize> {
    let mut added = 0;
    for plan in &config.plans {
        let Some(&counts) = apps.get(&plan.app) else {
            tracing::warn!(plan = plan.plan, app = plan.app, "no counts for the app");
            continue;
        };
        if db
            .transaction(async |t| observe_plan(t, plan, counts, again_after).await)
            .await?
        {
            added += 1;
            tracing::info!(
                plan = plan.plan,
                unsent = counts.unsent,
                in_progress = counts.in_progress,
                low_unsent = plan.low_unsent,
                "refill wanted"
            );
        }
    }
    Ok(added)
}

/// Removes hints that ended two weeks ago.
pub async fn prune(db: &Db) -> anyhow::Result<u64> {
    db.transaction(async |t| {
        Ok(t.execute(
            "DELETE FROM usnm_controller.jobs
             WHERE state IN ('done', 'exhausted') AND updated_at < now() - interval '14 days'",
            &[],
        )
        .await?)
    })
    .await
}
