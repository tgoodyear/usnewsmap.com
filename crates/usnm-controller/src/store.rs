//! The refill worker's own state (`scripts/onprem/queue/refill.sql`): the pages it claimed and the
//! tick has not taken over yet, a claim step under way, and each slice's submit. Every write goes
//! through the plan's lease ([`fenced`]).

use std::collections::BTreeMap;

use anyhow::Context;
use tokio_postgres::Transaction;

use crate::db::Db;
use crate::ledger::{fenced, Fence};
use crate::rules::Entry;

/// An entry and its number in the plan's one order.
pub type Numbered = (i64, Entry);

/// What an earlier hold left.
#[derive(Debug, Default)]
pub struct Left {
    /// Entries the tick has not taken yet, in their order.
    pub entries: Vec<Numbered>,
    /// The claim step whose result was not recorded.
    pub claim: Option<String>,
}

/// Pages that were being exported and submitted.
#[derive(Clone, Debug)]
pub struct Slice {
    pub id: i64,
    pub pages: Vec<String>,
    /// The jobs the submit steps named. None when no submit step was started.
    pub jobs: Option<Vec<String>>,
}

/// The BOINC host's checks refused a job for a reason that trying again can't change.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Refusal {
    pub job: String,
    /// The host's time of it.
    pub at: String,
    /// The host's reservation of the job. A page reserved again can get the same job id.
    pub stamp: String,
    pub reason: String,
}

/// The jobs that the BOINC host reports as refused so.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Lasting {
    /// The plan's own, by its journals.
    pub found: Vec<Refusal>,
    /// Every one, of any plan, with its stamp: the ledger keeps the rows it has of them.
    pub reported: Vec<(String, String)>,
    /// Those of them that the host settled as failed since.
    pub settled: Vec<(String, String)>,
}

/// What the ledger has of a job refused so.
#[derive(Clone, Copy, Debug)]
pub struct Tried {
    pub tries: i32,
    /// It may be submitted once more now.
    pub due: bool,
}

/// How long each wait of a hold took, in seconds.
#[derive(Clone, Copy, Debug, Default)]
pub struct Waits {
    pub tick_lock: Option<f64>,
    pub admission: Option<f64>,
    pub host_lock: Option<f64>,
    pub reading: Option<f64>,
}

/// Forgets the entries up to `taken`, which the tick has, and takes in those of the hand-over file
/// that the database does not have: it may be a restored one.
pub async fn sync(db: &Db, fence: &Fence, file: &[Numbered], taken: i64) -> anyhow::Result<Left> {
    let last = file.iter().map(|(seq, _)| *seq).fold(taken, i64::max);
    db.transaction(async |t| {
        fenced(t, fence).await?;
        let plan = &fence.plan;
        let claim = t
            .query_one(
                "INSERT INTO usnm_controller.refill_plans AS p (plan, last_seq) VALUES ($1, $2)
                 ON CONFLICT (plan) DO UPDATE SET last_seq = greatest(p.last_seq, EXCLUDED.last_seq)
                 RETURNING claim_nonce",
                &[plan, &last],
            )
            .await?
            .get(0);
        t.execute(
            "DELETE FROM usnm_controller.refill_entries WHERE plan=$1 AND seq <= $2",
            &[plan, &taken],
        )
        .await?;
        let newer: Vec<_> = file.iter().filter(|(seq, _)| *seq > taken).collect();
        if !newer.is_empty() {
            t.execute(
                "INSERT INTO usnm_controller.refill_entries(plan, seq, entry)
                 SELECT $1, (e->>0)::bigint, e->1 FROM jsonb_array_elements($2) AS all_of(e)
                 ON CONFLICT DO NOTHING",
                &[plan, &serde_json::to_value(&newer)?],
            )
            .await?;
        }
        let entries = t
            .query(
                "SELECT seq, entry FROM usnm_controller.refill_entries WHERE plan=$1 ORDER BY seq",
                &[plan],
            )
            .await?
            .iter()
            .map(|row| Ok((row.get(0), serde_json::from_value(row.get(1))?)))
            .collect::<anyhow::Result<_>>()
            .context("in the worker's entries")?;
        Ok(Left { entries, claim })
    })
    .await
}

/// Writes ahead that a claim step with this nonce is about to run.
pub async fn claiming(db: &Db, fence: &Fence, nonce: &str) -> anyhow::Result<()> {
    db.transaction(async |t| {
        fenced(t, fence).await?;
        t.execute(
            "UPDATE usnm_controller.refill_plans SET claim_nonce=$2 WHERE plan=$1",
            &[&fence.plan, &nonce],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Numbers and keeps the entries. With `claimed` they are all that the claim step under way took.
pub async fn append(
    db: &Db,
    fence: &Fence,
    entries: Vec<Entry>,
    claimed: bool,
) -> anyhow::Result<Vec<Numbered>> {
    let values = serde_json::to_value(&entries)?;
    let count = entries.len() as i64;
    let last: i64 = db
        .transaction(async |t| {
            fenced(t, fence).await?;
            let last: i64 = t
                .query_one(
                    "UPDATE usnm_controller.refill_plans SET last_seq = last_seq + $2,
                       claim_nonce = CASE WHEN $3 THEN NULL ELSE claim_nonce END
                     WHERE plan=$1 RETURNING last_seq",
                    &[&fence.plan, &count, &claimed],
                )
                .await?
                .get(0);
            t.execute(
                "INSERT INTO usnm_controller.refill_entries(plan, seq, entry)
                 SELECT $1, $2::bigint + n, entry
                 FROM jsonb_array_elements($3) WITH ORDINALITY AS e(entry, n)",
                &[&fence.plan, &(last - count), &values],
            )
            .await?;
            Ok(last)
        })
        .await?;
    Ok((last - count + 1..).zip(entries).collect())
}

pub async fn start_hold(db: &Db, fence: &Fence, low_period: Option<i64>) -> anyhow::Result<i64> {
    db.transaction(async |t| {
        fenced(t, fence).await?;
        Ok(t.query_one(
            "INSERT INTO usnm_controller.refill_holds(plan, low_period) VALUES ($1, $2)
             RETURNING id",
            &[&fence.plan, &low_period],
        )
        .await?
        .get(0))
    })
    .await
}

/// Only a record of how it went, so the generation does not matter.
pub async fn end_hold(db: &Db, hold: i64, outcome: &str, waits: Waits) -> anyhow::Result<()> {
    let outcome: String = outcome.chars().take(500).collect();
    db.transaction(async |t| {
        t.execute(
            "UPDATE usnm_controller.refill_holds SET ended_at=now(), outcome=$2,
               tick_lock_secs=$3, admission_secs=$4, host_lock_secs=$5, reading_secs=$6
             WHERE id=$1",
            &[
                &hold,
                &outcome,
                &waits.tick_lock,
                &waits.admission,
                &waits.host_lock,
                &waits.reading,
            ],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Written down when they are seen: the hold may end in an error, and its worker with it.
pub async fn scans_missing(db: &Db, hold: i64, pages: i32) -> anyhow::Result<()> {
    db.transaction(async |t| {
        t.execute(
            "UPDATE usnm_controller.refill_holds SET scans_missing = scans_missing + $2
             WHERE id=$1",
            &[&hold, &pages],
        )
        .await?;
        Ok(())
    })
    .await
}

/// In the transaction that reserved the slice's room and took its pages.
pub async fn add_slice(
    t: &Transaction<'_>,
    hold: i64,
    reservation: Option<i64>,
    pages: &[String],
) -> anyhow::Result<i64> {
    Ok(t.query_one(
        "INSERT INTO usnm_controller.refill_slices(hold, reservation, pages) VALUES ($1, $2, $3)
         RETURNING id",
        &[&hold, &reservation, &pages],
    )
    .await?
    .get(0))
}

/// Writes ahead that these jobs are about to be submitted.
pub async fn submitting(db: &Db, fence: &Fence, slice: i64, jobs: &[String]) -> anyhow::Result<()> {
    db.transaction(async |t| {
        fenced(t, fence).await?;
        t.execute(
            "UPDATE usnm_controller.refill_slices SET jobs=$2, submit_started_at=now() WHERE id=$1",
            &[&slice, &jobs],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Every submit step of the slice ended well, and BOINC took this many of its jobs. With `whole`
/// nothing is left to look up: each of its pages had a job.
pub async fn sent(
    t: &Transaction<'_>,
    slice: i64,
    submitted: usize,
    whole: bool,
) -> anyhow::Result<()> {
    let submitted = i32::try_from(submitted)?;
    t.execute(
        "UPDATE usnm_controller.refill_slices SET submitted=$2::integer,
           submitted_at = CASE WHEN $2::integer > 0 THEN now() END,
           reconciled_at = CASE WHEN $3 THEN now() END WHERE id=$1",
        &[&slice, &submitted, &whole],
    )
    .await?;
    Ok(())
}

/// The inventory and the journals say how many of the slice's jobs BOINC has.
pub async fn looked_up(t: &Transaction<'_>, slice: i64, submitted: usize) -> anyhow::Result<()> {
    let submitted = i32::try_from(submitted)?;
    t.execute(
        "UPDATE usnm_controller.refill_slices SET submitted=$2, reconciled_at=now() WHERE id=$1",
        &[&slice, &submitted],
    )
    .await?;
    Ok(())
}

/// The plan's slices whose end is not recorded.
pub async fn open_slices(db: &Db, plan: &str) -> anyhow::Result<Vec<Slice>> {
    db.transaction(async |t| {
        Ok(t.query(
            "SELECT s.id, s.pages, s.jobs FROM usnm_controller.refill_slices s
             JOIN usnm_controller.refill_holds h ON h.id = s.hold
             WHERE s.reconciled_at IS NULL AND h.plan=$1 ORDER BY s.id",
            &[&plan],
        )
        .await?
        .iter()
        .map(|row| Slice {
            id: row.get(0),
            pages: row.get(1),
            jobs: row.get(2),
        })
        .collect())
    })
    .await
}

/// Whether the plan's last hold left something that only another reading settles, and it is time
/// for one: ten minutes after a hold, or an hour after the start of one that recorded no end.
pub async fn owes(db: &Db, plan: &str) -> anyhow::Result<bool> {
    db.transaction(async |t| {
        Ok(t.query_one(
            "SELECT (EXISTS (
                 SELECT FROM usnm_controller.refill_slices s
                 JOIN usnm_controller.refill_holds h ON h.id = s.hold
                 WHERE s.reconciled_at IS NULL AND h.plan=$1)
               OR EXISTS (
                 SELECT FROM usnm_controller.room_charges c
                 JOIN usnm_controller.reservations r ON r.id = c.reservation
                 WHERE c.state = 'open' AND r.plan=$1)
               OR EXISTS (
                 SELECT FROM usnm_controller.refill_plans
                 WHERE plan=$1 AND claim_nonce IS NOT NULL))
             AND NOT EXISTS (
               SELECT FROM usnm_controller.refill_holds WHERE plan=$1
               AND coalesce(ended_at + interval '10 minutes', started_at + interval '1 hour')
                 > now())",
            &[&plan],
        )
        .await?
        .get(0))
    })
    .await
}

/// Counts the refusals of a submit step that the worker saw through, each once however often it is
/// read, and says so for a reason that the plan did not have in the last day.
pub async fn refused(db: &Db, fence: &Fence, found: &[Refusal]) -> anyhow::Result<()> {
    note_refused(db, fence, found, 1).await
}

/// Writes these refusals down as so many `tries` each: none for one that only the inventory tells
/// of, which can be of a step that failed or ran out of time.
async fn note_refused(db: &Db, fence: &Fence, found: &[Refusal], tries: i32) -> anyhow::Result<()> {
    if found.is_empty() {
        return Ok(());
    }
    let of = |part: fn(&Refusal) -> &String| found.iter().map(part).collect::<Vec<_>>();
    let (jobs, ats, reasons) = (of(|r| &r.job), of(|r| &r.at), of(|r| &r.reason));
    let stamps = of(|r| &r.stamp);
    let new = db
        .transaction(async |t| {
            fenced(t, fence).await?;
            let new = t
                .query(
                    "SELECT s.reason, count(*)
                     FROM unnest($2::text[], $3::text[], $4::text[]) AS s(job, at, reason)
                     WHERE NOT EXISTS (
                       SELECT FROM usnm_controller.refill_refusals r WHERE r.plan=$1
                       AND (r.job = s.job AND r.refused_at = s.at
                         OR r.reason = s.reason AND r.last_at > now() - interval '1 day'))
                     GROUP BY s.reason",
                    &[&fence.plan, &jobs, &ats, &reasons],
                )
                .await?;
            // The first wait is 15 minutes, and each one after a counted try four times the last, up
            // to a day. A page that was reserved again under the same id starts afresh, however its last
            // reservation ended.
            t.execute(
                "INSERT INTO usnm_controller.refill_refusals AS r
                   (plan, job, refused_at, reason, stamp, tries, next_try)
                 SELECT DISTINCT ON (s.job) $1, s.job, s.at, s.reason, s.stamp, $6::int,
                   now() + interval '15 minutes'
                 FROM unnest($2::text[], $3::text[], $4::text[], $5::text[])
                   AS s(job, at, reason, stamp)
                 ON CONFLICT (plan, job) DO UPDATE SET reason=EXCLUDED.reason,
                   refused_at=EXCLUDED.refused_at, stamp=EXCLUDED.stamp, last_at=now(),
                   tries=CASE WHEN r.stamp <> EXCLUDED.stamp THEN $6 ELSE r.tries + $6 END,
                   ended=CASE WHEN r.stamp = EXCLUDED.stamp THEN r.ended END,
                   next_try=now() + CASE WHEN r.stamp <> EXCLUDED.stamp THEN interval '15 minutes'
                     ELSE least(interval '15 minutes' * power(4, least(greatest(r.tries + $6 - 1, 0), 4)),
                       interval '1 day') END
                 WHERE r.refused_at <> EXCLUDED.refused_at",
                &[&fence.plan, &jobs, &ats, &reasons, &stamps, &tries],
            )
            .await?;
            Ok(new)
        })
        .await?;
    for row in new {
        let (reason, count): (String, i64) = (row.get(0), row.get(1));
        tracing::warn!(
            event = "boinc_refill_refused",
            plan = fence.plan,
            reason,
            count,
            "the BOINC host's checks refuse jobs, and trying again won't change that"
        );
    }
    Ok(())
}

/// Takes in the refusals that the inventory has, which count as no try: a submit step that failed or
/// ran out of time leaves them too. A job that the host no longer reports as refused starts afresh, and one of another reservation under the same id is another job. Returns the jobs
/// that the worker may not simply submit: a job that was given up and is not reported now is
/// history, and its id may be of a new reservation.
pub async fn refusals(
    db: &Db,
    fence: &Fence,
    lasting: &Lasting,
) -> anyhow::Result<BTreeMap<String, Tried>> {
    note_refused(db, fence, &lasting.found, 0).await?;
    let parts = |all: &[(String, String)]| all.iter().cloned().unzip::<_, _, Vec<_>, Vec<_>>();
    let (settled, settled_stamps) = parts(&lasting.settled);
    let (reported, stamps) = parts(&lasting.reported);
    db.transaction(async |t| {
        fenced(t, fence).await?;
        t.execute(
            "UPDATE usnm_controller.refill_refusals SET ended='given_up'
             WHERE plan=$1 AND ended IS DISTINCT FROM 'given_up'
             AND (job, stamp) IN (SELECT * FROM unnest($2::text[], $3::text[]))",
            &[&fence.plan, &settled, &settled_stamps],
        )
        .await?;
        t.execute(
            "DELETE FROM usnm_controller.refill_refusals WHERE plan=$1
             AND (job, stamp) NOT IN (SELECT * FROM unnest($2::text[], $3::text[]))
             AND (ended IS DISTINCT FROM 'given_up' OR last_at < now() - interval '90 days')",
            &[&fence.plan, &reported, &stamps],
        )
        .await?;
        Ok(t.query(
            "SELECT job, tries, ended IS NULL AND next_try <= now()
             FROM usnm_controller.refill_refusals WHERE plan=$1
             AND (job, stamp) IN (SELECT * FROM unnest($2::text[], $3::text[]))",
            &[&fence.plan, &reported, &stamps],
        )
        .await?
        .iter()
        .map(|row| {
            let (tries, due) = (row.get(1), row.get(2));
            (row.get(0), Tried { tries, due })
        })
        .collect())
    })
    .await
}

/// The worker submits these refused jobs no more.
pub async fn end_refusals(
    db: &Db,
    fence: &Fence,
    jobs: &[String],
    ended: &str,
) -> anyhow::Result<()> {
    db.transaction(async |t| {
        fenced(t, fence).await?;
        t.execute(
            "UPDATE usnm_controller.refill_refusals SET ended=$3
             WHERE plan=$1 AND job = ANY($2) AND ended IS NULL",
            &[&fence.plan, &jobs, &ended],
        )
        .await?;
        Ok(())
    })
    .await
}

/// The host can't give these jobs up yet: they wait, and it counts as no try.
pub async fn put_off(db: &Db, fence: &Fence, jobs: &[String]) -> anyhow::Result<()> {
    db.transaction(async |t| {
        fenced(t, fence).await?;
        t.execute(
            "UPDATE usnm_controller.refill_refusals SET next_try=now() + interval '1 hour'
             WHERE plan=$1 AND job = ANY($2)",
            &[&fence.plan, &jobs],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Removes the records of holds that ended over 90 days ago, as long as the report looks back.
pub async fn prune(db: &Db) -> anyhow::Result<u64> {
    db.transaction(async |t| {
        Ok(t.execute(
            "DELETE FROM usnm_controller.refill_holds h
             WHERE started_at < now() - interval '90 days' AND NOT EXISTS (
               SELECT FROM usnm_controller.refill_slices s
               WHERE s.hold = h.id AND s.reconciled_at IS NULL)",
            &[],
        )
        .await?)
    })
    .await
}
