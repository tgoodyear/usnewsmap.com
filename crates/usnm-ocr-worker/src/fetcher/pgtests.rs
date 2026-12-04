//! The PostgreSQL budgets and jobs against a real database with
//! `scripts/onprem/fetch/setup.sql` applied (`USNM_TEST_FETCH_DB`, a location
//! whose role is `fetch_service`; `USNM_TEST_FETCH_PRODUCER`, the same with
//! `fetch_producer`). Downloads come from the stand-in server only.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use sha2::{Digest, Sha256};
use tokio::sync::watch;

use super::*;
use crate::loc::global::epoch_ms_in;
use crate::standin::StandIn;

/// The service's and the producer's databases, or None to skip. Missing
/// locations fail the test when `USNM_TEST_FETCH_DB_REQUIRED` is set.
fn dbs() -> Option<(Arc<Db>, Arc<Db>)> {
    let (Ok(service), Ok(producer)) = (
        std::env::var("USNM_TEST_FETCH_DB"),
        std::env::var("USNM_TEST_FETCH_PRODUCER"),
    ) else {
        assert!(
            std::env::var_os("USNM_TEST_FETCH_DB_REQUIRED").is_none(),
            "USNM_TEST_FETCH_DB and USNM_TEST_FETCH_PRODUCER are required"
        );
        eprintln!("skipping: USNM_TEST_FETCH_DB and USNM_TEST_FETCH_PRODUCER not set");
        return None;
    };
    Some((
        Arc::new(Db::new(&service).unwrap()),
        Arc::new(Db::new(&producer).unwrap()),
    ))
}

/// A name no other test or run has used.
fn unique(what: &str) -> String {
    // Tests run at once in one process, so the time alone can repeat.
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    format!(
        "{what}-{}-{}-{}",
        std::process::id(),
        epoch_ms_in(Duration::ZERO),
        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    )
}

fn policy(name: &str, extra: &str) -> Policy {
    let text = format!(
        r#"
hosts = ["127.0.0.1"]
label = "{name}"
{extra}
[push_back]
default_hold_secs = 1
html = true
max_hold_secs = 3600
statuses = [403, 429]
"#
    );
    let mut p = Policy::parse(name, &text).unwrap();
    p.allow_plain_http = true;
    p
}

fn sha(b: &[u8]) -> String {
    usnm_core::digest::hex(&Sha256::digest(b))
}

fn new_job(name: &str, dir: &Path, url: &str, body: &[u8], priority: i32) -> NewJob {
    NewJob {
        job: Job {
            name: name.to_owned(),
            size: body.len() as u64,
            sha256: Some(sha(body)),
            dest: dir.join(name),
            sources: vec![url.to_owned()],
        },
        priority,
        requested_by: "test".into(),
        batch: Some("one".into()),
        max_attempts: 2,
    }
}

async fn state_of(db: &Db, queue: &str, name: &str) -> (String, i32, Option<String>) {
    let row = db
        .client()
        .await
        .unwrap()
        .query_one(
            "SELECT state, attempts, last_error FROM usnm_fetch.jobs WHERE queue=$1 AND name=$2",
            &[&queue, &name],
        )
        .await
        .unwrap();
    (row.get(0), row.get(1), row.get(2))
}

#[tokio::test]
async fn pg_fetch_budget_is_one_rate_for_every_handle() {
    let Some((db, _)) = dbs() else { return };
    let egress = unique("egress");
    let p = policy(
        "paced",
        "requests_per_minute = 600\nslow_requests_per_minute = 60\nslow_for_secs = 3600\n",
    );
    let (a, b) = (
        PgBudgets::new(Arc::clone(&db), &egress).of(&p),
        PgBudgets::new(Arc::clone(&db), &egress).of(&p),
    );
    // Slots are at least a gap apart, whichever handle takes them, and in step under
    // contention. The second is later than one gap when the database took longer than that
    // to answer.
    let (first, generation) = a.reserve(0).await.unwrap();
    let (second, _) = b.reserve(0).await.unwrap();
    assert!(second - first >= 100, "{first} then {second}");
    let mut taken = Vec::new();
    let (ra, rb) = tokio::join!(
        async {
            let mut v = Vec::new();
            for _ in 0..10 {
                v.push(a.reserve(0).await.unwrap().0);
            }
            v
        },
        async {
            let mut v = Vec::new();
            for _ in 0..10 {
                v.push(b.reserve(0).await.unwrap().0);
            }
            v
        }
    );
    taken.extend(ra);
    taken.extend(rb);
    taken.sort_unstable();
    assert!(
        taken.windows(2).all(|w| w[1] - w[0] >= 100),
        "two requests shared a slot: {taken:?}"
    );
    assert_eq!(a.state().await.unwrap().sent, 22);

    // Another egress address has a budget of its own.
    let other = PgBudgets::new(Arc::clone(&db), &unique("egress")).of(&p);
    assert_eq!(other.state().await.unwrap().sent, 0);

    // A hold is for everyone, and a slot taken before it no longer stands.
    assert!(b.still_good(generation).await);
    a.hold(Duration::from_secs(30)).await;
    assert!(!b.still_good(generation).await);
    let (after_hold, generation) = b.reserve(0).await.unwrap();
    assert!(after_hold >= epoch_ms_in(Duration::from_secs(29)));

    // A push-back slows everyone and keeps its first reason; only a reset or its time lifts it.
    a.slow_down("a 429").await;
    b.slow_down("a 403").await;
    assert!(!a.still_good(generation).await);
    let slowed = b.state().await.unwrap().slowed.unwrap();
    assert_eq!(slowed.why, "a 429");
    assert!(slowed.until_ms.unwrap() >= epoch_ms_in(Duration::from_secs(3590)));
    let (x, _) = a.reserve(0).await.unwrap();
    let (y, _) = b.reserve(0).await.unwrap();
    assert_eq!(y - x, 1000);
    b.reset().await.unwrap();
    assert!(a.state().await.unwrap().slowed.is_none());

    // The time of a user's last request outlives the handle.
    let stamped = PgBudgets::new(Arc::clone(&db), &egress).stamped_as("bulk");
    assert_eq!(stamped.of(&p).last_sent_ms().await, None);
    stamped.of(&p).mark_sent().await;
    let at = stamped.of(&p).last_sent_ms().await.unwrap();
    assert!(at <= epoch_ms_in(Duration::ZERO) && at > epoch_ms_in(Duration::ZERO) - 60_000);
    assert_eq!(a.last_sent_ms().await, None);
}

#[tokio::test]
async fn pg_fetch_budget_lifts_a_timed_slow_down_and_distrusts_a_damaged_state() {
    let Some((db, _)) = dbs() else { return };
    let egress = unique("egress");
    let timed = policy(
        "timed",
        "requests_per_minute = 600\nslow_requests_per_minute = 60\nslow_for_secs = 1\n",
    );
    let b = PgBudgets::new(Arc::clone(&db), &egress).of(&timed);
    b.slow_down("a 429").await;
    assert!(b.state().await.unwrap().slowed.is_some());
    tokio::time::sleep(Duration::from_millis(1100)).await;
    assert!(b.state().await.unwrap().slowed.is_none());

    // With no slow_for_secs, only a reset lifts it.
    let lasting = policy(
        "lasting",
        "requests_per_minute = 600\nslow_requests_per_minute = 60\n",
    );
    let l = PgBudgets::new(Arc::clone(&db), &egress).of(&lasting);
    l.slow_down("a 429").await;
    assert_eq!(l.state().await.unwrap().slowed.unwrap().until_ms, None);

    // A state that can't be read counts as slowed until an operator resets it.
    db.client()
        .await
        .unwrap()
        .execute(
            "UPDATE usnm_fetch.budgets SET state='{\"next_ms\": \"soon\"}' WHERE egress=$1 AND policy='timed'",
            &[&egress],
        )
        .await
        .unwrap();
    let s = b.state().await.unwrap();
    assert!(s.slowed.unwrap().why.contains("couldn't be read"));
    let (x, _) = b.reserve(0).await.unwrap();
    let (y, _) = b.reserve(0).await.unwrap();
    assert_eq!(y - x, 1000);
}

#[tokio::test]
async fn pg_fetch_daily_bytes_add_up_across_handles_and_days() {
    let Some((db, _)) = dbs() else { return };
    let egress = unique("egress");
    let p = policy("counted", "requests_per_minute = 600\n");
    let (one, two) = (
        PgBudgets::new(Arc::clone(&db), &egress),
        PgBudgets::new(Arc::clone(&db), &egress),
    );
    let (a, a2, b) = (
        one.ledger(&p).unwrap(),
        one.ledger(&p).unwrap(),
        two.ledger(&p).unwrap(),
    );
    assert_eq!(a.used("2026-11-30").unwrap(), 0);
    assert_eq!(a.add("2026-11-30", 700).unwrap(), 700);
    assert_eq!(a2.add("2026-11-30", 1).unwrap(), 701);
    assert_eq!(b.add("2026-11-30", 300).unwrap(), 1001);
    // A new day starts from zero, and a late count for the old day leaves it alone.
    assert_eq!(b.used("2026-12-01").unwrap(), 0);
    assert_eq!(b.add("2026-12-01", 5).unwrap(), 5);
    assert_eq!(a.add("2026-11-30", 9).unwrap(), 1010);
    assert_eq!(a.used("2026-12-01").unwrap(), 5);
    // Each policy and each egress address counts for itself.
    let q = policy("other", "requests_per_minute = 600\n");
    assert_eq!(one.ledger(&q).unwrap().used("2026-11-30").unwrap(), 0);
    let elsewhere = PgBudgets::new(Arc::clone(&db), &unique("egress"));
    assert_eq!(elsewhere.ledger(&p).unwrap().used("2026-11-30").unwrap(), 0);
    // A count never wraps.
    assert_eq!(a.add("2026-11-30", u64::MAX).unwrap(), i64::MAX as u64);
    assert_eq!(a.add("2026-11-30", 1).unwrap(), i64::MAX as u64);
}

#[tokio::test]
async fn pg_fetch_jobs_are_claimed_once_in_order_and_settled() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let queue = unique("queue");
    // A claim makes a job's destination directory, so the root is one that can hold it.
    let root = tempfile::tempdir().unwrap();
    let dir = root.path().canonicalize().unwrap();
    let url = "http://127.0.0.1:9/x";
    let jobs = [
        new_job("a.bin", &dir, url, b"a", 0),
        new_job("b.bin", &dir, url, b"b", 5),
        new_job("c.bin", &dir, url, b"c", 0),
    ];
    assert_eq!(PgJobs::add(&producer, &queue, &jobs).await.unwrap(), 3);
    // Asking again for a destination or a name the queue has adds nothing.
    let mut same_name = new_job("a.bin", &dir, url, b"a", 0);
    same_name.job.dest = dir.join("elsewhere");
    assert_eq!(
        PgJobs::add(&producer, &queue, &[jobs[0].clone(), same_name])
            .await
            .unwrap(),
        0
    );
    // The service's role can't add a job, and what can't be a job is refused before the database.
    assert!(
        PgJobs::add(&service, &queue, &[new_job("d.bin", &dir, url, b"d", 0)])
            .await
            .is_err()
    );
    for bad in [
        new_job("../d.bin", &dir, url, b"d", 0),
        new_job("d.bin", Path::new("relative"), url, b"d", 0),
        new_job("d.bin", &dir, "not a url", b"d", 0),
        new_job("d.bin", Path::new("/nowhere/../etc"), url, b"d", 0),
    ] {
        assert!(PgJobs::add(&producer, &queue, &[bad]).await.is_err());
    }

    let opts = QueueOptions {
        lease: Duration::from_secs(600),
        retry_after: Duration::ZERO,
        dest_roots: vec![dir.clone()],
        ..QueueOptions::default()
    };
    let one = PgJobs::new(Arc::clone(&service), &queue, "one", opts.clone());
    let two = PgJobs::new(Arc::clone(&service), &queue, "two", opts.clone());
    assert_eq!(one.waiting().await.unwrap(), 3);
    // Highest priority first, then the order added; no job goes to two fetchers.
    let b = one.claim().await.unwrap().unwrap();
    let a = two.claim().await.unwrap().unwrap();
    let c = one.claim().await.unwrap().unwrap();
    assert_eq!(
        (b.name.as_str(), a.name.as_str(), c.name.as_str()),
        ("b.bin", "a.bin", "c.bin")
    );
    assert_eq!(b, jobs[1].job);
    assert!(two.claim().await.unwrap().is_none());
    assert_eq!(state_of(&service, &queue, "a.bin").await.0, "claimed");

    // Done keeps what was got, without the URL's query.
    one.finished(
        &b,
        &Attempt::Fetched {
            source: "http://127.0.0.1:9/x?part=private".into(),
            bytes: 1,
            size: 1,
            sha256: sha(b"b"),
        },
    )
    .await
    .unwrap();
    let row = service
        .client()
        .await
        .unwrap()
        .query_one(
            "SELECT state, source, got_sha256 FROM usnm_fetch.jobs WHERE queue=$1 AND name='b.bin'",
            &[&queue],
        )
        .await
        .unwrap();
    assert_eq!(
        (
            row.get::<_, String>(0),
            row.get::<_, String>(1),
            row.get::<_, String>(2)
        ),
        ("done".into(), "http://127.0.0.1:9/x".into(), sha(b"b"))
    );

    // A job put down goes back in the queue, but not to the pass that put it down.
    one.release(&c).await.unwrap();
    assert_eq!(state_of(&service, &queue, "c.bin").await.0, "queued");
    assert!(one.claim().await.unwrap().is_none());
    let c = two.claim().await.unwrap().unwrap();
    assert_eq!(c.name, "c.bin");

    // A failed try waits for a later pass; the last allowed one leaves the job exhausted.
    let failed = Attempt::Failed {
        message: "c.bin: no source gave it".into(),
    };
    two.finished(&c, &failed).await.unwrap();
    assert_eq!(
        state_of(&service, &queue, "c.bin").await,
        ("queued".into(), 1, Some("c.bin: no source gave it".into()))
    );
    assert!(two.claim().await.unwrap().is_none());
    let three = PgJobs::new(Arc::clone(&service), &queue, "three", opts.clone());
    let c = three.claim().await.unwrap().unwrap();
    three.finished(&c, &failed).await.unwrap();
    assert_eq!(state_of(&service, &queue, "c.bin").await.0, "exhausted");
    assert!(PgJobs::new(Arc::clone(&service), &queue, "four", opts)
        .claim()
        .await
        .unwrap()
        .is_none());

    // A claim lasts for its own fetcher's lease, not for the lease of whoever asks next: a
    // fetcher with a short lease can't take a ten-minute claim that is a few seconds old.
    let quick = QueueOptions {
        lease: Duration::from_secs(3),
        retry_after: Duration::ZERO,
        dest_roots: vec![dir.clone()],
        ..QueueOptions::default()
    };
    let heir = PgJobs::new(Arc::clone(&service), &queue, "heir", quick.clone());
    assert_eq!(two.heartbeat().await.unwrap(), Vec::<PathBuf>::new());
    tokio::time::sleep(Duration::from_millis(3200)).await;
    assert_eq!(heir.waiting().await.unwrap(), 0);
    assert!(heir.claim().await.unwrap().is_none());

    // A claim whose fetcher died is taken once its lease is over, unless it is renewed; the
    // fetcher that lost it is told so, and can't settle it afterwards.
    two.release(&a).await.unwrap();
    let brief = Arc::new(PgJobs::new(
        Arc::clone(&service),
        &queue,
        "brief",
        quick.clone(),
    ));
    let a = brief.claim().await.unwrap().unwrap();
    assert_eq!(a.name, "a.bin");
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(brief.heartbeat().await.unwrap(), Vec::<PathBuf>::new());
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert!(heir.claim().await.unwrap().is_none());
    // A pass renews only the claims it made itself. A fetcher started again under the same
    // name, here with a ten-minute lease, leaves the earlier pass's claim to run out, and
    // then takes the job as its own: the earlier pass, whose name it shares, has lost it.
    let again = PgJobs::new(
        Arc::clone(&service),
        &queue,
        "brief",
        QueueOptions {
            lease: Duration::from_secs(600),
            ..quick
        },
    );
    assert_eq!(again.heartbeat().await.unwrap(), Vec::<PathBuf>::new());
    tokio::time::sleep(Duration::from_millis(3200)).await;
    assert_eq!(heir.waiting().await.unwrap(), 1);
    let taken = again.claim().await.unwrap().unwrap();
    assert_eq!(taken.name, "a.bin");
    assert_eq!(brief.heartbeat().await.unwrap(), vec![a.dest.clone()]);
    assert_eq!(again.heartbeat().await.unwrap(), Vec::<PathBuf>::new());
    // A pass that keeps its claims renewed is stopped by the one it lost.
    let (_go, outside) = watch::channel(false);
    let kept = brief.keep_claims(outside);
    let mut stopped = kept.stop.clone();
    tokio::time::timeout(Duration::from_secs(10), stopped.wait_for(|s| *s))
        .await
        .unwrap()
        .unwrap();
    assert!(kept.gave_up().unwrap().contains("a.bin"));
    drop(kept);
    brief.finished(&a, &failed).await.unwrap();
    assert_eq!(
        state_of(&service, &queue, "a.bin").await,
        ("claimed".into(), 0, None)
    );
    // Settling a job the pass never claimed, or has put down, is an error.
    assert!(brief.release(&a).await.is_err());
    assert!(one.release(&a).await.is_err());
}

#[tokio::test]
async fn pg_fetch_a_producer_adds_and_requeues_jobs_and_changes_nothing_else() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let queue = unique("queue");
    let root = tempfile::tempdir().unwrap();
    let (dir, url) = (root.path().canonicalize().unwrap(), "http://127.0.0.1:9/x");
    let mut once = new_job("in.bin", &dir, url, b"a", 0);
    once.max_attempts = 1;
    let out = new_job("out.bin", Path::new("/elsewhere"), url, b"b", 5);
    assert_eq!(
        PgJobs::add(&producer, &queue, &[once, out]).await.unwrap(),
        2
    );
    let as_producer = producer.client().await.unwrap();

    // The database refuses a destination that isn't an absolute path without `.` or `..`.
    // Nor one with a doubled or closing `/`, which would be a second text for one file.
    for dest in [
        "relative/x",
        "/nowhere/../x",
        "/nowhere/./x",
        "/nowhere/..",
        "/nowhere//x",
        "/nowhere/x/",
    ] {
        let refused = as_producer
            .execute(
                "INSERT INTO usnm_fetch.jobs(queue, name, size, dest, sources, requested_by)
                 VALUES($1, 'bad.bin', 1, $2, '[\"http://127.0.0.1:9/x\"]', 'test')",
                &[&queue, &dest],
            )
            .await;
        assert!(refused.is_err(), "{dest}");
    }
    // Nor sources with an element that isn't a string: the fetcher reads a list of URLs.
    for sources in [
        "[null]",
        "[1]",
        "[\"http://127.0.0.1:9/x\", null]",
        "[[\"http://127.0.0.1:9/x\"]]",
    ] {
        let refused = as_producer
            .execute(
                "INSERT INTO usnm_fetch.jobs(queue, name, size, dest, sources, requested_by)
                 VALUES($1, 'bad.bin', 1, '/nowhere/bad.bin', $2::text::jsonb, 'test')",
                &[&queue, &sources],
            )
            .await;
        assert!(refused.is_err(), "{sources}");
    }
    // A producer can't add a job that is already claimed or done, and can't change a job's
    // state, claim or result itself.
    for sql in [
        "INSERT INTO usnm_fetch.jobs(queue, name, size, dest, sources, requested_by, state)
         VALUES($1, 'done.bin', 1, '/nowhere/done.bin', '[\"http://127.0.0.1:9/x\"]', 'test', 'done')",
        "INSERT INTO usnm_fetch.jobs(queue, name, size, dest, sources, requested_by, claimed_by)
         VALUES($1, 'mine.bin', 1, '/nowhere/mine.bin', '[\"http://127.0.0.1:9/x\"]', 'test', 'me')",
        "UPDATE usnm_fetch.jobs SET state='done' WHERE queue=$1",
        "UPDATE usnm_fetch.jobs SET state='queued', claimed_by=NULL, claim_expires=NULL WHERE queue=$1",
        "UPDATE usnm_fetch.jobs SET priority=9 WHERE queue=$1",
        "DELETE FROM usnm_fetch.jobs WHERE queue=$1",
    ] {
        let refused = as_producer.execute(sql, &[&queue]).await;
        assert!(refused.is_err(), "{sql}");
    }

    // A fetcher writes only under its destination roots: a job for anywhere else is left
    // exhausted, and a fetcher with no roots takes nothing.
    let opts = QueueOptions {
        lease: Duration::from_secs(600),
        retry_after: Duration::ZERO,
        dest_roots: vec![dir.clone()],
        ..QueueOptions::default()
    };
    let store = PgJobs::new(Arc::clone(&service), &queue, "one", opts.clone());
    let claimed = store.claim().await.unwrap().unwrap();
    assert_eq!(claimed.name, "in.bin");
    let (state, attempts, error) = state_of(&service, &queue, "out.bin").await;
    assert_eq!((state.as_str(), attempts), ("exhausted", 0));
    assert!(error
        .unwrap()
        .contains("outside this fetcher's destination roots"));

    // Only an exhausted job is put back: a claimed one stays its fetcher's.
    assert!(!PgJobs::requeue(&producer, &queue, "in.bin").await.unwrap());
    assert_eq!(state_of(&service, &queue, "in.bin").await.0, "claimed");
    assert!(!PgJobs::requeue(&producer, &queue, "no-such.bin")
        .await
        .unwrap());
    let failed = Attempt::Failed {
        message: "in.bin: no source gave it".into(),
    };
    store.finished(&claimed, &failed).await.unwrap();
    assert_eq!(
        state_of(&service, &queue, "in.bin").await,
        (
            "exhausted".into(),
            1,
            Some("in.bin: no source gave it".into())
        )
    );
    assert!(PgJobs::requeue(&producer, &queue, "in.bin").await.unwrap());
    assert_eq!(
        state_of(&service, &queue, "in.bin").await,
        ("queued".into(), 0, Some("in.bin: no source gave it".into()))
    );
    // Putting jobs back is the producer's to do, not the fetcher's.
    assert!(PgJobs::requeue(&service, &queue, "out.bin").await.is_err());

    assert!(PgJobs::requeue(&producer, &queue, "out.bin").await.unwrap());
    let rootless = PgJobs::new(
        Arc::clone(&service),
        &queue,
        "rootless",
        QueueOptions {
            dest_roots: Vec::new(),
            ..opts
        },
    );
    assert!(rootless.claim().await.unwrap().is_none());
    assert_eq!(state_of(&service, &queue, "in.bin").await.0, "exhausted");
    assert_eq!(state_of(&service, &queue, "out.bin").await.0, "exhausted");
}

#[tokio::test]
async fn pg_fetch_failures_held_back_and_status_are_kept_per_queue() {
    let Some((service, _)) = dbs() else { return };
    let queue = unique("queue");
    let store = PgJobs::new(Arc::clone(&service), &queue, "one", QueueOptions::default());
    let job = new_job(
        "a.bin",
        Path::new("/nowhere"),
        "http://127.0.0.1:9/x",
        b"a",
        0,
    )
    .job;
    assert_eq!(store.checksum_failures().await.unwrap(), 0);
    assert_eq!(
        store.checksum_failed(&job, "sha256 differs").await.unwrap(),
        1
    );
    assert_eq!(
        store.checksum_failed(&job, "sha256 differs").await.unwrap(),
        2
    );
    let other = PgJobs::new(
        Arc::clone(&service),
        &unique("queue"),
        "one",
        QueueOptions::default(),
    );
    assert_eq!(other.checksum_failures().await.unwrap(), 0);

    let row = |name: &str, reason: &'static str| HeldBack {
        reason,
        name: name.to_owned(),
        size: 3,
        sha256: sha(b"x"),
        page_count: 7,
    };
    store
        .held_back(&[row("a", "absent-from-mirror"), row("b", "sha256-differs")])
        .await
        .unwrap();
    store
        .held_back(&[row("b", "absent-from-mirror"), row("c", "sha256-differs")])
        .await
        .unwrap();
    let rows = service
        .client()
        .await
        .unwrap()
        .query(
            "SELECT name, reason FROM usnm_fetch.held_back WHERE queue=$1 ORDER BY name",
            &[&queue],
        )
        .await
        .unwrap();
    let got: Vec<(String, String)> = rows.iter().map(|r| (r.get(0), r.get(1))).collect();
    assert_eq!(
        got,
        [
            ("b".to_owned(), "absent-from-mirror".to_owned()),
            ("c".to_owned(), "sha256-differs".to_owned())
        ]
    );

    let status = Status {
        state: "running".into(),
        archives: 4,
        ..Status::default()
    };
    store.status(&status).await.unwrap();
    store
        .status(&Status {
            done: 2,
            ..status.clone()
        })
        .await
        .unwrap();
    let row = service
        .client()
        .await
        .unwrap()
        .query_one(
            "SELECT owner, status FROM usnm_fetch.runs WHERE queue=$1",
            &[&queue],
        )
        .await
        .unwrap();
    let kept: Status = serde_json::from_value(row.get(1)).unwrap();
    assert_eq!(
        (row.get::<_, String>(0).as_str(), kept.archives, kept.done),
        ("one", 4, 2)
    );
}

/// The whole path: jobs added by a producer, fetched from a stand-in server
/// by a run whose budgets, byte count and jobs are all in the database.
#[tokio::test]
async fn pg_fetch_a_run_works_through_the_queue() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let s = StandIn::start().await;
    let root = s.iiif_root().trim_end_matches("/iiif/").to_owned();
    let dir = tempfile::tempdir().unwrap();
    let (out, part) = (dir.path().join("out"), dir.path().join("part"));
    std::fs::create_dir_all(&out).unwrap();
    std::fs::create_dir_all(&part).unwrap();
    let queue = unique("queue");
    let egress = unique("egress");
    let bodies: [(&str, &[u8]); 3] = [
        ("one.bin", b"first file"),
        ("two.bin", b"second file"),
        ("gone.bin", b"never served"),
    ];
    let mut jobs = Vec::new();
    for (name, body) in bodies {
        if name != "gone.bin" {
            s.put(&format!("/files/{name}"), body.to_vec());
        }
        jobs.push(new_job(
            name,
            &out,
            &format!("{root}/files/{name}"),
            body,
            0,
        ));
    }
    assert_eq!(PgJobs::add(&producer, &queue, &jobs).await.unwrap(), 3);

    let p = policy(
        "standin",
        "requests_per_minute = 60000\nattempts = 1\ndaily_byte_budget = 1000000\n",
    );
    let go = |owner: &'static str, queue: &str, most: Option<u64>| {
        let (service, queue, egress, out, part, p) = (
            Arc::clone(&service),
            queue.to_owned(),
            egress.clone(),
            out.clone(),
            part.clone(),
            p.clone(),
        );
        async move {
            let engine = Arc::new(
                Engine::new(
                    Policies::new(vec![p]).unwrap(),
                    Box::new(PgBudgets::new(Arc::clone(&service), &egress)),
                    EngineOptions {
                        who: "test".into(),
                        rate_file: None,
                    },
                )
                .unwrap(),
            );
            let store = Arc::new(PgJobs::new(
                service,
                &queue,
                owner,
                QueueOptions {
                    lease: Duration::from_secs(600),
                    retry_after: Duration::ZERO,
                    dest_roots: vec![out.clone()],
                    ..QueueOptions::default()
                },
            ));
            let waiting = store.waiting().await.unwrap();
            let (_keep, stop) = watch::channel(false);
            run::run(
                engine,
                store,
                run::RunOptions {
                    part_dir: part,
                    out,
                    workers: 2,
                    run_for: Duration::from_secs(60),
                    min_free_bytes: 0,
                    limit: None,
                    max_checksum_failures: most,
                },
                Status {
                    archives: usize::try_from(waiting).unwrap(),
                    ..Status::default()
                },
                stop,
            )
            .await
        }
    };
    let status = go("first", &queue, None).await.unwrap();
    assert_eq!((status.archives, status.done), (3, 2));
    assert_eq!(std::fs::read(out.join("one.bin")).unwrap(), b"first file");
    assert_eq!(std::fs::read(out.join("two.bin")).unwrap(), b"second file");
    assert_eq!(state_of(&service, &queue, "one.bin").await.0, "done");
    assert_eq!(state_of(&service, &queue, "gone.bin").await.0, "queued");
    // The day's bytes and the requests are on record for the egress address.
    let today = chrono::Utc::now().format("%Y-%m-%d").to_string();
    let budgets = PgBudgets::new(Arc::clone(&service), &egress);
    assert_eq!(
        budgets.ledger(&p).unwrap().used(&today).unwrap(),
        (b"first file".len() + b"second file".len()) as u64
    );
    assert!(budgets.of(&p).state().await.unwrap().sent >= 3);

    // The next pass asks only for what's left, and its second failure exhausts the job.
    let hits = s.hits("/files/one.bin");
    let status = go("second", &queue, None).await.unwrap();
    assert_eq!((status.archives, status.done), (1, 0));
    assert_eq!(s.hits("/files/one.bin"), hits);
    let (state, attempts, error) = state_of(&service, &queue, "gone.bin").await;
    assert_eq!((state.as_str(), attempts), ("exhausted", 2));
    assert!(error.unwrap().contains("gone.bin"));
    let status = go("third", &queue, None).await.unwrap();
    assert_eq!(status.archives, 0);

    // A run that stops at its limit of verification failures settles the job that failed
    // first: the try is counted and the claim isn't left to run out its ten minutes.
    let wrong = unique("queue");
    s.put("/files/bad.bin", b"other bytes".to_vec());
    let bad = new_job(
        "bad.bin",
        &out,
        &format!("{root}/files/bad.bin"),
        b"wanted ones",
        0,
    );
    assert_eq!(PgJobs::add(&producer, &wrong, &[bad]).await.unwrap(), 1);
    let stopped = go("fourth", &wrong, Some(1)).await.unwrap_err();
    assert!(stopped.to_string().contains("1 verification failures"));
    let (state, attempts, error) = state_of(&service, &wrong, "bad.bin").await;
    assert_eq!((state.as_str(), attempts), ("queued", 1));
    assert!(error.unwrap().contains("bad.bin"));
    assert!(!out.join("bad.bin").exists());
}

/// A pass's options for the stand-in server's files under `dir`.
fn a_pass(queue: &str, egress: &str, owner: &str, dir: &Path) -> command::Pass {
    // Neither directory exists yet: a first pass on a new host makes them. The partials are
    // under the destination root, as the README has them.
    let (out, part) = (dir.join("out"), dir.join("out/.part"));
    command::Pass {
        queue: queue.to_owned(),
        egress: egress.to_owned(),
        owner: owner.to_owned(),
        claims: QueueOptions {
            lease: Duration::from_secs(600),
            retry_after: Duration::ZERO,
            dest_roots: vec![out.clone()],
            ..QueueOptions::default()
        },
        run: run::RunOptions {
            part_dir: part,
            out,
            workers: 2,
            run_for: Duration::from_secs(60),
            min_free_bytes: 0,
            limit: None,
            max_checksum_failures: None,
        },
    }
}

#[tokio::test]
async fn pg_fetch_command_adds_from_a_file_runs_a_pass_and_reports() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let s = StandIn::start().await;
    let root = s.iiif_root().trim_end_matches("/iiif/").to_owned();
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("out");
    let (queue, egress) = (unique("queue"), unique("egress"));
    s.put("/files/one.bin", b"first file".to_vec());
    s.put("/files/two.bin", b"second file".to_vec());
    s.put("/files/three.bin", b"third file".to_vec());

    // One line is only a URL, one says everything, one is for a file that isn't there. One
    // goes to a directory nothing has made, and one would go among the partial downloads.
    let text = format!(
        "# a batch\n{root}/files/one.bin\n\n{}\n{root}/files/gone.bin\n{}\n{}\n",
        serde_json::json!({
            "sources": [format!("{root}/files/two.bin")],
            "name": "second.bin",
            "size": 11,
            "sha256": sha(b"second file"),
            "priority": 5,
        }),
        serde_json::json!({
            "sources": [format!("{root}/files/three.bin")],
            "dest": out.join("deep/new/three.bin"),
        }),
        serde_json::json!({
            "sources": [format!("{root}/files/three.bin")],
            "name": "sneak.bin",
            "dest": command::partials_dir(&out.join(".part"), &queue).join("one.bin.part"),
        }),
    );
    let defaults = command::Defaults {
        dest_dir: Some(out.clone()),
        max_bytes: Some(1000),
        priority: 0,
        requested_by: "test".into(),
        batch: Some("first".into()),
        max_attempts: 1,
    };
    let jobs = command::parse_jobs(&text, &defaults).unwrap();
    let added = command::add(&producer, &queue, &jobs).await.unwrap();
    assert_eq!((added.listed, added.added, added.already_there), (5, 5, 0));
    // The same file again adds nothing.
    let again = command::add(&producer, &queue, &jobs).await.unwrap();
    assert_eq!((again.added, again.already_there), (0, 5));

    let before = command::status(&service, &queue).await.unwrap();
    assert_eq!((before.total.queued, before.waiting), (5, 5));
    assert_eq!(before.total.bytes_left, 1000 + 11 + 1000 + 1000 + 1000);
    assert_eq!(before.last_run, None);
    let quiet = command::AlertOptions {
        queue: queue.clone(),
        egress: Some(egress.clone()),
        stalled_after: Duration::from_secs(3600),
    };
    assert_eq!(command::alerts(&service, &quiet).await.unwrap(), []);
    // Nothing has worked through it: with no patience at all, that is a stalled queue.
    let impatient = command::AlertOptions {
        stalled_after: Duration::ZERO,
        ..quiet.clone()
    };
    let found = command::alerts(&service, &impatient).await.unwrap();
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(
        (found[0].kind, found[0].subject.as_str()),
        ("stalled", &*queue)
    );
    assert!(found[0].detail.contains("no pass has ever run"));

    let p = policy(
        "standin",
        "requests_per_minute = 60000\nattempts = 1\ndaily_byte_budget = 1000000\n",
    );
    let (_keep, stop) = watch::channel(false);
    let status = command::pass(
        Arc::clone(&service),
        Policies::new(vec![p]).unwrap(),
        a_pass(&queue, &egress, "fetcher-one", dir.path()),
        stop,
    )
    .await
    .unwrap();
    assert_eq!((status.archives, status.fetched_this_run), (5, 3));
    // The byte total is the jobs' listed sizes, as `status` gave them before the pass.
    assert_eq!(status.bytes_total, 1000 + 11 + 1000 + 1000 + 1000);
    // Partials went under the queue's own directory, not beside another queue's.
    let partials = command::partials_dir(&out.join(".part"), &queue);
    assert!(partials.is_dir());
    // The pass made the directory a job named, and wrote nothing among the partials.
    assert_eq!(
        std::fs::read(out.join("deep/new/three.bin")).unwrap(),
        b"third file"
    );
    assert!(!partials.join("one.bin.part").exists());
    let (state, attempts, error) = state_of(&service, &queue, "sneak.bin").await;
    assert_eq!((state.as_str(), attempts), ("exhausted", 0));
    assert!(error.unwrap().contains("inside a directory it reserves"));
    assert_eq!(s.hits("/files/three.bin"), 1);
    assert_eq!(std::fs::read(out.join("one.bin")).unwrap(), b"first file");
    assert_eq!(
        std::fs::read(out.join("second.bin")).unwrap(),
        b"second file"
    );
    assert_eq!(s.hits("/files/one.bin"), 1);

    let after = command::status(&service, &queue).await.unwrap();
    assert_eq!(
        (after.total.done, after.total.exhausted, after.total.queued),
        (3, 2, 0)
    );
    assert_eq!(
        (after.waiting, after.total.bytes_fetched),
        (0, 10 + 11 + 10)
    );
    assert_eq!(after.batches.keys().collect::<Vec<_>>(), ["first"]);
    assert_eq!(after.batches["first"], after.total);
    let last = after.last_run.expect("the pass wrote its status");
    assert_eq!(last.owner, "fetcher-one");
    assert_eq!(last.status["fetched_this_run"], 3);
    // The job that used up its one try and the refused one are all there is to look at; a
    // reader's role sees them.
    let found = command::alerts(&producer, &impatient).await.unwrap();
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(found[0].kind, "exhausted");
    let detail = &found[0].detail;
    assert!(
        detail.starts_with("2 job(s) used up their tries: "),
        "{detail}"
    );
    assert!(
        detail.contains("gone.bin") && detail.contains("sneak.bin"),
        "{detail}"
    );
}

#[tokio::test]
async fn pg_fetch_alerts_name_slowed_budgets_and_checksum_failures() {
    let Some((service, _)) = dbs() else { return };
    let (queue, egress) = (unique("queue"), unique("egress"));
    let p = policy("standin", "requests_per_minute = 60000\n");
    let budgets = PgBudgets::new(Arc::clone(&service), &egress);
    let budget = budgets.of(&p);
    budget.slow_down("test: 429 from the host").await;
    let store = PgJobs::new(Arc::clone(&service), &queue, "one", QueueOptions::default());
    let bad = new_job(
        "bad.bin",
        Path::new("/tmp"),
        "http://127.0.0.1/bad.bin",
        b"bad",
        0,
    )
    .job;
    store
        .checksum_failed(&bad, "size 3, listed 4")
        .await
        .unwrap();

    let o = command::AlertOptions {
        queue: queue.clone(),
        egress: Some(egress.clone()),
        stalled_after: Duration::from_secs(3600),
    };
    let found = command::alerts(&service, &o).await.unwrap();
    let kinds: Vec<_> = found.iter().map(|a| a.kind).collect();
    assert_eq!(kinds, ["slowed", "checksum_failures"], "{found:?}");
    assert_eq!(found[0].subject, format!("{egress}/standin"));
    assert!(found[0].detail.contains("429 from the host"));
    assert!(found[1].detail.starts_with("1 download(s)"));
    assert_eq!(
        command::status(&service, &queue)
            .await
            .unwrap()
            .checksum_failures,
        1
    );
    // Another egress's budget isn't this one's alert.
    let other = command::AlertOptions {
        egress: Some(unique("other")),
        queue: unique("empty"),
        ..o
    };
    assert_eq!(command::alerts(&service, &other).await.unwrap(), []);
}

/// Nothing after the claim makes the directory a file goes in, so a job whose directory
/// can't be made is left for an operator at the claim, with the reason, and the pass goes on.
#[tokio::test]
async fn pg_fetch_a_job_whose_directory_cannot_be_made_is_left_exhausted() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let queue = unique("queue");
    let root = tempfile::tempdir().unwrap();
    let dir = root.path().canonicalize().unwrap();
    // A file where the job's directory would have to be: it resolves under the root, so the
    // roots allow it, and it can't be made a directory.
    std::fs::write(dir.join("taken"), b"a file").unwrap();
    let url = "http://127.0.0.1:9/x";
    let blocked = new_job("blocked.bin", &dir.join("taken"), url, b"a", 5);
    let fine = new_job("fine.bin", &dir.join("new/sub"), url, b"b", 0);
    assert_eq!(
        PgJobs::add(&producer, &queue, &[blocked, fine])
            .await
            .unwrap(),
        2
    );
    let opts = QueueOptions {
        lease: Duration::from_secs(600),
        retry_after: Duration::ZERO,
        dest_roots: vec![dir.clone()],
        ..QueueOptions::default()
    };
    let store = PgJobs::new(Arc::clone(&service), &queue, "one", opts);
    // The blocked job is first by priority; the claim passes over it and gives the next.
    let claimed = store.claim().await.unwrap().unwrap();
    assert_eq!(claimed.name, "fine.bin");
    assert!(dir.join("new/sub").is_dir());
    let (state, attempts, error) = state_of(&service, &queue, "blocked.bin").await;
    assert_eq!((state.as_str(), attempts), ("exhausted", 0));
    let error = error.unwrap();
    assert!(
        error.contains("can't create the destination directory"),
        "{error}"
    );
    assert!(error.contains("taken"), "{error}");
    assert!(dir.join("taken").is_file());
    // It is not offered again in this pass, and no claim is left on it.
    assert!(store.claim().await.unwrap().is_none());
    let held: i64 = service
        .client()
        .await
        .unwrap()
        .query_one(
            "SELECT count(*) FROM usnm_fetch.jobs
             WHERE queue=$1 AND name='blocked.bin' AND claimed_by IS NOT NULL",
            &[&queue],
        )
        .await
        .unwrap()
        .get(0);
    assert_eq!(held, 0);
}

/// A claim and a settlement take turns, so a claim never reads the list of jobs this pass
/// put back before a job that is being put back is on it. Workers that claim and put back at
/// once, with no wait before a job may be tried again, each get every job at most once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pg_fetch_a_pass_never_claims_again_what_it_is_putting_back() {
    let Some((service, producer)) = dbs() else {
        return;
    };
    let queue = unique("queue");
    let root = tempfile::tempdir().unwrap();
    let dir = root.path().canonicalize().unwrap();
    const JOBS: usize = 40;
    let jobs: Vec<NewJob> = (0..JOBS)
        .map(|i| {
            let mut job = new_job(
                &format!("{i:02}.bin"),
                &dir,
                "http://127.0.0.1:9/x",
                b"a",
                0,
            );
            job.max_attempts = 100;
            job
        })
        .collect();
    assert_eq!(PgJobs::add(&producer, &queue, &jobs).await.unwrap(), JOBS);
    let opts = QueueOptions {
        lease: Duration::from_secs(600),
        retry_after: Duration::ZERO,
        dest_roots: vec![dir.clone()],
        ..QueueOptions::default()
    };
    let store = Arc::new(PgJobs::new(Arc::clone(&service), &queue, "one", opts));
    let mut workers = Vec::new();
    for worker in 0..4 {
        let store = Arc::clone(&store);
        workers.push(tokio::spawn(async move {
            let mut taken = Vec::new();
            while let Some(job) = store.claim().await.unwrap() {
                taken.push(job.name.clone());
                // Half are put down unworked and half fail: both put the job back.
                if (taken.len() + worker) % 2 == 0 {
                    store.release(&job).await.unwrap();
                } else {
                    let failed = Attempt::Failed {
                        message: format!("{}: no source gave it", job.name),
                    };
                    store.finished(&job, &failed).await.unwrap();
                }
            }
            taken
        }));
    }
    let mut taken = Vec::new();
    for worker in workers {
        taken.extend(worker.await.unwrap());
    }
    taken.sort();
    let want: Vec<String> = (0..JOBS).map(|i| format!("{i:02}.bin")).collect();
    assert_eq!(taken, want, "each job once in the pass");
    let rows = service
        .client()
        .await
        .unwrap()
        .query(
            "SELECT state, attempts, claim_no FROM usnm_fetch.jobs WHERE queue=$1",
            &[&queue],
        )
        .await
        .unwrap();
    assert_eq!(rows.len(), JOBS);
    for row in rows {
        assert_eq!(row.get::<_, String>(0), "queued");
        assert!(row.get::<_, i32>(1) <= 1);
        assert_eq!(row.get::<_, i64>(2), 1);
    }
}
