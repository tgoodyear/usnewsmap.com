//! The refill worker: it takes a refill job and reads BOINC's counts again. In shadow, and for a
//! plan that is not live, it records what it would do. For a live plan it refills ([`live`]).

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

use anyhow::Context;
use serde_json::json;

use crate::config::{Config, Refill};
use crate::db::Db;
use crate::host::{Commands, Runner};
use crate::jobs::{self, Claimed, Kind};
use crate::live;
use crate::status::StatusPage;
use crate::store;

/// Long enough for one read of the status page and one write.
const LEASE: Duration = Duration::from_secs(120);

/// What the worker decided for a job.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decision {
    WouldRefill,
    /// The worker refilled, as far as the limits let it.
    Refilled,
    /// The count rose above the mark before the job was taken.
    NotNeeded,
    /// The configuration no longer has the plan.
    UnknownPlan,
}

impl Decision {
    fn name(self) -> &'static str {
        match self {
            Self::WouldRefill => "would_refill",
            Self::Refilled => "refilled",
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

/// Ends the job, and marks its low period as decided if that is still open: a period that began
/// after the claim is not this decision's. False when the claim was lost.
pub(crate) async fn settle(
    db: &Db,
    job: &Claimed,
    decision: Decision,
    result: &serde_json::Value,
) -> anyhow::Result<bool> {
    db.transaction(async |t| {
        // The scheduler locks the period before the job. The same order here, or the two could
        // wait for each other.
        let period = t
            .query_opt(
                "SELECT id FROM usnm_controller.low_periods
                 WHERE id=$1 AND ended_at IS NULL FOR UPDATE",
                &[&job.low_period],
            )
            .await?
            .map(|row| row.get::<_, i64>(0));
        if !jobs::finish(t, job, result).await? {
            return Ok(false);
        }
        if matches!(decision, Decision::WouldRefill | Decision::Refilled) {
            t.execute(
                "UPDATE usnm_controller.low_periods SET decided_at=now()
                 WHERE id=$1 AND decided_at IS NULL",
                &[&period],
            )
            .await?;
        }
        Ok(true)
    })
    .await
}

/// What a worker needs for plans that are live.
pub struct Live<'a, R> {
    /// Runs the plan's commands.
    pub runner: &'a dyn Fn(&Refill) -> R,
    /// Set to stop the worker after its running steps.
    pub stopping: &'a Cell<bool>,
    pub refusals: &'a Refusals,
}

/// Each plan's jobs that the BOINC host's checks refused for a lasting reason since it last took
/// one. A new start of the worker forgets them, and so ends a pause.
pub type Refusals = RefCell<BTreeMap<String, BTreeSet<String>>>;

/// The period was seen to: how long that took is reported.
async fn decided(db: &Db, job: &Claimed) -> anyhow::Result<()> {
    db.transaction(async |t| {
        t.execute(
            "UPDATE usnm_controller.low_periods SET decided_at=now()
             WHERE id=$1 AND ended_at IS NULL AND decided_at IS NULL",
            &[&job.low_period],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Takes one job if there is one, and only records what it would do.
pub async fn step(db: &Db, config: &Config, page: &StatusPage, who: &str) -> anyhow::Result<Step> {
    step_with(db, config, page, who, None::<&Live<Commands>>).await
}

/// Takes one job if there is one. Without `live` nothing is ever refilled.
pub async fn step_with<R: Runner>(
    db: &Db,
    config: &Config,
    page: &StatusPage,
    who: &str,
    live: Option<&Live<'_, R>>,
) -> anyhow::Result<Step> {
    let Some(job) = jobs::claim(db, Kind::Refill, who, LEASE).await? else {
        return Ok(Step::Idle);
    };
    let work = async {
        let (decision, unsent) = decide(config, page, &job).await?;
        let plan = config.plan(&job.plan);
        let refill = plan.and_then(|p| p.refill.as_ref()).filter(|r| r.live);
        let (Decision::WouldRefill, Some(plan), Some(refill), Some(live)) =
            (decision, plan, refill, live)
        else {
            return anyhow::Ok((decision, unsent, None));
        };
        decided(db, &job).await?;
        let runner = (live.runner)(refill);
        let done = live::Worker::new(db, page, &runner, Some(&job), plan, who, live)
            .run()
            .await?;
        // Nothing may be held, so nothing was done.
        let decision = if done.ended == live::IN_SHADOW {
            Decision::WouldRefill
        } else {
            Decision::Refilled
        };
        Ok((decision, unsent, Some(done)))
    };
    let (decision, unsent, done) = match work.await {
        Ok(decided) => decided,
        Err(error) if error.is::<live::Stopping>() => {
            jobs::put_back(db, &job).await?;
            tracing::info!(
                plan = job.plan,
                "stopping: refill job left to the next worker"
            );
            return Ok(Step::PutBack);
        }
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
    let shadow = decision != Decision::Refilled;
    let mut result = json!({"decision": decision.name(), "unsent": unsent, "shadow": shadow});
    if let Some(done) = done {
        result["refill"] = json!(done);
    }
    if !settle(db, &job, decision, &result).await? {
        tracing::warn!(plan = job.plan, "refill claim lost before it was settled");
        return Ok(Step::Lost);
    }
    tracing::info!(
        plan = job.plan,
        unsent,
        shadow,
        decision = decision.name(),
        result = %result,
        "refill"
    );
    Ok(Step::Decided(decision))
}

/// Settles what the last holds of the live plans left: submits whose end was not seen, charges
/// against the ledger's room, and a claim step's pages. Such a plan may have no refill job for
/// long. With `all`, every live plan has its turn at once, and one that is not settled is an error.
pub async fn settle_plans<R: Runner>(
    db: &Db,
    config: &Config,
    page: &StatusPage,
    who: &str,
    live: &Live<'_, R>,
    all: bool,
) -> anyhow::Result<()> {
    let mut plans = 0;
    let mut unsettled = Vec::new();
    for plan in &config.plans {
        let Some(refill) = plan.refill.as_ref().filter(|r| r.live) else {
            continue;
        };
        plans += 1;
        if !all && !store::owes(db, &plan.plan).await? {
            continue;
        }
        let runner = (live.runner)(refill);
        let done = live::Worker::new(db, page, &runner, None, plan, who, live)
            .run()
            .await;
        match done {
            Ok(done) if done.ended == live::SETTLED => {
                tracing::info!(plan = plan.plan, "settled the earlier holds")
            }
            Ok(done) => unsettled.push(format!("{}: {}", plan.plan, done.ended)),
            Err(error) => unsettled.push(format!("{}: {error:#}", plan.plan)),
        }
    }
    anyhow::ensure!(!all || plans > 0, "no plan is live");
    anyhow::ensure!(
        unsettled.is_empty(),
        "not settled: {}",
        unsettled.join("; ")
    );
    Ok(())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    /// No job was waiting.
    Idle,
    PutBack,
    Lost,
    Decided(Decision),
}

impl Step {
    /// An error unless the job was settled, or there was none: what `--once` exits with.
    pub fn settled(self) -> anyhow::Result<()> {
        match self {
            Self::Idle | Self::Decided(_) => Ok(()),
            Self::PutBack => anyhow::bail!("the refill job failed and was put back"),
            Self::Lost => anyhow::bail!("the refill claim was lost before it was settled"),
        }
    }
}
