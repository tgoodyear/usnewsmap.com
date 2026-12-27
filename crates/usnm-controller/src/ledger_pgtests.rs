//! The ledger, its lease and its restore against a live PostgreSQL, set up as in [`crate::pgtests`].
//! The ledger is one for the whole database, so each test closes it and opens it again.

use std::time::Duration;

use crate::db::Db;
use crate::lease::{acquire, release, renew, Taken};
use crate::ledger::{
    counted, fenced, give_pages, join, leave, open_charges, open_room, prune, stay, take_pages,
    ticket, unused, Amounts, Fence, Inventory, Mode, Resource, Stale, Ticket,
};
use crate::pgtests::{location, ONE_AT_A_TIME};
use crate::restore::{self, Input};
use crate::store::{refusals, Lasting, Refusal};

const TTL: Duration = Duration::from_secs(60);
const WU: Resource = Resource::Workunits;

fn amounts<const N: usize>(units: [(Resource, i64); N]) -> Amounts {
    Amounts::from(units)
}

fn pages(names: &[&str]) -> Vec<String> {
    names.iter().map(|&n| n.to_owned()).collect()
}

/// An empty ledger, open in this mode.
pub(crate) async fn opened(mode: Mode) -> Option<Db> {
    let db = Db::new(&location()?).unwrap();
    let restore_no = restore::close(&db).await.unwrap().restore_no;
    let empty = format!(r#"{{"restore_no":{restore_no},"pages":[],"charges":[]}}"#);
    let input = (mode == Mode::Live).then(|| Input::parse(&empty).unwrap());
    let state = restore::open(&db, mode, input.as_ref()).await.unwrap();
    assert!(state.same_database);
    assert_eq!((state.open_charges, state.pages), (0, 0));
    Some(db)
}

pub(crate) async fn sql(db: &Db, statement: &str) {
    db.transaction(async |t| Ok(t.batch_execute(statement).await?))
        .await
        .unwrap();
}

/// A worker under a lease that this takes for the plan.
async fn worker(db: &Db, plan: &str) -> Fence {
    let taken = acquire(db, plan, "holder", TTL).await.unwrap();
    assert!(matches!(taken, Taken::Held(_)), "{taken:?}");
    join(db, plan, "w", TTL).await.unwrap().unwrap()
}

fn inventory(ticket: Ticket, room: Amounts) -> Inventory {
    Inventory {
        ticket,
        room,
        plan_workunits: None,
    }
}

async fn reserve(
    db: &Db,
    fence: &Fence,
    inventory: &Inventory,
    want: &Amounts,
) -> anyhow::Result<Option<i64>> {
    db.transaction(async |t| {
        let mut room = open_room(t, fence, inventory).await?;
        room.reserve(t, want, "test").await
    })
    .await
}

async fn left(db: &Db, fence: &Fence, inventory: &Inventory, resource: Resource) -> i64 {
    db.transaction(async |t| Ok(open_room(t, fence, inventory).await?.left(resource)))
        .await
        .unwrap()
}

fn stale<T: std::fmt::Debug>(result: anyhow::Result<T>) -> bool {
    result.unwrap_err().is::<Stale>()
}

#[tokio::test]
async fn pg_controller_two_plans_race_for_the_same_room() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let mut plans = Vec::new();
    for n in 0..6 {
        plans.push(worker(&db, &format!("race-{n}")).await);
    }
    // Every plan read the same inventory: 100 workunits, and 60 slots on one computer.
    let room = inventory(
        ticket(&db).await.unwrap(),
        amounts([(WU, 100), (Resource::Host(7), 60)]),
    );
    let want = amounts([(WU, 30), (Resource::Host(7), 15)]);
    let mut racing = tokio::task::JoinSet::new();
    for fence in plans {
        let (room, want) = (room.clone(), want.clone());
        racing.spawn(async move {
            let db = Db::new(&location().unwrap()).unwrap();
            let mut got = 0;
            while reserve(&db, &fence, &room, &want).await.unwrap().is_some() {
                got += 1;
            }
            got
        });
    }
    assert_eq!(racing.join_all().await.iter().sum::<i32>(), 3);

    let last = worker(&db, "race-last").await;
    assert_eq!(left(&db, &last, &room, WU).await, 10);
    assert_eq!(left(&db, &last, &room, Resource::Host(7)).await, 15);
    // All or nothing: the slots are there, the workunits are not.
    let both = amounts([(WU, 11), (Resource::Host(7), 1)]);
    assert_eq!(reserve(&db, &last, &room, &both).await.unwrap(), None);
    // A computer the inventory did not name has no room.
    let other = amounts([(Resource::Host(8), 1)]);
    assert_eq!(reserve(&db, &last, &room, &other).await.unwrap(), None);
    // A plan's own high mark leaves less than the shared cap.
    let own = Inventory {
        plan_workunits: Some(8),
        ..room.clone()
    };
    assert_eq!(left(&db, &last, &own, WU).await, 8);
    reserve(&db, &last, &own, &amounts([(WU, 5)]))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(left(&db, &last, &own, WU).await, 3);
}

#[tokio::test]
async fn pg_controller_a_charge_stays_until_every_inventory_can_count_the_work() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let a = worker(&db, "count-a").await;
    let b = worker(&db, "count-b").await;
    let first = ticket(&db).await.unwrap();
    let cap = |ticket, room| inventory(ticket, amounts([(WU, room), (Resource::Journals, 50)]));
    let id = reserve(
        &db,
        &a,
        &cap(first, 100),
        &amounts([(WU, 40), (Resource::Journals, 40)]),
    )
    .await
    .unwrap()
    .unwrap();
    let settle = |ticket, units| {
        let (db, a) = (&db, &a);
        async move {
            db.transaction(async |t| counted(t, a, id, ticket, &amounts([(WU, units)])).await)
                .await
        }
    };
    // An inventory from before the reservation cannot settle it, and nothing settles too much.
    assert!(settle(first, 1).await.is_err());
    // b reads its inventory before a's submit ends: it shows none of the 40.
    let early = ticket(&db).await.unwrap();
    let later = ticket(&db).await.unwrap();
    assert!(settle(later, 41).await.is_err());
    settle(later, 30).await.unwrap();
    assert_eq!(left(&db, &b, &cap(early, 100), WU).await, 60);
    // An inventory that is read from now on counts the 30, and only 10 are taken off it.
    let now = ticket(&db).await.unwrap();
    assert_eq!(left(&db, &b, &cap(now, 70), WU).await, 60);
    // 5 were never submitted. That holds for every inventory.
    db.transaction(async |t| unused(t, &a, id, &amounts([(WU, 5)])).await)
        .await
        .unwrap();
    assert_eq!(left(&db, &b, &cap(early, 100), WU).await, 65);
    let open = open_charges(&db, "count-a").await.unwrap();
    assert_eq!(
        open.iter()
            .map(|c| (c.reservation, c.resource, c.units))
            .collect::<Vec<_>>(),
        [(id, Resource::Journals, 40), (id, WU, 5)]
    );
    // Only the plan that reserved may settle.
    let other = db
        .transaction(async |t| unused(t, &b, id, &amounts([(WU, 1)])).await)
        .await;
    assert!(other.is_err());

    // A record with nothing open goes after two weeks. One with open units never does.
    sql(
        &db,
        "UPDATE usnm_controller.reservations SET created_at = now() - interval '15 days'",
    )
    .await;
    assert_eq!(prune(&db).await.unwrap(), 0);
    let all = amounts([(WU, 5), (Resource::Journals, 40)]);
    db.transaction(async |t| unused(t, &a, id, &all).await)
        .await
        .unwrap();
    assert_eq!(prune(&db).await.unwrap(), 0);
    sql(
        &db,
        "UPDATE usnm_controller.room_charges SET ended_at = now() - interval '15 days'",
    )
    .await;
    assert_eq!(prune(&db).await.unwrap(), 1);
}

#[tokio::test]
async fn pg_controller_an_old_generation_can_write_nothing() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    assert_eq!(join(&db, "stale", "w", TTL).await.unwrap(), None);
    let old = worker(&db, "stale").await;
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 100)]));
    let want = amounts([(WU, 10)]);
    let id = reserve(&db, &old, &room, &want).await.unwrap().unwrap();

    // Not before it ran out, and a lease that ran out is still good until someone takes it over.
    let take = || acquire(&db, "stale", "other", TTL);
    assert_eq!(take().await.unwrap(), Taken::Busy);
    sql(
        &db,
        "UPDATE usnm_controller.plan_leases SET expires_at = now() - interval '1 s' WHERE holder IS NOT NULL",
    )
    .await;
    assert!(stay(&db, &old, TTL).await.unwrap());
    assert_eq!(join(&db, "stale", "late", TTL).await.unwrap(), None);
    // The same holder comes back: nothing changes for its workers.
    let back = acquire(&db, "stale", "holder", TTL).await.unwrap();
    assert_eq!(back, Taken::Held(old.generation));
    sql(
        &db,
        "UPDATE usnm_controller.plan_leases SET expires_at = now() - interval '1 s' WHERE holder IS NOT NULL",
    )
    .await;
    assert_eq!(take().await.unwrap(), Taken::Held(old.generation + 1));

    assert!(!stay(&db, &old, TTL).await.unwrap());
    assert!(!renew(&db, "stale", "holder", old.generation, TTL)
        .await
        .unwrap());
    assert!(!release(&db, "stale", "holder", old.generation)
        .await
        .unwrap());
    assert!(stale(reserve(&db, &old, &room, &want).await));
    let page = pages(&["p"]);
    let now = ticket(&db).await.unwrap();
    assert!(stale(
        db.transaction(async |t| take_pages(t, &old, &page).await)
            .await
    ));
    assert!(stale(
        db.transaction(async |t| give_pages(t, &old, &page).await)
            .await
    ));
    assert!(stale(
        db.transaction(async |t| counted(t, &old, id, now, &want).await)
            .await
    ));
    assert!(stale(
        db.transaction(async |t| unused(t, &old, id, &want).await)
            .await
    ));

    // The charge outlived the takeover, and the new generation settles it.
    let new = join(&db, "stale", "w", TTL).await.unwrap().unwrap();
    let open = open_charges(&db, "stale").await.unwrap();
    assert_eq!((open[0].generation, open[0].units), (old.generation, 10));
    db.transaction(async |t| counted(t, &new, id, now, &want).await)
        .await
        .unwrap();
    assert!(open_charges(&db, "stale").await.unwrap().is_empty());
}

#[tokio::test]
async fn pg_controller_a_takeover_waits_for_an_open_transaction() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let old = worker(&db, "open").await;
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 100)]));
    sql(
        &db,
        "UPDATE usnm_controller.plan_leases SET expires_at = now() - interval '1 s' WHERE holder IS NOT NULL",
    )
    .await;
    let want = amounts([(WU, 10)]);
    let taking = db
        .transaction(async |t| {
            let mut found = open_room(t, &old, &room).await?;
            let taking = tokio::spawn(async {
                let db = Db::new(&location().unwrap()).unwrap();
                acquire(&db, "open", "other", TTL).await.unwrap()
            });
            // Until the takeover waits for this transaction's lock.
            for _ in 0..200 {
                tokio::time::sleep(Duration::from_millis(25)).await;
                if waits(t).await? {
                    break;
                }
            }
            assert!(waits(t).await? && !taking.is_finished());
            assert!(found.reserve(t, &want, "").await?.is_some());
            Ok(taking)
        })
        .await
        .unwrap();
    assert_eq!(taking.await.unwrap(), Taken::Held(old.generation + 1));
    // What the old holder had begun was kept whole, and nothing of it comes later.
    assert_eq!(open_charges(&db, "open").await.unwrap().len(), 1);
    assert!(stale(db.transaction(async |t| fenced(t, &old).await).await));
}

/// Whether another session waits for a lock of this transaction.
async fn waits(t: &tokio_postgres::Transaction<'_>) -> anyhow::Result<bool> {
    Ok(t.query_one(
        "SELECT EXISTS (SELECT FROM pg_stat_activity a
                        WHERE pg_backend_pid() = ANY(pg_blocking_pids(a.pid)))",
        &[],
    )
    .await?
    .get(0))
}

#[tokio::test]
async fn pg_controller_a_worker_killed_before_its_commit_leaves_no_charge_and_no_lock() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let fence = worker(&db, "killed").await;
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 10)]));
    let (tx, reserved) = tokio::sync::oneshot::channel();
    let dying = tokio::spawn({
        let (fence, room) = (fence.clone(), room.clone());
        async move {
            let db = Db::new(&location().unwrap()).unwrap();
            db.transaction(async |t| {
                let mut found = open_room(t, &fence, &room).await?;
                found.reserve(t, &amounts([(WU, 10)]), "").await?;
                tx.send(()).unwrap();
                std::future::pending::<anyhow::Result<()>>().await
            })
            .await
        }
    });
    reserved.await.unwrap();
    dying.abort();
    assert!(dying.await.unwrap_err().is_cancelled());
    let all = amounts([(WU, 10)]);
    assert!(reserve(&db, &fence, &room, &all).await.unwrap().is_some());
    // Killed after its commit: the charge stays until someone settles it.
    assert_eq!(reserve(&db, &fence, &room, &all).await.unwrap(), None);
}

#[tokio::test]
async fn pg_controller_a_lease_is_not_released_while_a_worker_holds_it() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let fence = worker(&db, "held").await;
    let give = || release(&db, "held", "holder", fence.generation);
    assert!(!give().await.unwrap());
    assert!(renew(&db, "held", "holder", fence.generation, TTL)
        .await
        .unwrap());
    leave(&db, &fence).await.unwrap();
    assert!(give().await.unwrap());
    assert_eq!(join(&db, "held", "w", TTL).await.unwrap(), None);
    assert!(!stay(&db, &fence, TTL).await.unwrap());
    // Whoever is next, the generation rises. A worker that died holds it only for its own time.
    let next = worker(&db, "held").await;
    assert_eq!(next.generation, fence.generation + 1);
    sql(
        &db,
        "UPDATE usnm_controller.lease_workers SET expires_at = now() - interval '1 s'",
    )
    .await;
    assert!(release(&db, "held", "holder", next.generation)
        .await
        .unwrap());

    // Two first holders of one plan: one gets it.
    let mut first = tokio::task::JoinSet::new();
    for n in 0..4 {
        first.spawn(async move {
            let db = Db::new(&location().unwrap()).unwrap();
            acquire(&db, "held-new", &format!("h{n}"), TTL)
                .await
                .unwrap()
        });
    }
    let got = first.join_all().await;
    assert_eq!(got.iter().filter(|t| **t == Taken::Busy).count(), 3);
}

#[tokio::test]
async fn pg_controller_a_page_has_one_owner() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let mut racing = tokio::task::JoinSet::new();
    for n in 0..4 {
        let fence = worker(&db, &format!("pages-{n}")).await;
        racing.spawn(async move {
            let db = Db::new(&location().unwrap()).unwrap();
            // Overlapping pages in unlike orders, one of them twice.
            let mut names: Vec<String> = (n * 10..n * 10 + 40).map(|p| format!("p{p}")).collect();
            if n % 2 == 1 {
                names.reverse();
            }
            names.push(names[0].clone());
            db.transaction(async |t| take_pages(t, &fence, &names).await)
                .await
                .unwrap()
                .len()
        });
    }
    // 70 distinct pages, asked for 160 times.
    assert_eq!(racing.join_all().await.iter().sum::<usize>(), 160 - 70);

    let a = worker(&db, "pages-a").await;
    let b = worker(&db, "pages-b").await;
    let take = |fence: Fence, names: Vec<String>| {
        let db = &db;
        async move {
            db.transaction(async |t| take_pages(t, &fence, &names).await)
                .await
                .unwrap()
        }
    };
    assert!(take(a.clone(), pages(&["x", "y"])).await.is_empty());
    assert_eq!(take(b.clone(), pages(&["y", "z"])).await, ["y"]);
    assert!(take(a.clone(), pages(&["y"])).await.is_empty());
    let both = pages(&["x", "y", "z"]);
    let given = db
        .transaction(async |t| give_pages(t, &a, &both).await)
        .await
        .unwrap();
    assert_eq!(given, 2);
    assert_eq!(take(a, both).await, ["z"]);
}

#[tokio::test]
async fn pg_controller_shadow_records_and_holds_nothing() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Shadow).await else {
        return;
    };
    let fence = worker(&db, "shadow").await;
    assert_eq!(fence.mode, Mode::Shadow);
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 10)]));
    let id = reserve(&db, &fence, &room, &amounts([(WU, 10)]))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(left(&db, &fence, &room, WU).await, 10);
    let much = amounts([(WU, 11)]);
    assert_eq!(reserve(&db, &fence, &room, &much).await.unwrap(), None);
    db.transaction(async |t| {
        assert!(take_pages(t, &fence, &pages(&["p"])).await?.is_empty());
        unused(t, &fence, id, &amounts([(WU, 10)])).await?;
        let states = t
            .query(
                "SELECT state FROM usnm_controller.room_charges ORDER BY id",
                &[],
            )
            .await?;
        let states: Vec<String> = states.iter().map(|r| r.get(0)).collect();
        assert_eq!(states, ["shadow", "refused"]);
        Ok(())
    })
    .await
    .unwrap();
    assert_eq!(restore::state(&db).await.unwrap().pages, 0);
}

#[tokio::test]
async fn pg_controller_a_restore_stops_every_worker_until_the_rows_are_rebuilt() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let old = worker(&db, "restore").await;
    let before = ticket(&db).await.unwrap();
    let room = inventory(before, amounts([(WU, 100)]));
    reserve(&db, &old, &room, &amounts([(WU, 1)]))
        .await
        .unwrap();
    db.transaction(async |t| take_pages(t, &old, &pages(&["gone"])).await)
        .await
        .unwrap();

    let refused = async |what: &str| {
        assert!(!stay(&db, &old, TTL).await.unwrap(), "{what}");
        assert_eq!(join(&db, "restore", "w", TTL).await.unwrap(), None);
        let taken = acquire(&db, "restore", "holder", TTL).await.unwrap();
        assert_eq!(taken, Taken::Closed, "{what}");
        assert!(stale(reserve(&db, &old, &room, &amounts([(WU, 1)])).await));
    };
    // A database that is not the one the ledger was opened in counts as closed by itself.
    sql(
        &db,
        "UPDATE usnm_controller.ledger SET cluster = '1/00000001/1'",
    )
    .await;
    refused("another cluster").await;

    let closed = restore::close(&db).await.unwrap();
    assert_eq!((closed.leases_held, closed.workers), (0, 0));
    // Still there to be looked at.
    assert_eq!((closed.open_charges, closed.pages), (1, 1));
    refused("closed").await;

    let text = |restore_no: i64| {
        format!(
            r#"{{"restore_no":{restore_no},"pages":[{{"plan":"restore","page":"p1"}}],
                "charges":[{{"plan":"restore","workunits":3,"hosts":{{"7":2}},"note":"job a"}}]}}"#
        )
    };
    let earlier = Input::parse(&text(closed.restore_no - 1)).unwrap();
    assert!(restore::open(&db, Mode::Live, Some(&earlier))
        .await
        .is_err());
    assert!(restore::open(&db, Mode::Live, None).await.is_err());
    refused("still closed").await;
    let input = Input::parse(&text(closed.restore_no)).unwrap();
    // A backup from while the ledger was closed: it needs a restore number of its own.
    let copy = "UPDATE usnm_controller.ledger SET cluster = 'x' || cluster";
    sql(&db, copy).await;
    assert!(restore::open(&db, Mode::Live, Some(&input)).await.is_err());
    let undo = "UPDATE usnm_controller.ledger SET cluster = substr(cluster, 2)";
    sql(&db, undo).await;
    let live = restore::open(&db, Mode::Live, Some(&input)).await.unwrap();
    assert_eq!((live.mode.as_str(), live.same_database), ("live", true));
    assert_eq!((live.open_charges, live.pages), (2, 1));
    assert!(restore::open(&db, Mode::Live, Some(&input)).await.is_err());

    let new = worker(&db, "restore").await;
    assert!(new.generation > old.generation && new.generation > closed.restore_no);
    // A ticket from before belongs to an inventory from before.
    let refused = reserve(&db, &new, &room, &amounts([(WU, 1)])).await;
    assert!(!stale(refused));
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 100)]));
    assert_eq!(left(&db, &new, &room, WU).await, 97);
    let open = open_charges(&db, "restore").await.unwrap();
    assert_eq!((open[0].generation, open[0].note.as_str()), (0, "job a"));
}

/// Giving pages up locks the room first, as taking them does, whatever the transaction does next.
#[tokio::test]
async fn pg_controller_giving_and_taking_a_page_do_not_deadlock() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let fence = worker(&db, "give").await;
    let page = pages(&["p"]);
    db.transaction(async |t| take_pages(t, &fence, &page).await)
        .await
        .unwrap();
    let room = inventory(ticket(&db).await.unwrap(), amounts([(WU, 9)]));
    let id = reserve(&db, &fence, &room, &amounts([(WU, 9)]))
        .await
        .unwrap()
        .unwrap();
    let other = Db::new(&location().unwrap()).unwrap();
    let (given, taken) = tokio::sync::oneshot::channel();
    let giving = db.transaction(async |t| {
        give_pages(t, &fence, &page).await?;
        given.send(()).unwrap();
        // Long enough for the other transaction to wait for its first lock.
        tokio::time::sleep(Duration::from_millis(300)).await;
        unused(t, &fence, id, &amounts([(WU, 9)])).await
    });
    let taking = async {
        taken.await.unwrap();
        other
            .transaction(async |t| take_pages(t, &fence, &page).await)
            .await
    };
    let (gave, took) = tokio::join!(giving, taking);
    gave.unwrap();
    assert!(took.unwrap().is_empty());
}

/// A snapshot that lost only a new generation, or only a page's owner, is behind the holder's file.
#[tokio::test]
async fn pg_controller_a_ledger_behind_the_holders_file_is_closed() {
    let _one = ONE_AT_A_TIME.lock().await;
    let file = std::env::temp_dir().join(format!("usnm-seen-{}", std::process::id()));
    for lost in ["generation", "owner"] {
        let Some(db) = opened(Mode::Live).await else {
            return;
        };
        let _ = std::fs::remove_file(&file);
        let look = async || restore::close_if_behind(&db, &file).await.unwrap();
        let noted = || std::fs::read_to_string(&file).unwrap();
        assert!(!look().await);
        let mut before = noted();
        let fence = worker(&db, "seen").await;
        if lost == "owner" {
            assert!(!look().await);
            before = noted();
            db.transaction(async |t| take_pages(t, &fence, &pages(&["p"])).await)
                .await
                .unwrap();
        }
        assert!(!look().await);
        assert_ne!(noted(), before, "{lost}");

        let back = "UPDATE usnm_controller.room_lock SET event_no = event_no - 1";
        sql(&db, back).await;
        assert!(look().await, "{lost}");
        assert_eq!(restore::state(&db).await.unwrap().mode, "closed");
        // Closing raised the restore number, so the ledger is not behind any more.
        assert!(!look().await);
    }
    std::fs::remove_file(&file).unwrap();
}

/// A job whose journal the tick archived can be refused under a new reservation: that says nothing
/// of the last one.
#[tokio::test]
async fn pg_controller_a_refusal_of_another_reservation_leaves_the_last_ones_row() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some(db) = opened(Mode::Live).await else {
        return;
    };
    let plan = "refused-again";
    sql(
        &db,
        "DELETE FROM usnm_controller.refill_refusals WHERE plan='refused-again'",
    )
    .await;
    let fence = worker(&db, plan).await;
    let job = |name: &str, stamp: &str| (name.to_owned(), stamp.to_owned());
    let found = |name: &str| Refusal {
        job: name.to_owned(),
        at: "t1".to_owned(),
        stamp: "s1".to_owned(),
        reason: "r".to_owned(),
    };
    let first = Lasting {
        found: vec![found("a"), found("b")],
        reported: vec![job("a", "s1"), job("b", "s1")],
        settled: vec![job("b", "s1")],
    };
    let tried = refusals(&db, &fence, &first).await.unwrap();
    assert_eq!(tried.keys().collect::<Vec<_>>(), ["a", "b"]);
    let again = Lasting {
        found: Vec::new(),
        reported: vec![job("a", "s2"), job("b", "s2")],
        settled: vec![job("a", "s2")],
    };
    assert!(refusals(&db, &fence, &again).await.unwrap().is_empty());
    // What was given up is history. The other starts afresh, and is not given up.
    let left: Vec<(String, String, Option<String>)> = db
        .transaction(async |t| {
            let query =
                "SELECT job, stamp, ended FROM usnm_controller.refill_refusals WHERE plan=$1";
            let rows = t.query(query, &[&plan]).await?;
            Ok(rows
                .iter()
                .map(|r| (r.get(0), r.get(1), r.get(2)))
                .collect())
        })
        .await
        .unwrap();
    let given_up = Some("given_up".to_owned());
    assert_eq!(left, [("b".to_owned(), "s1".to_owned(), given_up)]);
}

#[test]
fn a_restore_input_says_each_page_once_and_nothing_unknown() {
    let good = r#"{"restore_no":1,"pages":[{"plan":"a","page":"p"}],"charges":[{"plan":"a","journals":2,"note":""}]}"#;
    assert!(Input::parse(good).is_ok());
    for (from, to) in [
        (r#""page":"p"}"#, r#""page":"p"},{"plan":"b","page":"p"}"#),
        (r#""journals":2"#, r#""journals":0"#),
        (r#""journals":2"#, r#""journals":-2"#),
        (r#""journals""#, r#""jobs""#),
        (r#""restore_no":1,"#, ""),
        // What the tables would refuse.
        (r#""plan":"a","journals""#, r#""plan":"a b","journals""#),
        (r#""plan":"a","page""#, r#""plan":"","page""#),
        (r#""page":"p""#, r#""page":"""#),
        (r#""page":"p""#, &format!(r#""page":"{}""#, "p".repeat(301))),
        (r#""journals""#, r#""hosts":{"-1":1},"journals""#),
        (
            r#""journals""#,
            r#""hosts":{"1000000000000000000":1},"journals""#,
        ),
    ] {
        assert!(Input::parse(&good.replace(from, to)).is_err(), "{to}");
    }
}
