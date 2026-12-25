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

use std::collections::BTreeMap;
use std::time::Duration;

use tokio_postgres::Transaction;

use crate::db::Db;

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

/// The ledger's place in its own order of events, taken before an inventory is read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ticket {
    restore_no: i64,
    settle_no: i64,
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

/// Works under the plan's lease for `ttl`: the lease is not released before then or [`leave`].
/// `None` when the ledger is closed or nobody holds the plan's lease.
pub async fn join(
    _db: &Db,
    _plan: &str,
    _worker: &str,
    _ttl: Duration,
) -> anyhow::Result<Option<Fence>> {
    todo!()
}

/// Stays for `ttl` from now. False when the generation is no longer current.
pub async fn stay(_db: &Db, _fence: &Fence, _ttl: Duration) -> anyhow::Result<bool> {
    todo!()
}

/// Ends the work under the lease. Charges and pages stay.
pub async fn leave(_db: &Db, _fence: &Fence) -> anyhow::Result<()> {
    todo!()
}

/// Locks the plan's generation for the rest of the transaction, or fails with [`Stale`].
pub async fn fenced(_t: &Transaction<'_>, _fence: &Fence) -> anyhow::Result<()> {
    todo!()
}

/// Taken before an inventory is read.
pub async fn ticket(_db: &Db) -> anyhow::Result<Ticket> {
    todo!()
}

/// Locks the room for every plan and takes the charges off the inventory's room. Calls [`fenced`].
pub async fn open_room(
    _t: &Transaction<'_>,
    _fence: &Fence,
    _inventory: &Inventory,
) -> anyhow::Result<Room> {
    todo!()
}

impl Room {
    /// Units left for this plan: 0 for a resource the inventory did not give.
    pub fn left(&self, resource: Resource) -> i64 {
        self.left.get(&resource).copied().unwrap_or(0).max(0)
    }

    /// Reserves all of `want`, or nothing: `None` when it does not fit. The note is for people.
    pub async fn reserve(
        &mut self,
        _t: &Transaction<'_>,
        _want: &Amounts,
        _note: &str,
    ) -> anyhow::Result<Option<i64>> {
        let _ = &self.fence;
        todo!()
    }
}

/// The plan's charges that are still open, oldest first.
pub async fn open_charges(_db: &Db, _plan: &str) -> anyhow::Result<Vec<OpenCharge>> {
    todo!()
}

/// Ends the charge for units that the inventory read after `ticket` counts. An error if more are
/// named than are open.
pub async fn counted(
    _t: &Transaction<'_>,
    _fence: &Fence,
    _reservation: i64,
    _ticket: Ticket,
    _units: &Amounts,
) -> anyhow::Result<()> {
    todo!()
}

/// Gives back units that were not used and no longer can be: no step that could use them is
/// running, and no submission of them is uncertain.
pub async fn unused(
    _t: &Transaction<'_>,
    _fence: &Fence,
    _reservation: i64,
    _units: &Amounts,
) -> anyhow::Result<()> {
    todo!()
}

/// Makes the plan the owner of each page, and returns the pages another plan owns: leave those
/// alone. A page the plan already owns stays its own.
pub async fn take_pages(
    _t: &Transaction<'_>,
    _fence: &Fence,
    _pages: &[String],
) -> anyhow::Result<Vec<String>> {
    todo!()
}

/// Gives up pages of the plan whose jobs are settled, or which were never exported. Returns how
/// many it owned.
pub async fn give_pages(
    _t: &Transaction<'_>,
    _fence: &Fence,
    _pages: &[String],
) -> anyhow::Result<u64> {
    todo!()
}
