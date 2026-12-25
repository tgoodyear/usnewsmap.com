//! Opening and closing the ledger (`docs/boinc/server/controller-workers-design.md`, "Running
//! stage 3"). After the database was restored, its reservations and page owners may be older than
//! the work they describe. So [`close`] stops every worker and raises every generation, the
//! operator lets the steps in flight end and gathers what is true now, and [`open`] replaces the
//! rows with it.

use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;

use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};

use crate::db::Db;
use crate::ledger::{charge, Amounts, Mode, Resource, CLUSTER};

/// The table takes 18 digits.
const MAX_HOST: i64 = 999_999_999_999_999_999;

/// What is true once every step in flight has ended, from the journals, the bridge's records and
/// the inventory.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
    /// The number `close` printed: rows gathered before it are refused.
    pub restore_no: i64,
    /// Every page with an unsettled job, with the plan that owns it.
    pub pages: Vec<PageOwner>,
    /// Work that is or may be submitted and that the inventory does not count.
    pub charges: Vec<Charge>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PageOwner {
    pub plan: String,
    pub page: String,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Charge {
    pub plan: String,
    #[serde(default)]
    pub workunits: i64,
    #[serde(default)]
    pub journals: i64,
    /// Units by BOINC host id (native plans).
    #[serde(default)]
    pub hosts: BTreeMap<i64, i64>,
    /// What the units are, for whoever settles them.
    pub note: String,
}

impl Charge {
    fn amounts(&self) -> Amounts {
        [
            (Resource::Workunits, self.workunits),
            (Resource::Journals, self.journals),
        ]
        .into_iter()
        .chain(self.hosts.iter().map(|(id, n)| (Resource::Host(*id), *n)))
        .filter(|(_, units)| *units != 0)
        .collect()
    }
}

impl Input {
    pub fn parse(text: &str) -> anyhow::Result<Self> {
        let input: Self = serde_json::from_str(text)?;
        // As the tables check them, so that a dry run finds what --apply would refuse.
        let plans = input.pages.iter().map(|p| &p.plan);
        for plan in plans.chain(input.charges.iter().map(|c| &c.plan)) {
            ensure!(
                (1..=80).contains(&plan.len())
                    && plan
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'),
                "{plan:?} is not a plan's name"
            );
        }
        for PageOwner { plan, page } in &input.pages {
            ensure!(
                (1..=300).contains(&page.chars().count()) && !page.contains('\0'),
                "{page:?} of plan {plan} is not a page: it needs 1 to 300 characters"
            );
        }
        let mut owners = BTreeMap::new();
        for PageOwner { plan, page } in &input.pages {
            let before = owners.insert(page, plan);
            ensure!(
                before.is_none(),
                "page {page} is listed twice (plans {} and {plan})",
                before.unwrap_or(plan)
            );
        }
        for charge in &input.charges {
            let amounts = charge.amounts();
            ensure!(
                !amounts.is_empty() && amounts.values().all(|n| *n > 0),
                "the charge {:?} of plan {} has no units, or fewer than none",
                charge.note,
                charge.plan
            );
            ensure!(
                !charge.note.contains('\0'),
                "the note {:?} of plan {} has a NUL character",
                charge.note,
                charge.plan
            );
            for id in charge.hosts.keys() {
                ensure!(
                    (0..=MAX_HOST).contains(id),
                    "the charge {:?} of plan {} names host {id}, which is no BOINC host id",
                    charge.note,
                    charge.plan
                );
            }
        }
        Ok(input)
    }
}

/// What the ledger holds, for a dry run and after a change.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct State {
    pub mode: String,
    /// The database is the one the ledger was last closed or opened in. If not, it is a copy, and
    /// counts as closed until it is closed anew.
    pub same_database: bool,
    pub restore_no: i64,
    pub leases_held: i64,
    pub workers: i64,
    pub open_charges: i64,
    pub pages: i64,
}

async fn read(t: &tokio_postgres::Transaction<'_>) -> anyhow::Result<State> {
    let row = t
        .query_one(
            &format!(
                "SELECT mode, coalesce(cluster = {CLUSTER}, false), restore_no,
                   (SELECT count(*) FROM usnm_controller.plan_leases WHERE holder IS NOT NULL),
                   (SELECT count(*) FROM usnm_controller.lease_workers
                    WHERE expires_at > clock_timestamp()),
                   (SELECT count(*) FROM usnm_controller.room_charges WHERE state = 'open'),
                   (SELECT count(*) FROM usnm_controller.page_owners)
                 FROM usnm_controller.ledger"
            ),
            &[],
        )
        .await?;
    Ok(State {
        mode: row.get(0),
        same_database: row.get(1),
        restore_no: row.get(2),
        leases_held: row.get(3),
        workers: row.get(4),
        open_charges: row.get(5),
        pages: row.get(6),
    })
}

pub async fn state(db: &Db) -> anyhow::Result<State> {
    db.transaction(async |t| read(t).await).await
}

/// Closes the ledger: no worker can join or write, and every generation given out so far is old,
/// those that a restored database no longer knows too. The reservations and owners stay to be
/// looked at until [`open`].
pub async fn close(db: &Db) -> anyhow::Result<State> {
    db.transaction(async |t| {
        // Waits for every open transaction of a worker or holder. The number is the clock's
        // microseconds, and a generation goes on from it one lease at a time: neither can meet a
        // number that the lost part of a restored database gave out.
        let restore_no: i64 = t
            .query_one(
                &format!(
                    "UPDATE usnm_controller.ledger
                     SET mode='closed', cluster={CLUSTER}, updated_at=now(),
                       restore_no = greatest(restore_no + 1,
                         (extract(epoch FROM clock_timestamp()) * 1000000)::bigint)
                     RETURNING restore_no"
                ),
                &[],
            )
            .await?
            .get(0);
        t.execute(
            "UPDATE usnm_controller.plan_leases SET holder=NULL, expires_at=NULL,
               generation = greatest(generation + 1, $1)",
            &[&restore_no],
        )
        .await?;
        t.execute("DELETE FROM usnm_controller.lease_workers", &[])
            .await?;
        read(t).await
    })
    .await
}

/// Opens a closed ledger. Live needs the input. In shadow nothing is held, so there is none.
pub async fn open(db: &Db, mode: Mode, input: Option<&Input>) -> anyhow::Result<State> {
    ensure!(
        input.is_some() == (mode == Mode::Live),
        "the live mode, and only that, is opened from an input file"
    );
    db.transaction(async |t| {
        t.query_one("SELECT FROM usnm_controller.ledger FOR UPDATE", &[])
            .await?;
        openable(&read(t).await?, input)?;
        let event_no: i64 = t
            .query_one(
                "UPDATE usnm_controller.room_lock SET event_no = event_no + 1 RETURNING event_no",
                &[],
            )
            .await?
            .get(0);
        // The charges go with their reservations.
        t.batch_execute(
            "DELETE FROM usnm_controller.reservations; DELETE FROM usnm_controller.page_owners",
        )
        .await?;
        if let Some(input) = input {
            let pages: Vec<&str> = input.pages.iter().map(|p| p.page.as_str()).collect();
            let plans: Vec<&str> = input.pages.iter().map(|p| p.plan.as_str()).collect();
            t.execute(
                "INSERT INTO usnm_controller.page_owners(page, plan, generation)
                 SELECT page, plan, 0 FROM unnest($1::text[], $2::text[]) AS p(page, plan)",
                &[&pages, &plans],
            )
            .await
            .context("the input's pages")?;
            for entry in &input.charges {
                let id: i64 = t
                    .query_one(
                        "INSERT INTO usnm_controller.reservations
                           (plan, generation, worker, note, event_no)
                         VALUES ($1, 0, 'restore', $2, $3) RETURNING id",
                        &[&entry.plan, &entry.note, &event_no],
                    )
                    .await
                    .context("the input's charges")?
                    .get(0);
                charge(t, id, &entry.amounts(), "open").await?;
            }
        }
        t.execute(
            &format!(
                "UPDATE usnm_controller.ledger SET mode=$1, cluster={CLUSTER}, updated_at=now()"
            ),
            &[&if mode == Mode::Live { "live" } else { "shadow" }],
        )
        .await?;
        read(t).await
    })
    .await
}

/// Whether [`open`] would go on, for its dry run too.
pub fn openable(state: &State, input: Option<&Input>) -> anyhow::Result<()> {
    let State {
        mode, restore_no, ..
    } = state;
    let restore_no = *restore_no;
    ensure!(
        mode == "closed" && restore_no > 0,
        "the ledger was not closed with --begin first (mode {mode}, restore number {restore_no})"
    );
    ensure!(
        state.same_database,
        "the ledger was closed in another copy of this database: run --begin here first"
    );
    if let Some(input) = input {
        ensure!(
            input.restore_no == restore_no,
            "the input is for restore number {}, and this is {restore_no}: gather it again",
            input.restore_no
        );
    }
    Ok(())
}

/// How far the ledger had come when a holder last looked, kept in a file outside the database.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
struct Seen {
    restore_no: i64,
    event_no: i64,
}

/// Closes the ledger when it is behind what `file` says it once was: then the database's disk was
/// put back, which nothing inside the database shows. Otherwise moves the file on. True when it
/// closed the ledger.
pub async fn close_if_behind(db: &Db, file: &Path) -> anyhow::Result<bool> {
    let name = || format!("the holder's file {}", file.display());
    let seen: Option<Seen> = match std::fs::read_to_string(file) {
        Ok(text) => Some(serde_json::from_str(&text).with_context(name)?),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => return Err(error).with_context(name),
    };
    let row = db
        .transaction(async |t| {
            Ok(t.query_one(
                "SELECT restore_no, event_no FROM usnm_controller.ledger, usnm_controller.room_lock",
                &[],
            )
            .await?)
        })
        .await?;
    let now = Seen {
        restore_no: row.get(0),
        event_no: row.get(1),
    };
    if seen.is_some_and(|seen| now < seen) {
        close(db).await?;
        return Ok(true);
    }
    if seen != Some(now) {
        let new = file.with_extension("new");
        let write = || {
            let mut out = std::fs::File::create(&new)?;
            out.write_all(&serde_json::to_vec(&now)?)?;
            out.sync_all()?;
            std::fs::rename(&new, file)?;
            // The new name has to survive a power cut too.
            let dir = file.parent().filter(|dir| !dir.as_os_str().is_empty());
            std::fs::File::open(dir.unwrap_or(Path::new(".")))?.sync_all()
        };
        write().with_context(name)?;
    }
    Ok(false)
}
