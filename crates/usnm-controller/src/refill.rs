//! The refill worker, in shadow: it takes a refill job, reads BOINC's counts again and records
//! what it would do. It has no code that claims pages or submits jobs.

use std::time::Duration;

use anyhow::Context;
use serde_json::json;

use crate::config::Config;
use crate::db::Db;
use crate::jobs::{self, Claimed, Kind};
use crate::status::StatusPage;

/// Long enough for one read of the status page and one write.
const LEASE: Duration = Duration::from_secs(120);

/// What the worker decided for a job.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decision {
    WouldRefill,
    /// The count rose above the mark before the job was taken.
    NotNeeded,
    /// The configuration no longer has the plan.
    UnknownPlan,
}

impl Decision {
    fn name(self) -> &'static str {
        match self {
            Self::WouldRefill => "would_refill",
            Self::NotNeeded => "not_needed",
            Self::UnknownPlan => "unknown_plan",
        }
    }
}

async fn decide(
    config: &Config,
    page: &StatusPage,
    job: &Claimed,
) -> anyhow::Result<(Decision, Option<u64>)> {
    let Some(plan) = config.plan(&job.plan) else {
        return Ok((Decision::UnknownPlan, None));
    };
    let apps = page.read().await?;
    let counts = apps
        .get(&plan.app)
        .with_context(|| format!("no counts for {}", plan.app))?;
    let decision = if counts.unsent <= u64::from(plan.low_unsent) {
        Decision::WouldRefill
    } else {
        Decision::NotNeeded
    };
    Ok((decision, Some(counts.unsent)))
}

/// Takes one job if there is one. None when there was none, or it was put back or lost.
pub async fn step(db: &Db, config: &Config, page: &StatusPage, who: &str) -> anyhow::Result<Step> {
    let Some(job) = jobs::claim(db, Kind::Refill, who, LEASE).await? else {
        return Ok(Step::Idle);
    };
    let (decision, unsent) = match decide(config, page, &job).await {
        Ok(decided) => decided,
        Err(error) => {
            tracing::warn!(
                plan = job.plan,
                error = format!("{error:#}"),
                "refill job put back"
            );
            jobs::fail(db, &job, &format!("{error:#}")).await?;
            return Ok(Step::PutBack);
        }
    };
    let result = json!({"decision": decision.name(), "unsent": unsent, "shadow": true});
    let kept = db
        .transaction(async |t| {
            if !jobs::finish(t, &job, &result).await? {
                return Ok(false);
            }
            if decision == Decision::WouldRefill {
                t.execute(
                    "UPDATE usnm_controller.low_periods SET decided_at=now()
                     WHERE plan=$1 AND ended_at IS NULL AND decided_at IS NULL",
                    &[&job.plan],
                )
                .await?;
            }
            Ok(true)
        })
        .await?;
    if !kept {
        tracing::warn!(plan = job.plan, "refill claim lost before it was settled");
        return Ok(Step::Lost);
    }
    tracing::info!(
        plan = job.plan,
        unsent,
        decision = decision.name(),
        "refill (shadow)"
    );
    Ok(Step::Decided(decision))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    Idle,
    PutBack,
    Lost,
    Decided(Decision),
}
