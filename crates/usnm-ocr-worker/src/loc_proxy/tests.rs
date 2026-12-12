use super::*;
use axum::body::Body;
use axum::extract::connect_info::MockConnectInfo;
use axum::http::Request;
use std::sync::atomic::{AtomicUsize, Ordering};
use tower::ServiceExt;

/// A stand-in for LoC on a local port, reached as `tile.loc.gov`.
async fn upstream(hits: Arc<AtomicUsize>) -> u16 {
    let app = Router::new()
        .route(
            "/ok.jp2",
            get({
                let hits = hits.clone();
                move || async move {
                    hits.fetch_add(1, Ordering::SeqCst);
                    ([(header::CONTENT_TYPE, "image/jp2")], "JP2BYTES")
                }
            }),
        )
        .route(
            "/gone",
            get({
                let hits = hits.clone();
                move || async move {
                    hits.fetch_add(1, Ordering::SeqCst);
                    StatusCode::NOT_FOUND
                }
            }),
        )
        .route(
            "/challenge",
            get({
                let hits = hits.clone();
                move || async move {
                    hits.fetch_add(1, Ordering::SeqCst);
                    ([("cf-mitigated", "challenge")], "<html></html>")
                }
            }),
        );
    let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = l.local_addr().unwrap().port();
    tokio::spawn(async move { axum::serve(l, app).await.unwrap() });
    port
}

struct Rig {
    app: Router,
    pacer: Arc<GlobalPacer>,
    hits: Arc<AtomicUsize>,
    port: u16,
    _dir: tempfile::TempDir,
}

async fn rig(gap_ms: u64, max_wait: Duration) -> Rig {
    let dir = tempfile::tempdir().unwrap();
    let hits = Arc::new(AtomicUsize::new(0));
    let port = upstream(hits.clone()).await;
    let pacer = Arc::new(GlobalPacer::with_gaps(
        dir.path().join("pacer.json"),
        Duration::from_millis(gap_ms),
        Duration::from_millis(gap_ms * 2),
    ));
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .resolve("tile.loc.gov", SocketAddr::from(([127, 0, 0, 1], port)))
        .build()
        .unwrap();
    let opts = ProxyOptions {
        pacer: pacer.clone(),
        cache: dir.path().join("cache"),
        allow: vec!["127.0.0.0/8".parse().unwrap()],
        max_wait,
        max_bytes: 1 << 20,
        client,
        allow_http: true,
    };
    let app = router(opts).layer(MockConnectInfo(SocketAddr::from(([127, 0, 0, 1], 9))));
    Rig {
        app,
        pacer,
        hits,
        port,
        _dir: dir,
    }
}

impl Rig {
    async fn get(&self, path: &str, extra: &str) -> (StatusCode, HeaderMap, String) {
        let url = format!("http://tile.loc.gov:{}{path}", self.port);
        let uri = format!("/loc?url={}{extra}", urlencode(&url));
        let req = Request::get(uri)
            .header("x-usnm-caller", "chr-2128")
            .body(Body::empty())
            .unwrap();
        let resp = self.app.clone().oneshot(req).await.unwrap();
        let status = resp.status();
        let headers = resp.headers().clone();
        let body = axum::body::to_bytes(resp.into_body(), 1 << 20)
            .await
            .unwrap();
        (status, headers, String::from_utf8_lossy(&body).into_owned())
    }
}

fn urlencode(s: &str) -> String {
    s.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' => (b as char).to_string(),
            _ => format!("%{b:02X}"),
        })
        .collect()
}

#[tokio::test]
async fn second_read_comes_from_the_cache() {
    let r = rig(10, Duration::from_secs(5)).await;
    let (s1, h1, b1) = r.get("/ok.jp2", "").await;
    let (s2, h2, b2) = r.get("/ok.jp2", "").await;
    assert_eq!((s1, s2), (StatusCode::OK, StatusCode::OK));
    assert_eq!((b1.as_str(), b2.as_str()), ("JP2BYTES", "JP2BYTES"));
    assert_eq!(h1["x-usnm-cache"], "miss");
    assert_eq!(h2["x-usnm-cache"], "hit");
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn not_found_is_cached_too() {
    let r = rig(10, Duration::from_secs(5)).await;
    assert_eq!(r.get("/gone", "").await.0, StatusCode::NOT_FOUND);
    assert_eq!(r.get("/gone", "").await.0, StatusCode::NOT_FOUND);
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn a_challenge_slows_the_shared_budget_and_stops_fetches() {
    let r = rig(10, Duration::from_secs(5)).await;
    let (s, h, _) = r.get("/challenge", "").await;
    assert_eq!(s, StatusCode::SERVICE_UNAVAILABLE);
    assert!(h.contains_key(header::RETRY_AFTER));
    assert!(r.pacer.slowed().unwrap().is_some());
    let (s, _, _) = r.get("/ok.jp2", "").await;
    assert_eq!(s, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        r.hits.load(Ordering::SeqCst),
        1,
        "nothing goes upstream while slowed"
    );
}

#[tokio::test]
async fn fail_fast_refuses_without_taking_a_slot() {
    let r = rig(60_000, Duration::from_secs(5)).await;
    assert_eq!(r.get("/ok.jp2", "").await.0, StatusCode::OK);
    let next = r.pacer.state().unwrap().next_ms;
    let (s, h, _) = r.get("/gone", "&wait=0").await;
    assert_eq!(s, StatusCode::SERVICE_UNAVAILABLE);
    assert!(h.contains_key(header::RETRY_AFTER));
    assert_eq!(r.pacer.state().unwrap().next_ms, next);
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn other_hosts_are_refused() {
    let r = rig(10, Duration::from_secs(5)).await;
    let req = Request::get(format!("/loc?url={}", urlencode("https://example.com/x")))
        .body(Body::empty())
        .unwrap();
    let resp = r.app.clone().oneshot(req).await.unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    assert!(loc_host("tile.loc.gov") && loc_host("LOC.GOV.") && !loc_host("evilloc.gov"));
}

#[test]
fn nets_match_their_range() {
    let n: Net = "198.51.0.0/16".parse().unwrap();
    assert!(n.contains(&"198.51.100.4".parse().unwrap()));
    assert!(!n.contains(&"198.52.0.1".parse().unwrap()));
}
