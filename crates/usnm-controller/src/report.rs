//! What the low periods say: how long the worker took to decide, and how long plans stayed low.
//! And what the holds say: how soon and how fast a live plan was refilled.

use std::collections::BTreeMap;

use serde_json::{Map, Value};

use crate::db::Db;

/// By plan, over the holds and slices of the last `days`.
///
/// `submit_secs` is the time from the start of a low period to the first submit for it, over the
/// periods that began in that time. `pages_per_hour` is over the time spent in holds, their waits
/// included, and `lock_wait_secs` is a hold's waits for its three locks together. `open_slices`
/// have a submit whose end is not recorded.
const REFILLS: &str = "
    WITH h AS (
      SELECT *, extract(epoch FROM ended_at - started_at)::float8 AS secs,
        coalesce(tick_lock_secs, 0) + coalesce(admission_secs, 0) + coalesce(host_lock_secs, 0)
          AS waited
      FROM usnm_controller.refill_holds
      WHERE started_at > now() - make_interval(days => $1)
    ), s AS (
      SELECT h.plan, sum(s.submitted) AS pages,
        sum(s.submitted) FILTER (WHERE h.ended_at IS NOT NULL) AS timed,
        count(*) FILTER (WHERE s.reconciled_at IS NULL) AS open
      FROM usnm_controller.refill_slices s JOIN h ON h.id = s.hold GROUP BY h.plan
    ), first AS (
      SELECT p.plan, extract(epoch FROM
        min(coalesce(s.submitted_at, s.reconciled_at)) - p.started_at)::float8 AS secs
      FROM usnm_controller.low_periods p
      JOIN usnm_controller.refill_holds r ON r.low_period = p.id
      JOIN usnm_controller.refill_slices s ON s.hold = r.id AND s.submitted > 0
      WHERE p.started_at > now() - make_interval(days => $1) GROUP BY p.id
    )
    SELECT h.plan, json_build_object('holds', count(*),
      'refilled_pages', coalesce((SELECT pages FROM s WHERE s.plan = h.plan), 0),
      'open_slices', coalesce((SELECT open FROM s WHERE s.plan = h.plan), 0),
      'pages_per_hour', (SELECT timed FROM s WHERE s.plan = h.plan) * 3600
        / nullif(sum(h.secs), 0),
      'lock_wait_secs_p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY waited),
      'lock_wait_secs_p90', percentile_cont(0.9) WITHIN GROUP (ORDER BY waited),
      'submit_secs_p50', (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY secs)
        FROM first WHERE first.plan = h.plan),
      'submit_secs_p90', (SELECT percentile_cont(0.9) WITHIN GROUP (ORDER BY secs)
        FROM first WHERE first.plan = h.plan))
    FROM h GROUP BY h.plan";

/// Jobs that the BOINC host's checks refused for a lasting reason: those tried again, and those
/// that ended so in that time. `refusals_paused`: the plan's last refill job ended because of them.
const REFUSALS: &str = "
    WITH counts AS (
      SELECT plan, count(*) FILTER (WHERE ended IS NULL) AS refused,
        count(*) FILTER (WHERE ended = 'given_up') AS given_up,
        count(*) FILTER (WHERE ended = 'kept') AS kept,
        (array_agg(reason ORDER BY last_at DESC))[1] AS reason
      FROM usnm_controller.refill_refusals
      WHERE ended IS NULL OR last_at > now() - make_interval(days => $1) GROUP BY plan),
    last AS (
      SELECT DISTINCT ON (plan) plan,
        coalesce(result #>> '{refill,ended}' = 'refusals_paused', false) AS paused
      FROM usnm_controller.jobs WHERE kind = 'refill' AND state = 'done'
      ORDER BY plan, id DESC)
    SELECT plan, json_build_object(
      'refused_jobs', coalesce(refused, 0), 'given_up_jobs', coalesce(given_up, 0),
      'kept_refused_jobs', coalesce(kept, 0), 'last_refusal', reason,
      'refusals_paused', coalesce(paused, false))
    FROM counts FULL JOIN last USING (plan) WHERE counts.plan IS NOT NULL OR paused";

/// Pages that refill jobs set aside because the scan store did not have their scans (#1698). A page
/// counts once for each job that looked for it.
const SCANS_MISSING: &str = "
    SELECT plan, json_build_object('scans_missing',
      sum((result #>> '{refill,scans_missing}')::bigint))
    FROM usnm_controller.jobs WHERE kind = 'refill' AND state = 'done'
      AND updated_at > now() - make_interval(days => $1)
    GROUP BY plan HAVING sum((result #>> '{refill,scans_missing}')::bigint) > 0";

/// One JSON object per plan with a low period or a hold in the last `days`.
///
/// `low_periods` counts the periods that began in that time, `still_low` those open now whenever
/// they began. `decide_secs` covers decisions made in that time, and `low_secs` periods that ended
/// in it by the count rising above the mark. An open period has no length yet: `still_low_secs` is
/// how long the plan has been low so far.
pub async fn lines(db: &Db, days: u16) -> anyhow::Result<Vec<String>> {
    db.transaction(async |t| {
        let rows = t
            .query(
                "SELECT plan, json_build_object('plan', plan,
                   'low_periods', count(*) FILTER (WHERE started_at > since),
                   'still_low', count(*) FILTER (WHERE ended_at IS NULL),
                   'still_low_secs', max(extract(epoch FROM now() - started_at))
                     FILTER (WHERE ended_at IS NULL),
                   'retired', count(*) FILTER (WHERE retired),
                   'min_unsent', min(min_unsent),
                   'decided', count(*) FILTER (WHERE decided_at > since),
                   'decide_secs_p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY decide)
                     FILTER (WHERE decided_at > since),
                   'decide_secs_p90', percentile_cont(0.9) WITHIN GROUP (ORDER BY decide)
                     FILTER (WHERE decided_at > since),
                   'recovered', count(*) FILTER (WHERE ended_at IS NOT NULL AND NOT retired),
                   'low_secs_p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY low)
                     FILTER (WHERE ended_at IS NOT NULL AND NOT retired),
                   'low_secs_p90', percentile_cont(0.9) WITHIN GROUP (ORDER BY low)
                     FILTER (WHERE ended_at IS NOT NULL AND NOT retired))
                 FROM (SELECT *, now() - make_interval(days => $1) AS since,
                     extract(epoch FROM decided_at - started_at)::float8 AS decide,
                     extract(epoch FROM ended_at - started_at)::float8 AS low
                   FROM usnm_controller.low_periods) AS p
                 WHERE ended_at IS NULL OR ended_at > since
                 GROUP BY plan ORDER BY plan",
                &[&i32::from(days)],
            )
            .await?;
        // refill.sql may not have been run again since the table was added to it.
        let table = "SELECT to_regclass('usnm_controller.refill_refusals') IS NOT NULL";
        let refusals = if t.query_one(table, &[]).await?.get(0) {
            t.query(REFUSALS, &[&i32::from(days)]).await?
        } else {
            Vec::new()
        };
        let mut plans: BTreeMap<String, Map<String, Value>> = BTreeMap::new();
        for row in rows
            .iter()
            .chain(&t.query(REFILLS, &[&i32::from(days)]).await?)
            .chain(&refusals)
            .chain(&t.query(SCANS_MISSING, &[&i32::from(days)]).await?)
        {
            let Value::Object(found) = row.get(1) else {
                continue;
            };
            let plan: String = row.get(0);
            let line = plans.entry(plan.clone()).or_default();
            line.insert("plan".into(), plan.into());
            line.extend(found);
        }
        Ok(plans
            .into_values()
            .map(|line| Value::Object(line).to_string())
            .collect())
    })
    .await
}
