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
            "/page",
            get({
                let hits = hits.clone();
                move || async move {
                    hits.fetch_add(1, Ordering::SeqCst);
                    (
                        [
                            (header::CONTENT_TYPE, "text/html"),
                            (header::SERVER, "cloudflare"),
                        ],
                        "<html>an ordinary page</html>",
                    )
                }
            }),
        )
        .route(
            "/slow",
            get({
                let hits = hits.clone();
                move || async move {
                    hits.fetch_add(1, Ordering::SeqCst);
                    tokio::time::sleep(Duration::from_millis(300)).await;
                    "SLOW"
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
    shared: Arc<Shared>,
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
    let (shared, app) = app_for(opts);
    Rig {
        app,
        shared,
        pacer,
        hits,
        port,
        _dir: dir,
    }
}

fn app_for(opts: ProxyOptions) -> (Arc<Shared>, Router) {
    let shared = Arc::new(Shared {
        opts,
        counts: Mutex::new(BTreeMap::new()),
        inflight: Mutex::default(),
    });
    let app = routes(shared.clone()).layer(MockConnectInfo(SocketAddr::from(([127, 0, 0, 1], 9))));
    (shared, app)
}

impl Rig {
    async fn get(&self, path: &str, extra: &str) -> (StatusCode, HeaderMap, String) {
        self.get_at(self.port, path, extra).await
    }

    async fn get_at(&self, port: u16, path: &str, extra: &str) -> (StatusCode, HeaderMap, String) {
        let url = format!("http://tile.loc.gov:{port}{path}");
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
        "nothing goes upstream while the push-back hold lasts"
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

#[tokio::test]
async fn a_slowed_budget_still_serves_at_the_slow_rate() {
    let r = rig(10, Duration::from_secs(5)).await;
    r.pacer.slow_down("a test push-back");
    let (s, _, b) = r.get("/ok.jp2", "").await;
    assert_eq!((s, b.as_str()), (StatusCode::OK, "JP2BYTES"));
    assert!(r.pacer.slowed().unwrap().is_some());
}

#[tokio::test]
async fn an_ordinary_html_page_is_not_a_push_back() {
    let r = rig(10, Duration::from_secs(5)).await;
    let (s, h, _) = r.get("/page", "").await;
    assert_eq!(s, StatusCode::OK);
    assert_eq!(h["x-usnm-cache"], "miss");
    assert!(r.pacer.slowed().unwrap().is_none());
    assert_eq!(r.get("/page", "").await.1["x-usnm-cache"], "hit");
}

#[tokio::test]
async fn requests_for_one_url_share_one_fetch() {
    let r = rig(10, Duration::from_secs(5)).await;
    let (a, b) = tokio::join!(r.get("/slow", ""), r.get("/slow", ""));
    assert_eq!((a.0, b.0), (StatusCode::OK, StatusCode::OK));
    let mut caches = [
        a.1["x-usnm-cache"].to_str().unwrap().to_owned(),
        b.1["x-usnm-cache"].to_str().unwrap().to_owned(),
    ];
    caches.sort();
    assert_eq!(caches, ["hit", "miss"]);
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
    assert!(
        r.shared.inflight.lock().unwrap().is_empty(),
        "no per-URL lock is left behind"
    );
}

#[tokio::test]
async fn many_requests_for_one_url_leave_no_lock_behind() {
    let r = rig(10, Duration::from_secs(5)).await;
    let g = || r.get("/slow", "");
    let (a, b, c, d, e, f) = tokio::join!(g(), g(), g(), g(), g(), g());
    assert!([a, b, c, d, e, f].iter().all(|x| x.0 == StatusCode::OK));
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
    assert!(r.shared.inflight.lock().unwrap().is_empty());
}

#[tokio::test]
async fn no_wait_takes_an_idle_budget() {
    let r = rig(10, Duration::from_secs(5)).await;
    let (s, h, b) = r.get("/ok.jp2", "&wait=0").await;
    assert_eq!((s, b.as_str()), (StatusCode::OK, "JP2BYTES"));
    assert_eq!(h["x-usnm-cache"], "miss");
    assert_eq!(r.hits.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn a_cached_answer_over_a_smaller_cap_is_not_served() {
    let r = rig(10, Duration::from_secs(5)).await;
    assert_eq!(r.get("/ok.jp2", "").await.0, StatusCode::OK);
    // The same cache under a cap below the 8-byte body.
    let mut opts = r.shared.opts.clone();
    opts.max_bytes = 4;
    let (_, app) = app_for(opts);
    let small = Rig { app, ..r };
    let (s, _, b) = small.get("/ok.jp2", "").await;
    assert_eq!(s, StatusCode::BAD_GATEWAY);
    assert!(b.contains("over the 4-byte cap"), "{b}");
    assert_eq!(small.hits.load(Ordering::SeqCst), 1, "not fetched again");
}

/// An upstream that sends a chunked body with no `Content-Length`, far
/// past the proxy's cap; returns its port.
async fn endless_chunks() -> u16 {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = l.local_addr().unwrap().port();
    tokio::spawn(async move {
        while let Ok((mut c, _)) = l.accept().await {
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let _ = c.read(&mut buf).await;
                let head = "HTTP/1.1 200 OK\r\nContent-Type: image/jp2\r\nTransfer-Encoding: chunked\r\n\r\n";
                if c.write_all(head.as_bytes()).await.is_err() {
                    return;
                }
                let chunk = vec![b'x'; 64 * 1024];
                for _ in 0..64 {
                    let frame =
                        [format!("{:x}\r\n", chunk.len()).as_bytes(), &chunk, b"\r\n"].concat();
                    if c.write_all(&frame).await.is_err() {
                        return;
                    }
                }
                let _ = c.write_all(b"0\r\n\r\n").await;
            });
        }
    });
    port
}

#[tokio::test]
async fn a_chunked_answer_over_the_cap_is_cut_off() {
    let r = rig(10, Duration::from_secs(5)).await;
    let port = endless_chunks().await;
    let (s, h, _) = r.get_at(port, "/big.jp2", "").await;
    assert_eq!(s, StatusCode::BAD_GATEWAY);
    assert!(!h.contains_key("x-usnm-cache"));
    assert_eq!(
        r.get_at(port, "/big.jp2", "").await.0,
        StatusCode::BAD_GATEWAY
    );
}

#[tokio::test]
async fn stats_are_for_allowed_clients_only() {
    let r = rig(10, Duration::from_secs(5)).await;
    let get_stats = |app: Router| async move {
        let req = Request::get("/loc/stats").body(Body::empty()).unwrap();
        app.oneshot(req).await.unwrap().status()
    };
    assert_eq!(get_stats(r.app.clone()).await, StatusCode::OK);
    let dir = tempfile::tempdir().unwrap();
    let outside = router(ProxyOptions {
        pacer: r.pacer.clone(),
        cache: dir.path().join("cache"),
        allow: vec!["127.0.0.0/8".parse().unwrap()],
        max_wait: Duration::from_secs(5),
        max_bytes: 1 << 20,
        client: reqwest::Client::new(),
        allow_http: true,
    })
    .layer(MockConnectInfo(SocketAddr::from(([198, 51, 100, 7], 9))));
    assert_eq!(get_stats(outside).await, StatusCode::FORBIDDEN);
}
