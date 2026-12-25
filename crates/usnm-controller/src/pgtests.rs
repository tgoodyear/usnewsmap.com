//! Against a live PostgreSQL with `scripts/onprem/queue/controller.sql`: `USNM_TEST_CONTROLLER`
//! is the location of the `controller_service` role. Skipped when unset, unless
//! `USNM_TEST_CONTROLLER_REQUIRED` is set. Each test uses plans of its own, but a claim takes any
//! plan's job, so the tests run one at a time.

use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use crate::config::{Config, Plan};
use crate::db::Db;
use crate::jobs::{self, Kind};
use crate::refill::{self, Decision, Step};
use crate::scheduler::observe;
use crate::status::{AppCounts, Apps, StatusPage};

static ONE_AT_A_TIME: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
const AGAIN: Duration = Duration::from_secs(600);
const LEASE: Duration = Duration::from_secs(60);

fn location() -> Option<String> {
    match std::env::var("USNM_TEST_CONTROLLER") {
        Ok(location) => Some(location),
        Err(_) => {
            assert!(
                std::env::var_os("USNM_TEST_CONTROLLER_REQUIRED").is_none(),
                "USNM_TEST_CONTROLLER is not set"
            );
            None
        }
    }
}

/// An empty job table, and a plan no other test uses.
async fn fixture() -> Option<(Db, Config)> {
    static N: AtomicU32 = AtomicU32::new(0);
    let db = Db::new(&location()?).unwrap();
    db.transaction(async |t| Ok(t.execute("DELETE FROM usnm_controller.jobs", &[]).await?))
        .await
        .unwrap();
    let ms = std::time::UNIX_EPOCH.elapsed().unwrap().as_millis();
    let n = N.fetch_add(1, Ordering::Relaxed);
    let plan = Plan {
        plan: format!("t-{}-{ms}-{n}", std::process::id()),
        app: "app".into(),
        low_unsent: 100,
    };
    let config = Config {
        server_status_url: "https://unused.invalid/".into(),
        plans: vec![plan],
    };
    Some((db, config))
}

fn counts(unsent: u64) -> Apps {
    Apps::from([(
        "app".to_owned(),
        AppCounts {
            unsent,
            in_progress: 5,
        },
    )])
}

/// A status page on this machine whose unsent count the test sets. None answers 503.
async fn page(unsent: Arc<StdMutex<Option<u64>>>) -> StatusPage {
    use axum::http::StatusCode;
    let app = axum::Router::new().route(
        "/",
        axum::routing::get(move || {
            let unsent = *unsent.lock().unwrap();
            async move {
                match unsent {
                    Some(n) => (StatusCode::OK, format!("<server_status><tasks_by_app><app><name>app</name><unsent>{n}</unsent><in_progress>1</in_progress></app></tasks_by_app></server_status>")),
                    None => (StatusCode::SERVICE_UNAVAILABLE, String::new()),
                }
            }
        }),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/", listener.local_addr().unwrap());
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    StatusPage::new(&url).unwrap()
}

async fn end_lease(db: &Db, id: i64) {
    db.transaction(async |t| {
        Ok(t.execute(
            "UPDATE usnm_controller.jobs SET claim_expires = now() - interval '1 s' WHERE id=$1",
            &[&id],
        )
        .await?)
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn pg_controller_a_low_plan_gets_one_job_and_one_decision() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some((db, config)) = fixture().await else {
        return;
    };
    let unsent = Arc::new(StdMutex::new(Some(100)));
    let page = page(Arc::clone(&unsent)).await;
    let plan = config.plans[0].plan.clone();

    assert_eq!(observe(&db, &config, &counts(101), AGAIN).await.unwrap(), 0);
    assert_eq!(observe(&db, &config, &Apps::new(), AGAIN).await.unwrap(), 0);
    assert_eq!(
        refill::step(&db, &config, &page, "w").await.unwrap(),
        Step::Idle
    );

    // At the mark counts as low; looking again adds nothing.
    assert_eq!(observe(&db, &config, &counts(100), AGAIN).await.unwrap(), 1);
    assert_eq!(observe(&db, &config, &counts(90), AGAIN).await.unwrap(), 0);
    // An empty queue raises the waiting job, once.
    assert_eq!(observe(&db, &config, &counts(0), AGAIN).await.unwrap(), 1);
    assert_eq!(observe(&db, &config, &counts(0), AGAIN).await.unwrap(), 0);

    let decided = refill::step(&db, &config, &page, "w").await.unwrap();
    assert_eq!(decided, Step::Decided(Decision::WouldRefill));
    // Still low: no new job until AGAIN has passed.
    assert_eq!(observe(&db, &config, &counts(3), AGAIN).await.unwrap(), 0);
    assert_eq!(
        observe(&db, &config, &counts(3), Duration::ZERO)
            .await
            .unwrap(),
        1
    );
    // Filled meanwhile: the worker reads the count again rather than trust the row.
    *unsent.lock().unwrap() = Some(500);
    let decided = refill::step(&db, &config, &page, "w").await.unwrap();
    assert_eq!(decided, Step::Decided(Decision::NotNeeded));

    assert_eq!(observe(&db, &config, &counts(500), AGAIN).await.unwrap(), 0);
    let rows = db
        .transaction(async |t| {
            Ok(t.query(
                "SELECT unsent, min_unsent, decided_at IS NOT NULL, ended_at IS NOT NULL
                 FROM usnm_controller.low_periods WHERE plan=$1",
                &[&plan],
            )
            .await?)
        })
        .await
        .unwrap();
    assert_eq!(rows.len(), 1);
    let row = &rows[0];
    assert_eq!((row.get::<_, i64>(0), row.get::<_, i64>(1)), (100, 0));
    assert!(row.get::<_, bool>(2) && row.get::<_, bool>(3));

    // A new low period is not held back by the job that ended in the last one.
    assert_eq!(observe(&db, &config, &counts(1), AGAIN).await.unwrap(), 1);
}

#[tokio::test]
async fn pg_controller_a_lost_claim_changes_nothing() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some((db, config)) = fixture().await else {
        return;
    };
    observe(&db, &config, &counts(1), AGAIN).await.unwrap();
    let claim = || jobs::claim(&db, Kind::Refill, "w", LEASE);
    let first = claim().await.unwrap().unwrap();
    assert!(claim().await.unwrap().is_none(), "claimed twice");
    assert!(jobs::heartbeat(&db, &first, LEASE).await.unwrap());
    end_lease(&db, first.id).await;
    let second = claim().await.unwrap().unwrap();
    assert_eq!((second.id, second.claim_no), (first.id, first.claim_no + 1));

    assert!(!jobs::heartbeat(&db, &first, LEASE).await.unwrap());
    assert!(!jobs::fail(&db, &first, "late").await.unwrap());
    let done = serde_json::json!({});
    let finish = async |job| {
        db.transaction(async |t| jobs::finish(t, job, &done).await)
            .await
            .unwrap()
    };
    assert!(!finish(&first).await);
    assert!(finish(&second).await);
    assert!(!finish(&second).await, "ended twice");
}

#[tokio::test]
async fn pg_controller_a_failing_job_waits_and_then_stops() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some((db, config)) = fixture().await else {
        return;
    };
    let page = page(Arc::new(StdMutex::new(None))).await;
    observe(&db, &config, &counts(1), AGAIN).await.unwrap();
    for _ in 0..5 {
        assert_eq!(
            refill::step(&db, &config, &page, "w").await.unwrap(),
            Step::PutBack
        );
        // Not before its wait is over.
        assert_eq!(
            refill::step(&db, &config, &page, "w").await.unwrap(),
            Step::Idle
        );
        db.transaction(async |t| {
            Ok(
                t.execute("UPDATE usnm_controller.jobs SET not_before=now()", &[])
                    .await?,
            )
        })
        .await
        .unwrap();
    }
    assert_eq!(
        refill::step(&db, &config, &page, "w").await.unwrap(),
        Step::Idle
    );
    let state: String = db
        .transaction(async |t| {
            Ok(t.query_one("SELECT state FROM usnm_controller.jobs", &[])
                .await?
                .get(0))
        })
        .await
        .unwrap();
    assert_eq!(state, "exhausted");
    // It holds nothing up: the plan gets another job.
    assert_eq!(
        observe(&db, &config, &counts(1), Duration::ZERO)
            .await
            .unwrap(),
        1
    );
}

#[tokio::test]
async fn pg_controller_a_new_job_wakes_an_idle_worker() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some((db, config)) = fixture().await else {
        return;
    };
    let worker = Db::new(&location().unwrap()).unwrap();
    assert!(jobs::claim(&worker, Kind::Refill, "w", LEASE)
        .await
        .unwrap()
        .is_none());
    let waited = std::time::Instant::now();
    let ((), added) = tokio::join!(worker.wait(Duration::from_secs(20)), async {
        tokio::time::sleep(Duration::from_millis(200)).await;
        observe(&db, &config, &counts(1), AGAIN).await.unwrap()
    });
    assert_eq!(added, 1);
    assert!(waited.elapsed() < Duration::from_secs(10), "not woken");
    assert!(jobs::claim(&worker, Kind::Refill, "w", LEASE)
        .await
        .unwrap()
        .is_some());
}

#[tokio::test]
async fn pg_controller_a_failed_transaction_writes_nothing_and_the_next_one_works() {
    let _one = ONE_AT_A_TIME.lock().await;
    let Some((db, _)) = fixture().await else {
        return;
    };
    let failed = db
        .transaction(async |t| -> anyhow::Result<()> {
            t.execute(
                "INSERT INTO usnm_controller.jobs(kind, plan) VALUES('refill', 'p')",
                &[],
            )
            .await?;
            anyhow::bail!("stop")
        })
        .await;
    assert!(failed.is_err());
    assert!(jobs::claim(&db, Kind::Refill, "w", LEASE)
        .await
        .unwrap()
        .is_none());
}
