//! The scheduler: reads BOINC's counts, and adds a job for each plan that needs something. It
//! does no plan's work itself, so nothing it does can hold up the next look.

use std::time::Duration;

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
        // A job still waiting is not urgent any more.
        jobs::lower(t, Kind::Refill, &plan.plan, 0).await?;
        return Ok(false);
    }
    let low_period: i64 = t
        .query_one(
            "INSERT INTO usnm_controller.low_periods(plan, app, low_mark, unsent, min_unsent)
             VALUES($1, $2, $3, $4, $4)
             ON CONFLICT (plan) WHERE ended_at IS NULL
             DO UPDATE SET min_unsent = least(low_periods.min_unsent, excluded.min_unsent)
             RETURNING id",
            &[&plan.plan, &plan.app, &low_mark, &unsent],
        )
        .await?
        .get(0);
    let priority = if unsent == 0 { EMPTY } else { 0 };
    jobs::add(
        t,
        Kind::Refill,
        &plan.plan,
        priority,
        low_period,
        again_after,
    )
    .await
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

/// Closes the low periods of plans the configuration no longer has as they were: nobody will see
/// them end. They are marked as retired, so the report doesn't take them for a recovery.
pub async fn retire(db: &Db, config: &Config) -> anyhow::Result<u64> {
    let plans: Vec<&str> = config.plans.iter().map(|p| p.plan.as_str()).collect();
    let apps: Vec<&str> = config.plans.iter().map(|p| p.app.as_str()).collect();
    let marks: Vec<i64> = config
        .plans
        .iter()
        .map(|p| i64::from(p.low_unsent))
        .collect();
    db.transaction(async |t| {
        Ok(t.execute(
            "UPDATE usnm_controller.low_periods p SET ended_at=now(), retired=true
             WHERE ended_at IS NULL AND NOT EXISTS (
               SELECT FROM unnest($1::text[], $2::text[], $3::bigint[]) AS c(plan, app, low_mark)
               WHERE c.plan=p.plan AND c.app=p.app AND c.low_mark=p.low_mark)",
            &[&plans, &apps, &marks],
        )
        .await?)
    })
    .await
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
