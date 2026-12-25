//! The reservation ledger and the plan lease that fences it
//! (`docs/boinc/server/controller-workers-design.md`, section 5): how much room under the caps
//! each plan has taken that the inventory does not count yet, and which plan owns a page. Tables:
//! `scripts/onprem/queue/controller.sql`.
//!
//! In a transaction, call [`fenced`] or [`open_room`] before anything else: every writer locks the
//! ledger's state, then its plan, then the room, then other rows, so no two wait for each other.
//!
//! A worker's order of work:
//! 1. [`join`] the plan's lease. `None`: do nothing. [`Mode::Shadow`]: claim and submit nothing.
//! 2. Take the tick's admission lock ([`crate::admission`]) and keep it until the submit has ended.
//! 3. Take a [`ticket`], and only then read the inventory and the journals.
//! 4. [`open_room`], [`Room::reserve`] and, for the pages, [`take_pages`], in one transaction.
//! 5. Export and submit.
//! 6. Give back what was not used ([`unused`]). Later, take a new ticket, read the inventory, and
//!    settle the units it counts ([`counted`]). [`open_charges`] lists what is left to settle,
//!    from a worker that died too.

use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};

use anyhow::{bail, ensure, Context};
use tokio_postgres::Transaction;

use crate::db::Db;

/// How old a [`Ticket`] may be.
const TICKET_AGE: Duration = Duration::from_secs(3600);
/// How long a reservation with nothing open is kept as a record. It must be longer than
/// [`TICKET_AGE`]: an older ticket needs the charges settled since.
const KEEP: &str = "14 days";

/// What tells this ledger from a restored copy of itself, as SQL: the cluster's number, its
/// timeline, and the table's own number, which a dump loaded again changes.
pub(crate) const CLUSTER: &str = "(SELECT system_identifier FROM pg_control_system())::text
    || '/' || left(pg_walfile_name(pg_current_wal_lsn()), 8)
    || '/' || 'usnm_controller.ledger'::regclass::oid::text";

/// Something with a cap that plans share.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Resource {
    /// Workunits under the global caps.
    Workunits,
    /// Hand-off journals under the journal cap.
    Journals,
    /// One computer's slots, by its BOINC host id (native plans).
    Host(i64),
}

impl Resource {
    pub(crate) fn name(self) -> String {
        match self {
            Self::Workunits => "workunits".into(),
            Self::Journals => "journals".into(),
            Self::Host(id) => format!("host:{id}"),
        }
    }

    fn parse(name: &str) -> anyhow::Result<Self> {
        Ok(match name {
            "workunits" => Self::Workunits,
            "journals" => Self::Journals,
            _ => Self::Host(
                name.strip_prefix("host:")
                    .and_then(|id| id.parse().ok())
                    .with_context(|| format!("unknown resource {name}"))?,
            ),
        })
    }
}

/// Units of each resource.
pub type Amounts = BTreeMap<Resource, i64>;

/// What the ledger is used for. While it is closed no worker can join, so none sees that.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    /// Reservations are only recorded: the worker claims, exports and submits nothing.
    Shadow,
    Live,
}

/// A worker's proof that it works under the plan's lease. Every write names it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Fence {
    pub plan: String,
    pub generation: i64,
    pub worker: String,
    pub mode: Mode,
}

/// The error of a write under an old generation, or while the ledger is closed: stop, and join
/// again. Find it with `error.downcast_ref::<Stale>()`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Stale {
    pub plan: String,
    pub generation: i64,
}

impl std::fmt::Display for Stale {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "generation {} of plan {} is no longer current",
            self.generation, self.plan
        )
    }
}

impl std::error::Error for Stale {}

/// The ledger's place in its own order of events, taken before an inventory is read. It is refused
/// after an hour.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ticket {
    restore_no: i64,
    event_no: i64,
    taken: Instant,
}

/// Room as one inventory shows it: the cap less what it counts, with no reservation taken off.
/// Negative when a cap is passed.
#[derive(Clone, Debug)]
pub struct Inventory {
    pub ticket: Ticket,
    pub room: Amounts,
    /// Workunits left up to this plan's own high mark, if it has one.
    pub plan_workunits: Option<i64>,
}

/// The room lock, held until the transaction ends.
#[derive(Debug)]
pub struct Room {
    fence: Fence,
    left: Amounts,
}

/// Units of a reservation that no inventory has counted yet.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct OpenCharge {
    pub reservation: i64,
    /// The generation that reserved it. If it is older than the caller's, let that generation's
    /// steps end before the charge is settled or given back.
    pub generation: i64,
    pub note: String,
    pub resource: Resource,
    pub units: i64,
}

/// Locks the ledger's state against a restore for the rest of the transaction, and reads it:
/// `None` while it is closed, or in a restored copy of the database.
pub(crate) async fn gate(t: &Transaction<'_>) -> anyhow::Result<Option<(Mode, i64)>> {
    let row = t
        .query_one(
            &format!(
                "SELECT mode, coalesce(cluster = {CLUSTER}, false), restore_no
                 FROM usnm_controller.ledger FOR SHARE"
            ),
            &[],
        )
        .await?;
    let mode = match row.get::<_, &str>(0) {
        "shadow" => Mode::Shadow,
        "live" => Mode::Live,
        _ => return Ok(None),
    };
    Ok(row.get::<_, bool>(1).then(|| (mode, row.get(2))))
}

/// Works under the plan's lease for `ttl`: the lease is not released before then or [`leave`].
/// `None` when the ledger is closed or nobody holds the plan's lease. No two workers of a plan
/// may use one name at a time.
pub async fn join(
    db: &Db,
    plan: &str,
    worker: &str,
    ttl: Duration,
) -> anyhow::Result<Option<Fence>> {
    let secs = ttl.as_secs_f64();
    db.transaction(async |t| {
        let Some((mode, _)) = gate(t).await? else {
            return Ok(None);
        };
        let Some(row) = t
            .query_opt(
                "SELECT generation, expires_at > clock_timestamp()
                 FROM usnm_controller.plan_leases
                 WHERE plan=$1 AND holder IS NOT NULL FOR SHARE",
                &[&plan],
            )
            .await?
        else {
            return Ok(None);
        };
        if !row.get::<_, bool>(1) {
            return Ok(None);
        }
        let generation: i64 = row.get(0);
        present(t, plan, worker, generation, secs).await?;
        Ok(Some(Fence {
            plan: plan.to_owned(),
            generation,
            worker: worker.to_owned(),
            mode,
        }))
    })
    .await
}

async fn present(
    t: &Transaction<'_>,
    plan: &str,
    worker: &str,
    generation: i64,
    secs: f64,
) -> anyhow::Result<()> {
    t.execute(
        "INSERT INTO usnm_controller.lease_workers(plan, worker, generation, expires_at)
         VALUES ($1, $2, $3, clock_timestamp() + $4::float8 * interval '1 second')
         ON CONFLICT (plan, worker) DO UPDATE
         SET generation=EXCLUDED.generation, expires_at=EXCLUDED.expires_at",
        &[&plan, &worker, &generation, &secs],
    )
    .await?;
    Ok(())
}

/// Stays for `ttl` from now. False when the generation is no longer current.
pub async fn stay(db: &Db, fence: &Fence, ttl: Duration) -> anyhow::Result<bool> {
    let secs = ttl.as_secs_f64();
    let stayed = db
        .transaction(async |t| {
            fenced(t, fence).await?;
            present(t, &fence.plan, &fence.worker, fence.generation, secs).await
        })
        .await;
    match stayed {
        Ok(()) => Ok(true),
        Err(error) if error.is::<Stale>() => Ok(false),
        Err(error) => Err(error),
    }
}

/// Ends the work under the lease. Charges and pages stay.
pub async fn leave(db: &Db, fence: &Fence) -> anyhow::Result<()> {
    db.transaction(async |t| {
        t.execute(
            "DELETE FROM usnm_controller.lease_workers
             WHERE plan=$1 AND worker=$2 AND generation=$3",
            &[&fence.plan, &fence.worker, &fence.generation],
        )
        .await?;
        Ok(())
    })
    .await
}

/// Locks the plan's generation for the rest of the transaction, or fails with [`Stale`]. A lease
/// that ran out and that nobody took over is still current.
pub async fn fenced(t: &Transaction<'_>, fence: &Fence) -> anyhow::Result<()> {
    current(t, fence).await.map(|_| ())
}

/// [`fenced`], and the ledger's restore number.
async fn current(t: &Transaction<'_>, fence: &Fence) -> anyhow::Result<i64> {
    let stale = || Stale {
        plan: fence.plan.clone(),
        generation: fence.generation,
    };
    let Some((mode, restore_no)) = gate(t).await? else {
        bail!(stale());
    };
    let row = t
        .query_opt(
            "SELECT generation FROM usnm_controller.plan_leases
             WHERE plan=$1 AND holder IS NOT NULL FOR SHARE",
            &[&fence.plan],
        )
        .await?;
    ensure!(
        mode == fence.mode && row.is_some_and(|r| r.get::<_, i64>(0) == fence.generation),
        stale()
    );
    Ok(restore_no)
}

/// Taken before an inventory is read.
pub async fn ticket(db: &Db) -> anyhow::Result<Ticket> {
    let taken = Instant::now();
    db.transaction(async |t| {
        let row = t
            .query_one(
                "SELECT restore_no, event_no FROM usnm_controller.ledger, usnm_controller.room_lock",
                &[],
            )
            .await?;
        Ok(Ticket {
            restore_no: row.get(0),
            event_no: row.get(1),
            taken,
        })
    })
    .await
}

/// Locks the room for every plan, and refuses a ticket from before a restore or too long ago.
async fn room_lock(t: &Transaction<'_>, restore_no: i64, ticket: &Ticket) -> anyhow::Result<()> {
    let row = t
        .query_one(
            "SELECT event_no FROM usnm_controller.room_lock FOR UPDATE",
            &[],
        )
        .await?;
    ensure!(
        ticket.restore_no == restore_no
            && ticket.event_no <= row.get(0)
            && ticket.taken.elapsed() < TICKET_AGE,
        "the ledger's ticket is too old: take a new one and read the inventory again"
    );
    Ok(())
}

/// The next place in the order of events; locks the room. Whatever a restored copy of the database
/// must not lose unnoticed takes one: a reservation, a settlement, a page's new owner, and a new
/// generation (see [`crate::restore::close_if_behind`]).
pub(crate) async fn event(t: &Transaction<'_>) -> anyhow::Result<i64> {
    Ok(t.query_one(
        "UPDATE usnm_controller.room_lock SET event_no = event_no + 1 RETURNING event_no",
        &[],
    )
    .await?
    .get(0))
}

/// Locks the room for every plan and takes the charges off the inventory's room. Calls [`fenced`].
pub async fn open_room(
    t: &Transaction<'_>,
    fence: &Fence,
    inventory: &Inventory,
) -> anyhow::Result<Room> {
    let restore_no = current(t, fence).await?;
    room_lock(t, restore_no, &inventory.ticket).await?;
    // A charge that was settled after the ticket was taken may be work this inventory does not
    // show: it still counts here.
    let rows = t
        .query(
            "SELECT c.resource, sum(c.units)::bigint,
                    coalesce(sum(c.units) FILTER (WHERE r.plan = $2), 0)::bigint
             FROM usnm_controller.room_charges c
             JOIN usnm_controller.reservations r ON r.id = c.reservation
             WHERE c.state = 'open' OR (c.state = 'counted' AND c.event_no > $1)
             GROUP BY c.resource",
            &[&inventory.ticket.event_no, &fence.plan],
        )
        .await?;
    let mut left = inventory.room.clone();
    let mut own_workunits = 0;
    for row in &rows {
        let resource = Resource::parse(row.get(0))?;
        if let Some(room) = left.get_mut(&resource) {
            *room = room.saturating_sub(row.get(1));
        }
        if resource == Resource::Workunits {
            own_workunits = row.get(2);
        }
    }
    if let (Some(own), Some(room)) = (inventory.plan_workunits, left.get_mut(&Resource::Workunits))
    {
        *room = (*room).min(own.saturating_sub(own_workunits));
    }
    Ok(Room {
        fence: fence.clone(),
        left,
    })
}

impl Room {
    /// Units left for this plan: 0 for a resource the inventory did not give.
    pub fn left(&self, resource: Resource) -> i64 {
        self.left.get(&resource).copied().unwrap_or(0).max(0)
    }

    /// Reserves all of `want`, or nothing: `None` when it does not fit. The note is for people.
    /// `t` is the transaction that opened the room.
    pub async fn reserve(
        &mut self,
        t: &Transaction<'_>,
        want: &Amounts,
        note: &str,
    ) -> anyhow::Result<Option<i64>> {
        ensure!(
            !want.is_empty() && want.values().all(|units| *units > 0),
            "a reservation is one or more units of each resource it names"
        );
        let fits = want.iter().all(|(r, units)| *units <= self.left(*r));
        let state = match (self.fence.mode, fits) {
            (Mode::Live, true) => "open",
            (Mode::Live, false) => return Ok(None),
            (Mode::Shadow, true) => "shadow",
            (Mode::Shadow, false) => "refused",
        };
        let at = event(t).await?;
        let id: i64 = t
            .query_one(
                "INSERT INTO usnm_controller.reservations(plan, generation, worker, note, event_no)
                 VALUES ($1, $2, $3, $4, $5) RETURNING id",
                &[
                    &self.fence.plan,
                    &self.fence.generation,
                    &self.fence.worker,
                    &note,
                    &at,
                ],
            )
            .await?
            .get(0);
        charge(t, id, want, state).await?;
        if !fits {
            return Ok(None);
        }
        for (resource, units) in want {
            if let Some(room) = self.left.get_mut(resource) {
                *room -= units;
            }
        }
        Ok(Some(id))
    }
}

pub(crate) async fn charge(
    t: &Transaction<'_>,
    reservation: i64,
    units: &Amounts,
    state: &str,
) -> anyhow::Result<()> {
    for (resource, units) in units {
        t.execute(
            "INSERT INTO usnm_controller.room_charges(reservation, resource, units, state, ended_at)
             VALUES ($1, $2, $3, $4, CASE WHEN $4 = 'open' THEN NULL ELSE now() END)",
            &[&reservation, &resource.name(), units, &state],
        )
        .await?;
    }
    Ok(())
}

/// The plan's charges that are still open, oldest first.
pub async fn open_charges(db: &Db, plan: &str) -> anyhow::Result<Vec<OpenCharge>> {
    let rows = db
        .transaction(async |t| {
            Ok(t.query(
                "SELECT r.id, r.generation, r.note, c.resource, c.units
                 FROM usnm_controller.room_charges c
                 JOIN usnm_controller.reservations r ON r.id = c.reservation
                 WHERE c.state = 'open' AND r.plan = $1 ORDER BY r.id, c.resource",
                &[&plan],
            )
            .await?)
        })
        .await?;
    rows.iter()
        .map(|row| {
            Ok(OpenCharge {
                reservation: row.get(0),
                generation: row.get(1),
                note: row.get(2),
                resource: Resource::parse(row.get(3))?,
                units: row.get(4),
            })
        })
        .collect()
}

/// Ends the charge for units that the inventory read after `ticket` counts. An error if more are
/// named than are open.
pub async fn counted(
    t: &Transaction<'_>,
    fence: &Fence,
    reservation: i64,
    ticket: Ticket,
    units: &Amounts,
) -> anyhow::Result<()> {
    let restore_no = current(t, fence).await?;
    if fence.mode == Mode::Shadow {
        return Ok(());
    }
    room_lock(t, restore_no, &ticket).await?;
    end(t, fence, reservation, Some(ticket), units).await
}

/// Gives back units that were not used and no longer can be: no step that could use them is
/// running, and no submission of them is uncertain.
pub async fn unused(
    t: &Transaction<'_>,
    fence: &Fence,
    reservation: i64,
    units: &Amounts,
) -> anyhow::Result<()> {
    fenced(t, fence).await?;
    if fence.mode == Mode::Shadow {
        return Ok(());
    }
    t.execute("SELECT FROM usnm_controller.room_lock FOR UPDATE", &[])
        .await?;
    end(t, fence, reservation, None, units).await
}

/// Ends open units: counted with a ticket, unused without. The caller holds the room lock.
async fn end(
    t: &Transaction<'_>,
    fence: &Fence,
    reservation: i64,
    ticket: Option<Ticket>,
    units: &Amounts,
) -> anyhow::Result<()> {
    let made = t
        .query_opt(
            "SELECT event_no FROM usnm_controller.reservations WHERE id=$1 AND plan=$2",
            &[&reservation, &fence.plan],
        )
        .await?
        .with_context(|| format!("plan {} has no reservation {reservation}", fence.plan))?;
    if let Some(ticket) = ticket {
        ensure!(
            ticket.event_no >= made.get(0),
            "the inventory may be from before reservation {reservation}: it cannot settle it"
        );
    }
    let (state, at) = match ticket {
        Some(_) => ("counted", Some(event(t).await?)),
        None => ("unused", None),
    };
    for (resource, units) in units.iter().filter(|(_, units)| **units != 0) {
        let name = resource.name();
        let open = t
            .query_opt(
                "SELECT id, units FROM usnm_controller.room_charges
                 WHERE reservation=$1 AND resource=$2 AND state='open'",
                &[&reservation, &name],
            )
            .await?;
        let (id, had): (i64, i64) = open.map_or((0, 0), |row| (row.get(0), row.get(1)));
        ensure!(
            (1..=had).contains(units),
            "reservation {reservation} has {had} units of {name} open, not {units}"
        );
        if *units == had {
            t.execute(
                "UPDATE usnm_controller.room_charges SET state=$2, event_no=$3, ended_at=now()
                 WHERE id=$1",
                &[&id, &state, &at],
            )
            .await?;
            continue;
        }
        t.execute(
            "UPDATE usnm_controller.room_charges SET units=units-$2 WHERE id=$1",
            &[&id, units],
        )
        .await?;
        t.execute(
            "INSERT INTO usnm_controller.room_charges
               (reservation, resource, units, state, event_no, ended_at)
             VALUES ($1, $2, $3, $4, $5, now())",
            &[&reservation, &name, units, &state, &at],
        )
        .await?;
    }
    Ok(())
}

/// Makes the plan the owner of each page, and returns the pages another plan owns: leave those
/// alone. A page the plan already owns stays its own. In shadow nothing is recorded, and none is
/// owned.
pub async fn take_pages(
    t: &Transaction<'_>,
    fence: &Fence,
    pages: &[String],
) -> anyhow::Result<Vec<String>> {
    fenced(t, fence).await?;
    if fence.mode == Mode::Shadow {
        return Ok(Vec::new());
    }
    event(t).await?;
    let mut others: BTreeSet<&str> = pages.iter().map(String::as_str).collect();
    // In one order, so two plans that take the same pages cannot wait for each other. The update
    // locks a row that is there already, whoever owns it, so no page is given up in between.
    let sorted: Vec<&str> = others.iter().copied().collect();
    let mine = t
        .query(
            "INSERT INTO usnm_controller.page_owners AS o (page, plan, generation)
             SELECT page, $2, $3 FROM unnest($1::text[]) WITH ORDINALITY AS p(page, n) ORDER BY n
             ON CONFLICT (page) DO UPDATE SET generation = EXCLUDED.generation
             WHERE o.plan = EXCLUDED.plan
             RETURNING page",
            &[&sorted, &fence.plan, &fence.generation],
        )
        .await?;
    for row in &mine {
        others.remove(row.get::<_, &str>(0));
    }
    Ok(others.into_iter().map(str::to_owned).collect())
}

/// Gives up pages of the plan whose jobs are settled, or which were never exported. Returns how
/// many it owned.
pub async fn give_pages(
    t: &Transaction<'_>,
    fence: &Fence,
    pages: &[String],
) -> anyhow::Result<u64> {
    fenced(t, fence).await?;
    // In the order of `take_pages`: the room, then the pages by their bytes.
    t.execute("SELECT FROM usnm_controller.room_lock FOR UPDATE", &[])
        .await?;
    Ok(t.execute(
        "DELETE FROM usnm_controller.page_owners WHERE page IN (
           SELECT page FROM usnm_controller.page_owners
           WHERE page = ANY($1) AND plan = $2 ORDER BY page COLLATE \"C\" FOR UPDATE)",
        &[&pages, &fence.plan],
    )
    .await?)
}

/// Removes reservations that have had nothing open for two weeks.
pub async fn prune(db: &Db) -> anyhow::Result<u64> {
    db.transaction(async |t| {
        t.execute("SELECT FROM usnm_controller.room_lock FOR UPDATE", &[])
            .await?;
        Ok(t.execute(
            &format!(
                "DELETE FROM usnm_controller.reservations r
                 WHERE created_at < now() - interval '{KEEP}' AND NOT EXISTS (
                   SELECT FROM usnm_controller.room_charges c WHERE c.reservation = r.id
                   AND (c.state = 'open' OR c.ended_at > now() - interval '{KEEP}'))"
            ),
            &[],
        )
        .await?)
    })
    .await
}
