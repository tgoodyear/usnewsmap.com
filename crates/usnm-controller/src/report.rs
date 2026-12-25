//! What the low periods say: how long the shadow worker took to decide, and how long plans stayed
//! low.

use crate::db::Db;

/// One JSON object per plan with a low period in the last `days`.
///
/// `low_periods` counts the periods that began in that time, `still_low` those open now whenever
/// they began. `decide_secs` covers decisions made in that time, and `low_secs` periods that ended
/// in it by the count rising above the mark. An open period has no length yet: `still_low_secs` is
/// how long the plan has been low so far.
pub async fn lines(db: &Db, days: u16) -> anyhow::Result<Vec<String>> {
    db.transaction(async |t| {
        let rows = t
            .query(
                "SELECT json_build_object('plan', plan,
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
                     FILTER (WHERE ended_at IS NOT NULL AND NOT retired))::text
                 FROM (SELECT *, now() - make_interval(days => $1) AS since,
                     extract(epoch FROM decided_at - started_at)::float8 AS decide,
                     extract(epoch FROM ended_at - started_at)::float8 AS low
                   FROM usnm_controller.low_periods) AS p
                 WHERE ended_at IS NULL OR ended_at > since
                 GROUP BY plan ORDER BY plan",
                &[&i32::from(days)],
            )
            .await?;
        Ok(rows.iter().map(|row| row.get(0)).collect())
    })
    .await
}
